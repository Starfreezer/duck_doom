#!/usr/bin/env python3
"""F-B04a: unchanged static-world SQL, stock DuckDB versions and threads."""
import argparse, csv, datetime, hashlib, json, math, os, platform, random
import re, shutil, statistics, subprocess, sys, tempfile, time, traceback, venv
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from profile_helpers import normalized_profile, plan_info

HERE = Path(__file__).resolve().parent
REFERENCE = '2.0.1'
SIZE = 53760
TABLES = ['maps','things','nodes','node_children','node_path_steps','render_segs','sectors']
PROFILE_POSES = ['spawn_00','busy_00','complex_00']
SQL = (HERE/'renderer_flat_late.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
SETUP = (HERE/'renderer_flat_setup.sql').read_text(encoding='utf-8-sig')
BUDGET = 1000/35

def dump(p, x):
    p.write_text(json.dumps(x,indent=2,default=str),encoding='utf-8')

def csv_write(p, rows):
    fields=list(dict.fromkeys(k for r in rows for k in r)) or ['status']
    with p.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)

def csv_read(p):
    if not p.exists():return []
    with p.open(newline='',encoding='utf-8') as f:return list(csv.DictReader(f))

def sha(b):return hashlib.sha256(b).hexdigest()

def file_hash(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()

def qs(s):return "'"+str(s).replace("'","''")+"'"

def qi(s):return '"'+str(s).replace('"','""')+'"'

def snapshot(src,dst):
    wal=Path(str(src)+'.wal')
    if wal.exists():raise RuntimeError('Source WAL exists; stop all game/database writers and cleanly close the DB.')
    before=file_hash(src);shutil.copyfile(src,dst)
    if wal.exists() or file_hash(src)!=before or file_hash(dst)!=before:
        raise RuntimeError('Database changed while copying; stop writers and retry.')
    return before

def query_dict(con,q,params=None):
    cur=con.execute(q) if params is None else con.execute(q,params)
    names=[d[0] for d in cur.description]
    return [dict(zip(names,row)) for row in cur.fetchall()]

def table_stats(con):
    return {t:dict(columns=[[r[0],r[1]] for r in con.execute('DESCRIBE SELECT * FROM '+qi(t)).fetchall()],
                   rows=con.execute('SELECT COUNT(*) FROM '+qi(t)).fetchone()[0]) for t in TABLES}

def catalog(con):
    ret={}
    for name,q in [
      ('tables',"SELECT schema_name,table_name FROM duckdb_tables() WHERE NOT internal AND NOT temporary ORDER BY schema_name,table_name"),
      ('columns',"SELECT schema_name,table_name,column_name,column_index,data_type,is_nullable,column_default FROM duckdb_columns() WHERE NOT internal AND schema_name='main' ORDER BY table_name,column_index"),
      ('constraints',"SELECT schema_name,table_name,constraint_type,constraint_text FROM duckdb_constraints() WHERE schema_name='main' ORDER BY table_name,constraint_type,constraint_text"),
      ('indexes',"SELECT schema_name,table_name,index_name,is_unique,is_primary,expressions FROM duckdb_indexes() WHERE schema_name='main' ORDER BY table_name,index_name"),
      ('views',"SELECT schema_name,view_name FROM duckdb_views() WHERE NOT internal AND NOT temporary ORDER BY schema_name,view_name")]:
        try:ret[name]=query_dict(con,q)
        except Exception as e:ret[name+'_error']=repr(e)
    return ret

def params(world,p):return tuple(world)+tuple(float(p[k]) for k in ('x','y','z','angle'))

def literal(v):
    if isinstance(v,int):return f'CAST({v} AS INTEGER)'
    if not math.isfinite(float(v)):raise ValueError('Nonfinite parameter')
    return f'CAST({float(v)!r} AS DOUBLE)'

def prefix(stage):
    marker='-- @test-cut: '+stage
    if SQL.count(marker)!=1:raise RuntimeError('Expected unique marker '+marker)
    return SQL.split(marker)[0]

def connect(duckdb,path,threads=1):
    return duckdb.connect(str(path),read_only=True,config={'threads':str(threads)})

def initialize(con,threads):
    con.execute(f'SET threads={threads}')
    con.execute("SET disabled_optimizers=''")
    con.execute('SET perfect_ht_threshold=12')
    con.execute(SETUP)
    assert con.execute('SELECT COUNT(*),COUNT(DISTINCT pixel_id),MIN(pixel_id),MAX(pixel_id) FROM flat_pixel_grid').fetchone()==(SIZE,SIZE,0,SIZE-1)
    assert con.execute('SELECT hex_colors FROM flat_color_lut').fetchone()[0]==[f'{i:02x}' for i in range(256)]

class Runner:
    def __init__(self,con,world,threads,mode):
        self.con=con;self.world=world;self.mode=mode;self.prepare_ms=None
        initialize(con,threads)
        if mode=='prepared':
            t=time.perf_counter_ns();con.execute('PREPARE fb04a_frame AS '+SQL)
            self.prepare_ms=(time.perf_counter_ns()-t)/1e6
    def statement(self,p):
        values=params(self.world,p)
        if self.mode=='prepared':
            return 'EXECUTE fb04a_frame('+','.join(map(literal,values))+')',None
        return SQL,values
    def frame(self,p):
        q,values=self.statement(p)
        start=time.perf_counter_ns()
        cur=self.con.execute(q) if values is None else self.con.execute(q,values)
        mid=time.perf_counter_ns();rows=cur.fetchall();end=time.perf_counter_ns()
        if len(rows)!=1 or len(rows[0])!=1 or not isinstance(rows[0][0],bytes) or len(rows[0][0])!=SIZE:
            raise ValueError(f'Expected exactly one {SIZE}-byte BLOB')
        return rows[0][0],dict(execute_ms=(mid-start)/1e6,fetch_ms=(end-mid)/1e6,total_ms=(end-start)/1e6)
    def explain(self,p):
        q,values=self.statement(p)
        rows=self.con.execute('EXPLAIN '+q).fetchall() if values is None else self.con.execute('EXPLAIN '+q,values).fetchall()
        return '\n'.join(str(k)+'\n'+str(v) for k,v in rows)
    def profile(self,p,path,expected):
        rec={}
        try:
            self.con.execute("SET enable_profiling='json'")
            self.con.execute("SET profiling_mode='detailed'")
            self.con.execute('SET profiling_output='+qs(path.resolve()))
            path.unlink(missing_ok=True)
            frame,_=self.frame(p);rec['correct']=frame==expected
            if not path.exists():raise RuntimeError('No profile JSON emitted')
            obj=json.loads(path.read_text(encoding='utf-8'))
            rec.update(normalized_profile(obj));rec['plan_signature'],rec['filters']=plan_info(obj)
            return rec,obj
        except Exception as e:
            rec['error']=repr(e)
            return rec,None
        finally:
            try:self.con.execute('PRAGMA disable_profiling')
            except Exception:pass

def operator_rows(obj):
    def walk(node,path):
        if not isinstance(node,dict):return
        yield dict(node=path,operator=node.get('operator_type') or node.get('type') or node.get('name'),
                   name=node.get('operator_name') or node.get('name'),
                   cardinality=node.get('operator_cardinality',node.get('intermediate_rows',node.get('cardinality'))),
                   rows_scanned=node.get('operator_rows_scanned'),
                   intermediate_size_bytes=node.get('intermediate_size_bytes'),
                   operator_timing=node.get('operator_timing',node.get('timing')),
                   extra_info=json.dumps(node.get('extra_info',{}),default=str))
        for i,c in enumerate(node.get('children',[])):yield from walk(c,path+'.'+str(i))
    roots=obj.get('operator') or obj.get('children') or []
    if isinstance(roots,dict):roots=[roots]
    for i,c in enumerate(roots):yield from walk(c,str(i))

def source_setup(a,duckdb,poses):
    root=a.run_root;native=a.scratch/'native.db'
    con=connect(duckdb,native)
    try:
        stats=table_stats(con);cat=catalog(con)
        dump(root/'source_tables.json',stats);dump(root/'source_catalog.json',cat)
        map_id,=con.execute('SELECT map_id FROM maps WHERE name=?',[a.map]).fetchone()
        player,=con.execute('SELECT id FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1',[map_id]).fetchone()
        world=(int(map_id),int(player),2)
        dump(root/'world.json',world)
        try:
            con.execute('EXPORT DATABASE '+qs(a.scratch/'full_export')+' (FORMAT PARQUET)')
            dump(root/'export_status.json',dict(status='complete'))
        except Exception as e:
            dump(root/'export_status.json',dict(status='failed',error=repr(e)))
        r=Runner(con,world,1,'direct')
        refs=a.scratch/'reference_frames';refs.mkdir()
        checks=[]
        for i,p in enumerate(poses):
            frame,t=r.frame(p);(refs/f'{i:04d}.bin').write_bytes(frame)
            checks.append(dict(pose_id=p['pose_id'],sha256=sha(frame),nonzero=sum(x!=0 for x in frame),**t))
        if not any(x['nonzero'] for x in checks):raise RuntimeError('All reference frames black; verify map and poses')
        csv_write(root/'reference_frames.csv',checks)
        dump(root/'reference_status.json',dict(status='complete',poses=len(poses)))
    finally:con.close()

def build_layout(a,duckdb,layout,folder):
    p=a.scratch/'native.db'
    if layout=='rebuilt':
        if json.loads((a.run_root/'export_status.json').read_text())['status']!='complete':
            raise RuntimeError('Full source export failed')
        p=a.scratch/(a.version+'_rebuilt.db')
        con=duckdb.connect(str(p),config={'threads':'1'})
        try:
            con.execute('IMPORT DATABASE '+qs(a.scratch/'full_export'));con.execute('CHECKPOINT')
        finally:con.close()
    con=connect(duckdb,p)
    try:
        stats=table_stats(con);cat=catalog(con)
        dump(folder/'table_stats.json',stats);dump(folder/'catalog.json',cat)
        expected=json.loads((a.run_root/'source_tables.json').read_text())
        if stats!=expected:raise RuntimeError('Required tables differ in type/count')
        src=json.loads((a.run_root/'source_catalog.json').read_text())
        dump(folder/'catalog_comparison.json',{k:cat[k]==src[k] if k in cat and k in src else None for k in ('tables','columns','constraints','indexes','views')})
        storage_errors=[]
        for t in TABLES:
            try:csv_write(folder/(t+'_storage.csv'),query_dict(con,'PRAGMA storage_info('+qs(t)+')'))
            except Exception as e:storage_errors.append(dict(table=t,error=repr(e)))
        dump(folder/'storage_errors.json',storage_errors)
    finally:con.close()
    dump(folder/'database_file.json',dict(bytes=p.stat().st_size,sha256=file_hash(p)))
    return p

def cardinalities(con,poses,world,folder,errors):
    # Diagnostics on 2.0.1 native only; no timing attribution. This query's
    # plan can differ from the actual renderer; real frame profiles are separate.
    stages=['segment_columns','column_crossings','sector_intervals','plane_spans','clamped_spans',
            'wall_fragments','plane_fragments','combined_fragments','resolved_pixels']
    q=prefix('resolved_pixels')+'SELECT '+','.join(f'(SELECT COUNT(*) FROM {s}) AS {s}' for s in stages)
    rows=[]
    for p in poses:
        try:
            row=query_dict(con,q,params(world,p))[0]
            rows.append(dict(pose_id=p['pose_id'],position=p['position'],**row,
                             discarded_candidates=row['combined_fragments']-row['resolved_pixels'],
                             uncovered_pixels=SIZE-row['resolved_pixels']))
        except Exception:errors.append(dict(stage='cardinality',pose_id=p['pose_id'],error=traceback.format_exc()))
    csv_write(folder/'cardinalities.csv',rows)
    (folder/'cardinality_query.sql').write_text(q,encoding='utf-8')

def run_layout(a,duckdb,layout,poses,world,expected):
    folder=a.run_root/'versions'/a.version/layout;folder.mkdir(parents=True)
    copies=a.scratch/(a.version+'_'+layout+'_copies');copies.mkdir()
    status=[];samples=[];validations=[];profiles=[];operators=[];errors=[];runners={}
    def save():
        for name,rows in [('config_status',status),('samples',samples),('validation',validations),
                          ('profile_metrics',profiles),('profile_operators',operators)]:csv_write(folder/(name+'.csv'),rows)
        dump(folder/'errors.json',errors)
    layout_status=dict(status='setup')
    try:
        path=build_layout(a,duckdb,layout,folder)
        configs=[(t,m) for t in a.threads for m in ['direct','prepared']]
        for t,m in configs:
            name=f't{t}_{m}';s=dict(config=name,threads=t,mode=m,status='setup',valid_frames=0,prepare_ms=None)
            status.append(s);con=None
            try:
                cp=copies/(name+'.db');shutil.copyfile(path,cp)
                con=connect(duckdb,cp,t)
                r=Runner(con,world,t,m);s['prepare_ms']=r.prepare_ms
                for p in poses:
                    pid=p['pose_id'];frame,_=r.frame(p);ok=frame==expected[pid]
                    validations.append(dict(config=name,pose_id=pid,correct=ok,sha256=sha(frame),
                                            changed_bytes=sum(x!=y for x,y in zip(frame,expected[pid])) if not ok else 0))
                    if not ok:raise ValueError('Reference mismatch at '+pid)
                    s['valid_frames']+=1
                s['status']='validated';runners[name]=(r,s)
            except Exception:
                s.update(status='invalid',error=traceback.format_exc())
                errors.append(dict(config=name,stage='setup_or_validation',error=s['error']))
                if con:con.close()
            save()
        rng=random.Random(a.seed)
        for rid in range(a.rounds):
            order=list(poses);rng.shuffle(order)
            for p in order:
                names=[f't{t}_{m}' for t,m in configs];rng.shuffle(names)
                for name in names:
                    if name not in runners:continue
                    r,s=runners[name]
                    if s['status']=='invalid':continue
                    try:
                        pid=p['pose_id'];frame,times=r.frame(p);ok=frame==expected[pid]
                        samples.append(dict(config=name,round=rid,pose_id=pid,position=p['position'],correct=ok,sha256=sha(frame),**times))
                        if not ok:raise ValueError('Timed framebuffer mismatch at '+pid)
                    except Exception:
                        s.update(status='invalid',error=traceback.format_exc())
                        errors.append(dict(config=name,stage='timing',error=s['error']))
            save();print(f'{a.version} {layout}: round {rid+1}/{a.rounds}, {len(samples)} timings',flush=True)
        selected=[p for p in poses if p['pose_id'] in PROFILE_POSES] or poses[:3]
        for name,(r,s) in runners.items():
            if s['status']=='invalid':continue
            s['status']='complete'
            if a.no_profiles:continue
            for i,p in enumerate(selected):
                pid=p['pose_id'];pf=folder/'profiles'/name;pf.mkdir(parents=True,exist_ok=True)
                pp=pf/f'{i:02d}.json'
                try:(pf/f'{i:02d}_explain.txt').write_text(r.explain(p),encoding='utf-8')
                except Exception:errors.append(dict(config=name,pose_id=pid,stage='explain',error=traceback.format_exc()))
                rec,obj=r.profile(p,pp,expected[pid])
                profiles.append(dict(config=name,pose_id=pid,path=str(pp.relative_to(folder)),**rec))
                if rec.get('correct') is False:s.update(status='invalid',error='Profiled framebuffer mismatch')
                if rec.get('error'):errors.append(dict(config=name,pose_id=pid,stage='profile',error=rec['error']))
                if obj is not None:
                    operators.extend(dict(config=name,pose_id=pid,**x) for x in operator_rows(obj))
            save()
        if a.version==REFERENCE and layout=='native' and not a.no_cardinalities:
            con=connect(duckdb,path)
            try:
                initialize(con,1);cardinalities(con,poses,world,folder,errors)
            finally:con.close()
        layout_status['status']='complete' if all(s['status']=='complete' for s in status) else 'partial_or_invalid'
    except Exception:
        layout_status.update(status='layout_unavailable',error=traceback.format_exc())
        errors.append(dict(stage='layout',error=layout_status['error']))
    finally:
        save()
        for r,_ in runners.values():r.con.close()
        shutil.rmtree(copies,ignore_errors=True)
        if layout=='rebuilt':
            for suffix in ('','.wal'):(a.scratch/(a.version+'_rebuilt.db'+suffix)).unlink(missing_ok=True)
        dump(folder/'layout_status.json',dict(**layout_status,samples=len(samples),profiles=len(profiles),errors=len(errors)))
        print(a.version,layout,layout_status['status'],flush=True)

def worker(a):
    import duckdb
    if duckdb.__version__!=a.version:raise RuntimeError('Wrong engine version '+duckdb.__version__)
    poses=json.loads((a.run_root/'poses.json').read_text())
    if a.version==REFERENCE:source_setup(a,duckdb,poses)
    world=json.loads((a.run_root/'world.json').read_text())
    expected={p['pose_id']:(a.scratch/'reference_frames'/f'{i:04d}.bin').read_bytes() for i,p in enumerate(poses)}
    layouts=['native','rebuilt'] if a.version==REFERENCE else ['rebuilt']
    if a.native_only:layouts=['native'] if a.version==REFERENCE else []
    for layout in layouts:run_layout(a,duckdb,layout,poses,world,expected)

def percentile(vals,p):return sorted(vals)[max(0,math.ceil(p*len(vals))-1)]
def summary(root,expected_keys):
    results=[];by_pose=[];valid={};profile_summary=[];layout_status=[]
    for vd in sorted((root/'versions').iterdir()):
        for ld in sorted(p for p in vd.iterdir() if p.is_dir()):
            if (ld/'layout_status.json').exists():layout_status.append(dict(version=vd.name,layout=ld.name,**json.loads((ld/'layout_status.json').read_text())))
            samples=csv_read(ld/'samples.csv'); profiles=csv_read(ld/'profile_metrics.csv')
            for s in csv_read(ld/'config_status.csv'):
                name=s['config'];r=[x for x in samples if x['config']==name]
                keys={(x['pose_id'],int(x['round'])) for x in r}
                ok=s['status']=='complete' and len(r)==len(keys)==len(expected_keys) and keys==expected_keys and all(x['correct']=='True' for x in r)
                key=(vd.name,ld.name,name)
                if ok:valid[key]={(x['pose_id'],int(x['round'])):float(x['total_ms']) for x in r}
                positions=['all']+sorted(set(x['position'] for x in r))
                for pos in positions:
                    subset=[x for x in r if pos=='all' or x['position']==pos];vals=[float(x['total_ms']) for x in subset]
                    med=statistics.median(vals) if ok and vals else None
                    results.append(dict(version=vd.name,layout=ld.name,config=name,threads=s['threads'],mode=s['mode'],position=pos,eligible=ok,status=s['status'],samples=len(vals),
                        median_ms=med,mean_ms=statistics.mean(vals) if med else None,p95_ms=percentile(vals,.95) if med else None,
                        p99_ms=percentile(vals,.99) if med else None,median_equivalent_fps=1000/med if med else None,
                        over_35fps_budget=sum(v>BUDGET for v in vals) if med else None,
                        median_execute_ms=statistics.median(float(x['execute_ms']) for x in subset) if med else None,
                        median_fetch_ms=statistics.median(float(x['fetch_ms']) for x in subset) if med else None,prepare_ms=s['prepare_ms']))
                for pid in sorted({x['pose_id'] for x in r}):
                    vals=[float(x['total_ms']) for x in r if x['pose_id']==pid]
                    by_pose.append(dict(version=vd.name,layout=ld.name,config=name,pose_id=pid,
                        eligible=ok,samples=len(vals),median_ms=statistics.median(vals) if ok else None,
                        p95_ms=percentile(vals,.95) if ok else None,
                        over_35fps_budget=sum(v>BUDGET for v in vals) if ok else None))
                pr=[p for p in profiles if p['config']==name and p.get('correct')=='True' and not p.get('error')]
                ps=dict(version=vd.name,layout=ld.name,config=name,n=len(pr))
                for metric in ('optimizer_us','planner_us','binding_us','physical_planner_us','physical_create_us','latency_us','cpu_us'):
                    vals=[float(p[metric]) for p in pr if p.get(metric)]
                    ps[metric+'_n']=len(vals);ps[metric+'_median']=statistics.median(vals) if vals else None
                profile_summary.append(ps)
    paired=[]
    for (v,l,c),data in sorted(valid.items()):
        t,m=c.split('_')
        comparisons=[('same_layout_vs_2.0.1',(REFERENCE,l,c)),('vs_native_2.0.1',(REFERENCE,'native',c)),
                     ('same_layout_vs_1thread',(v,l,'t1_'+m)),('same_thread_vs_direct',(v,l,t+'_direct'))]
        for label,basekey in comparisons:
            if basekey==(v,l,c) or basekey not in valid:continue
            base=valid[basekey];keys=sorted(data.keys()&base.keys())
            paired.append(dict(version=v,layout=l,config=c,comparison=label,baseline='/'.join(basekey),pairs=len(keys),
                               median_delta_ms=statistics.median(data[k]-base[k] for k in keys),
                               median_speedup=statistics.median(base[k]/data[k] for k in keys),
                               candidate_faster=sum(data[k]<base[k] for k in keys)))
    csv_write(root/'summary.csv',results);csv_write(root/'by_pose.csv',by_pose);csv_write(root/'paired_speedups.csv',paired)
    csv_write(root/'profile_summary.csv',profile_summary);csv_write(root/'layout_status.csv',layout_status)

def run_logged(cmd,log,timeout):
    with log.open('w',encoding='utf-8') as f:
        return subprocess.run(list(map(str,cmd)),stdout=f,stderr=subprocess.STDOUT,timeout=timeout).returncode

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('duck_doom_test.db'));p.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    p.add_argument('--versions',nargs='+',default=[REFERENCE,'1.5.0']);p.add_argument('--threads',nargs='+',type=int,default=[1,2,4,8])
    p.add_argument('--rounds',type=int,default=3);p.add_argument('--seed',type=int,default=20261220)
    p.add_argument('--map',default='E1M1');p.add_argument('--poses',type=Path,default=HERE/'flat_poses.json')
    p.add_argument('--quick',action='store_true');p.add_argument('--no-profiles',action='store_true')
    p.add_argument('--no-cardinalities',action='store_true');p.add_argument('--native-only',action='store_true')
    p.add_argument('--python',action='append',default=[],metavar='VERSION=PATH',help='Use existing interpreter for a pinned version instead of pip/venv')
    p.add_argument('--worker-timeout',type=int,default=3600);p.add_argument('--install-timeout',type=int,default=300)
    p.add_argument('--worker',action='store_true',help=argparse.SUPPRESS);p.add_argument('--version',help=argparse.SUPPRESS)
    p.add_argument('--run-root',type=Path,help=argparse.SUPPRESS);p.add_argument('--scratch',type=Path,help=argparse.SUPPRESS)
    a=p.parse_args()
    if min(a.rounds,a.worker_timeout,a.install_timeout,*a.threads)<1:p.error('Positive thread counts, rounds and timeouts required')
    if len(set(a.threads))!=len(a.threads):p.error('Unique threads required')
    if a.worker:return worker(a)
    if not a.db.is_file():p.error('DB not found: '+str(a.db))
    if len(set(a.versions))!=len(a.versions) or any(not re.fullmatch(r'\d+\.\d+\.\d+',v) for v in a.versions):p.error('Use unique pinned X.Y.Z versions')
    versions=[REFERENCE]+[v for v in a.versions if v!=REFERENCE]
    if a.native_only:versions=[REFERENCE]
    overrides={}
    for s in a.python:
        version,sep,path=s.partition('=')
        # Keep venv symlink path; resolve() would select the wrong interpreter.
        if not sep or version not in versions or not Path(path).is_file():p.error('Invalid --python VERSION=PATH')
        overrides[version]=Path(path).absolute()
    obj=json.loads(a.poses.read_text());poses=obj['poses'] if isinstance(obj,dict) else obj
    if a.quick:
        sel=[x for x in poses if x['pose_id'] in ('spawn_00','spawn_17','busy_00','busy_28','complex_00')]
        poses=sel or poses[:5]
    if not poses or len({x['pose_id'] for x in poses})!=len(poses) or not all('position' in x and all(math.isfinite(float(x[k])) for k in ('x','y','z','angle')) for x in poses):p.error('Invalid poses')
    root=(a.out_dir/('f_b04a_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    root.mkdir(parents=True);(root/'versions').mkdir()
    dump(root/'poses.json',poses)
    keys={(x['pose_id'],i) for x in poses for i in range(a.rounds)}
    metadata=dict(versions=versions,threads=a.threads,modes=['direct','prepared'],rounds=a.rounds,seed=a.seed,map=a.map,pose_count=len(poses),
                  expected_samples_per_config=len(keys),python=sys.version,platform=platform.platform(),cpu_count=os.cpu_count(),
                  native_only=a.native_only,profiles=not a.no_profiles,cardinalities=not a.no_cardinalities,perfect_ht_threshold=12,
                  source_size=a.db.stat().st_size,timing='execute + fetchall; prepare, validation, hashes, profiles excluded',
                  sql_sha256={x.name:file_hash(x) for x in HERE.glob('*.sql')})
    dump(root/'run_metadata.json',metadata)
    source=root/'benchmark_source';source.mkdir()
    for x in HERE.iterdir():
        if x.is_file() and x.suffix in ('.sql','.py','.json','.md'):shutil.copyfile(x,source/x.name)
    statuses=[]
    try:
        with tempfile.TemporaryDirectory(prefix='doomdb_fb04a_',dir=root.parent) as tmp:
            tmp=Path(tmp);metadata['source_sha256']=snapshot(a.db.resolve(),tmp/'native.db');dump(root/'run_metadata.json',metadata)
            for v in versions:
                d=root/'versions'/v;d.mkdir();s=dict(version=v,stage='install');statuses.append(s)
                print('=== DuckDB',v,'; log:',d/'worker.log',flush=True)
                env=tmp/('venv_'+v)
                try:
                    if v in overrides:py=overrides[v]
                    else:
                        venv.EnvBuilder(with_pip=True).create(env);py=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                        rc=run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:','--retries','1','--timeout','20','duckdb=='+v],d/'install.log',a.install_timeout)
                        if rc:raise RuntimeError('pip failed; see install.log')
                    s['stage']='worker'
                    cmd=[py,Path(__file__).absolute(),'--worker','--version',v,'--run-root',root,'--scratch',tmp,
                         '--map',a.map,'--threads',*a.threads,'--rounds',a.rounds,'--seed',a.seed]
                    for flag,enabled in [('--no-profiles',a.no_profiles),('--no-cardinalities',a.no_cardinalities),('--native-only',a.native_only)]:
                        if enabled:cmd.append(flag)
                    rc=run_logged(cmd,d/'worker.log',a.worker_timeout)
                    s.update(stage='worker_complete' if rc==0 else 'worker_failed',returncode=rc)
                except Exception:
                    s.update(stage='error',error=traceback.format_exc());(d/'runner_error.log').write_text(s['error'])
                finally:
                    shutil.rmtree(env,ignore_errors=True);dump(root/'version_status.json',statuses)
                print(v,s['stage'],flush=True)
                if v==REFERENCE and not (root/'reference_status.json').exists():
                    print('Reference failed; stopping. See worker.log.',flush=True);break
    except KeyboardInterrupt:
        metadata['interrupted']=True;print('Interrupted; packaging partial results.',flush=True)
    except Exception:
        (root/'runner_error.log').write_text(traceback.format_exc());print('Runner failed; see log.',flush=True)
    finally:
        if 'source_sha256' in metadata:
            try:metadata['source_unchanged_after_run']=file_hash(a.db.resolve())==metadata['source_sha256'] and not Path(str(a.db.resolve())+'.wal').exists()
            except Exception as e:metadata['source_final_check_error']=repr(e)
        dump(root/'run_metadata.json',metadata);summary(root,keys)
        all_rows=[r for r in csv_read(root/'summary.csv') if r['position']=='all']
        expected_configs=len(a.threads)*2*(1 if a.native_only else len(versions)+1)
        eligible=sum(r['eligible']=='True' for r in all_rows)
        dump(root/'run_status.json',dict(expected_configs=expected_configs,eligible_configs=eligible,
              expected_timed_samples=expected_configs*len(keys),
              observed_timed_samples=sum(int(r['samples']) for r in all_rows),
              complete=eligible==expected_configs and metadata.get('source_unchanged_after_run') is True,
              note='Complete refers to timed correctness; review profile/explain/cardinality errors separately.'))
        archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for x in sorted(root.rglob('*')):
                if x.is_file():z.write(x,x.relative_to(root))
        with ZipFile(archive) as z:
            if z.testzip():raise RuntimeError('ZIP CRC failure')
        print('Archive:',archive,flush=True)
if __name__=='__main__':main()
