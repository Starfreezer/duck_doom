#!/usr/bin/env python3
"""DoomDB F-B02b.2: pixel keys and perfect hash aggregation.
Run from project root: python benchmark_flat_pixel_ids.py duck_doom_test.db
Uses the exact F-B02b.1 ZIP, not the current production SQL. No production edits.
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
import threading
from contextlib import contextmanager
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


def params(world,p):
    return world+tuple(p[k] for k in ('x','y','z','angle'))


class QueryTimeout(RuntimeError):
    pass


@contextmanager
def query_guard(con, seconds, label):
    # DuckDB supports interrupting a running query from another thread.
    # Start/stop the watchdog outside the measured execute/fetch interval.
    fired = threading.Event() if seconds > 0 else None
    timer = None
    if fired is not None:
        def interrupt():
            fired.set()
            con.interrupt()
        timer = threading.Timer(seconds, interrupt)
        timer.daemon = True
        timer.start()
    try:
        yield
    except Exception as exc:
        if fired is not None and fired.is_set():
            raise QueryTimeout(f'{label}: exceeded {seconds:g} s') from exc
        # DuckDB may translate Ctrl+C into RuntimeError: Query interrupted.
        if ('query interrupted' in str(exc).lower()
                or type(exc).__name__ == 'InterruptException'):
            raise KeyboardInterrupt(f'{label}: query interrupted') from exc
        raise
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
    if fired is not None and fired.is_set():
        raise QueryTimeout(f'{label}: exceeded {seconds:g} s')


def run_frame(con, sql, par, timeout=0, label='frame'):
    with query_guard(con, timeout, label):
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
    if not isinstance(actual,bytes) or len(actual)!=len(expected):
        raise AssertionError(f'{label}: expected {len(expected)} raw bytes, got {type(actual).__name__} of length {len(actual) if hasattr(actual,"__len__") else "unknown"}')
    if actual!=expected:
        i=next(i for i,(a,b) in enumerate(zip(actual,expected)) if a!=b)
        raise AssertionError(f'{label}: pixel ({i%WIDTH},{i//WIDTH}) expected {expected[i]}, got {actual[i]}')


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


import zipfile

REFERENCE_NAME = 'f_b02b1_20261209_032819_258208.zip'
REFERENCE_SHA = '9aac9c784e63937bd00ca7ebd278364efd3a2e156abb5174078c52ba11c20789'
REPRESENTATIONS = ('xy', 'linear_order', 'linear_group', 'fully_linear')
THRESHOLDS = (12, 16, 18)
KEY = '(y::INTEGER * 320 + x::INTEGER)::USMALLINT'
ARG = 'ARG_MIN(color, STRUCT_PACK(depth := depth, stable_id := stable_id, color := color)) AS color'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_reference(path, out):
    if sha(path.read_bytes()) != REFERENCE_SHA:
        raise ValueError('Reference ZIP differs from the completed F-B02b.1 archive')
    with zipfile.ZipFile(path) as z:
        root = path.name.removesuffix('.zip') + '/'
        # Allow a renamed ZIP, but require one unambiguous archive root.
        manifests = [n for n in z.namelist() if n.endswith('/reference_manifest.json')]
        if len(manifests) != 1:
            raise ValueError('Expected exactly one reference manifest')
        root = manifests[0].removesuffix('reference_manifest.json')
        ref = json.loads(z.read(root+'reference_manifest.json'))
        meta = json.loads(z.read(root+'metadata.json'))
        if meta['status'] != 'complete':
            raise ValueError('Reference benchmark was not complete')
        sqls = {}
        for name in ('renderer_flat_late.sql','renderer_flat_setup.sql','lookup_setup.sql','full_lookup_table_list.sql','full_printf.sql'):
            raw = z.read(root+'sql/'+name)
            if sha(raw) != meta['variant_sql_sha256'][name]:
                raise AssertionError(f'Invalid source hash: {name}')
            (out/'sql'/name).write_bytes(raw)
            sqls[name] = raw.decode('utf-8-sig')
        if sqls['full_printf.sql'] != sqls['renderer_flat_late.sql']:
            raise AssertionError('Original renderer and printf control differ')
        frames = {}
        for p in ref['poses']:
            pid = p['pose_id']
            if not re.fullmatch(r'[a-z0-9_]+', pid) or pid in frames:
                raise AssertionError('Invalid or duplicate pose ID')
            b = z.read(root+'frames/'+pid+'.bin')
            if len(b) != FRAME_SIZE or sha(b) != ref['frame_sha256'][pid]:
                raise AssertionError(f'Invalid archived frame {pid}')
            frames[pid] = b
            (out/'frames'/f'{pid}.bin').write_bytes(b)
        if len(frames) != 73:
            raise AssertionError('Expected 73 poses')
        dump(out/'reference_manifest.json', ref)
    return sqls, ref, frames


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'Expected exactly one occurrence of {old!r}')
    return text.replace(old, new, 1)


def tails(rep, stored=False):
    # The isolated diagnostic and synthetic cases use the same grouping and
    # framebuffer logic as the full query. Input has x/y or a stored ID.
    if rep in ('xy','linear_order'):
        resolution = f''', resolved_pixels AS (
    SELECT x, y, {ARG}
    FROM wall_fragments GROUP BY x, y
)
'''
    else:
        key = 'pixel_id' if stored else KEY
        resolution = f''', resolved_pixels AS (
    SELECT {key} AS pixel_id, {ARG}
    FROM wall_fragments GROUP BY pixel_id
)
'''
    if rep == 'linear_group':
        resolution += ''', decoded_pixels AS (
    SELECT (pixel_id::INTEGER % 320)::USMALLINT AS x,
           (pixel_id::INTEGER // 320)::UTINYINT AS y, color
    FROM resolved_pixels
)
'''
    if rep == 'fully_linear':
        grid_fields, join, order = 'g.pixel_id', 'p.pixel_id = g.pixel_id', 'f.pixel_id'
        source = 'resolved_pixels'
    else:
        grid_fields = 'g.pixel_id' if rep == 'linear_order' else 'g.x, g.y'
        join = 'p.x = g.x AND p.y = g.y'
        order = 'f.pixel_id' if rep == 'linear_order' else 'f.y, f.x'
        source = 'decoded_pixels' if rep == 'linear_group' else 'resolved_pixels'
    return resolution + f''', framebuffer AS (
    SELECT {grid_fields}, COALESCE(p.color, 0::UTINYINT) AS color
    FROM flat_pixel_grid g LEFT JOIN {source} p ON {join}
)
SELECT UNHEX(STRING_AGG(LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1), '' ORDER BY {order})) AS frame_gray
FROM framebuffer f CROSS JOIN fb02b1_lut l;
'''


def build_queries(sqls):
    original = sqls['renderer_flat_late.sql']
    pfx = prefix(original,'wall_fragments')
    # Keep the exact benchmarked xy lookup query; for linear ordering only
    # change the grid projection and ordering expression.
    xy = sqls['full_lookup_table_list.sql']
    if not xy.startswith(pfx):
        raise AssertionError('Lookup query geometry prefix differs')
    linear_order = replace_once(xy, '        g.x,\n        g.y,', '        g.pixel_id,')
    linear_order = replace_once(linear_order, 'ORDER BY f.y, f.x', 'ORDER BY f.pixel_id')
    # Compute ID at fragment creation, not after carrying both coordinates.
    linear_pfx = replace_once(pfx,
        '        s.col_x::USMALLINT AS x,\n        ys.y::UTINYINT AS y,',
        '        (ys.y::INTEGER * 320 + s.col_x::INTEGER)::USMALLINT AS pixel_id,')
    return {'xy':xy, 'linear_order':linear_order,
            'linear_group':linear_pfx+tails('linear_group',stored=True),
            'fully_linear':linear_pfx+tails('fully_linear',stored=True),
            'printf_control':original}


def configs():
    return [(rep,t) for rep in REPRESENTATIONS for t in THRESHOLDS]+[('printf_control',12)]


def config_name(c):
    return f'{c[0]}_ht{c[1]}'


def set_threshold(con, t, verify_setting=False):
    if t not in THRESHOLDS:
        raise ValueError('Unexpected threshold')
    con.execute(f'SET perfect_ht_threshold = {t}')
    if verify_setting and int(con.execute("SELECT current_setting('perfect_ht_threshold')").fetchone()[0]) != t:
        raise AssertionError(f'Threshold {t} was not applied')


def init_lut(con, setup):
    con.execute(setup)
    if con.execute('SELECT hex_colors FROM fb02b1_lut').fetchall() != [([f'{i:02x}' for i in range(256)],)]:
        raise AssertionError('Invalid archived color lookup')


def diagnostic_query(table, rep, stored=False):
    if not re.fullmatch(r'[a-z0-9_]+', table):
        raise ValueError('Unsafe temporary table name')
    fields = 'pixel_id, depth, stable_id, color' if stored else 'x, y, depth, stable_id, color'
    return f'WITH wall_fragments AS (SELECT {fields} FROM {table})\n'+tails(rep, stored)


def python_frame(rows):
    winners = {}
    for x,y,depth,sid,color in rows:
        if not (0 <= x < WIDTH and 0 <= y < HEIGHT and 0 <= color <= 255 and math.isfinite(depth)):
            raise AssertionError('Unexpected fragment domain')
        key = y*WIDTH+x
        value = (depth,sid,color)
        if key not in winners or value < winners[key]:
            winners[key] = value
    frame = bytearray(FRAME_SIZE)
    for i,(_,_,color) in winners.items():
        frame[i] = color
    return bytes(frame)


def synthetic(con, cfgs, timeout):
    # All coordinates and all byte values, deliberately scrambled. Overlaps
    # include nearest black, equal depth/ID ties, and BIGINT IDs.
    con.execute('''CREATE TEMP TABLE fb02b2_synthetic AS
        SELECT x,y,pixel_id,100.0::DOUBLE AS depth, 4294967296::BIGINT AS stable_id,
               (pixel_id % 256)::UTINYINT AS color
        FROM flat_pixel_grid ORDER BY (pixel_id::INTEGER * 37) % 53760''')
    extra = [(319,167,1.0,4294967297,0),(0,0,100.0,4294967295,200),
             (0,0,100.0,4294967295,199),(0,0,101.0,0,255),
             (0,1,99.99999999999999,4294967297,123),(0,1,100.0,0,255)]
    con.executemany('INSERT INTO fb02b2_synthetic VALUES (?,?,?,?,?,?)',
                    [(x,y,y*WIDTH+x,d,s,c) for x,y,d,s,c in extra])
    con.execute('CREATE TEMP TABLE fb02b2_empty AS SELECT * FROM fb02b2_synthetic WHERE FALSE')
    expected = python_frame(con.execute('SELECT x,y,depth,stable_id,color FROM fb02b2_synthetic').fetchall())
    assert expected[-1] == 0 and expected[0] == 199 and expected[320] == 123
    for rep,t in cfgs:
        if rep == 'printf_control':
            continue
        set_threshold(con,t,True)
        for table,ref in [('fb02b2_synthetic',expected),('fb02b2_empty',bytes(FRAME_SIZE))]:
            q = diagnostic_query(table,rep,stored=rep in ('linear_group','fully_linear'))
            actual,_ = run_frame(con,q,[],timeout,f'synthetic {rep} {t} {table}')
            verify(actual,ref,f'synthetic {rep} {t} {table}')
    print('Synthetic full/empty, all colors and depth ties: PASS',flush=True)


def profile_one(con,sql,par,expected,folder,label,timeout):
    # Never point profiling_output at the durable archive file: subsequent
    # SET statements may overwrite it (observed in F-B02a and F-B02b.1).
    capture = folder/'capture.tmp.json'
    path = folder/'profile.json'
    escaped = str(capture.resolve()).replace("'","''")
    raw = None
    try:
        con.execute('PRAGMA disable_profiling')
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        con.execute(f"SET profiling_output = '{escaped}'")
        con.execute("SET enable_profiling = 'json'")
        with query_guard(con,timeout,f'profile {label}'):
            cur = con.execute(sql,par)
            rows = cur.fetchall()
        if tuple((d[0],str(d[1])) for d in cur.description) != (('frame_gray','BLOB'),) or len(rows)!=1:
            raise AssertionError('Invalid profiled result schema')
        verify(rows[0][0],expected,str(label))
        raw = capture.read_bytes()
        data = json.loads(raw)
        query = data.get('query',{})
        captured = query.get('sql',data.get('query_name')) if isinstance(query,dict) else data.get('query_name')
        if not isinstance(captured,str) or not captured.lstrip().upper().startswith('WITH') or 'frame_gray' not in captured.lower():
            raise RuntimeError('Profile query identity could not be verified')
        ops = operator_rows(data,label)
        groups = [o for o in ops if 'GROUP_BY' in str(o['operator']).upper()]
        pixels = [o for o in groups if 'arg_min' in o['extra_info'].lower()]
        result = dict(**label,**metrics(data),
            group_by_operators=';'.join(str(o['operator']) for o in groups),
            pixel_group_operator=';'.join(str(o['operator']) for o in pixels) or 'UNIDENTIFIED',
            pixel_group_cpu_ms=sum(float(o['cpu_seconds'])*1000 for o in pixels if o['cpu_seconds'] is not None) if pixels else None,
            pixel_group_rows=sum(int(o['rows']) for o in pixels if o['rows'] is not None) if pixels else None,
            pixel_group_bytes=sum(int(o['bytes']) for o in pixels if o['bytes'] is not None) if pixels else None)
    finally:
        con.execute('PRAGMA disable_profiling')
        capture.unlink(missing_ok=True)
    # Only persist the bytes captured before disabling profiling.
    path.write_bytes(raw)
    return result,ops


def collect_profile(con,q,par,ref,folder,label,args,profiles,operators,errors):
    folder.mkdir(parents=True,exist_ok=True)
    (folder/'query.sql').write_text(q,encoding='utf-8')
    try:
        with query_guard(con,args.query_timeout,f'explain {label}'):
            plan = con.execute('EXPLAIN '+q,par).fetchall()
        (folder/'explain.txt').write_text('\n\n'.join(f'{k}\n{v}' for k,v in plan),encoding='utf-8')
    except Exception as exc:
        errors.append(dict(**label,diagnostic='explain',error=repr(exc)))
    try:
        pr,ops = profile_one(con,q,par,ref,folder,label,args.query_timeout)
        profiles.append(pr); operators.extend(ops)
    except AssertionError:
        raise
    except Exception as exc:
        errors.append(dict(**label,diagnostic='profile',error=repr(exc)))


def summarize(samples):
    groups = defaultdict(list)
    index = {(r['variant'],r['threshold'],r['round'],r['pose_id']):r['total_ms'] for r in samples}
    for r in samples:
        for pos in ('all',r['position']):
            groups[r['variant'],r['threshold'],pos].append(r)
    result=[]
    for (rep,t,pos),rows in groups.items():
        row=dict(variant=rep,threshold=t,position=pos,**stats([r['total_ms'] for r in rows]),
                 median_execute_ms=st.median(r['execute_ms'] for r in rows),median_fetch_ms=st.median(r['fetch_ms'] for r in rows))
        for label,b_rep,b_t in [('xy12','xy',12),('xy_matched','xy',t),('same_key12',rep,12),('printf','printf_control',12)]:
            pairs=[(r['total_ms'],index[b_rep,b_t,r['round'],r['pose_id']]) for r in rows if (b_rep,b_t,r['round'],r['pose_id']) in index]
            row[label+'_paired_n']=len(pairs)
            row[label+'_median_delta_ms']=st.median(a-b for a,b in pairs) if pairs else None
            row[label+'_median_reduction_pct']=st.median(100*(b-a)/b for a,b in pairs) if pairs else None
            row[label+'_win_pct']=100*sum(a<b for a,b in pairs)/len(pairs) if pairs else None
        result.append(row)
    return sorted(result,key=lambda r:(r['position'],r['median_ms']))


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db',type=Path,nargs='?',default=Path('duck_doom_test.db'))
    ap.add_argument('--reference-archive',type=Path,default=Path('benchmarks')/REFERENCE_NAME)
    ap.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    ap.add_argument('--rounds',type=int,default=5)
    ap.add_argument('--warmup',type=int,default=3)
    ap.add_argument('--seed',type=int,default=20261211)
    ap.add_argument('--quick',action='store_true',help='one timing round; still validate all 73 poses')
    ap.add_argument('--validate-only',action='store_true')
    ap.add_argument('--no-profiles',action='store_true')
    ap.add_argument('--query-timeout',type=float,default=10.0)
    ap.add_argument('--timed-watchdog',action='store_true')
    args=ap.parse_args();args.threads=1
    if args.quick: args.rounds=1
    if args.rounds<1 or args.warmup<0 or not math.isfinite(args.query_timeout) or args.query_timeout<0:
        ap.error('Invalid rounds, warmup or timeout')
    if not args.reference_archive.is_file():
        ap.error(f'Reference archive not found: {args.reference_archive}. Supply --reference-archive PATH to the completed F-B02b.1 ZIP.')
    args.db=args.db.resolve()
    out=(args.out_dir/f'f_b02b2_{datetime.now():%Y%m%d_%H%M%S_%f}').resolve()
    for d in ('sql','profiles','frames'): (out/d).mkdir(parents=True,exist_ok=False)
    shutil.copy2(Path(__file__).resolve(),out/'benchmark_flat_pixel_ids.py')
    samples,checks,profiles,operators,errors=[],[],[],[],[]
    cfgs=configs();rng=random.Random(args.seed);exit_code=0
    meta=dict(benchmark='F-B02b.2',status='running',args=vars(args),started_utc=datetime.now(timezone.utc).isoformat(),
              python=sys.version,duckdb=duckdb.__version__,platform=platform.platform(),logical_cpus=os.cpu_count(),
              threads=1,method='direct',optimizer='default',reference_archive_sha256=REFERENCE_SHA,
              configs=[dict(variant=r,threshold=t) for r,t in cfgs],planned_samples=0,
              timing_design='randomized configuration order within each pose/round block; SET outside timer; exact BLOB checks outside timer',
              diagnostic_note='materialized fragment probes are separate profiles, not full-renderer timings')
    try:
        sqls,ref,refs=read_reference(args.reference_archive,out)
        queries=build_queries(sqls);poses=ref['poses'];world=tuple(ref['world'])
        by_id={p['pose_id']:p for p in poses};selected=[by_id[i] for i in ref['profile_poses']]
        setup=sqls['renderer_flat_setup.sql'];lookup=sqls['lookup_setup.sql']
        for name,q in queries.items(): (out/'sql'/f'candidate_{name}.sql').write_text(q,encoding='utf-8')
        meta['sql_sha256']={p.name:sha(p.read_bytes()) for p in (out/'sql').glob('*.sql')}
        meta['db_bytes']=args.db.stat().st_size;meta['db_mtime_ns']=args.db.stat().st_mtime_ns
        cpuinfo=Path('/proc/cpuinfo')
        if cpuinfo.is_file(): meta['cpu_model']=next((l.split(':',1)[1].strip() for l in cpuinfo.read_text().splitlines() if l.startswith('model name')),None)
        meta['planned_samples']=0 if args.validate_only else len(cfgs)*len(poses)*args.rounds
        with connect(args,setup) as con:
            init_lut(con,lookup)
            meta['database_version']=con.execute('SELECT version()').fetchone()[0]
            meta['settings']=con.execute("SELECT name,value FROM duckdb_settings() WHERE name IN ('threads','memory_limit','disabled_optimizers','preserve_insertion_order','default_null_order','perfect_ht_threshold') ORDER BY name").fetchall()
            if meta['database_version']!=ref['database_version'] or meta['db_bytes']!=ref['db_bytes']:
                print('WARNING: database version or size differs from reference; exact frame checks still required.',flush=True)
            # Validate the original baseline before any experimental settings.
            for rep,t in [('printf_control',12)]+[c for c in cfgs if c[0]!='printf_control']:
                set_threshold(con,t,True)
                print(f'Validating {config_name((rep,t))}: {len(poses)} poses',flush=True)
                for i,p in enumerate(poses,1):
                    pid=p['pose_id']
                    if i==1 or i%10==0 or i==len(poses): print(f'  {i}/{len(poses)} {pid}',flush=True)
                    frame,_=run_frame(con,queries[rep],params(world,p),args.query_timeout,f'validate {rep} {t} {pid}')
                    verify(frame,refs[pid],f'{rep} {t} {pid}')
                    checks.append(dict(variant=rep,threshold=t,**p,sha256=sha(frame)))
                csv_out(out/'validation.csv',checks)
            synthetic(con,cfgs,args.query_timeout)
        if not args.validate_only:
            # Fresh connection avoids materialized synthetic data in timed phase.
            with connect(args,setup) as con:
                init_lut(con,lookup)
                last=None
                def run(c,p):
                    nonlocal last
                    rep,t=c
                    if last!=t: set_threshold(con,t);last=t
                    pid=p['pose_id']
                    actual,times=run_frame(con,queries[rep],params(world,p),args.query_timeout if args.timed_watchdog else 0,f'timed {rep} {t} {pid}')
                    verify(actual,refs[pid],f'timed {rep} {t} {pid}')
                    return times
                for _ in range(args.warmup):
                    order=cfgs.copy();rng.shuffle(order);p=rng.choice(poses)
                    for c in order: run(c,p)
                for r in range(1,args.rounds+1):
                    order=poses.copy();rng.shuffle(order)
                    for i,p in enumerate(order,1):
                        if i==1 or i%10==0 or i==len(order): print(f'Timing round {r}/{args.rounds}: pose {i}/{len(order)} {p["pose_id"]}',flush=True)
                        candidates=cfgs.copy();rng.shuffle(candidates)
                        for j,c in enumerate(candidates):
                            times=run(c,p)
                            samples.append(dict(round=r,block_pose_index=i,order_in_block=j,variant=c[0],threshold=c[1],**p,**times))
                    csv_out(out/'samples.csv',samples)
                if len(samples)!=meta['planned_samples']: raise AssertionError('Incomplete timing matrix')
            if not args.no_profiles:
                with connect(args,setup) as con:
                    init_lut(con,lookup)
                    for rep,t in cfgs:
                        set_threshold(con,t,True)
                        print(f'Profiling {config_name((rep,t))}',flush=True)
                        for p in selected:
                            pid=p['pose_id'];label=dict(phase='full',variant=rep,threshold=t,**p)
                            collect_profile(con,queries[rep],params(world,p),refs[pid],out/'profiles'/'full'/config_name((rep,t))/pid,label,args,profiles,operators,errors)
                    # Stored vs computed keys on identical materialized fragments.
                    # No timing comparison with full renderer; setup excluded.
                    for pid in ('spawn_00','busy_28'):
                        p=by_id[pid];table='fb02b2_'+pid
                        set_threshold(con,12,True)
                        materialize=(f'CREATE TEMP TABLE {table} AS '+prefix(sqls['renderer_flat_late.sql'],'wall_fragments')+
                                     f'SELECT x,y,{KEY} AS pixel_id,depth,stable_id,color FROM wall_fragments')
                        (out/'sql'/f'materialize_{pid}.sql').write_text(materialize,encoding='utf-8')
                        with query_guard(con,args.query_timeout,f'materialize {pid}'):
                            con.execute(materialize,params(world,p))
                            rows=con.execute(f'SELECT x,y,depth,stable_id,color FROM {table}').fetchall()
                        verify(python_frame(rows),refs[pid],f'materialized {pid}')
                        del rows
                        # DuckDB collects min/max statistics on stored columns.
                        # Record the observed ranges, not an assumed optimizer estimate.
                        info=con.execute(f'SELECT count(*),min(x),max(x),min(y),max(y),min(pixel_id),max(pixel_id) FROM {table}').fetchone()
                        dump(out/'profiles'/f'{pid}_fragment_ranges.json',dict(zip(('rows','min_x','max_x','min_y','max_y','min_id','max_id'),info)))
                        for name,rep,stored in [('xy','xy',False),('computed_id','fully_linear',False),('stored_id','fully_linear',True)]:
                            q=diagnostic_query(table,rep,stored)
                            for t in THRESHOLDS:
                                set_threshold(con,t,True)
                                label=dict(phase='materialized',variant=name,threshold=t,**p)
                                collect_profile(con,q,[],refs[pid],out/'profiles'/'materialized'/config_name((name,t))/pid,label,args,profiles,operators,errors)
                        con.execute(f'DROP TABLE {table}')
        meta['status']='complete_with_diagnostic_warnings' if errors else ('validated_only' if args.validate_only else 'complete')
    except BaseException as exc:
        exit_code=130 if isinstance(exc,KeyboardInterrupt) else 1
        meta['status']='interrupted' if exit_code==130 else 'failed'
        errors.append(dict(phase='fatal',error=repr(exc),traceback=traceback.format_exc()));traceback.print_exc()
    finally:
        # Old scratch paths may have been recreated by profiling SETs; never
        # archive them as renderer profiles.
        for p in (out/'profiles').rglob('capture.tmp.json'): p.unlink(missing_ok=True)
        meta.update(finished_utc=datetime.now(timezone.utc).isoformat(),actual_samples=len(samples),validated_frames=len(checks),profile_count=len(profiles),diagnostic_errors=len(errors))
        meta['sql_sha256']={p.name:sha(p.read_bytes()) for p in (out/'sql').glob('*.sql')}
        dump(out/'metadata.json',meta);dump(out/'errors.json',errors)
        summary=summarize(samples)
        for name,rows in [('samples',samples),('validation',checks),('summary',summary),('profile_summary',profiles),('operators',operators)]: csv_out(out/f'{name}.csv',rows)
        archive=shutil.make_archive(str(out),'zip',root_dir=out.parent,base_dir=out.name)
        print(f'\nStatus: {meta["status"]}\nValidated frames: {len(checks)}\nSamples: {len(samples)}/{meta["planned_samples"]}\nProfiles: {len(profiles)}\nZIP: {archive}',flush=True)
        for r in summary:
            if r['position']=='all': print(f'{r["variant"]:18} ht={r["threshold"]:2} {r["median_ms"]:8.3f} ms')
    return exit_code


if __name__=='__main__':
    sys.exit(main())

