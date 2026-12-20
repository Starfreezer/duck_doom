#!/usr/bin/env python3
"""P03b: reproducible renderer-version comparison, no writes to the game DB."""
import argparse, csv, datetime, hashlib, json, math, os, platform, random, re
import shutil, statistics, subprocess, sys, tempfile, time, traceback, venv
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from profile_helpers import normalized_profile, plan_info
HERE=Path(__file__).resolve().parent
VERSIONS=['2.0.1','2.0.0','1.5.0','1.4.5','1.3.2']
TABLES='sectors linedefs nodes node_children node_path_steps render_segs colormap_rgb wall_texture_columns weapon_defs weapon_frames sector_light_fx player_weapons player_state'.split()
WORLD=(1,0,2)
SIZE=53760
CONFIGS=[
 ('flat_linear_direct','flat_linear','direct',1,''),
 ('flat_linear_prepared','flat_linear','prepared',1,''),
 ('flat_printf_direct','flat_printf','direct',1,''),
 ('textured_reference_direct','textured_reference','direct',1,''),
 ('textured_reference_prepared','textured_reference','prepared',1,''),
 ('textured_winner_prepared','textured_winner','prepared',4,'join_order,build_side_probe_side'),
 ('textured_winner_direct','textured_winner','direct',4,'join_order,build_side_probe_side'),
]
def dump(p,x): p.write_text(json.dumps(x,indent=2,default=str),encoding='utf-8')
def sha(b): return hashlib.sha256(b).hexdigest()
def qi(s): return '"'+s.replace('"','""')+'"'
def qs(s): return "'"+str(s).replace("'","''")+"'"
def sql(name): return (HERE/name).read_text(encoding='utf-8-sig').strip().rstrip(';')
def csv_write(p,rows):
    fields=list(dict.fromkeys(k for r in rows for k in r)) or ['status']
    with p.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)
def read_poses(quick):
    m=json.loads((HERE/'flat_poses.json').read_text())
    assert tuple(m['world'])==WORLD
    poses=m['poses']
    if quick: poses=[p for p in poses if p['pose_id'] in ('spawn_00','spawn_17','busy_00','busy_28','complex_00')]
    historical={'flat':m['frame_sha256'],'textured':{}}
    with (HERE/'textured_poses.csv').open() as f:
        historical['textured']={r['pose_id']:r['sha256'] for r in csv.DictReader(f)}
    return poses,historical
def params(p): return WORLD+tuple(float(p[k]) for k in ('x','y','z','angle'))
def literal(v):
    return f'CAST({v} AS INTEGER)' if isinstance(v,int) else f'CAST({float(v)!r} AS DOUBLE)'
def schema(con,t):
    return [[r[0],r[1]] for r in con.execute('DESCRIBE SELECT * FROM '+qi(t)).fetchall()]
def table_stats(con,t):
    # Count and type checks catch import schema drift; frame hashes catch output drift.
    cols=schema(con,t)
    count=con.execute('SELECT count(*) FROM '+qi(t)).fetchone()[0]
    return dict(columns=cols,rows=count)
def export_tables(con,portable):
    meta={}
    for t in TABLES:
        info=table_stats(con,t)
        path=portable/(t+'.parquet')
        con.execute(f'COPY (SELECT * FROM {qi(t)}) TO {qs(path)} (FORMAT PARQUET)')
        info['parquet_sha256']=sha(path.read_bytes())
        meta[t]=info
    dump(portable/'tables.json',meta)
    return meta
def import_tables(con,portable):
    meta=json.loads((portable/'tables.json').read_text())
    for t,info in meta.items():
        path=portable/(t+'.parquet')
        if sha(path.read_bytes())!=info['parquet_sha256']: raise ValueError('Parquet checksum changed: '+t)
        expr=', '.join(f'CAST({qi(name)} AS {typ}) AS {qi(name)}' for name,typ in info['columns'])
        con.execute(f'CREATE TABLE {qi(t)} AS SELECT {expr} FROM read_parquet({qs(path)})')
        if table_stats(con,t)!={k:info[k] for k in ('columns','rows')}: raise ValueError('Import schema/count mismatch: '+t)
    return meta
