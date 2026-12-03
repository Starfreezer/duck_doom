#!/usr/bin/env python3
"""DoomDB B05: prepared plan reuse diagnostic. Run beside wireframe.py.
Read-only Doom DB; synthetic tables are TEMP. Default optimizers, one thread.
Native C API is optional, isolated in a subprocess, same engine version required.
No external dependency beyond the existing project environment.
"""
import argparse
import ctypes as C
import csv
import hashlib
import importlib.util
import json
import math
import os
import platform
import random
import re
import statistics
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

PARAM = re.compile(r'\$(\d+)\b')
SETUP = [
    'CREATE TEMP TABLE b05_a AS SELECT i::INTEGER id, (i%64)::INTEGER k, (i%17)::INTEGER v FROM range(4096) t(i)',
    'CREATE TEMP TABLE b05_b AS SELECT i::INTEGER k, (i%9)::INTEGER w FROM range(64) t(i)',
]
PY_MODES = ('python_direct', 'sql_prepared')
NATIVE_MODES = ('native_direct', 'native_prepared')

def now(): return perf_counter_ns()
def ms(a,b): return (b-a)/1e6

def dump(path,obj):
    path.write_text(json.dumps(obj,indent=2,allow_nan=False),encoding='utf-8')

def csv_out(path,rows):
    if rows:
        fields=list(dict.fromkeys(k for row in rows for k in row))
        with path.open('w',newline='',encoding='utf-8') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)

def lit(v):
    if type(v) is int:
        if not -2**31 <= v < 2**31: raise ValueError('Integer out of range')
        return f'CAST({v} AS INTEGER)'
    v=float(v)
    if not math.isfinite(v): raise ValueError('Non-finite argument')
    return f'CAST({v!r} AS DOUBLE)'

def inline(sql,params):
    ids={int(m.group(1)) for m in PARAM.finditer(sql)}
    if ids != set(range(1,len(params)+1)): raise ValueError(f'Parameter mismatch: {ids}')
    return PARAM.sub(lambda m:lit(params[int(m.group(1))-1]),sql)

def prefix(sql,stage,tail):
    lines=sql.splitlines(); marker=f'-- @test-cut: {stage}'
    hits=[i for i,line in enumerate(lines) if line.strip()==marker]
    if len(hits)!=1: raise ValueError(f'Expected unique marker {marker}')
    return '\n'.join(lines[:hits[0]])+'\n'+tail

def cases(sql,world,spawn):
    x,y,z,a=spawn
    poses=[world+[x,y,z,(a+i)%360] for i in (0,10,90,180)]
    p=[[],[],[],[]]; q=[[n] for n in (16,32,48,8)]
    def make(name,query,params):
        return dict(name=name,sql=query,params=params)
    result=[make('select42','SELECT 42::BIGINT',p),
        make('range_sum','SELECT SUM(i)::BIGINT FROM range(1000) t(i)',p),
        make('table_scan','SELECT SUM(v)::BIGINT FROM b05_a',p),
        make('filter','SELECT SUM(v)::BIGINT FROM b05_a WHERE k < $1::INTEGER',q),
        make('join','SELECT SUM(a.v*b.w)::BIGINT FROM b05_a a JOIN b05_b b USING(k) WHERE a.k < $1::INTEGER',q),
        make('ctes','''WITH a AS (SELECT * FROM b05_a WHERE k < $1::INTEGER),
        j AS (SELECT a.k, a.v*b.w AS v FROM a JOIN b05_b b USING(k)),
        g AS (SELECT k, SUM(v)::BIGINT v FROM j GROUP BY k)
        SELECT SUM(g.v)::BIGINT FROM g JOIN b05_b b USING(k) WHERE b.w >= 0''',q),
        make('bsp_prefix',prefix(sql,'bsp_order','SELECT ssector_id,bsp_seq FROM bsp_order ORDER BY bsp_seq,ssector_id'),poses),
        make('projected_prefix',prefix(sql,'projected','SELECT seg_id,screen_x1,screen_x2,invx1,invx2 FROM projected ORDER BY seg_id'),poses),
        make('wireframe',sql,poses),
        make('wireframe_constant',inline(sql,poses[0]),p)]
    for case in result:
        for params in case['params']: inline(case['sql'],params)
    return result

def check_rows(actual,expected,label):
    if len(actual)!=len(expected): raise AssertionError(f'{label}: row count {len(actual)} != {len(expected)}')
    for ar,er in zip(actual,expected):
        if len(ar)!=len(er): raise AssertionError(f'{label}: column count')
        for a,e in zip(ar,er):
            if a is None or e is None or type(e) is int: ok=a==e
            else: ok=math.isclose(a,e,rel_tol=1e-10,abs_tol=1e-8)
            if not ok: raise AssertionError(f'{label}: {ar!r} != {er!r}')

