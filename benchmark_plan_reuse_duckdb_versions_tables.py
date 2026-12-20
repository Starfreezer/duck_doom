#!/usr/bin/env python3
"""DoomDB P03a: frame parameter transport and plan-reuse benchmark.
Run with Python 3.9+ (3.12 recommended). No dependencies in parent environment.
Only installs pinned DuckDB wheels into fresh virtual environments. In-memory SQL.
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
import traceback
import venv
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

VERSIONS = ('2.0.1','2.0.0','1.5.0','1.4.5','1.3.2')
CASES = ('filter','join','camera_like')
MODES = ('direct_literal','sql_prepared','state_cross_direct','state_cross_prepared',
         'state_scalar_prepared','state_cross_literal_update')
VALUES = (1,1,100,9999,-1,5000,10001,1)
PROFILE_VALUES = (1,1,100,9999,-1,1)
SAMPLE_FIELDS = ['version','case','optimizer','mode','round','value','update_ms','query_ms','total_ms','correct','result']
PROFILE_FIELDS = ['version','case','optimizer','mode','phase','ordinal','value','update_ms','sql','reported_query','query_matches','correct','result','error','file','plan_signature','filters','metric_paths']

METRICS = {'optimizer_us': (('optimizer','total_time'), ('all_optimizers',)),
           'planner_us': (('planner','total_time'), ('planner',)),
           'binding_us': (('planner','binding_time'), ('planner_binding',)),
           'physical_planner_us': (('physical_planner','total_time'), ('physical_planner',)),
           'physical_create_us': (('physical_planner','create_plan'), ('physical_planner_create_plan',)),
           'latency_us': (('query','total_time'), ('latency',)),
           'cpu_us': (('query','cpu_time'), ('cpu_time',))}
def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str) + '\n', encoding='utf-8')


def write_csv(path, rows, fields=None):
    rows = list(rows)
    if fields is None:
        fields = list(dict.fromkeys(k for row in rows for k in row)) or ['version']
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(rows)


def percentile(values, p):
    s = sorted(values)
    return s[max(0, math.ceil(len(s)*p)-1)] if s else None



PROFILE_FIELDS += list(METRICS)

def values_for(value):
    return value, value-250, (value % 17)-8

def expected(case,value,extra=False):
    a=range(10000)
    if extra: a=list(a)+[-2]
    hi,lo,shift=values_for(value)
    if case=='filter': return [(sum(i<hi for i in a),)]
    if case=='join': return [(sum(i<hi and i%2==0 for i in a),)]
    chosen=[i for i in a if lo<=i<hi]
    return [(len(chosen),sum(i+shift for i in chosen) if chosen else None)]

def query_for(case,mode,value=None):
    state=mode.startswith('state_')
    if mode=='state_scalar_prepared':
        hi,lo,shift=[f'(SELECT {c} FROM camera_state)' for c in ('hi','lo','shift')]
        from_state=''
    elif state:
        hi,lo,shift=('s.hi','s.lo','s.shift'); from_state=' CROSS JOIN camera_state s'
    elif mode=='direct_literal':
        hi,lo,shift=[f'({x})::BIGINT' for x in values_for(value)]; from_state=''
    else:
        hi,lo,shift=('$1::BIGINT','$2::BIGINT','$3::BIGINT'); from_state=''
    if case=='filter': return f'SELECT count(*) FROM a{from_state} WHERE a.i < {hi}'
    if case=='join': return f'SELECT count(*) FROM a JOIN b USING (i){from_state} WHERE a.i < {hi}'
    return f'SELECT count(*),sum(a.i+{shift}) FROM a{from_state} WHERE a.i >= {lo} AND a.i < {hi}'

def is_prepared(mode): return mode not in ('direct_literal','state_cross_direct')
def is_state(mode): return mode.startswith('state_')

def state_reference_sql(case,mode):
    return query_for(case,mode) if is_state(mode) else None

def setup(duckdb,opt,case,mode):
    con=duckdb.connect(':memory:')
    try:
        con.execute('SET threads=1')
        con.execute('CREATE TABLE a AS SELECT i FROM range(10000) r(i)')
        con.execute('CREATE TABLE b AS SELECT i FROM range(0,10000,2) r(i)')
        con.execute('CREATE TABLE camera_state(hi BIGINT,lo BIGINT,shift BIGINT)')
        con.execute('INSERT INTO camera_state VALUES (1,-249,-7)')
        con.execute('PRAGMA enable_optimizer' if opt else 'PRAGMA disable_optimizer')
        prep=0.0; upd_prep=0.0
        if is_prepared(mode): prep,_=timed(con,'PREPARE p AS '+query_for(case,mode))
        if is_state(mode) and mode!='state_cross_literal_update':
            upd_prep,_=timed(con,'PREPARE u AS UPDATE camera_state SET hi=$1::BIGINT, lo=$2::BIGINT, shift=$3::BIGINT')
        return con,prep,upd_prep
    except Exception:
        con.close(); raise

def exec_args(value,case):
    vals=values_for(value) if case=='camera_like' else (value,)
    return ','.join(f'{v}::BIGINT' for v in vals)

def select_sql(case,mode,value):
    if is_prepared(mode):
        return 'EXECUTE p' if is_state(mode) else f'EXECUTE p({exec_args(value,case)})'
    return query_for(case,mode,value)

def update_sql(mode,value):
    vals=values_for(value)
    if mode=='state_cross_literal_update':
        return 'UPDATE camera_state SET hi=%d,lo=%d,shift=%d'%vals
    return 'EXECUTE u('+','.join(f'{v}::BIGINT' for v in vals)+')'

def frame(con,case,mode,value):
    start=time.perf_counter_ns()
    if is_state(mode): con.execute(update_sql(mode,value)).fetchall()
    after_update=time.perf_counter_ns()
    rows=con.execute(select_sql(case,mode,value)).fetchall()
    end=time.perf_counter_ns()
    return (after_update-start)/1e6 if is_state(mode) else 0.0,(end-after_update)/1e6,(end-start)/1e6,rows

def timed(con, sql):
    t = time.perf_counter_ns()
    rows = con.execute(sql).fetchall()
    return (time.perf_counter_ns()-t)/1e6, rows


def norm_sql(s):
    return re.sub(r'\s+', '', str(s)).rstrip(';').lower()


def normalized_profile(obj):
    # DuckDB 2.0 uses nested phase metrics; older versions use flat fields.
    # Do NOT turn missing metrics into zero or add overlapping phase totals.
    out, paths = {}, {}
    for key, alternatives in METRICS.items():
        out[key] = None
        for path in alternatives:
            val = obj
            for part in path:
                val = val.get(part) if isinstance(val,dict) else None
            if isinstance(val,(float,int)) and not isinstance(val,bool) and math.isfinite(val):
                out[key] = val*1e6
                paths[key] = '.'.join(path)
                break
    # Legacy 0.10/1.0 JSON uses a list of annotated phase timings.
    legacy = {r.get('annotation'):r.get('timing') for r in obj.get('timings',[]) if isinstance(r,dict)}
    legacy_keys = {'optimizer_us':'optimizer','planner_us':'planner',
                   'binding_us':'planner > binder','physical_planner_us':'physical_planner',
                   'physical_create_us':'physical_planner > create_plan'}
    for key, annotation in legacy_keys.items():
        val=legacy.get(annotation)
        if out[key] is None and isinstance(val,(int,float)) and not isinstance(val,bool) and math.isfinite(val):
            out[key]=val*1e6; paths[key]='timings:'+annotation
    if out['latency_us'] is None and isinstance(obj.get('timing'),(int,float)) and obj.get('name')=='Query':
        out['latency_us']=obj['timing']*1e6; paths['latency_us']='timing'
    out['metric_paths'] = json.dumps(paths, sort_keys=True)
    q = obj.get('query', {})
    out['reported_query'] = q.get('sql') if isinstance(q,dict) else None
    out['reported_query'] = out['reported_query'] or obj.get('query_name') or (obj.get('extra-info') if obj.get('name')=='Query' else None)
    return out


def plan_info(obj):
    # Diagnostic fingerprint excludes timings, row counts, and estimates.
    # A stable fingerprint is evidence of stable shape, NOT proof of reuse.
    filters = []
    def walk(node):
        if not isinstance(node, dict): return None
        extra = node.get('extra_info', {})
        if isinstance(extra,dict):
            selected = {k:v for k,v in extra.items() if 'estimated' not in k.lower()}
            for k,v in selected.items():
                if 'filter' in k.lower() or 'condition' in k.lower(): filters.append([k,v])
        else:
            selected = re.sub(r'(?m)^EC:.*$', '', extra).strip() if isinstance(extra,str) else extra
            if selected: filters.append(['legacy_extra_info',selected])
        return [node.get('operator_type',node.get('type',node.get('name'))),
                node.get('operator_name',node.get('name')),selected,
                [walk(c) for c in node.get('children',[])]]
    roots = obj.get('operator') or obj.get('children') or []
    if isinstance(roots,dict): roots=[roots]
    if not roots: return None, json.dumps(filters)
    shape = [walk(node) for node in roots]
    return hashlib.sha256(json.dumps(shape,sort_keys=True,default=str).encode()).hexdigest(),json.dumps(filters)


def profile(con, sql, path, expected_result):
    capture = path.with_suffix('.capture.json').resolve()
    row = dict(sql=sql, correct=None, error=None, file=None, query_matches=None)
    notes=[]
    capture.unlink(missing_ok=True)
    try:
        con.execute("SET enable_profiling='json'")
        try: con.execute("SET profiling_mode='detailed'")
        except Exception as e: notes.append('detailed setting: '+repr(e))
        escaped = str(capture).replace("'", "''")
        con.execute(f"SET profiling_output='{escaped}'")
        capture.unlink(missing_ok=True)
        rows=con.execute(sql).fetchall()
        row['correct']=(rows==expected_result)
        row['result']=repr(rows)
        if not capture.exists(): raise RuntimeError('No JSON profile produced')
        raw=capture.read_bytes()
        path.write_bytes(raw); row['file']='profiles/'+path.name
        obj=json.loads(raw)
        row.update(normalized_profile(obj))
        reported=row.get('reported_query')
        if reported is not None:
            row['query_matches']=norm_sql(reported)==norm_sql(sql)
            if not row['query_matches']: notes.append('Profile query name differs from requested SQL; inspect raw profile')
        row['plan_signature'],row['filters']=plan_info(obj)
    except Exception as e: notes.append(repr(e))
    finally:
        try: con.execute('PRAGMA disable_profiling')
        except Exception as e: notes.append('disable profiling: '+repr(e))
        capture.unlink(missing_ok=True)
    if notes: row['error']='; '.join(notes)
    return row



def safety_check(duckdb,case,opt,mode):
    # Separate isolated DB: not included in timing samples. A wrong result is evidence, not silently discarded.
    con,_,_=setup(duckdb,opt,case,mode)
    out=[]
    try:
        def check(label,value,extra=False):
            rows=con.execute(select_sql(case,mode,value)).fetchall()
            fresh=con.execute(query_for(case,'direct_literal',value)).fetchall()
            fresh_state=con.execute(state_reference_sql(case,mode)).fetchall()
            actual_state=con.execute('SELECT hi,lo,shift FROM camera_state').fetchall()
            exp=expected(case,value,extra)
            out.append(dict(check=label,value=value,correct=rows==fresh==fresh_state==exp and actual_state==[values_for(value)],result=repr(rows),fresh=repr(fresh),fresh_state=repr(fresh_state),actual_state=repr(actual_state),expected_state=repr([values_for(value)]),expected=repr(exp)))
        con.execute(update_sql(mode,100)).fetchall();check('committed_state',100)
        con.execute('BEGIN TRANSACTION')
        con.execute(update_sql(mode,9999)).fetchall();check('state_inside_transaction',9999)
        con.execute('ROLLBACK');check('state_after_rollback',100)
        con.execute(update_sql(mode,-1)).fetchall();check('empty_result_before_insert',-1)
        con.execute('BEGIN TRANSACTION')
        con.execute('INSERT INTO a VALUES (-2)');con.execute('INSERT INTO b VALUES (-2)')
        check('geometry_insert_inside_transaction',-1,True)
        con.execute('ROLLBACK');check('geometry_after_rollback',-1)
        con.execute('INSERT INTO a VALUES (-2)');con.execute('INSERT INTO b VALUES (-2)')
        check('geometry_insert_committed',-1,True)
    finally:con.close()
    return out

def worker(args):
    import duckdb
    root=args.worker_out.resolve();root.mkdir(parents=True,exist_ok=True);(root/'profiles').mkdir(exist_ok=True)
    version=duckdb.__version__
    if args.expected_version and version!=args.expected_version:raise RuntimeError('unexpected DuckDB version '+version)
    with duckdb.connect(':memory:') as con:
        metadata=dict(version=version,pragma_version=con.execute('PRAGMA version').fetchall(),python=sys.version,platform=platform.platform(),rounds=args.rounds,seed=args.seed,threads=1,values=VALUES,cases=CASES,modes=MODES,expected_samples=len(CASES)*2*len(MODES)*args.rounds)
    dump(root/'metadata.json',metadata)
    samples=[];prep=[];profiles=[];safety=[];errors=[]
    rng=random.Random(args.seed);groups=[(c,o) for c in CASES for o in (True,False)];rng.shuffle(groups)
    for case,opt in groups:
        common=dict(version=version,case=case,optimizer=opt)
        print(version,case,opt,flush=True)
        cons={}
        try:
            for mode in MODES:
                try:
                    con,t,u=setup(duckdb,opt,case,mode);cons[mode]=con
                    upd,q,total,rows=frame(con,case,mode,VALUES[0])
                    prep.append(dict(**common,mode=mode,prepare_ms=t,update_prepare_ms=u,first_total_ms=total,first_correct=rows==expected(case,VALUES[0])))
                    for val in VALUES:
                        *_,rows=frame(con,case,mode,val)
                        if rows!=expected(case,val):
                            actual_state=con.execute('SELECT hi,lo,shift FROM camera_state').fetchall() if is_state(mode) else None
                            fresh_state=con.execute(state_reference_sql(case,mode)).fetchall() if is_state(mode) else None
                            errors.append(dict(**common,mode=mode,stage='warmup_correctness',value=val,result=repr(rows),expected=repr(expected(case,val)),actual_state=repr(actual_state),fresh_state=repr(fresh_state)))
                except Exception as e:
                    errors.append(dict(**common,mode=mode,stage='setup',error=repr(e)))
                    if mode in cons:cons.pop(mode).close()
            for i in range(args.rounds):
                val=VALUES[i%len(VALUES)]; modes=list(cons);rng.shuffle(modes)
                for mode in modes:
                    try:
                        upd,q,total,rows=frame(cons[mode],case,mode,val)
                        samples.append(dict(**common,mode=mode,round=i,value=val,update_ms=upd,query_ms=q,total_ms=total,correct=rows==expected(case,val),result=repr(rows)))
                    except Exception as e:errors.append(dict(**common,mode=mode,stage='timing',round=i,error=repr(e)))
        finally:
            for con in cons.values():con.close()
        for mode in MODES:
            label=f'{case}_{"on" if opt else "off"}_{mode}'
            try:
                con,_,_=setup(duckdb,opt,case,mode)
                try:
                    # No intervening writes: distinguish read-only reuse from rebind after UPDATE.
                    for phase,vals in [('read_only',(1,1,1)),('frame_update',PROFILE_VALUES)]:
                        for j,val in enumerate(vals):
                            u=0.0
                            if phase=='frame_update' and is_state(mode):u,_=timed(con,update_sql(mode,val))
                            row=profile(con,select_sql(case,mode,val),root/'profiles'/f'{label}_{phase}_{j}.json',expected(case,val))
                            profiles.append(dict(**common,mode=mode,phase=phase,ordinal=j,value=val,update_ms=u,**row))
                finally:con.close()
            except Exception as e:errors.append(dict(**common,mode=mode,stage='profile',error=repr(e)))
            if is_state(mode) and is_prepared(mode):
                try:
                    safety.extend(dict(**common,mode=mode,**r) for r in safety_check(duckdb,case,opt,mode))
                except Exception as e:errors.append(dict(**common,mode=mode,stage='safety',error=repr(e)))
        write_csv(root/'samples.csv',samples,SAMPLE_FIELDS);write_csv(root/'profiles.csv',profiles,PROFILE_FIELDS)
        write_csv(root/'preparation.csv',prep);write_csv(root/'safety.csv',safety);dump(root/'errors.json',errors)
    metadata.update(actual_samples=len(samples),profile_attempts=len(profiles),profile_errors=sum(bool(r['error']) for r in profiles),case_errors=len(errors),incorrect_samples=sum(not r['correct'] for r in samples),safety_failures=sum(not r['correct'] for r in safety))
    dump(root/'metadata.json',metadata)
    return int(bool(errors) or metadata['incorrect_samples'] or metadata['safety_failures'] or any(r.get('correct') is False for r in profiles) or any(not r['first_correct'] for r in prep) or len(samples)!=metadata['expected_samples'])

def run_logged(command, path, timeout):
    print('  '+ ' '.join(map(str,command)),flush=True)
    with path.open('w',encoding='utf-8') as log:
        try:
            return subprocess.run(list(map(str,command)),stdout=log,stderr=subprocess.STDOUT,
                                  timeout=timeout,check=False).returncode
        except subprocess.TimeoutExpired:
            log.write('\nTIMEOUT\n'); return 124
        except OSError as e:
            log.write(repr(e)+'\n'); return 125


def read_csv(path):
    if not path.exists(): return []
    with path.open(newline='',encoding='utf-8') as f: return list(csv.DictReader(f))



def summarize(root):
    samples=[];profiles=[];prep=[];safety=[];errors=[]
    for d in sorted((root/'versions').iterdir()):
        if d.is_dir():
            samples+=read_csv(d/'samples.csv');profiles+=read_csv(d/'profiles.csv');prep+=read_csv(d/'preparation.csv');safety+=read_csv(d/'safety.csv')
            if (d/'errors.json').exists():errors+=json.loads((d/'errors.json').read_text())
    write_csv(root/'all_samples.csv',samples,SAMPLE_FIELDS);write_csv(root/'all_profiles.csv',profiles,PROFILE_FIELDS);write_csv(root/'all_preparation.csv',prep);write_csv(root/'all_safety.csv',safety);dump(root/'all_errors.json',errors)
    groups={}
    for r in samples:groups.setdefault((r['version'],r['case'],r['optimizer']),[]).append(r)
    summary=[]
    for (ver,case,opt),rows in sorted(groups.items()):
        base={(r['round'],r['value']):float(r['total_ms']) for r in rows if r['mode']=='sql_prepared' and r['correct']=='True'}
        for mode in MODES:
            allrows=[r for r in rows if r['mode']==mode];good=[r for r in allrows if r['correct']=='True']
            if not allrows:continue
            rec=dict(version=ver,case=case,optimizer=opt,mode=mode,n=len(allrows),correct_n=len(good),incorrect_n=len(allrows)-len(good))
            match=lambda r:str(r.get('version'))==ver and r.get('case')==case and str(r.get('optimizer'))==opt and r.get('mode')==mode
            failures=sum(match(r) for r in errors)+sum(match(r) and r['correct']=='False' for r in profiles)+sum(match(r) and r['correct']=='False' for r in safety)+sum(match(r) and r.get('first_correct')=='False' for r in prep)+rec['incorrect_n']
            rec['failure_observations']=failures
            rec['eligible']=failures==0 and len(good)==len(base)
            for k in ('update_ms','query_ms','total_ms'):
                vals=[float(r[k])*1000 for r in good]
                rec[k.replace('_ms','_median_us')]=statistics.median(vals) if vals else None
                rec[k.replace('_ms','_p95_us')]=percentile(vals,.95)
            reductions=[100*(base[(r['round'],r['value'])]-float(r['total_ms']))/base[(r['round'],r['value'])] for r in good if (r['round'],r['value']) in base and base[(r['round'],r['value'])]>0]
            rec.update(paired_n=len(reductions),paired_median_reduction_vs_prepared_pct=statistics.median(reductions) if reductions and rec['eligible'] else None,paired_wins=sum(x>0 for x in reductions) if rec['eligible'] else None)
            summary.append(rec)
    write_csv(root/'timing_summary.csv',summary)
    pgroups={}
    for r in profiles:pgroups.setdefault((r['version'],r['case'],r['optimizer'],r['mode'],r['phase']),[]).append(r)
    ps=[]
    for (ver,case,opt,mode,phase),rows in sorted(pgroups.items()):
        good=[r for r in rows if r['ordinal']!='0' and r['correct']=='True' and not r['error'] and r['query_matches']!='False']
        rec=dict(version=ver,case=case,optimizer=opt,mode=mode,phase=phase,attempted=len(rows),steady_usable=len(good),distinct_steady_shapes=len({r['plan_signature'] for r in good if r['plan_signature']}))
        for k in METRICS:
            vals=[float(r[k]) for r in good if r[k]!=''];rec[k+'_median']=statistics.median(vals) if vals else None;rec[k+'_n']=len(vals)
        ps.append(rec)
    write_csv(root/'profile_summary.csv',ps)
    return len(samples),len(profiles)

def self_test():
    assert expected('filter',1)==[(1,)] and expected('join',100)==[(50,)]
    assert expected('filter',-1,True)==[(1,)] and expected('camera_like',-1,True)==[(1, -2+values_for(-1)[2])]
    assert '$1' in query_for('filter','sql_prepared') and '$1' not in query_for('filter','state_cross_prepared')
    assert normalized_profile({'optimizer':{'total_time':.001}})['optimizer_us']==1000
    print('P03a self-test passed');return 0

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--versions',nargs='+',default=list(VERSIONS),help='Pinned PyPI release versions')
    parser.add_argument('--rounds',type=int,default=70,help='Paired timing rounds per case/optimizer (default 70)')
    parser.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    parser.add_argument('--seed',type=int,default=20261210)
    parser.add_argument('--install-timeout',type=int,default=300)
    parser.add_argument('--worker-timeout',type=int,default=300)
    parser.add_argument('--keep-envs',action='store_true')
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--worker-out',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--expected-version',help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.rounds<1 or args.install_timeout<1 or args.worker_timeout<1: parser.error('rounds and timeouts must be positive')
    if args.self_test: return self_test()
    if args.worker_out: return worker(args)
    if len(set(args.versions))!=len(args.versions) or any(not re.fullmatch(r'\d+\.\d+\.\d+',v) for v in args.versions): parser.error('Use unique pinned X.Y.Z versions')
    root=(args.out_dir / ('p03a_'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    root.mkdir(parents=True); (root/'versions').mkdir(); envroot=root/'venvs'; envroot.mkdir()
    script=root/Path(__file__).name; shutil.copyfile(__file__,script)
    metadata=dict(python=sys.version,platform=platform.platform(),processor=platform.processor(),
                  cpu_count=os.cpu_count(),versions=args.versions,rounds=args.rounds,seed=args.seed,
                  expected_samples_per_version=len(CASES)*2*len(MODES)*args.rounds,
                  note='Single-thread in-memory; frame state updates included in end-to-end time; independent correctness checks; missing metrics are not zero; profile shapes are not cache-hit counters.')
    dump(root/'run_metadata.json',metadata)
    statuses=[]; interrupted=False
    try:
        for version in args.versions:
            print(f'\n=== DuckDB {version} ===',flush=True)
            d=root/'versions'/version; d.mkdir(); e=envroot/version
            status=dict(version=version,stage='venv',returncode=None); statuses.append(status)
            try:
                # New environment per version; no existing projects or databases touched.
                venv.EnvBuilder(with_pip=True).create(e)
                py=e/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                status['stage']='install'
                rc=run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:',
                               '--retries','1','--timeout','20',f'duckdb=={version}'],d/'install.log',args.install_timeout)
                status['returncode']=rc
                if rc: print('  Installation failed; moving on. See install.log.',flush=True); continue
                status['stage']='benchmark'
                rc=run_logged([py,script,'--worker-out',d,'--expected-version',version,'--rounds',args.rounds,'--seed',args.seed],d/'worker.log',args.worker_timeout)
                status['returncode']=rc
                status['stage']='complete' if rc==0 else 'benchmark_failed'
                if (d/'metadata.json').exists():
                    m=json.loads((d/'metadata.json').read_text()); status.update({k:m.get(k) for k in ('pragma_version','actual_samples','profile_attempts','profile_errors','case_errors','incorrect_samples','safety_failures')})
                print(f'  {status["stage"]}; samples={status.get("actual_samples","unknown")}; profile warnings={status.get("profile_errors","unknown")}',flush=True)
            except Exception as exc:
                status['error']=repr(exc); (d/'runner_error.log').write_text(traceback.format_exc(),encoding='utf-8')
            finally:
                dump(root/'version_status.json',statuses)
                if not args.keep_envs: shutil.rmtree(e,ignore_errors=True)
    except KeyboardInterrupt:
        interrupted=True; print('\nInterrupted; packaging partial results.',flush=True)
    finally:
        dump(root/'version_status.json',statuses)
        counts=summarize(root)
        metadata.update(actual_samples=counts[0],actual_profiles=counts[1],interrupted=interrupted)
        dump(root/'run_metadata.json',metadata)
        archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for path in sorted(root.rglob('*')):
                if path.is_file() and envroot not in path.parents: z.write(path,path.relative_to(root.parent))
        with ZipFile(archive) as z:
            bad=z.testzip()
            if bad: raise RuntimeError('ZIP CRC failure: '+bad)
        print(f'\nArchive: {archive}\nTiming rows: {counts[0]}; profile attempts: {counts[1]}',flush=True)
    return int(interrupted or any(s['stage']!='complete' for s in statuses))


if __name__=='__main__':
    raise SystemExit(main())

