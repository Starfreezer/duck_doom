#!/usr/bin/env python3
"""DoomDB F-B02a: unchanged flat wall renderer baseline.
Run from project root: python benchmark_flat_baseline.py duck_doom_test.db
Read-only database, exact framebuffer checks, separate diagnostics, ZIP on failure.
"""
import argparse
import csv
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import statistics as st
import sys
import traceback
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns

import duckdb

WIDTH, HEIGHT = 320, 168
FRAME_SIZE = WIDTH * HEIGHT
MARKERS = ('inputs', 'render_settings', 'cam', 'visible_children', 'bsp_order',
           'player_sector', 'segs_with_verts', 'viewspace', 'visible', 'clipped',
           'projected', 'on_screen', 'heights', 'segment_columns', 'column_boundaries',
           'wall_spans', 'clamped_spans', 'wall_fragments', 'resolved_pixels', 'framebuffer')
EXPECTED_SOURCE_SHA = '5869185def70cf7ca89d9dfa173f5b73b7422f3bb239e37b7cd693a64d9171c9'


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str, allow_nan=False), encoding='utf-8')


def csv_out(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def prefix(sql, stage):
    lines = sql.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == f'-- @test-cut: {stage}']
    if len(hits) != 1:
        raise ValueError(f'Expected exactly one marker for {stage}, found {len(hits)}')
    return '\n'.join(lines[:hits[0]]) + '\n'