class PythonConn:
    def __init__(self,db):
        import duckdb
        self.con=duckdb.connect(db,read_only=True,config={'threads':'1'})
    def command(self,sql): self.con.execute(sql).fetchall()
    def direct(self,sql,params): return self.con.execute(sql,params).fetchall()
    def prepare(self,sql): self.command('PREPARE b05_stmt AS '+sql)
    def run(self,mode,sql,params):
        t=now()
        if mode=='sql_prepared':
            command='EXECUTE b05_stmt'+('('+','.join(map(lit,params))+')' if params else '')
            cursor=self.con.execute(command)
        else: cursor=self.con.execute(sql,params)
        e=now(); rows=cursor.fetchall(); f=now()
        return rows,dict(bind_ms=None,execute_ms=ms(t,e),fetch_ms=ms(e,f),total_ms=ms(t,f))
    def close(self): self.con.close()

# Stable C API v1 duckdb_result layout, verified against duckdb.h. Accessors
# only: do not read deprecated fields. All native calls run in a child process.
class Result(C.Structure):
    _fields_=[('deprecated_column_count',C.c_uint64),('deprecated_row_count',C.c_uint64),
              ('deprecated_rows_changed',C.c_uint64),('deprecated_columns',C.c_void_p),
              ('deprecated_error_message',C.c_void_p),('internal_data',C.c_void_p)]

class NativeAPI:
    def __init__(self,path,version):
        self.lib=C.CDLL(path); self.path=path
        H=C.c_void_p; P=C.POINTER(H); R=C.POINTER(Result); U=C.c_uint64; S=C.c_char_p
        def f(name,ret,*args):
            fn=getattr(self.lib,'duckdb_'+name); fn.restype=ret; fn.argtypes=list(args); setattr(self,name,fn)
        f('library_version',S); self.version=self.library_version().decode()
        if self.version.lstrip('v')!=version.lstrip('v'): raise RuntimeError(f'Version mismatch: C {self.version} vs Python {version}')
        f('create_config',C.c_int,P); f('set_config',C.c_int,H,S,S); f('destroy_config',None,P)
        f('open_ext',C.c_int,S,P,H,P); f('close',None,P); f('connect',C.c_int,H,P); f('disconnect',None,P); f('free',None,H)
        f('query',C.c_int,H,S,R); f('destroy_result',None,R); f('result_error',S,R)
        f('row_count',U,R); f('column_count',U,R); f('value_is_null',C.c_bool,R,U,U)
        f('value_int64',C.c_int64,R,U,U); f('value_double',C.c_double,R,U,U)
        f('prepare',C.c_int,H,S,P); f('destroy_prepare',None,P); f('prepare_error',S,H); f('nparams',U,H)
        f('bind_int32',C.c_int,H,U,C.c_int32); f('bind_double',C.c_int,H,U,C.c_double)
        f('execute_prepared',C.c_int,H,R)

def require(code,msg):
    if code!=0: raise RuntimeError(msg)

class NativeConn:
    def __init__(self,api,db,integer_columns):
        self.a=api; self.db=C.c_void_p(); self.con=C.c_void_p(); self.stmt=C.c_void_p(); self.ints=integer_columns
        config=C.c_void_p(); error=C.c_void_p()
        try:
            require(api.create_config(C.byref(config)),'create_config failed')
            require(api.set_config(config,b'access_mode',b'read_only'),'read_only setting failed')
            require(api.set_config(config,b'threads',b'1'),'threads setting failed')
            rc=api.open_ext(os.fsencode(db),C.byref(self.db),config,C.byref(error))
            require(rc,C.string_at(error).decode(errors='replace') if error.value else 'open failed')
            require(api.connect(self.db,C.byref(self.con)),'connect failed')
        except BaseException:
            self.close(); raise
        finally:
            if error.value: api.free(error)
            api.destroy_config(C.byref(config))
    def error(self,r): return (self.a.result_error(C.byref(r)) or b'query failed').decode(errors='replace')
    def command(self,sql):
        r=Result()
        try:
            require(self.a.query(self.con,sql.encode(),C.byref(r)),self.error(r))
        finally: self.a.destroy_result(C.byref(r))
    def prepare(self,sql):
        rc=self.a.prepare(self.con,sql.encode(),C.byref(self.stmt))
        require(rc,(self.a.prepare_error(self.stmt) or b'prepare failed').decode(errors='replace'))
    def run(self,mode,sql,params):
        a=self.a; r=Result(); rp=C.byref(r); t=now()
        try:
            if mode=='native_prepared':
                if a.nparams(self.stmt)!=len(params): raise RuntimeError('Native parameter count mismatch')
                for i,v in enumerate(params,1):
                    fn=a.bind_int32 if type(v) is int else a.bind_double
                    require(fn(self.stmt,i,v),f'Native bind {i} failed')
                b=now(); rc=a.execute_prepared(self.stmt,rp)
            else:
                command=inline(sql,params).encode(); b=now(); rc=a.query(self.con,command,rp)
            e=now(); require(rc,self.error(r) if rc else '')
            rows=[tuple(None if a.value_is_null(rp,col,row) else
                        (a.value_int64 if col in self.ints else a.value_double)(rp,col,row)
                        for col in range(a.column_count(rp))) for row in range(a.row_count(rp))]
        finally: a.destroy_result(rp)
        f=now()
        return rows,dict(bind_ms=ms(t,b),execute_ms=ms(b,e),fetch_ms=ms(e,f),total_ms=ms(t,f))
    def close(self):
        if self.stmt.value: self.a.destroy_prepare(C.byref(self.stmt))
        if self.con.value: self.a.disconnect(C.byref(self.con))
        if self.db.value: self.a.close(C.byref(self.db))

