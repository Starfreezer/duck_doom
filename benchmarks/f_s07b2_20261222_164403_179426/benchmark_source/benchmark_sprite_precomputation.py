#!/usr/bin/env python3
"""F-S07b2: bounded precomputation, physical layout and full-frame sweep."""
import argparse, csv, datetime, hashlib, itertools, json, math, os, random, shutil, statistics, subprocess, sys, tempfile, time, traceback, venv
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
import benchmark_sprite_quantization as ref
from benchmark_support import Runner, initialize, qs, params, operator_rows, run_logged
from lookup_sql import Spec, asset_setup, build_sql, layout_sql, renderer, FULL, MARK
HERE=Path(__file__).resolve().parent
def dump(p,data):
    tmp=p.with_suffix(p.suffix+'.tmp'); tmp.write_text(json.dumps(data,indent=2,default=str),encoding='utf-8');tmp.replace(p)
def append(p,rows):
    # JSONL checkpoint unit: complete case written atomically as one record.
    with p.open('a',encoding='utf-8') as f:f.write(json.dumps(rows,default=str)+'\n');f.flush();os.fsync(f.fileno())
def read_log(p):
    rows=[]
    if p.exists():
        for i,line in enumerate(p.read_text(encoding='utf-8').splitlines()):
            try:rows.append(json.loads(line))
            except json.JSONDecodeError:raise RuntimeError(f'Damaged checkpoint {p}, line {i+1}; preserve it for inspection')
    return rows
def sha(data):return hashlib.sha256(data).hexdigest()
def elapsed(start):return (time.perf_counter_ns()-start)/1e6
def percentile(xs,q):return sorted(xs)[max(0,math.ceil(q*len(xs))-1)]
def specs(a):
    reps=[('float',0),('float_list',0)]+[(r,p) for r in ('run','pixel','run_list','pixel_list') for p in (1,2,4)]
    if a.quick:return [Spec('height',4,1,r,p) for r,p in [('float',0),('float_list',0),('run',1),('pixel',1),('run_list',2),('pixel_list',1)]]
    return [Spec(pol,step,cap,r,p) for pol,step,cap,(r,p) in itertools.product(a.policies,a.steps,a.caps,reps)]
def estimate(s,assets,g,counts):
    """Conservative bounds; actual rows and disk measured after CTAS. No giant allocations."""
    keys=rows=0;n=max(1,s.phase)**2
    for lump,flip,w,h,l,t in assets:
        den=g if s.policy=='global' else ref.extent(w,h,l,t) if s.policy=='extent' else h
        tiers={s.step} if s.policy!='adaptive' else {s.step,.5,min(1,s.step)}
        runs,max_col=counts.get(lump,(0,0))
        for step in tiers:
            interval=step/den; k=math.floor(s.cap/interval+.5);keys+=k*n
            si=k*(k+1)/2;si2=k*(k+1)*(2*k+1)/6
            # Integer bounding box has at most scaled extent+2 samples per axis.
            if s.floating:upper=k*runs
            elif s.pixels:upper=w*h*interval**2*si2+2*(w+h)*interval*si+4*k
            else:upper=(w*interval*si+2*k)*max_col
            rows+=math.ceil(upper*n)
    return keys,rows
def local_mask(sprite,scale,ax,ay,phase,asset_rows):
    """Independent sampling in lookup-local coordinates, then integer translation."""
    if not phase:
        bounds=(ax-scale*sprite.left,ax+scale*(sprite.w-sprite.left),ay-scale*sprite.top,ay+scale*(sprite.h-sprite.top))
        return ref.mask(sprite,scale,bounds,asset_rows)
    ix,iy=math.floor(ax),math.floor(ay)
    px,py=ax-ix,ay-iy
    xl,xr=px-scale*sprite.left,px+scale*(sprite.w-sprite.left)
    yt,yb=py-scale*sprite.top,py+scale*(sprite.h-sprite.top)
    if ix+xr<=0 or ix+xl>=ref.WIDTH or iy+yb<=0 or iy+yt>=ref.HEIGHT:return 0
    cols={}
    for x in range(max(-ix,math.floor(xl)),min(ref.WIDTH-ix,math.ceil(xr))):
        u=max(0,min(sprite.w-1,math.floor((x-xl)/scale)))
        if sprite.flipped:u=sprite.w-1-u
        cols[u]=cols.get(u,0)|(1<<(x+ix))
    result=0
    for y in range(max(-iy,math.floor(yt)),min(ref.HEIGHT-iy,math.ceil(yb))):
        v=max(0,min(sprite.h-1,math.floor((y-yt)/scale)))
        source=asset_rows.get(sprite.lump,{}).get(v,0);r=0
        for u,xb in cols.items():
            if (source>>u)&1:r|=xb
        result|=r<<(ref.WIDTH*(y+iy))
    return result