def definitions(kind):
    if kind=='flat_linear': return [('frame',sql('candidate_fully_linear.sql'))]
    if kind=='flat_printf': return [('frame',sql('candidate_printf_control.sql'))]
    if kind=='textured_reference': return [('frame',sql('reference_window.sql'))]
    return [(n,sql('textured_winner/'+file)) for n,file in [('clear','00_clear_bsp_order.sql'),('write','01_write_bsp_order.sql'),('frame','02_frame.sql')]]
def compact(q):
    ids=sorted({int(x) for x in re.findall(r'\$(\d+)',q)})
    return re.sub(r'\$(\d+)',lambda m:'$'+str(ids.index(int(m[1]))+1),q),ids
class Runner:
    def __init__(self,con,cfg,pose):
        self.con=con; self.cfg=cfg; self.steps=[]; self.prepare_ms=0
        name,kind,mode,threads,disabled=cfg
        con.execute(f'SET threads={threads}')
        con.execute("SET disabled_optimizers="+qs(disabled))
        if kind.startswith('flat'):
            con.execute(sql('renderer_flat_setup.sql'))
            con.execute(sql('lookup_setup.sql'))
            con.execute('SET perfect_ht_threshold=12')
        else:
            con.execute(sql('renderer_helpers_used.sql'))
            con.execute('CREATE TEMP TABLE bopt_x AS SELECT x FROM range(320) t(x)')
            con.execute('CREATE TEMP TABLE bopt_y AS SELECT y FROM range(168) t(y)')
            con.execute('CREATE TEMP TABLE bopt_grid AS SELECT pix, pix%320 AS x, pix//320 AS y FROM range(53760) t(pix)')
        if kind=='textured_winner':
            q,ids=compact(sql('textured_winner/init_bsp_order.sql'))
            con.execute(q,[params(pose)[i-1] for i in ids])
        start=time.perf_counter_ns()
        for i,(name,q) in enumerate(definitions(kind)):
            q,ids=compact(q); pname='p03b_stmt_'+str(i)
            if mode=='prepared': con.execute('PREPARE '+pname+' AS '+q)
            self.steps.append((name,q,ids,pname))
        if mode=='prepared': self.prepare_ms=(time.perf_counter_ns()-start)/1e6
    def execute_step(self,step,p):
        name,q,ids,pname=step; values=[params(p)[i-1] for i in ids]
        if self.cfg[2]=='prepared':
            q='EXECUTE '+pname+('('+','.join(map(literal,values))+')' if values else '')
            rows=self.con.execute(q).fetchall()
        else: rows=(self.con.execute(q,values) if values else self.con.execute(q)).fetchall()
        return rows
    def frame(self,p):
        start=time.perf_counter_ns(); parts={}
        for step in self.steps:
            t=time.perf_counter_ns(); rows=self.execute_step(step,p); parts[step[0]+'_ms']=(time.perf_counter_ns()-t)/1e6
        ms=(time.perf_counter_ns()-start)/1e6
        return check_frame(rows,self.cfg[1]),ms,parts
    def profile(self,p,expected,folder):
        folder.mkdir(parents=True,exist_ok=True); result=[]
        for step in self.steps:
            path=(folder/(step[0]+'.json')).resolve()
            record=dict(step=step[0],file=str(path.name),error=None)
            try:
                self.con.execute("SET enable_profiling='json'")
                self.con.execute("SET profiling_mode='detailed'")
                try: self.con.execute("SET profiling_coverage='ALL'")
                except Exception: pass
                self.con.execute("SET profiling_output="+qs(path))
                path.unlink(missing_ok=True)
                rows=self.execute_step(step,p)
                if step[0]=='frame': record['correct']=sha(check_frame(rows,self.cfg[1]))==expected
                if not path.exists(): raise RuntimeError('No profile file')
                obj=json.loads(path.read_text())
                record.update(normalized_profile(obj))
                record['plan_signature'],record['filters']=plan_info(obj)
            except Exception as e: record['error']=repr(e)
            finally:
                try:self.con.execute('PRAGMA disable_profiling')
                except Exception:pass
            result.append(record)
        return result