def profile_metrics(data):
    def obj(v): return v if isinstance(v,dict) else {}
    q=obj(data.get('query')); opt=obj(data.get('optimizer')); plan=data.get('planner'); phys=data.get('physical_planner')
    def m(*values): return next((v*1000 for v in values if isinstance(v,(int,float))),None)
    return dict(profile_sql=str(q.get('sql',data.get('query_name','')))[:180],
                latency_ms=m(q.get('total_time'),data.get('latency')),
                planner_ms=m(obj(plan).get('total_time'),q.get('planner_time'),plan,data.get('planner_time')),
                optimizer_ms=m(opt.get('total_time'),q.get('optimizer_time'),data.get('all_optimizers')),
                physical_planner_ms=m(obj(phys).get('total_time'),q.get('physical_planner_time'),phys),
                cpu_ms=m(q.get('cpu_time'),data.get('cpu_time')))

def profile(conn,case,mode,tx,folder,expected):
    # Profile once after the unprofiled samples. The prepared handle and
    # transaction remain unchanged. No intervening SQL between captures.
    # Enabling profiling may itself affect reuse; retain that caveat.
    capture=folder/'capture.json'; out=[]; errors=[]
    try:
        conn.command("SET profiling_mode = 'detailed'")
        conn.command("SET profiling_coverage = 'ALL'")
        conn.command("SET enable_profiling = 'json'")
        conn.command("SET profiling_output = '"+str(capture.resolve()).replace("'","''")+"'")
        for label,i in [('same_1',0),('same_2',0),('changed_1',1),('changed_2',1)]:
            capture.unlink(missing_ok=True)
            rows,timing=conn.run(mode,case['sql'],case['params'][i]); check_rows(rows,expected[i],label)
            entry=dict(case=case['name'],method=mode,transaction=tx,observation=label,wall_ms=timing['total_ms'])
            if not capture.exists():
                errors.append(f'{label}: no profile file produced'); continue
            data=json.loads(capture.read_text()); capture.rename(folder/f'{label}.json')
            out.append(dict(**entry,**profile_metrics(data)))
    except Exception as e: errors.append(str(e))
    finally:
        try: conn.command('PRAGMA disable_profiling')
        except Exception as e: errors.append(f'disable: {e}')
        capture.unlink(missing_ok=True)
    return out,errors