def refs_for(s,poses,source,g,asset_rows,canonical=True):
    cfg=ref.Config(s.policy,float(s.step),1/s.phase if s.phase else 0)
    out={}
    for p in poses:
        pid=p['pose_id'];ss,world,base,exact_masks=source[pid];masks={};hits=fallback=0
        for sp in ss:
            sc,b,k,fb=ref.projection(sp,cfg,g)
            use=sp.scale<=s.cap and not fb
            if not use:sc=sp.scale
            ax=ref.round_grid(sp.anchor_x,cfg.phase);ay=ref.round_grid(sp.anchor_y,cfg.phase)
            if use and canonical:
                m=local_mask(sp,sc,ax,ay,s.phase,asset_rows)
            else:
                m=ref.mask(sp,sc,(ax-sc*sp.left,ax+sc*(sp.w-sp.left),ay-sc*sp.top,ay+sc*(sp.h-sp.top)),asset_rows)
            if m:
                masks[sp.ident]=m;hits+=use;fallback+=not use
        win=ref.sprite_winners(world,ss,masks);expected=ref.frame(world,win)
        out[pid]=(expected,masks,hits,fallback,ref.compare_masks(exact_masks,masks),sum(x!=y for x,y in zip(base,expected)))
    return out
def source_reference(con,poses,world,asset_rows):
    data={};spriteq=ref.cut(FULL,'sprite_fragments')+'SELECT pixel_id,depth,stable_id,color FROM sprite_fragments'
    worldq=ref.cut(ref.STATIC,'combined_fragments')+'SELECT pixel_id,depth,stable_id,color FROM combined_fragments'
    for p in poses:
        values=params(world,p);ss=ref.load_sprites(con,values)
        wr=ref.world_winners(con.execute(worldq,values).fetchall())
        masks={s.ident:m for s in ss if (m:=ref.mask(s,s.scale,s.exact_bounds,asset_rows))}
        sqlrows=con.execute(spriteq,values).fetchall()
        if ref.sql_masks(sqlrows)!=masks:raise RuntimeError('Exact sprite sampling mismatch: '+p['pose_id'])
        infos={s.ident:(s.depth,s.color) for s in ss}
        if any(infos[i-ref.BASE]!=(d,c) for _,d,i,c in sqlrows):raise RuntimeError('Exact source depth/color mismatch')
        expected=ref.frame(wr,ref.sprite_winners(wr,ss,masks))
        if con.execute(FULL,values).fetchone()[0]!=expected:raise RuntimeError('Exact source frame mismatch: '+p['pose_id'])
        data[p['pose_id']]=(ss,wr,expected,masks)
    return data
def stats(rows):
    if not rows:return {}
    t=[r['total_ms'] for r in rows];return dict(samples=len(t),mean_ms=statistics.mean(t),median_ms=statistics.median(t),p95_ms=percentile(t,.95),max_ms=max(t),fps=1000/statistics.mean(t))
