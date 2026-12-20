#!/usr/bin/env python3
"""P03c: same renderer SQL, different persistent storage layouts and versions."""
import argparse,csv,datetime,hashlib,json,math,os,platform,random,re,shutil,statistics,sys,tempfile,traceback,venv
from pathlib import Path
from zipfile import ZipFile,ZIP_DEFLATED
import benchmark_renderer_versions as b

HERE=Path(__file__).resolve().parent
LAYOUTS=['native','rebuilt_schema','disk_ctas','memory_ctas']
def file_hash(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()
def snapshot(src,dst):
    wal=Path(str(src)+'.wal')
    if wal.exists():raise RuntimeError('Source WAL exists. Close DoomDB and cleanly close/checkpoint its database before retrying. No source was changed.')
    before=file_hash(src)
    shutil.copyfile(src,dst)
    if wal.exists() or file_hash(src)!=before or file_hash(dst)!=before:
        raise RuntimeError('Source database changed while copying. Stop all writers and retry.')
    return before
def query_dict(con,q):
    cur=con.execute(q); names=[x[0] for x in cur.description]
    return [dict(zip(names,row)) for row in cur.fetchall()]
def catalog(con):
    result={}
    for name,q in [
      ('constraints',"SELECT schema_name,table_name,constraint_type,constraint_text FROM duckdb_constraints() WHERE schema_name='main' ORDER BY table_name,constraint_type,constraint_text"),
      ('indexes',"SELECT schema_name,table_name,index_name,is_unique,is_primary,expressions FROM duckdb_indexes() WHERE schema_name='main' ORDER BY table_name,index_name"),
      ('tables',"SELECT schema_name,table_name FROM duckdb_tables() WHERE NOT internal AND NOT temporary ORDER BY schema_name,table_name"),
      ('views',"SELECT schema_name,view_name FROM duckdb_views() WHERE NOT internal AND NOT temporary ORDER BY schema_name,view_name"),
      ('columns',"SELECT schema_name,table_name,column_name,column_index,data_type,is_nullable,column_default FROM duckdb_columns() WHERE NOT internal AND schema_name='main' ORDER BY table_name,column_index"),
      ('database_size','PRAGMA database_size')]:
        try:result[name]=query_dict(con,q)
        except Exception as e:result[name+'_error']=repr(e)
    return result
def inspect_db(con,folder,expected=None):
    folder.mkdir(parents=True,exist_ok=True)
    stats={t:b.table_stats(con,t) for t in b.TABLES}
    b.dump(folder/'table_stats.json',stats)
    cat=catalog(con);b.dump(folder/'catalog.json',cat)
    errors=[]
    for t in b.TABLES:
        try:b.csv_write(folder/(t+'_storage.csv'),query_dict(con,'PRAGMA storage_info('+b.qs(t)+')'))
        except Exception as e:errors.append(dict(table=t,error=repr(e)))
    b.dump(folder/'storage_errors.json',errors)
    if expected is not None and stats!=expected:raise RuntimeError('Source table type or row count differs from reference')
    return stats,cat
def source_setup(args,duckdb,poses,historical):
    root=args.run_root;native=args.scratch/'native.db';portable=args.scratch/'portable'
    portable.mkdir()
    con=b.connect_db(duckdb,native)
    try:
        stats,cat=inspect_db(con,root/'source_layout')
        b.dump(root/'source_tables.json',b.export_tables(con,portable))
        # Complete schema export: all tables, enum types, indexes, views, constraints.
        try:
            con.execute('EXPORT DATABASE '+b.qs(args.scratch/'full_export')+' (FORMAT PARQUET)')
            b.dump(root/'full_export_status.json',dict(status='complete'))
        except Exception as e:
            b.dump(root/'full_export_status.json',dict(status='failed',error=repr(e)))
    finally:con.close()
    refs={}; checks=[]
    for group,kind in [('flat','flat_printf'),('textured','textured_reference')]:
        con=b.connect_db(duckdb,native)
        try:
            r=b.Runner(con,('source_reference',kind,'direct',1,''),poses[0])
            refs[group]={}
            for p in poses:
                pid=p['pose_id'];h=b.sha(r.frame(p)[0]);refs[group][pid]=h
                old=historical[group].get(pid)
                checks.append(dict(group=group,pose_id=pid,sha256=h,historical_sha256=old,historical_match=old==h if old else None))
        finally:con.close()
    b.dump(root/'reference_hashes.json',refs);b.csv_write(root/'original_reference.csv',checks)

def prepare_layout(args,duckdb,layout,folder):
    scratch=args.scratch; expected=json.loads((args.run_root/'source_layout/table_stats.json').read_text())
    path=None
    if layout=='native':
        path=scratch/'native.db'
    elif layout in ('disk_ctas','rebuilt_schema'):
        path=scratch/(args.version+'_'+layout+'.db')
        if layout=='rebuilt_schema':
            if json.loads((args.run_root/'full_export_status.json').read_text())['status']!='complete':
                raise RuntimeError('Full source export failed; see full_export_status.json')
        con=duckdb.connect(str(path),config={'threads':'1'})
        try:
            if layout=='disk_ctas':b.import_tables(con,scratch/'portable')
            else:con.execute('IMPORT DATABASE '+b.qs(scratch/'full_export'))
            con.execute('CHECKPOINT')
        finally:con.close()
    con=b.connect_db(duckdb,path)
    try:
        if path is None:b.import_tables(con,scratch/'portable')
        _,cat=inspect_db(con,folder/'storage',expected)
        source=json.loads((args.run_root/'source_layout/catalog.json').read_text())
        checks={k:(cat[k]==source[k] if k in cat and k in source else None) for k in ('tables','views','constraints','indexes','columns')}
        b.dump(folder/'catalog_comparison.json',checks)
        # Native/rebuilt should preserve logical catalog. Catalog representation may vary
        # across engine releases; record differences separately rather than assume loss.
    finally:con.close()
    if path:
        b.dump(folder/'file_info.json',dict(bytes=path.stat().st_size,sha256=file_hash(path)))
    return path

def run_layout(args,duckdb,layout,folder,poses,refs):
    folder.mkdir(parents=True,exist_ok=True)
    statuses=[];samples=[];profiles=[];errors=[];runners={}
    copies=folder.name+'_'+args.version+'_copies'
    copydir=args.scratch/copies;copydir.mkdir()
    def save():
        b.csv_write(folder/'samples.csv',samples);b.csv_write(folder/'config_status.csv',statuses)
        b.csv_write(folder/'profiles.csv',profiles);b.dump(folder/'errors.json',errors)
    path=None
    lstatus=dict(layout=layout,status='setup')
    try:
        path=prepare_layout(args,duckdb,layout,folder)
        for cfg in b.CONFIGS:
            name,kind,mode,threads,disabled=cfg
            s=dict(config=name,kind=kind,mode=mode,threads=threads,disabled=disabled,status='setup',valid_frames=0,prepare_ms=None)
            statuses.append(s);con=None
            try:
                # A private copy per configuration avoids cross-connection global
                # optimizer/thread settings and preserves byte-identical physical layout.
                if path:
                    cp=copydir/(name+'.db');shutil.copyfile(path,cp)
                    con=b.connect_db(duckdb,cp)
                else:
                    con=b.connect_db(duckdb);b.import_tables(con,args.scratch/'portable')
                r=b.Runner(con,cfg,poses[0]);s['prepare_ms']=r.prepare_ms
                group='flat' if kind.startswith('flat') else 'textured'
                for p in poses:
                    h=b.sha(r.frame(p)[0])
                    if h!=refs[group][p['pose_id']]:raise ValueError('Validation mismatch at '+p['pose_id']+': '+h)
                    s['valid_frames']+=1
                s['status']='validated';runners[name]=(r,s,group)
            except Exception as e:
                s.update(status='invalid',error=repr(e));errors.append(dict(config=name,stage='setup_or_validation',error=traceback.format_exc()))
                if con:con.close()
            save()
        rng=random.Random(args.seed)
        for round_id in range(args.rounds):
            order=list(poses);rng.shuffle(order)
            for p in order:
                # Shuffle all configured names even if one failed, for reproducibility.
                names=[c[0] for c in b.CONFIGS];rng.shuffle(names)
                for name in names:
                    if name not in runners:continue
                    r,s,group=runners[name]
                    if s['status']=='invalid':continue
                    try:
                        frame,ms,parts=r.frame(p);h=b.sha(frame);ok=h==refs[group][p['pose_id']]
                        samples.append(dict(config=name,round=round_id,pose_id=p['pose_id'],position=p['position'],ms=ms,correct=ok,sha256=h,**parts))
                        if not ok:raise ValueError('Timed framebuffer mismatch: '+p['pose_id'])
                    except Exception as e:
                        s.update(status='invalid',error=repr(e));errors.append(dict(config=name,stage='timing',error=traceback.format_exc()))
            save();print(f'{args.version} {layout}: round {round_id+1}/{args.rounds}, {len(samples)} samples',flush=True)
        for name,(r,s,group) in runners.items():
            if s['status']=='invalid':continue
            s['status']='complete'
            if args.no_profiles:continue
            for p in [x for x in poses if x['pose_id'] in ('spawn_00','busy_28','complex_00')]:
                try:
                    records=r.profile(p,refs[group][p['pose_id']],folder/'profiles'/name/p['pose_id'])
                    for x in records:
                        if x.get('correct') is False:s.update(status='invalid',error='Profiled framebuffer mismatch')
                        profiles.append(dict(config=name,pose_id=p['pose_id'],**x))
                except Exception:errors.append(dict(config=name,stage='profile',error=traceback.format_exc()))
            save()
        lstatus['status']='complete' if all(s['status']=='complete' for s in statuses) else 'partial_or_invalid'
    except Exception as e:
        lstatus.update(status='layout_unavailable',error=repr(e));errors.append(dict(stage='layout',error=traceback.format_exc()))
    finally:
        save()
        for r,_,_ in runners.values():r.con.close()
        shutil.rmtree(copydir,ignore_errors=True)
        # Rebuilt originals are temporary; native snapshot is reused by each version.
        if layout in ('disk_ctas','rebuilt_schema'):
            for suffix in ('','.wal'):
                (args.scratch/(args.version+'_'+layout+'.db'+suffix)).unlink(missing_ok=True)
        lstatus.update(samples=len(samples),profiles=len(profiles));b.dump(folder/'layout_status.json',lstatus)
        print(args.version,lstatus,flush=True)
    return lstatus

def worker(args):
    import duckdb
    if duckdb.__version__!=args.version:raise RuntimeError('Wrong installed version')
    poses,historical=b.read_poses(args.quick)
    if args.version=='2.0.1' and not (args.run_root/'reference_hashes.json').exists():
        source_setup(args,duckdb,poses,historical)
    refs=json.loads((args.run_root/'reference_hashes.json').read_text())
    d=args.run_root/'versions'/args.version
    # Counterbalance layout sequence by engine version, independent of timing RNG.
    layouts=list(args.layouts)
    offset=args.version_index%len(layouts);layouts=layouts[offset:]+layouts[:offset]
    b.dump(d/'layout_order.json',layouts)
    for layout in layouts:run_layout(args,duckdb,layout,d/layout,poses,refs)

def readcsv(p):
    if not p.exists():return []
    with p.open(newline='',encoding='utf-8') as f:return list(csv.DictReader(f))
def summary(root,expected):
    out=[];valid={};all_layouts=[]
    for vd in sorted((root/'versions').iterdir()):
        for ld in sorted(p for p in vd.iterdir() if p.is_dir()):
            s=readcsv(ld/'config_status.csv'); rows=readcsv(ld/'samples.csv')
            if (ld/'layout_status.json').exists():all_layouts.append(dict(version=vd.name,**json.loads((ld/'layout_status.json').read_text())))
            for c in s:
                name=c['config'];r=[x for x in rows if x['config']==name]
                keys={(x['pose_id'],x['round']) for x in r}
                ok=c['status']=='complete' and len(r)==len(keys)==expected and all(x['correct']=='True' for x in r)
                if ok:valid[(vd.name,ld.name,name)]={(x['pose_id'],x['round']):float(x['ms']) for x in r}
                for position in ('all','spawn','busy','complex'):
                    values=sorted(float(x['ms']) for x in r if position=='all' or x['position']==position)
                    med=statistics.median(values) if ok and values else None
                    out.append(dict(version=vd.name,layout=ld.name,config=name,position=position,eligible=ok,status=c['status'],samples=len(values),median_ms=med,p95_ms=values[math.ceil(.95*len(values))-1] if med else None,median_wall_render_fps=1000/med if med else None,prepare_ms=c['prepare_ms'],error=c.get('error')))
    b.csv_write(root/'summary.csv',out);b.csv_write(root/'layout_status.csv',all_layouts)
    paired=[]
    for (v,l,c),data in sorted(valid.items()):
        for comparison,basekey in [('vs_2.0.1_same_layout',('2.0.1',l,c)),('vs_memory_same_version',(v,'memory_ctas',c)),('vs_native_same_version',(v,'native',c)),('vs_disk_ctas_same_version',(v,'disk_ctas',c))]:
            if basekey==(v,l,c) or basekey not in valid:continue
            base=valid[basekey]; ratios=[base[k]/data[k] for k in sorted(base.keys()&data.keys())]
            if ratios:paired.append(dict(version=v,layout=l,config=c,comparison=comparison,paired_samples=len(ratios),median_paired_speedup=statistics.median(ratios)))
    b.csv_write(root/'paired_speedups.csv',paired)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('duck_doom_test.db'));p.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    p.add_argument('--versions',nargs='+',default=b.VERSIONS);p.add_argument('--layouts',nargs='+',choices=LAYOUTS,default=LAYOUTS)
    p.add_argument('--rounds',type=int,default=3);p.add_argument('--seed',type=int,default=20261217)
    p.add_argument('--quick',action='store_true');p.add_argument('--no-profiles',action='store_true')
    p.add_argument('--worker-timeout',type=int,default=3600);p.add_argument('--install-timeout',type=int,default=300)
    p.add_argument('--worker',action='store_true',help=argparse.SUPPRESS);p.add_argument('--version',help=argparse.SUPPRESS)
    p.add_argument('--version-index',type=int,default=0,help=argparse.SUPPRESS)
    p.add_argument('--run-root',type=Path,help=argparse.SUPPRESS);p.add_argument('--scratch',type=Path,help=argparse.SUPPRESS)
    a=p.parse_args()
    if min(a.rounds,a.worker_timeout,a.install_timeout)<1:p.error('Positive rounds and timeouts required')
    if a.worker:return worker(a)
    if not a.db.is_file():p.error('DB not found: '+str(a.db))
    if len(set(a.versions))!=len(a.versions) or any(not re.fullmatch(r'\d+\.\d+\.\d+',v) for v in a.versions):p.error('Use unique pinned X.Y.Z versions')
    if len(set(a.layouts))!=len(a.layouts):p.error('Layouts must be unique')
    versions=['2.0.1']+[v for v in a.versions if v!='2.0.1']
    root=(a.out_dir/('p03c_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    root.mkdir(parents=True);(root/'versions').mkdir()
    poses,_=b.read_poses(a.quick);expected=len(poses)*a.rounds
    meta=dict(versions=versions,layouts=a.layouts,rounds=a.rounds,seed=a.seed,poses=poses,configs=b.CONFIGS,python=sys.version,platform=platform.platform(),cpu_count=os.cpu_count(),expected_samples_per_config=expected,source_size_bytes=a.db.stat().st_size,profiles=not a.no_profiles,sql_sha256={str(x.relative_to(HERE)):file_hash(x) for x in [*HERE.glob('*.sql'),*(HERE/'textured_winner').glob('*.sql')]})
    b.dump(root/'run_metadata.json',meta)
    source=root/'benchmark_source';source.mkdir()
    for x in [*HERE.glob('*.sql'),*HERE.glob('*.json'),*HERE.glob('*.csv'),*HERE.glob('*.py'),HERE/'README.md',*(HERE/'textured_winner').glob('*')]:
        if x.is_file():
            target=source/x.relative_to(HERE);target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(x,target)
    statuses=[]
    try:
        with tempfile.TemporaryDirectory(prefix='doomdb_p03c_',dir=root.parent) as tmp:
            tmp=Path(tmp);meta['source_sha256']=snapshot(a.db.resolve(),tmp/'native.db');b.dump(root/'run_metadata.json',meta)
            for index,v in enumerate(versions):
                d=root/'versions'/v;d.mkdir();status=dict(version=v,stage='install');statuses.append(status)
                print(f'=== DuckDB {v} ===',flush=True)
                env=tmp/('venv_'+v)
                try:
                    venv.EnvBuilder(with_pip=True).create(env);py=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                    rc=b.run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:','--retries','1','--timeout','20','duckdb=='+v],d/'install.log',a.install_timeout)
                    if rc:raise RuntimeError('pip failed; see install.log')
                    status['stage']='worker'
                    cmd=[py,HERE/Path(__file__).name,'--worker','--version',v,'--version-index',index,'--run-root',root,'--scratch',tmp,'--layouts',*a.layouts,'--rounds',a.rounds,'--seed',a.seed]
                    if a.quick:cmd.append('--quick')
                    if a.no_profiles:cmd.append('--no-profiles')
                    rc=b.run_logged(cmd,d/'worker.log',a.worker_timeout)
                    status.update(stage='complete' if rc==0 else 'worker_failed',returncode=rc)
                except Exception as e:status.update(stage='error',error=repr(e));(d/'runner_error.log').write_text(traceback.format_exc())
                finally:
                    shutil.rmtree(env,ignore_errors=True);b.dump(root/'version_status.json',statuses)
                print(status,flush=True)
                if v=='2.0.1' and not (root/'reference_hashes.json').exists():print('Reference failed; stopping.',flush=True);break
    except KeyboardInterrupt:print('Interrupted; packaging partial results.',flush=True)
    except Exception as e:
        (root/'runner_error.log').write_text(traceback.format_exc());print('Error:',repr(e),flush=True)
    finally:
        if 'source_sha256' in meta:
            try: meta['source_unchanged_after_run']=file_hash(a.db.resolve())==meta['source_sha256'] and not Path(str(a.db.resolve())+'.wal').exists()
            except Exception as e: meta['source_final_check_error']=repr(e)
            b.dump(root/'run_metadata.json',meta)
        summary(root,expected);archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for x in sorted(root.rglob('*')):
                if x.is_file():z.write(x,x.relative_to(root.parent))
        with ZipFile(archive) as z:
            if z.testzip():raise RuntimeError('Archive CRC failure')
        print('Archive:',archive,flush=True)
if __name__=='__main__':main()