def check_frame(rows,kind):
    size=SIZE if kind.startswith('flat') else SIZE*3
    if len(rows)!=1 or len(rows[0])!=1 or not isinstance(rows[0][0],bytes) or len(rows[0][0])!=size:
        raise ValueError(f'Expected single {size}-byte BLOB')
    return rows[0][0]
def connect_db(duckdb,path=None):
    if path: return duckdb.connect(str(path),read_only=True,config={'threads':'1'})
    return duckdb.connect(':memory:',config={'threads':'1'})
def source_reference(args,duckdb,poses,historical,root,portable):
    con=connect_db(duckdb,args.db)
    try: meta=export_tables(con,portable)
    finally:con.close()
    dump(root/'source_tables.json',meta)
    # Independent reference, direct query on the untouched original DB.
    refs={}; checks=[]
    for group,kind in [('flat','flat_printf'),('textured','textured_reference')]:
        con=connect_db(duckdb,args.db)
        try:
            r=Runner(con,('reference',kind,'direct',1,''),poses[0])
            refs[group]={}
            for p in poses:
                pid=p['pose_id']; b,ms,_=r.frame(p); h=sha(b); refs[group][pid]=h
                old=historical[group].get(pid)
                checks.append(dict(group=group,pose_id=pid,sha256=h,historical_sha256=old,historical_match=(old==h) if old else None,original_ms=ms))
        finally: con.close()
    dump(root/'reference_hashes.json',refs); csv_write(root/'original_reference.csv',checks)
    return refs
def worker(args):
    import duckdb
    root=args.run_root; d=root/'versions'/args.version; portable=args.portable
    poses,historical=read_poses(args.quick)
    if duckdb.__version__!=args.version: raise RuntimeError('Wrong installed version: '+duckdb.__version__)
    if args.version=='2.0.1' and not (root/'reference_hashes.json').exists():
        source_reference(args,duckdb,poses,historical,root,portable)
    refs=json.loads((root/'reference_hashes.json').read_text())
    # Independent in-memory instances isolate global optimizer/thread settings.
    # All are imported from exactly the same Parquet files.
    samples=[]; statuses=[]; profiles=[]; errors=[]; runners={}
    rng=random.Random(args.seed)
    def save():
        csv_write(d/'samples.csv',samples); csv_write(d/'config_status.csv',statuses)
        csv_write(d/'profiles.csv',profiles); dump(d/'errors.json',errors)
    try:
        for cfg in CONFIGS:
            name,kind,mode,threads,disabled=cfg
            s=dict(config=name,kind=kind,mode=mode,threads=threads,disabled=disabled,status='setup',valid_frames=0,prepare_ms=None)
            statuses.append(s); con=connect_db(duckdb)
            try:
                import_tables(con,portable)
                r=Runner(con,cfg,poses[0]); s['prepare_ms']=r.prepare_ms
                group='flat' if kind.startswith('flat') else 'textured'
                for p in poses:
                    b,_,_=r.frame(p)
                    expected=refs[group][p['pose_id']]
                    if sha(b)!=expected: raise ValueError(f"Validation mismatch {p['pose_id']}: expected {expected}, got {sha(b)}")
                    s['valid_frames']+=1
                s['status']='validated'; runners[name]=(r,s,group)
            except Exception as e:
                s.update(status='invalid',error=repr(e)); errors.append(dict(config=name,stage='setup_or_validation',error=traceback.format_exc())); con.close()
            save()
        for round_id in range(args.rounds):
            order=list(poses); rng.shuffle(order)
            for p in order:
                names=list(runners);rng.shuffle(names)
                for name in names:
                    r,s,group=runners[name]
                    if s['status']=='invalid': continue
                    try:
                        b,ms,parts=r.frame(p); h=sha(b); ok=h==refs[group][p['pose_id']]
                        samples.append(dict(config=name,round=round_id,pose_id=p['pose_id'],position=p['position'],ms=ms,correct=ok,sha256=h,**parts))
                        if not ok: raise ValueError('Timed framebuffer mismatch: '+p['pose_id'])
                    except Exception as e:
                        s.update(status='invalid',error=repr(e));errors.append(dict(config=name,stage='timing',error=traceback.format_exc()))
            save();print(f'{args.version}: round {round_id+1}/{args.rounds}, {len(samples)} samples',flush=True)
        for name,(r,s,group) in runners.items():
            if s['status']=='invalid':continue
            s['status']='complete'
            if args.no_profiles:continue
            for p in [x for x in poses if x['pose_id'] in ('spawn_00','busy_28','complex_00')]:
                try:
                    folder=d/'profiles'/name/p['pose_id']
                    records=r.profile(p,refs[group][p['pose_id']],folder)
                    for x in records:
                        if x.get('correct') is False: s.update(status='invalid',error='Profiled framebuffer mismatch')
                        profiles.append(dict(config=name,pose_id=p['pose_id'],**x))
                except Exception as e:errors.append(dict(config=name,stage='profile',error=traceback.format_exc()))
            save()
    finally:
        save()
        for r,_,_ in runners.values():r.con.close()
    dump(d/'metadata.json',dict(version=duckdb.__version__,platform=platform.platform(),rounds=args.rounds,poses=len(poses),samples=len(samples),profiles=len(profiles)))