def test_case(con,name,query,poses,world,expected,threads,mode,rounds,seed,folder,profiles,fragment_check=True):
    con.execute(f'SET threads={threads}')
    t=time.perf_counter_ns();runner=Runner(con,world,threads,mode,query,'sprite_bench')
    prepare=runner.prepare_ms;validation=[];timings=[];prof=[];errors=[];isolated=[]
    try:
        # Validate fragment coverage, depth and color separately from grayscale composite.
        fragq=query.split(MARK('sprite_fragments'))[0]+'SELECT pixel_id,depth,stable_id,color FROM sprite_fragments'
        for p in poses:
            pid=p['pose_id'];b,_=runner.frame(p);e=expected[pid];ok=b==e[0]
            m_ok=True
            if fragment_check:
                actual=con.execute(fragq,params(world,p)).fetchall()
                try:
                    m_ok=ref.sql_masks(actual)==e[1]
                    if len(e)>6:
                        m_ok=m_ok and all(e[6][i-ref.BASE]==(d,c) for _,d,i,c in actual)
                except (ValueError,KeyError):m_ok=False
            validation.append(dict(pose_id=pid,frame_correct=ok,fragments_correct=m_ok,reference_sha=sha(e[0]),actual_sha=sha(b),
                 unexpected_frame_pixels=sum(x!=y for x,y in zip(b,e[0])),lookup_entities=e[2],fallback_entities=e[3],expected_changed_pixels=e[5],**e[4]))
        if not all(v['frame_correct'] and v['fragments_correct'] for v in validation):
            return dict(status='validation_failed',validation=validation,prepare_ms=prepare)
        for rnd in range(rounds):
            order=list(poses);random.Random(seed+rnd).shuffle(order)
            for p in order:
                b,t=runner.frame(p)
                if b!=expected[p['pose_id']][0]:raise RuntimeError('Timed frame deviated from reference')
                timings.append(dict(pose_id=p['pose_id'],position=p['position'],round=rnd,**t))
        # Isolate sprite fragment production with a scalar consumer (not subtractable
        # from full-frame latency). Include all columns to limit projection pruning.
        if profiles:
            iso=fragq.rsplit('SELECT pixel_id,depth,stable_id,color FROM sprite_fragments',1)[0]+"""SELECT count(*),sum(pixel_id::BIGINT),sum(depth),sum(stable_id::HUGEINT),sum(color::BIGINT) FROM sprite_fragments"""
            for p in (poses[0],poses[len(poses)//2],poses[-1]):
                values=params(world,p)
                con.execute(iso,values).fetchall()
                for repeat in range(3):
                    t=time.perf_counter_ns();result=con.execute(iso,values).fetchall()
                    isolated.append(dict(pose_id=p['pose_id'],repeat=repeat,total_ms=elapsed(t),fragment_count=result[0][0],mode='direct'))
        if profiles:
            for p in [poses[0]] if len(poses)<4 else [poses[0],poses[len(poses)//2],poses[-1]]:
                pid=p['pose_id'];base=folder/(name+'_'+pid)
                try:
                    base.with_suffix('.plan.txt').write_text(runner.explain(p),encoding='utf-8')
                    pr,obj=runner.profile(p,base.with_suffix('.profile.json'),expected[pid][0])
                    prof.append(dict(pose_id=pid,**pr))
                    if obj:ref.csv_write(base.with_suffix('.operators.csv'),list(operator_rows(obj)))
                except Exception:errors.append(traceback.format_exc())
        return dict(status='ok',prepare_ms=prepare,validation=validation,timings=timings,profiles=prof,profile_errors=errors,isolated=isolated,**stats(timings))
    finally:
        if mode=='prepared':con.execute('DEALLOCATE sprite_bench')
def attach(con,path,rg):
    options=f' (ROW_GROUP_SIZE {rg})' if rg else ''
    con.execute('ATTACH '+qs(path)+' AS lut'+options)
def scope_poses(poses,quick):
    ids=('spawn_00','spawn_17','busy_00','busy_28','complex_00')
    return [p for p in poses if p['pose_id'] in ids] or poses[:5]
def flatten(root):
    allcases=[];raw=[];val=[];mat=[];pr=[];iso=[]
    for f in sorted(root.glob('*/cases.jsonl')):
        for c in read_log(f):
            header={k:v for k,v in c.items() if k not in ('timings','validation','profiles','profile_errors','error','storage_info','isolated')}
            allcases.append(header)
            for key,bag in [('timings',raw),('validation',val),('profiles',pr),('isolated',iso)]:
                bag.extend(dict(case_id=c['case_id'],version=c['version'],**r) for r in c.get(key,[]))
    for f in sorted(root.glob('*/materialization.jsonl')):mat+=read_log(f)
    baselines=defaultdict(list)
    for r in raw:
        if r['case_id'].startswith('baseline_'):baselines[(r['version'],r['case_id'])].append(r)
    bycase=defaultdict(list)
    for r in raw:bycase[(r['version'],r['case_id'])].append(r)
    validations=defaultdict(list)
    for r in val:validations[(r['version'],r['case_id'])].append(r)
    for c in allcases:
        k=(c['version'],c['case_id']);v=validations[k]
        if v:
            c['silhouette_iou']=sum(r['intersection'] for r in v)/max(1,sum(r['union'] for r in v))
            c['mean_changed_pixels']=statistics.mean(r['expected_changed_pixels'] for r in v)
            c['lookup_nonempty_entities']=sum(r['lookup_entities'] for r in v)
            c['fallback_nonempty_entities']=sum(r['fallback_entities'] for r in v)
        if c.get('status')!='ok' or c.get('stage','').startswith('baseline'):continue
        samples=bycase[k]
        baseid=f"baseline_t{c['threads']}_{c['mode']}" if c['stage']=='full' else f"baseline_screen_t{c['threads']}_direct"
        bm={(r['pose_id'],r['round']):r['total_ms'] for r in baselines[(c['version'],baseid)]}
        matched=[(bm[(r['pose_id'],r['round'])],r['total_ms']) for r in samples if (r['pose_id'],r['round']) in bm]
        if len(matched)==len(samples) and matched:
            c['matched_baseline_mean_ms']=statistics.mean(x[0] for x in matched)
            c['speedup_vs_matched_exact']=sum(x[0] for x in matched)/sum(x[1] for x in matched)
    for name,rows in [('summary.csv',allcases),('timings.csv',raw),('validation.csv',val),('profiles.csv',pr),('sprite_isolation.csv',iso),('materialization.csv',mat)]:ref.csv_write(root/name,rows)
    return allcases
def worker(a):
    import duckdb
    version=duckdb.__version__;root=a.root;folder=root/version;folder.mkdir(exist_ok=True)
    (folder/'profiles').mkdir(exist_ok=True);(folder/'sql').mkdir(exist_ok=True)
    done={x['case_id']:x for x in read_log(folder/'cases.jsonl')}
    materials=read_log(folder/'materialization.jsonl')
    poses=json.loads((root/'poses.json').read_text());screen=scope_poses(poses,a.quick)
    if a.quick:poses=screen
    # Workers operate on private databases only. Reference engine exports once.
    scratch=a.scratch;db=scratch/f'{version}.db'
    if a.worker_version!=version:raise RuntimeError(f'Expected {a.worker_version}, got {version}')
    if a.reference:
        shutil.copyfile(scratch/'source.db',db)
        if not a.native_only and not (scratch/'export').exists():
            con=duckdb.connect(str(db),read_only=True)
            try:con.execute('EXPORT DATABASE '+qs(scratch/'export')+' (FORMAT PARQUET)')
            finally:con.close()
    if not a.native_only:
        db.unlink(missing_ok=True)
        con=duckdb.connect(str(db))
        try:con.execute('IMPORT DATABASE '+qs(scratch/'export'))
        finally:con.close()
    con=duckdb.connect(str(db),config={'threads':str(a.build_threads)})
    try:
        if a.memory_limit:con.execute('SET memory_limit='+qs(a.memory_limit))
        initialize(con,a.build_threads);asset_setup(con)
        map_id,=con.execute('SELECT map_id FROM maps WHERE name=?',[a.map]).fetchone()
        player,=con.execute('SELECT id FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1',[map_id]).fetchone()
        world=(int(map_id),int(player),2)
        assets=[(n,bool(f),int(w),int(h),int(l),int(t)) for n,f,w,h,l,t in con.execute('SELECT lump_name,flipped,width,height,left_offset,top_offset FROM sprite_scale_assets ORDER BY asset_id').fetchall()]
        g=max(ref.extent(w,h,l,t) for n,f,w,h,l,t in assets)
        counts={n:(int(r),int(m)) for n,r,m in con.execute('SELECT lump_name,sum(n),max(n) FROM (SELECT lump_name,x,count(*) n FROM sprite_opaque_runs GROUP BY ALL) GROUP BY lump_name').fetchall()}
        asset_rows=defaultdict(dict)
        for n,x,y in con.execute('SELECT lump_name,x,y FROM sprite_pixels').fetchall():asset_rows[n][y]=asset_rows[n].get(y,0)|(1<<x)
        print(version,'validating exact source',flush=True)
        source=source_reference(con,poses,world,asset_rows)
        exact={pid:(b,m,0,0,ref.compare_masks(m,m),0,{s.ident:(s.depth,s.color) for s in ss}) for pid,(ss,w,b,m) in source.items()}
        dump(folder/'source_reference.json',{pid:sha(v[0]) for pid,v in exact.items()})
        ref.csv_write(folder/'pose_workload.csv',[dict(pose_id=pid,eligible_entities=len(ss),nonempty_sprites=len(m),sprite_fragments=sum(v.bit_count() for v in m.values()),min_visible_depth=min((sp.depth for sp in ss if sp.ident in m),default=None)) for pid,(ss,w,b,m) in source.items()])
        def case(cid,query,pp,expect,th,mode,rnd,meta,profiles=True):
            if cid in done:return done[cid]
            print(version,cid,flush=True)
            # Save exact executable SQL and the build SQL for audit.
            (folder/'sql'/(cid+'.sql')).write_text(query+';\n',encoding='utf-8')
            try:r=test_case(con,cid,query,pp,world,expect,th,mode,rnd,a.seed,folder/'profiles',profiles and not a.no_profiles)
            except Exception:r=dict(status='error',error=traceback.format_exc())
            r.update(case_id=cid,version=version,threads=th,mode=mode,**meta);append(folder/'cases.jsonl',r);done[cid]=r
            return r
        case(f'baseline_screen_t{a.threads[0]}_direct',FULL,screen,exact,a.threads[0],'direct',1,dict(stage='baseline_screen',spec='exact'),profiles=False)
        for th,mode in itertools.product(a.threads,('direct','prepared')):
            case(f'baseline_t{th}_{mode}',FULL,poses,exact,th,mode,a.rounds,dict(stage='baseline',spec='exact'))
        candidates=specs(a); random.Random(a.seed).shuffle(candidates); dump(folder/'matrix.json',[dict(name=s.name,**s.__dict__) for s in candidates])
        def record_material(**r):append(folder/'materialization.jsonl',dict(version=version,**r))
        # Screen all representations on identical poses/direct mode. Then retain best
        # of every representation/phase plus overall fast candidates for layout/full sweep.
        def process(s,stage,layouts,pp,methods,threads,modes,rounds,groups):
            work=[]
            for layout,rg,method,th,mode in itertools.product(layouts,groups,methods,threads,modes):
                cid=f'{stage}_{s.name}_{layout}_rg{rg}_{method}_t{th}_{mode}'
                if cid not in done:work.append((layout,rg,method,th,mode,cid))
            if not work:return
            keys,bound=estimate(s,assets,g,counts)
            if bound>a.max_rows or keys>a.max_keys:
                for layout,rg,method,th,mode,cid in work:
                    r=dict(case_id=cid,version=version,stage=stage,spec=s.name,layout=layout,row_group_size=rg,method=method,threads=th,mode=mode,status='capacity_skipped',estimated_keys=keys,upper_rows=bound)
                    append(folder/'cases.jsonl',r);done[cid]=r
                return
            start=time.perf_counter_ns();con.execute(f'SET threads={a.build_threads}')
            try:
                sql=build_sql(s);(folder/'sql'/('build_'+s.name+'.sql')).write_text(sql)
                con.execute('CREATE OR REPLACE TEMP TABLE lookup_raw AS '+sql)
                build_ms=elapsed(start);rows=con.execute('SELECT count(*) FROM lookup_raw').fetchone()[0]
                actual_keys=con.execute('SELECT count(DISTINCT lookup_key) FROM lookup_raw').fetchone()[0]
                record_material(spec=s.name,stage=stage,status='raw_ok',raw_rows=rows,actual_nonempty_keys=actual_keys,estimated_keys=keys,upper_rows=bound,build_ms=build_ms)
            except Exception:
                err=traceback.format_exc();record_material(spec=s.name,stage=stage,status='raw_error',error=err)
                for layout,rg,method,th,mode,cid in work:
                    r=dict(case_id=cid,version=version,stage=stage,spec=s.name,status='build_error',error=err);append(folder/'cases.jsonl',r);done[cid]=r
                return
            try:
                expect=refs_for(s,pp,source,g,asset_rows)
                expect={pid:(*v,{sp.ident:(sp.depth,sp.color) for sp in source[pid][0]}) for pid,v in expect.items()}
                for (layout,rg),items in itertools.groupby(sorted(work),key=lambda x:x[:2]):
                    items=list(items);path=scratch/'lookup.db'
                    for f in (path,Path(str(path)+'.wal')):f.unlink(missing_ok=True)
                    attached=False
                    try:
                        con.execute(f'SET threads={a.build_threads}');attach(con,path,rg);attached=True
                        start=time.perf_counter_ns();con.execute(layout_sql(s,layout));layout_ms=elapsed(start)
                        con.execute('CHECKPOINT lut')
                        disk=path.stat().st_size
                        row_count=con.execute('SELECT count(*) FROM lut.sprite_lookup').fetchone()[0]
                        record_material(spec=s.name,stage=stage,status='layout_ok',layout=layout,row_group_size=rg,rows=row_count,disk_bytes=disk,layout_ms=layout_ms)
                        try:
                            info=ref.query_dict(con,"PRAGMA storage_info('lut.sprite_lookup')")
                            ref.csv_write(folder/'profiles'/f'storage_{stage}_{s.name}_{layout}_rg{rg}.csv',info)
                        except Exception as e:
                            record_material(spec=s.name,stage=stage,status='storage_info_unavailable',layout=layout,row_group_size=rg,error=repr(e))
                        # Avoid indexes contaminating non-index cases.
                        for _,_,method,th,mode,cid in sorted(items,key=lambda x:(x[2]=='indexed',x[2],x[3],x[4])):
                            if method=='indexed' and not getattr(process,'indexed',False):
                                t=time.perf_counter_ns();con.execute('CREATE INDEX lookup_index ON lut.sprite_lookup(lookup_key)')
                                con.execute('CHECKPOINT lut');process.indexed=True
                                record_material(spec=s.name,stage=stage,status='index_ok',layout=layout,row_group_size=rg,index_ms=elapsed(t),disk_bytes=path.stat().st_size)
                            case(cid,renderer(s,'key' if method=='indexed' else method),pp,expect,th,mode,rounds,
                                dict(stage=stage,spec=s.name,layout=layout,row_group_size=rg,method=method,raw_rows=rows,disk_bytes=disk,estimated_keys=keys,upper_rows=bound),profiles=stage!='screen')
                    except Exception:
                        err=traceback.format_exc()
                        for _,_,method,th,mode,cid in items:
                            if cid not in done:
                                r=dict(case_id=cid,version=version,stage=stage,spec=s.name,layout=layout,row_group_size=rg,method=method,threads=th,mode=mode,status='layout_error',error=err);append(folder/'cases.jsonl',r);done[cid]=r
                    finally:
                        process.indexed=False
                        if attached:con.execute('DETACH lut')
                        for f in (path,Path(str(path)+'.wal')):f.unlink(missing_ok=True)
            finally:con.execute('DROP TABLE IF EXISTS lookup_raw')
        for s in candidates:process(s,'screen',['key'],screen,['key'],[a.threads[0]],['direct'],1,[0])
        ok=[r for r in done.values() if r['stage']=='screen' and r['status']=='ok']
        ranked=sorted(ok,key=lambda r:r['mean_ms'])
        selected={r['spec'] for r in ranked[:a.finalists]}
        # Preserve the best candidate in every representation/phase, and each scale policy.
        byname={s.name:s for s in candidates}
        for group in ('rep_phase','policy','step','cap'):
            seen=set()
            for r in ranked:
                s=byname[r['spec']];key=(s.rep,s.phase) if group=='rep_phase' else getattr(s,group)
                if key not in seen:seen.add(key);selected.add(s.name)
        if not a.reference:
            reference_version=json.loads((root/'manifest.json').read_text())['versions'][0]
            prev=root/reference_version/'finalists.json'
            if prev.exists():selected.update(json.loads(prev.read_text()))
        if a.exhaustive:selected={s.name for s in candidates}
        dump(folder/'finalists.json',sorted(selected))
        for s in candidates:
            if s.name not in selected:continue
            layouts=['sprite','scale','key','shuffled'] if not a.quick else ['key','scale']
            methods=['key','components','filtered','indexed'] if not a.quick else ['key','filtered']
            # Layout screening on short pose set, then top layout per method & row-group
            # plus the overall best proceed to all poses, unless exhaustive requested.
            process(s,'layout',layouts,screen,methods,[a.threads[0]],['direct'],1,a.row_groups)
            choices=[r for r in done.values() if r['stage']=='layout' and r['spec']==s.name and r['status']=='ok']
            choices.sort(key=lambda r:r['mean_ms'])
            chosen=set()
            for r in choices:
                pair=(r['layout'],r['row_group_size'],r['method'])
                if a.exhaustive or not any(x[2]==pair[2] for x in chosen):chosen.add(pair)
            if not a.reference:
                prev=root/reference_version/'cases.jsonl'
                for r in read_log(prev):
                    if r.get('stage')=='full' and r.get('spec')==s.name and r.get('status')=='ok':
                        chosen.add((r['layout'],r['row_group_size'],r['method']))
            # Quantized runtime-only control: no lookup, same scale cutoff/anchor policy.
            # Validate direct projected coordinates (not canonical lookup-local coordinates).
            ctrl=refs_for(s,screen,source,g,asset_rows,canonical=False)
            ctrl={pid:(*v,{sp.ident:(sp.depth,sp.color) for sp in source[pid][0]}) for pid,v in ctrl.items()}
            case('quantized_control_'+s.name,renderer(s,reference=True),screen,ctrl,a.threads[0],'direct',1,
                dict(stage='quantized_control',spec=s.name),profiles=False)
            for layout,rg,method in sorted(chosen):
                process(s,'full',[layout],poses,[method],a.threads,['direct','prepared'],a.rounds,[rg])
    finally:con.close()

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--db',type=Path,default=Path('duck_doom_test.db'));a.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    a.add_argument('--poses',type=Path,default=HERE/'flat_poses.json');a.add_argument('--map',default='E1M1')
    a.add_argument('--threads',nargs='+',type=int,default=[2,1,4]);a.add_argument('--build-threads',type=int,default=4)
    a.add_argument('--rounds',type=int,default=3);a.add_argument('--seed',type=int,default=20261222)
    a.add_argument('--policies',nargs='+',choices=['global','height','extent','adaptive'],default=['global','height','extent','adaptive'])
    a.add_argument('--steps',nargs='+',type=int,choices=[1,2,4,8],default=[1,2,4,8])
    a.add_argument('--caps',nargs='+',type=int,choices=[1,2,4,8],default=[1,2,4,8])
    a.add_argument('--row-groups',nargs='+',type=int,default=[0,16384])
    a.add_argument('--max-rows',type=int,default=20_000_000);a.add_argument('--max-keys',type=int,default=2_000_000)
    a.add_argument('--memory-limit',default='4GB');a.add_argument('--finalists',type=int,default=8)
    a.add_argument('--versions',nargs='+',default=['1.5.0']);a.add_argument('--python',action='append',default=[])
    a.add_argument('--quick',action='store_true');a.add_argument('--exhaustive',action='store_true')
    a.add_argument('--native-only',action='store_true');a.add_argument('--no-profiles',action='store_true')
    a.add_argument('--resume',type=Path);a.add_argument('--worker-timeout',type=int,default=259200)
    a.add_argument('--worker',action='store_true',help=argparse.SUPPRESS);a.add_argument('--worker-version',help=argparse.SUPPRESS)
    a.add_argument('--reference',action='store_true',help=argparse.SUPPRESS);a.add_argument('--root',type=Path,help=argparse.SUPPRESS);a.add_argument('--scratch',type=Path,help=argparse.SUPPRESS)
    a=a.parse_args()
    if min(*a.threads,a.build_threads,a.rounds,a.max_rows,a.max_keys,a.finalists,a.worker_timeout)<1 or min(a.row_groups)<0:a.error('Invalid nonpositive settings')
    if a.quick:
        a.threads=a.threads[:1];a.rounds=1;a.row_groups=[0]
    if a.worker:return worker(a)
    import duckdb
    ref_version=duckdb.__version__
    if not a.db.is_file():a.error('Database missing: '+str(a.db))
    versions=[ref_version]+([] if a.native_only else [v for v in dict.fromkeys(a.versions) if v!=ref_version])
    overrides=dict(x.split('=',1) for x in a.python)
    for v,path in overrides.items():
        if v not in versions or not Path(path).is_file():a.error('Invalid --python VERSION=PATH')
    poses=json.loads(a.poses.read_text());poses=poses['poses'] if isinstance(poses,dict) else poses
    if not poses or len({p['pose_id'] for p in poses})!=len(poses):a.error('Invalid pose list')
    if a.quick:poses=scope_poses(poses,True)
    options={k:getattr(a,k) for k in ('map','threads','build_threads','rounds','seed','policies','steps','caps','row_groups','max_rows','max_keys','memory_limit','finalists','quick','exhaustive','native_only','no_profiles')}
    manifest=dict(options=options,versions=versions,source_sha256=ref.file_hash(a.db),poses_sha256=sha(json.dumps(poses,sort_keys=True).encode()),source_hashes={p.name:ref.file_hash(p) for p in HERE.iterdir() if p.suffix in ('.sql','.py','.json')})
    root=a.resume.resolve() if a.resume else (a.out_dir/('f_s07b2_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    if a.resume:
        if manifest!=json.loads((root/'manifest.json').read_text()):a.error('Resume input/options/source changed; use identical options and DB or start a new run')
    else:
        root.mkdir(parents=True);dump(root/'manifest.json',manifest);dump(root/'poses.json',poses)
        src=root/'benchmark_source';src.mkdir()
        for p in HERE.iterdir():
            if p.is_file() and p.suffix in ('.sql','.py','.json','.md'):shutil.copyfile(p,src/p.name)
    statuses=[];interrupted=False
    try:
        with tempfile.TemporaryDirectory(prefix='fs07b2_private_',dir=root.parent) as tmp:
            tmp=Path(tmp);ref.snapshot(a.db.resolve(),tmp/'source.db')
            for v in versions:
                folder=root/v;folder.mkdir(exist_ok=True)
                st=dict(version=v,status='starting');statuses.append(st)
                env=tmp/('venv_'+v)
                try:
                    if v in overrides:py=Path(overrides[v]).absolute()
                    elif v==ref_version:py=sys.executable
                    else:
                        venv.EnvBuilder(with_pip=True).create(env);py=env/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                        rc=run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:','--retries','1','--timeout','20','duckdb=='+v],folder/'install.log',600)
                        if rc:raise RuntimeError('Version install failed')
                    cmd=[py,Path(__file__).absolute(),'--worker','--worker-version',v,'--root',root,'--scratch',tmp,'--map',a.map,
                         '--threads',*a.threads,'--build-threads',a.build_threads,'--rounds',a.rounds,'--seed',a.seed,'--policies',*a.policies,'--steps',*a.steps,'--caps',*a.caps,
                         '--row-groups',*a.row_groups,'--max-rows',a.max_rows,'--max-keys',a.max_keys,'--memory-limit',a.memory_limit,'--finalists',a.finalists]
                    for flag,yes in [('--reference',v==ref_version),('--quick',a.quick),('--exhaustive',a.exhaustive),('--native-only',a.native_only),('--no-profiles',a.no_profiles)]:
                        if yes:cmd.append(flag)
                    rc=run_logged(cmd,folder/'worker.log',a.worker_timeout);st.update(status='complete' if rc==0 else 'worker_failed',returncode=rc)
                except Exception:st.update(status='error',error=traceback.format_exc())
                finally:shutil.rmtree(env,ignore_errors=True);dump(root/'version_status.json',statuses)
                if v==ref_version and st['status']!='complete':break
    except KeyboardInterrupt:interrupted=True;print('Interrupted. Packaging completed cases.',flush=True)
    finally:
        rows=flatten(root)
        source_unchanged=ref.file_hash(a.db)==manifest['source_sha256'] and not Path(str(a.db)+'.wal').exists()
        refs={}
        for v in versions:
            f=root/v/'source_reference.json'
            if f.exists():refs[v]=json.loads(f.read_text())
        cross_equal=all(x==refs.get(ref_version) for x in refs.values())
        counts={k:sum(r['status']==k for r in rows) for k in sorted({r['status'] for r in rows})}
        dump(root/'run_status.json',dict(complete=not interrupted and len(statuses)==len(versions) and all(s['status']=='complete' for s in statuses)
            and source_unchanged and cross_equal and not any(k not in ('ok','capacity_skipped') for k in counts),
            matrix_completed=not interrupted and len(statuses)==len(versions) and all(s['status']=='complete' for s in statuses),
            source_unchanged=source_unchanged,cross_version_exact_frames_match=cross_equal,reference_versions=list(refs),case_counts=counts,interrupted=interrupted,
            note='Capacity skips are explicit. Validation failures are not performance winners. Screen/layout/full differ in pose sets; compare only matched cases.'))
        archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for p in sorted(root.rglob('*')):
                if p.is_file():z.write(p,p.relative_to(root))
        with ZipFile(archive) as z:
            if z.testzip():raise RuntimeError('Result ZIP checksum failed')
        print('Archive:',archive,flush=True)
if __name__=='__main__':main()