def connect(args, setup):
    con = duckdb.connect(str(args.db), read_only=True, config={'threads': str(args.threads)})
    try:
        con.execute("SET disabled_optimizers = ''")
        con.execute(setup)
        actual = con.execute("SELECT current_setting('threads'), current_setting('disabled_optimizers')").fetchone()
        if int(actual[0]) != args.threads or actual[1]:
            raise RuntimeError(f'Unexpected settings: {actual}')
        grid = con.execute('SELECT pixel_id,x,y FROM flat_pixel_grid ORDER BY pixel_id')
        if tuple(str(d[1]) for d in grid.description) != ('USMALLINT','USMALLINT','UTINYINT'):
            raise AssertionError('Unexpected grid types')
        if grid.fetchall() != [(i,i%WIDTH,i//WIDTH) for i in range(FRAME_SIZE)]:
            raise AssertionError('Incorrect static grid')
        return con
    except BaseException:
        con.close()
        raise


def get_poses(con, sql, args):
    row = con.execute('SELECT map_id FROM maps WHERE name = ?', [args.map.upper()]).fetchone()
    if row is None:
        raise ValueError(f'Map not found: {args.map}')
    map_id = int(row[0])
    row = con.execute('SELECT id, spawn_x, spawn_y, spawn_angle FROM things WHERE map_id = ? AND type = 1 ORDER BY id LIMIT 1', [map_id]).fetchone()
    if row is None:
        raise ValueError('Player spawn not found')
    pid,x,y,angle = row
    world = (map_id,int(pid),args.skill)
    x,y,angle = map(float,(x,y,angle))
    floor = con.execute(prefix(sql,'player_sector')+'SELECT floor_height FROM player_sector', world+(x,y,0.0,angle)).fetchone()
    if floor is None or floor[0] is None:
        raise ValueError('Could not resolve spawn floor')
    spawn = (x,y,float(floor[0])+41.0,angle)
    poses = []
    for position, base in [('spawn',spawn),('busy',args.busy)]:
        for i in range(args.angles):
            poses.append(dict(pose_id=f'{position}_{i:02d}',position=position,x=base[0],y=base[1],z=base[2],angle=(base[3]+i*360.0/args.angles)%360.0))
    x,y,z,a = args.complex_pose
    poses.append(dict(pose_id='complex_00',position='complex',x=x,y=y,z=z,angle=a%360.0))
    if not all(math.isfinite(p[k]) for p in poses for k in ('x','y','z','angle')):
        raise ValueError('Nonfinite pose')
    return world,poses


def params(world,p):
    return world+tuple(p[k] for k in ('x','y','z','angle'))


def run_frame(con, sql, par):
    t0=perf_counter_ns()
    cur=con.execute(sql,par)
    t1=perf_counter_ns()
    row=cur.fetchone()
    t2=perf_counter_ns()
    if tuple((d[0],str(d[1])) for d in cur.description) != (('frame_gray','BLOB'),):
        raise AssertionError(f'Unexpected frame schema: {cur.description}')
    if row is None or not isinstance(row[0],bytes) or len(row[0])!=FRAME_SIZE or cur.fetchone() is not None:
        raise AssertionError('Expected exactly one 53760-byte BLOB')
    return row[0],dict(execute_ms=(t1-t0)/1e6,fetch_ms=(t2-t1)/1e6,total_ms=(t2-t0)/1e6)


def verify(actual,expected,label):
    if actual!=expected:
        i=next(i for i,(a,b) in enumerate(zip(actual,expected)) if a!=b)
        raise AssertionError(f'{label}: pixel ({i%WIDTH},{i//WIDTH}) expected {expected[i]}, got {actual[i]}')


def reference_from_spans(spans):
    # Independent downstream reference: no SQL pixel expansion, aggregation or packing.
    winners={}
    fragments=0
    for seg_id,x,depth,part,y0,y1,light in spans:
        if not (0<=x<WIDTH and 0<=y0<=y1<HEIGHT and math.isfinite(depth) and depth>0 and part in (0,1,2)):
            raise AssertionError(f'Invalid clamped span: {(seg_id,x,depth,part,y0,y1,light)}')
        color=max(0,min(255,0 if light is None else light))
        key=(depth,seg_id*4+part,color)
        fragments+=y1-y0+1
        for y in range(y0,y1+1):
            i=y*WIDTH+x
            if i not in winners or key<winners[i]:
                winners[i]=key
    frame=bytearray(FRAME_SIZE)
    for i,key in winners.items():
        frame[i]=key[2]
    return bytes(frame),fragments,len(winners)

def metrics(data):
    # DuckDB 2.x nested profile and older flat profile formats.
    def get(section, key, legacy):
        obj = data.get(section, {})
        value = obj.get(key) if isinstance(obj, dict) else None
        if value is None:
            value = data.get(legacy)
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    result = {}
    for name, section, key, legacy in [
        ('latency_ms','query','total_time','latency'),
        ('planner_ms','planner','total_time','planner_time'),
        ('binding_ms','planner','binding_time','planner_binding'),
        ('optimizer_ms','optimizer','total_time','all_optimizers'),
        ('physical_planner_ms','physical_planner','total_time','physical_planner'),
        ('cpu_ms','query','cpu_time','cpu_time'),
        ('rows_scanned','query','total_rows_scanned','cumulative_rows_scanned'),
        ('intermediate_rows','query','total_intermediate_rows','cumulative_cardinality'),
        ('intermediate_bytes','query','total_intermediate_size_bytes','cumulative_result_set_size'),
        ('peak_buffer_bytes','system','peak_buffer_memory','system_peak_buffer_memory'),
        ('peak_temp_bytes','system','peak_temp_dir_size','system_peak_temp_dir_size'),
        ('bytes_read','io','total_bytes_read','total_bytes_read'),
        ('bytes_written','io','total_bytes_written','total_bytes_written')]:
        value = get(section, key, legacy)
        result[name] = value * 1000 if value is not None and name.endswith('_ms') else value
    parts = [result[k] for k in ('planner_ms','optimizer_ms','physical_planner_ms')]
    result['planning_total_ms'] = sum(parts) if all(v is not None for v in parts) else None
    for k in ('join_order','build_side_probe_side','unused_columns','cte_inlining',
              'projection_pullup','projection_placement','statistics_propagation','filter_pushdown'):
        value = get('optimizer', k, 'optimizer_'+k)
        result['opt_'+k+'_ms'] = None if value is None else value*1000
    return result


def operator_rows(data, label):
    result = []
    def walk(node, path):
        if not isinstance(node, dict):
            return
        result.append(dict(**label, path=path,
            operator=node.get('type', node.get('operator_type', node.get('name'))),
            rows=node.get('intermediate_rows', node.get('operator_cardinality')),
            bytes=node.get('intermediate_size_bytes', node.get('result_set_size')),
            rows_scanned=node.get('rows_scanned', node.get('operator_rows_scanned')),
            cpu_seconds=node.get('timing', node.get('operator_timing')),
            extra_info=json.dumps(node.get('extra_info', {}), default=str)))
        for i, child in enumerate(node.get('children', [])):
            walk(child, f'{path}.{i}')
    for i, node in enumerate(data.get('operator', data.get('children', []))):
        walk(node, str(i))
    return result


def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    return s[lo]+(s[min(lo+1,len(s)-1)]-s[lo])*(i-lo)


def stats(values):
    return dict(n=len(values), min_ms=min(values), median_ms=st.median(values),
                mean_ms=st.mean(values), stdev_ms=st.stdev(values) if len(values)>1 else 0,
                p95_ms=percentile(values,.95), p99_ms=percentile(values,.99), max_ms=max(values))


def profile_one(con,sql,par,expected,folder,label):
    path=folder/'profile.json'
    try:
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        con.execute("SET enable_profiling = 'json'")
        escaped=str(path.resolve()).replace("'","''")
        con.execute(f"SET profiling_output = '{escaped}'")
        # Consume all rows before reading the profile; unlike the timed path,
        # this guarantees completion even if fetchone does not finalize it.
        cur=con.execute(sql,par)
        rows=cur.fetchall()
        if len(rows)!=1 or len(rows[0])!=1:
            raise AssertionError('Invalid profiled result')
        verify(rows[0][0],expected,str(label))
        data=json.loads(path.read_text(encoding='utf-8'))
        query=data.get('query',{})
        captured=query.get('sql',data.get('query_name')) if isinstance(query,dict) else data.get('query_name')
        if not isinstance(captured,str) or not captured.lstrip().upper().startswith('WITH') or 'frame_gray' not in captured.lower():
            raise RuntimeError('Profile query identity could not be verified')
        ops=operator_rows(data,label)
        result=dict(**label,**metrics(data))
        result['group_by_operators']=';'.join(str(o['operator']) for o in ops if 'GROUP_BY' in str(o['operator']).upper())
        return result,ops
    finally:
        con.execute('PRAGMA disable_profiling')


def summarize(samples):
    groups=defaultdict(list)
    for row in samples:
        groups['all'].append(row)
        groups[row['position']].append(row)
    return [dict(position=k,**stats([r['total_ms'] for r in rows]),
                 median_execute_ms=st.median(r['execute_ms'] for r in rows),
                 median_fetch_ms=st.median(r['fetch_ms'] for r in rows)) for k,rows in groups.items()]


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db',type=Path,nargs='?',default=Path('duck_doom_test.db'))
    ap.add_argument('--sql-dir',type=Path,default=Path('sql'))
    ap.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    ap.add_argument('--map',default='E1M1')
    ap.add_argument('--skill',type=int,choices=range(5),default=2)
    ap.add_argument('--threads',type=int,default=1)
    ap.add_argument('--angles',type=int,default=36)
    ap.add_argument('--rounds',type=int,default=5)
    ap.add_argument('--warmup',type=int,default=10)
    ap.add_argument('--seed',type=int,default=20261209)
    ap.add_argument('--busy',type=float,nargs=4,default=(1104.4,-3323.2,41.0,84.0))
    ap.add_argument('--complex-pose',type=float,nargs=4,default=(1223.4,-3159.7,41.0,345.7))
    ap.add_argument('--no-profiles',action='store_true')
    args=ap.parse_args()
    if min(args.threads,args.angles,args.rounds)<1 or args.warmup<0:
        ap.error('threads, angles, rounds must be positive; warmup nonnegative')
    args.db=args.db.resolve()
    out=(args.out_dir/f'f_b02a_{datetime.now():%Y%m%d_%H%M%S_%f}').resolve()
    (out/'sql').mkdir(parents=True)
    (out/'profiles').mkdir()
    (out/'frames').mkdir()
    shutil.copy2(Path(__file__).resolve(),out/'benchmark_flat_baseline.py')
    samples,counts,overdraw,profiles,operators,errors,checks=[],[],[],[],[],[],[]
    meta=dict(benchmark='F-B02a',status='running',started_utc=datetime.now(timezone.utc).isoformat(),args=vars(args),python=sys.version,duckdb=duckdb.__version__,platform=platform.platform(),processor=platform.processor(),logical_cpus=os.cpu_count(),method='direct',optimizer='default',planned_samples=(2*args.angles+1)*args.rounds,stage_count_scope='independent logical prefix queries, not timed physical stages')
    rng=random.Random(args.seed)
    exit_code=0
    try:
        stat=args.db.stat()
        meta.update(db_bytes=stat.st_size,db_mtime_ns=stat.st_mtime_ns)
        cpuinfo=Path('/proc/cpuinfo')
        if cpuinfo.is_file():
            meta['cpu_model']=next((l.split(':',1)[1].strip() for l in cpuinfo.read_text().splitlines() if l.startswith('model name')),None)
        for name in ('renderer_flat_late.sql','renderer_flat_setup.sql'):
            shutil.copyfile(args.sql_dir/name,out/'sql'/name)
        sql=(out/'sql'/'renderer_flat_late.sql').read_text(encoding='utf-8-sig')
        setup=(out/'sql'/'renderer_flat_setup.sql').read_text(encoding='utf-8-sig')
        meta['sql_sha256']={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (out/'sql').glob('*.sql')}
        meta['uploaded_source_match']=hashlib.sha256(sql.strip().encode()).hexdigest()==EXPECTED_SOURCE_SHA
        if not meta['uploaded_source_match']:
            print('WARNING: local renderer differs from uploaded source (possibly formatting); archived exact local SQL.',flush=True)
        markers=tuple(re.findall(r'^\s*-- @test-cut: (\w+)\s*$',sql,re.M))
        if markers!=MARKERS:
            raise ValueError(f'Unexpected stage markers: {markers}')
        count_queries={stage:prefix(sql,stage)+f'SELECT COUNT(*) FROM {stage}' for stage in MARKERS[3:]}
        span_sql=prefix(sql,'clamped_spans')+'SELECT seg_id,col_x,depth_x,part,y_start,y_end,f_light FROM clamped_spans'
        refs={}
        with connect(args,setup) as con:
            meta['database_version']=con.execute('SELECT version()').fetchone()[0]
            meta['settings']=con.execute("SELECT name,value FROM duckdb_settings() WHERE name IN ('threads','memory_limit','disabled_optimizers','preserve_insertion_order','default_null_order','perfect_ht_threshold') ORDER BY name").fetchall()
            world,poses=get_poses(con,sql,args)
            meta.update(world=world,poses=poses)
            dump(out/'metadata.json',meta)
            print(f'F-B02a: {len(poses)} poses, {meta["planned_samples"]} timed frames; {args.threads} thread(s)',flush=True)
            # Untimed independent validation, and reference BLOBs for later variants.
            for p in poses:
                par=params(world,p)
                spans=con.execute(span_sql,par).fetchall()
                expected,nfrag,nvisible=reference_from_spans(spans)
                actual,_=run_frame(con,sql,par)
                verify(actual,expected,p['pose_id'])
                refs[p['pose_id']]=expected
                (out/'frames'/f'{p["pose_id"]}.bin').write_bytes(expected)
                checks.append(dict(**p,sha256=hashlib.sha256(expected).hexdigest(),clamped_spans=len(spans),fragments=nfrag,visible_pixels=nvisible))
            if not any(c['visible_pixels'] for c in checks if c['position']=='spawn'):
                raise AssertionError('No visible spawn geometry')
            csv_out(out/'validation.csv',checks)
            # Match the preview: direct execute + fetchone on a persistent connection.
            for r in range(1,args.rounds+1):
                for _ in range(args.warmup):
                    p=rng.choice(poses)
                    actual,_=run_frame(con,sql,params(world,p))
                    verify(actual,refs[p['pose_id']],f'warmup {p["pose_id"]}')
                order=poses.copy();rng.shuffle(order)
                for p in order:
                    actual,times=run_frame(con,sql,params(world,p))
                    verify(actual,refs[p['pose_id']],f'round {r} {p["pose_id"]}')
                    samples.append(dict(round=r,sequence=len(samples)+1,**p,**times))
                csv_out(out/'samples.csv',samples)
                print(f'Round {r}/{args.rounds}: median {st.median(s["total_ms"] for s in samples if s["round"]==r):.3f} ms',flush=True)
        # Separate connection and phase: diagnostics cannot pollute timed samples.
        with connect(args,setup) as con:
            print('Collecting logical stage cardinalities...',flush=True)
            for p,c in zip(poses,checks):
                par=params(world,p)
                d={}
                for stage,q in count_queries.items():
                    n=con.execute(q,par).fetchone()[0]
                    d[stage]=n
                    counts.append(dict(**p,stage=stage,rows=n))
                if (d['clamped_spans'],d['wall_fragments'],d['resolved_pixels'],d['framebuffer'])!=(c['clamped_spans'],c['fragments'],c['visible_pixels'],FRAME_SIZE):
                    raise AssertionError(f'Logical cardinality mismatch at {p["pose_id"]}')
                nfrag,nvisible=d['wall_fragments'],d['resolved_pixels']
                overdraw.append(dict(**p,**d,overdraw_ratio=nfrag/nvisible if nvisible else None,redundant_fragments=nfrag-nvisible,redundant_fraction=(nfrag-nvisible)/nfrag if nfrag else None,coverage_fraction=nvisible/FRAME_SIZE,clipped_away=d['wall_spans']-d['clamped_spans']))
            csv_out(out/'stage_counts.csv',counts)
            csv_out(out/'overdraw.csv',overdraw)
            # Always include the screenshot and historical reference poses, then extremes.
            selected={p['pose_id']:p for p in (poses[0],poses[args.angles],poses[-1])}
            for c in (min(overdraw,key=lambda x:x['wall_fragments']),max(overdraw,key=lambda x:x['wall_fragments']),max(overdraw,key=lambda x:x['overdraw_ratio'] or 0)):
                selected[c['pose_id']]=next(p for p in poses if p['pose_id']==c['pose_id'])
            meta['profile_poses']=list(selected) if not args.no_profiles else []
            if not args.no_profiles:
                for p in selected.values():
                    label=dict(**p,threads=args.threads,method='direct',optimizer='default')
                    folder=out/'profiles'/p['pose_id'];folder.mkdir()
                    par=params(world,p)
                    print(f'Profiling {p["pose_id"]}',flush=True)
                    try:
                        plan=con.execute('EXPLAIN '+sql,par).fetchall()
                        (folder/'explain.txt').write_text('\n\n'.join(f'{k}\n{v}' for k,v in plan),encoding='utf-8')
                    except Exception as exc:
                        errors.append(dict(**label,phase='explain',error=repr(exc)))
                    try:
                        pr,ops=profile_one(con,sql,par,refs[p['pose_id']],folder,label)
                        profiles.append(pr);operators.extend(ops)
                    except AssertionError:
                        raise
                    except Exception as exc:
                        errors.append(dict(**label,phase='profile',error=repr(exc)))
        meta['status']='complete_with_diagnostic_warnings' if errors else 'complete'
    except BaseException as exc:
        exit_code=130 if isinstance(exc,KeyboardInterrupt) else 1
        meta['status']='interrupted' if exit_code==130 else 'failed'
        errors.append(dict(phase='fatal',error=repr(exc),traceback=traceback.format_exc()))
        traceback.print_exc()
    finally:
        meta.update(finished_utc=datetime.now(timezone.utc).isoformat(),actual_samples=len(samples),validated_poses=len(checks),profile_count=len(profiles),diagnostic_errors=len(errors))
        dump(out/'metadata.json',meta)
        dump(out/'errors.json',errors)
        for name,rows in [('samples',samples),('validation',checks),('stage_counts',counts),('overdraw',overdraw),('profile_summary',profiles),('operators',operators),('summary',summarize(samples))]:
            csv_out(out/f'{name}.csv',rows)
        archive=shutil.make_archive(str(out),'zip',root_dir=out.parent,base_dir=out.name)
        print(f'\nStatus: {meta["status"]}\nTimed samples: {len(samples)}/{meta["planned_samples"]}\nZIP: {archive}',flush=True)
    return exit_code


if __name__=='__main__':
    sys.exit(main())