def run_logged(cmd,log,timeout):
    with log.open('w',encoding='utf-8') as f:
        return subprocess.run(list(map(str,cmd)),stdout=f,stderr=subprocess.STDOUT,timeout=timeout).returncode
def summarize(root,expected):
    out=[]
    for d in sorted((root/'versions').iterdir()):
        if not (d/'config_status.csv').exists():continue
        statuses=list(csv.DictReader((d/'config_status.csv').open()))
        samples=list(csv.DictReader((d/'samples.csv').open()))
        for s in statuses:
            rows=[r for r in samples if r['config']==s['config']]
            valid=s['status']=='complete' and len(rows)==expected and all(r['correct']=='True' for r in rows)
            for position in ('all','spawn','busy','complex'):
                values=[float(r['ms']) for r in rows if position=='all' or r['position']==position]
                med=statistics.median(values) if valid and values else None
                p95=sorted(values)[max(0,math.ceil(.95*len(values))-1)] if valid and values else None
                out.append(dict(version=d.name,config=s['config'],position=position,eligible=valid,status=s['status'],samples=len(values),median_ms=med,p95_ms=p95,median_render_fps=1000/med if med else None,prepare_ms=s['prepare_ms'],error=s.get('error')))
    csv_write(root/'summary.csv',out)
    # Pair same configuration, camera pose and round against 2.0.1.
    eligible={(r['version'],r['config']) for r in out if r['position']=='all' and r['eligible']}
    paired=[]
    ref_file=root/'versions'/'2.0.1'/'samples.csv'
    if ref_file.exists():
        with ref_file.open() as f:
            reference={(r['config'],r['pose_id'],r['round']):float(r['ms']) for r in csv.DictReader(f)}
        for d in sorted((root/'versions').iterdir()):
            if d.name=='2.0.1' or not (d/'samples.csv').exists():continue
            groups={}
            with (d/'samples.csv').open() as f:
                for r in csv.DictReader(f):
                    c=r['config']; key=(c,r['pose_id'],r['round'])
                    if (d.name,c) not in eligible or ('2.0.1',c) not in eligible or key not in reference:continue
                    groups.setdefault(c,[]).append(reference[key]/float(r['ms']))
            for c,values in groups.items():
                paired.append(dict(version=d.name,config=c,paired_samples=len(values),median_paired_speedup=statistics.median(values)))
    csv_write(root/'paired_speedups.csv',paired)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('duck_doom_test.db'));p.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    p.add_argument('--versions',nargs='+',default=VERSIONS);p.add_argument('--rounds',type=int,default=3);p.add_argument('--seed',type=int,default=20261217)
    p.add_argument('--quick',action='store_true');p.add_argument('--no-profiles',action='store_true')
    p.add_argument('--worker-timeout',type=int,default=1800);p.add_argument('--install-timeout',type=int,default=300)
    p.add_argument('--worker',action='store_true',help=argparse.SUPPRESS);p.add_argument('--version',help=argparse.SUPPRESS)
    p.add_argument('--run-root',type=Path,help=argparse.SUPPRESS);p.add_argument('--portable',type=Path,help=argparse.SUPPRESS)
    a=p.parse_args()
    if a.rounds<1 or a.worker_timeout<1 or a.install_timeout<1:p.error('Positive rounds and timeouts required')
    if a.worker:return worker(a)
    if not a.db.is_file():p.error('DB not found: '+str(a.db))
    if len(set(a.versions))!=len(a.versions) or any(not re.fullmatch(r'\d+\.\d+\.\d+',v) for v in a.versions):p.error('Use unique pinned X.Y.Z versions')
    versions=['2.0.1']+[v for v in a.versions if v!='2.0.1']
    root=(a.out_dir/('p03b_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    root.mkdir(parents=True);(root/'versions').mkdir()
    poses,_=read_poses(a.quick); expected=a.rounds*len(poses)
    dump(root/'run_metadata.json',dict(versions=versions,rounds=a.rounds,seed=a.seed,poses=poses,configs=CONFIGS,python=sys.version,platform=platform.platform(),cpu_count=os.cpu_count(),expected_samples_per_config=expected,database_size_bytes=a.db.stat().st_size,storage='same imported in-memory CTAS tables; source is read-only; PKs/indexes not copied',sql_sha256={str(x.relative_to(HERE)):sha(x.read_bytes()) for x in [*HERE.glob('*.sql'), *(HERE/'textured_winner').glob('*.sql')]},profiles=not a.no_profiles))
    source=root/'benchmark_source';source.mkdir()
    for x in [*HERE.glob('*.sql'), *HERE.glob('*.json'), *HERE.glob('*.csv'), HERE/'profile_helpers.py', HERE/Path(__file__).name, HERE/'README.md', *(HERE/'textured_winner').glob('*')]:
        if x.is_file():
            target=source/x.relative_to(HERE);target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(x,target)
    statuses=[]
    try:
        with tempfile.TemporaryDirectory(prefix='doomdb_p03b_') as tmp:
            tmp=Path(tmp);portable=tmp/'portable';portable.mkdir()
            for v in versions:
                d=root/'versions'/v;d.mkdir();status=dict(version=v,stage='install');statuses.append(status)
                print(f'=== DuckDB {v} ===',flush=True)
                try:
                    env=tmp/('venv_'+v);venv.EnvBuilder(with_pip=True).create(env)
                    py=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                    rc=run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:','--retries','1','--timeout','20','duckdb=='+v],d/'install.log',a.install_timeout)
                    if rc:raise RuntimeError('pip failed; see install.log')
                    status['stage']='worker'
                    cmd=[py,HERE/Path(__file__).name,'--worker','--version',v,'--run-root',root,'--portable',portable,'--db',a.db.resolve(),'--rounds',a.rounds,'--seed',a.seed]
                    if a.quick:cmd.append('--quick')
                    if a.no_profiles:cmd.append('--no-profiles')
                    rc=run_logged(cmd,d/'worker.log',a.worker_timeout)
                    status.update(stage='complete' if rc==0 else 'worker_failed',returncode=rc)
                except Exception as e:status.update(stage='error',error=repr(e));(d/'runner_error.log').write_text(traceback.format_exc())
                finally:
                    shutil.rmtree(tmp/('venv_'+v),ignore_errors=True)
                    dump(root/'version_status.json',statuses)
                print(status,flush=True)
                if v=='2.0.1' and not (root/'reference_hashes.json').exists():
                    print('Could not establish reference; stopping. See worker.log.',flush=True);break
    except KeyboardInterrupt:print('Interrupted; packaging partial results.',flush=True)
    finally:
        summarize(root,expected);archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for x in sorted(root.rglob('*')):
                if x.is_file():z.write(x,x.relative_to(root.parent))
        with ZipFile(archive) as z:
            if z.testzip():raise RuntimeError('Archive CRC failure')
        print('Archive:',archive,flush=True)
if __name__=='__main__':main()