def run_backend(out,job,backend,api=None):
    modes=PY_MODES if backend=='python' else NATIVE_MODES
    configs=[(case,mode,tx) for case in job['cases'] for mode in modes for tx in ('autocommit','single_tx')]
    samples=[]; status=[]; profiles=[]; rng=random.Random(job['seed'])
    for round_id in range(job['rounds']):
        order=configs[:]; rng.shuffle(order)
        for case,mode,tx in order:
            name=case['name']; expected=job['reference'][name]; conn=None; pending=[]
            label=f'{name}/{mode}/{tx}/r{round_id+1}'
            try:
                first=next((row for group in expected for row in group),[])
                ints={i for i,v in enumerate(first) if type(v) is int}
                conn=PythonConn(job['db']) if backend=='python' else NativeConn(api,job['db'],ints)
                for s in SETUP: conn.command(s)
                # PREPARE occurs within the transaction in single_tx mode. Both
                # prepare and all repetitions see one catalog snapshot.
                start=now()
                if tx=='single_tx': conn.command('BEGIN TRANSACTION')
                begin_ms=ms(start,now()) if tx=='single_tx' else None; start=now()
                if mode.endswith('prepared'): conn.prepare(case['sql'])
                prepare_ms=ms(start,now()) if mode.endswith('prepared') else None
                for i in range(job['warmup']):
                    idx=(i//2)%4; rows,_=conn.run(mode,case['sql'],case['params'][idx]); check_rows(rows,expected[idx],label+' warmup')
                # Repeated values and changes appear in the same deterministic sequence.
                for i in range(job['iterations']):
                    idx=(i//2)%4
                    rows,timing=conn.run(mode,case['sql'],case['params'][idx]); check_rows(rows,expected[idx],label)
                    pending.append(dict(case=name,method=mode,transaction=tx,round=round_id+1,frame=i,
                        input_index=idx,input_changed=(None if i==0 else idx!=((i-1)//2)%4) if case['params'][0] else False,
                        rows=len(rows),**timing))
                # Timed samples are complete. Profile the same handle, keeping
                # the explicit transaction open, without adding profile samples
                # to the measured distribution.
                if round_id==job['rounds']-1 and not job['no_profiles']:
                    folder=out/'profiles'/name/mode/tx; folder.mkdir(parents=True,exist_ok=True)
                    try:
                        p,errs=profile(conn,case,mode,tx,folder,expected); profiles.extend(p)
                        if errs: dump(folder/'errors.json',errs)
                    except Exception as e: dump(folder/'errors.json',[str(e)])
                start=now()
                if tx=='single_tx': conn.command('COMMIT')
                commit_ms=ms(start,now()) if tx=='single_tx' else None
                samples.extend(pending)
                status.append(dict(case=name,method=mode,transaction=tx,round=round_id+1,status='ok',prepare_ms=prepare_ms,begin_ms=begin_ms,commit_ms=commit_ms,error=''))
                print(f'{label}: median {statistics.median(s["total_ms"] for s in pending):.3f} ms',flush=True)
            except Exception as e:
                status.append(dict(case=name,method=mode,transaction=tx,round=round_id+1,status='failed',error=str(e)))
                print(f'FAILED {label}: {e}',flush=True)
            finally:
                if conn is not None: conn.close()
                csv_out(out/f'{backend}_samples.csv',samples); csv_out(out/f'{backend}_status.csv',status); csv_out(out/f'{backend}_profiles.csv',profiles)
    dump(out/f'{backend}_complete.json',{'samples':len(samples),'status':len(status),'profiles':len(profiles)})

def summarize(out):
    samples=[]; status=[]; profiles=[]
    for backend in ('python','native'):
        for suffix,target in [('samples',samples),('status',status),('profiles',profiles)]:
            f=out/f'{backend}_{suffix}.csv'
            if f.exists():
                with f.open(newline='') as stream: target.extend(csv.DictReader(stream))
    for name,rows in [('samples',samples),('status',status),('profile_summary',profiles)]: csv_out(out/f'{name}.csv',rows)
    def pct(values,p):
        x=sorted(values); i=(len(x)-1)*p; j=int(i); return x[j]+(x[min(j+1,len(x)-1)]-x[j])*(i-j)
    summary=[]
    job=json.loads((out/'job.json').read_text())
    for key in sorted({(s['case'],s['method'],s['transaction']) for s in samples}):
        group=[s for s in samples if (s['case'],s['method'],s['transaction'])==key]
        times=[float(s['total_ms']) for s in group]
        records=[s for s in status if (s['case'],s['method'],s['transaction'])==key]
        complete=(len(records)==job['rounds'] and all(s['status']=='ok' for s in records) and len(group)==job['rounds']*job['iterations'])
        def med(field):
            vals=[float(s[field]) for s in group if s.get(field,'')!='']; return statistics.median(vals) if vals else None
        def status_med(field):
            vals=[float(s[field]) for s in records if s.get(field,'')!='']; return statistics.median(vals) if vals else None
        summary.append(dict(case=key[0],method=key[1],transaction=key[2],complete=complete,rounds_ok=sum(s['status']=='ok' for s in records),n=len(times),median_ms=statistics.median(times),p95_ms=pct(times,.95),p99_ms=pct(times,.99),max_ms=max(times),median_bind_ms=med('bind_ms'),median_execute_ms=med('execute_ms'),median_fetch_ms=med('fetch_ms'),median_prepare_ms=status_med('prepare_ms'),median_begin_ms=status_med('begin_ms'),median_commit_ms=status_med('commit_ms')))
    csv_out(out/'summary.csv',summary)

def native_worker(out):
    job=json.loads((out/'job.json').read_text())
    import duckdb  # load the Python extension before looking up its C exports
    api=NativeAPI(job['native_lib'],job['duckdb'])
    dump(out/'native_metadata.json',dict(library=api.path,version=api.version))
    run_backend(out,job,'native',api)

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db',nargs='?',type=Path); ap.add_argument('--map',default='E1M1'); ap.add_argument('--skill',type=int,default=2,choices=range(5))
    ap.add_argument('--iterations',type=int,default=32,help='Samples per round, per configuration'); ap.add_argument('--warmup',type=int,default=8); ap.add_argument('--rounds',type=int,default=3)
    ap.add_argument('--seed',type=int,default=20261203); ap.add_argument('--output',type=Path); ap.add_argument('--native-lib',type=Path); ap.add_argument('--no-native',action='store_true'); ap.add_argument('--no-profiles',action='store_true'); ap.add_argument('--cases',nargs='+'); ap.add_argument('--native-timeout',type=int,default=600)
    ap.add_argument('--native-worker',type=Path,help=argparse.SUPPRESS); args=ap.parse_args()
    if args.native_worker: native_worker(args.native_worker); return
    if not args.db or not args.db.is_file(): ap.error('Supply an existing database file')
    if min(args.iterations,args.warmup,args.rounds,args.native_timeout)<1: ap.error('Positive counts required')
    import duckdb
    from wireframe import load_wireframe_sql,get_spawn
    out=(args.output or Path('benchmarks')/datetime.now().strftime('b05_reuse_%Y%m%d_%H%M%S_%f')).resolve(); out.mkdir(parents=True,exist_ok=False)
    sql=load_wireframe_sql(); db=str(args.db.resolve())
    con=PythonConn(db)
    try:
        map_id,player_id,pose=get_spawn(con.con,args.map,args.skill); world=[int(map_id),int(player_id),args.skill]; spawn=list(map(float,pose))
        work=cases(sql,world,spawn)
        if args.cases:
            unknown=set(args.cases)-{c['name'] for c in work}
            if unknown: ap.error(f'Unknown cases: {unknown}')
            work=[c for c in work if c['name'] in args.cases]
        for s in SETUP: con.command(s)
        reference={c['name']:[con.direct(c['sql'],p) for p in c['params']] for c in work}
        for name,groups in reference.items():
            for rows in groups:
                for row in rows:
                    if any(v is not None and (type(v) not in (int,float) or not math.isfinite(v)) for v in row):
                        raise ValueError(f'{name}: expected finite numeric/NULL output; check renderer schema')
        if 'wireframe' in reference and not reference['wireframe'][0]:
            raise ValueError('Empty spawn wireframe; check database and map')
    finally: con.close()
    # The installed Python extension may export stable C symbols. Do not assume it does.
    spec=importlib.util.find_spec('_duckdb')
    native_lib=str(args.native_lib.resolve()) if args.native_lib else (spec.origin if spec else None)
    job=dict(db=db,duckdb=duckdb.__version__,python=platform.python_version(),platform=platform.platform(),cpus=os.cpu_count(),threads=1,world=world,spawn=spawn,map=args.map,seed=args.seed,rounds=args.rounds,iterations=args.iterations,warmup=args.warmup,no_profiles=args.no_profiles,native_lib=native_lib,cases=work,reference=reference,wireframe_sha256=hashlib.sha256(sql.encode()).hexdigest())
    dump(out/'job.json',job)
    for case in work: (out/f'{case["name"]}.sql').write_text(case['sql'],encoding='utf-8')
    print(f'B05 | DuckDB {duckdb.__version__} | {out}',flush=True)
    run_backend(out,job,'python'); summarize(out)
    if not args.no_native and native_lib:
        with (out/'native_worker.log').open('w',encoding='utf-8') as f:
            try:
                p=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--native-worker',str(out)],stdout=f,stderr=subprocess.STDOUT,timeout=args.native_timeout)
                dump(out/'native_worker_status.json',dict(returncode=p.returncode,library=native_lib))
                print(f'Native worker exit code: {p.returncode}; see native_worker.log',flush=True)
            except subprocess.TimeoutExpired: dump(out/'native_worker_status.json',dict(error='timeout',library=native_lib)); print('Native worker timed out; partial results retained')
    else: dump(out/'native_worker_status.json',dict(skipped='disabled or no candidate library'))
    summarize(out); 

if __name__=='__main__': main()

