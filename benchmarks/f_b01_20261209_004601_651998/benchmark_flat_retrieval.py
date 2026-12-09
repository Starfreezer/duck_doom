#!/usr/bin/env python3
"""DoomDB F-B01: preliminary flat-renderer sector retrieval benchmark.
Run from the project root: python benchmark_flat_retrieval.py duck_doom_test.db
Read-only database; no renderer edits. Automatically archives results, even on failure.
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

FILES = {v: f'renderer_flat_{v}.sql' for v in ('stable', 'late', 'early')}
MARKERS = ('inputs', 'render_settings', 'cam', 'visible_children', 'bsp_order',
           'player_sector', 'segs_with_verts', 'viewspace', 'visible', 'clipped',
           'projected', 'on_screen', 'heights')
GEOMETRY = ('seg_id', 'map_id', 'bsp_seq', 'screen_x1', 'screen_x2', 'invx1', 'invx2')
RAW = GEOMETRY + ('fsec', 'bsec', 'x_offset', 'y_offset', 'upper_tex', 'mid_tex',
                  'lower_tex', 'flags', 'f_floor', 'f_ceil', 'f_ceil_tex', 'f_light',
                  'b_floor', 'b_ceil', 'b_ceil_tex', 'b_light')
NORMAL = GEOMETRY + ('fsec', 'bsec', 'f_floor', 'f_ceil', 'f_light', 'f_is_sky',
                     'b_floor', 'b_ceil', 'b_light', 'b_is_sky', 'has_midmask')
NORMAL_SELECT = '''SELECT seg_id, map_id, bsp_seq, screen_x1, screen_x2, invx1, invx2,
    fsec, bsec, f_floor, f_ceil, f_light,
    COALESCE(f_ceil_tex = 'F_SKY1', FALSE) AS f_is_sky,
    b_floor, b_ceil, b_light,
    COALESCE(b_ceil_tex = 'F_SKY1', FALSE) AS b_is_sky,
    (bsec IS NOT NULL AND mid_tex IS NOT NULL AND mid_tex <> '-') AS has_midmask
FROM heights;'''
VARIANTS = ('stable_raw', 'stable_normalized', 'late', 'early')
METHODS = ('direct', 'prepared')
OPTIMIZERS = {'default': '', 'join_pair_off': 'join_order,build_side_probe_side'}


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


def load_sql(folder, out):
    sources = {}
    for variant, name in FILES.items():
        path = folder / name
        raw = path.read_bytes()
        (out / 'sql' / name).write_bytes(raw)
        sql = raw.decode('utf-8-sig')
        markers = tuple(re.findall(r'^\s*-- @test-cut: (\w+)\s*$', sql, re.M))
        if markers != MARKERS:
            raise ValueError(f'{name}: unexpected markers: {markers}; use corrected F01.4 files')
        sources[variant] = sql
    # Guard against accidentally benchmarking unrelated renderer changes.
    if len({prefix(s, 'player_sector') for s in sources.values()}) != 1:
        raise ValueError('Shared prefix through player_sector differs; inspect source snapshots')
    if prefix(sources['stable'], 'on_screen') != prefix(sources['late'], 'on_screen'):
        raise ValueError('Stable and late geometry prefixes differ')
    queries = {v: prefix(sources['stable' if v.startswith('stable_') else v], 'heights')
               + (NORMAL_SELECT if v == 'stable_normalized' else 'SELECT * FROM heights;')
               for v in VARIANTS}
    for v, sql in queries.items():
        (out / 'sql' / f'query_{v}.sql').write_text(sql, encoding='utf-8')
    return sources, queries


def connect(args, threads, opt):
    config = {'threads': str(threads)}
    if args.memory_limit:
        config['memory_limit'] = args.memory_limit
    con = duckdb.connect(str(args.db), read_only=True, config=config)
    try:
        con.execute(f"SET disabled_optimizers = '{OPTIMIZERS[opt]}'")
        actual = con.execute("SELECT current_setting('threads'), current_setting('disabled_optimizers')").fetchone()
        if int(actual[0]) != threads or set(filter(None, actual[1].split(','))) != set(filter(None, OPTIMIZERS[opt].split(','))):
            raise RuntimeError(f'Unexpected settings: {actual}')
        return con
    except BaseException:
        con.close()
        raise


def get_poses(con, stable, args):
    row = con.execute('SELECT map_id FROM maps WHERE name = ?', [args.map.upper()]).fetchone()
    if row is None:
        raise ValueError(f'Map not found: {args.map}')
    map_id = int(row[0])
    row = con.execute('''SELECT id, spawn_x, spawn_y, spawn_angle FROM things
                         WHERE map_id = ? AND type = 1 ORDER BY id LIMIT 1''', [map_id]).fetchone()
    if row is None:
        raise ValueError('Player spawn not found')
    pid, x, y, angle = row
    world = (map_id, int(pid), args.skill)
    x, y, angle = map(float, (x, y, angle))
    floor = con.execute(prefix(stable, 'player_sector') + 'SELECT floor_height FROM player_sector',
                        world + (x, y, 0.0, angle)).fetchone()
    if floor is None or floor[0] is None:
        raise ValueError('Could not resolve player sector at spawn')
    spawn = (x, y, float(floor[0]) + 41.0, angle)
    poses = []
    for position, pose in [('spawn', spawn), ('busy', args.busy)]:
        for i in range(args.angles):
            p = dict(pose_id=f'{position}_{i:02d}', position=position,
                     x=pose[0], y=pose[1], z=pose[2], angle=(pose[3]+i*360.0/args.angles)%360.0)
            if not all(math.isfinite(p[k]) for k in ('x', 'y', 'z', 'angle')):
                raise ValueError('Non-finite camera pose')
            poses.append(p)
    return world, poses


def params(world, pose):
    return world + tuple(pose[k] for k in ('x', 'y', 'z', 'angle'))


def command(queries, variant, method, p):
    if method == 'direct':
        return queries[variant], p
    # EXECUTE does not accept Python-bound placeholders on our DuckDB version.
    if not all(type(v) is int for v in p[:3]) or not all(math.isfinite(v) for v in p[3:]):
        raise ValueError('Invalid numeric parameters')
    literals = ', '.join([str(v) for v in p[:3]] + [repr(float(v)) for v in p[3:]])
    return f'EXECUTE fb01_{variant}({literals})', None


def run(con, queries, variant, method, p):
    t0 = perf_counter_ns()
    sql, bindings = command(queries, variant, method, p)
    t1 = perf_counter_ns()
    cur = con.execute(sql, bindings) if bindings is not None else con.execute(sql)
    t2 = perf_counter_ns()
    rows = cur.fetchall()
    t3 = perf_counter_ns()
    schema = tuple((c[0], str(c[1])) for c in cur.description)
    return schema, rows, dict(dispatch_ms=(t1-t0)/1e6, execute_ms=(t2-t1)/1e6,
                              fetch_ms=(t3-t2)/1e6, total_ms=(t3-t0)/1e6)


def canonical(rows):
    result = sorted(rows, key=lambda r: (r[1], r[0]))
    if len({(r[1], r[0]) for r in result}) != len(result):
        raise AssertionError('Duplicate (map_id, seg_id)')
    return result


def normalize(schema, rows):
    # Independent Python interpretation of the three booleans.
    names = [c[0] for c in schema]
    result = []
    for row in rows:
        d = dict(zip(names, row))
        d['f_is_sky'] = d['f_ceil_tex'] == 'F_SKY1'
        d['b_is_sky'] = d['b_ceil_tex'] == 'F_SKY1'
        d['has_midmask'] = d['bsec'] is not None and d['mid_tex'] not in (None, '-')
        result.append(tuple(d[k] for k in NORMAL))
    types = dict(schema)
    types.update(f_is_sky='BOOLEAN', b_is_sky='BOOLEAN', has_midmask='BOOLEAN')
    return tuple((k, types[k]) for k in NORMAL), canonical(result)


def verify(schema, rows, reference, context):
    expected_schema, expected = reference
    if schema != expected_schema:
        raise AssertionError(f'{context}: schema differs\nExpected {expected_schema}\nActual {schema}')
    actual = canonical(rows)
    if actual != expected:
        e = {(r[1], r[0]): r for r in expected}
        a = {(r[1], r[0]): r for r in actual}
        different = [(k, e[k], a[k]) for k in sorted(e.keys() & a.keys()) if e[k] != a[k]]
        raise AssertionError(f'{context}: exact tuple mismatch; missing={sorted(e.keys()-a.keys())[:10]}, '
                             f'extra={sorted(a.keys()-e.keys())[:10]}, differences={different[:3]}')


def prepare(con, queries, rng, prep, group, phase, round_id):
    variants = list(VARIANTS)
    rng.shuffle(variants)
    for v in variants:
        t = perf_counter_ns()
        con.execute(f'PREPARE fb01_{v} AS ' + queries[v]).fetchall()
        prep.append(dict(**group, phase=phase, round=round_id, variant=v,
                         prepare_ms=(perf_counter_ns()-t)/1e6))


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


def profile_one(con, queries, variant, method, p, reference, folder, label):
    path = folder / 'profile.json'
    path.unlink(missing_ok=True)
    try:
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        con.execute("SET enable_profiling = 'json'")
        escaped = str(path.resolve()).replace("'", "''")
        con.execute(f"SET profiling_output = '{escaped}'")
        schema, rows, _ = run(con, queries, variant, method, p)
        verify(schema, rows, reference, str(label))
        data = json.loads(path.read_text(encoding='utf-8'))
        query = data.get('query', {})
        captured = query.get('sql', data.get('query_name')) if isinstance(query, dict) else data.get('query_name')
        if not isinstance(captured, str) or not captured.lstrip().upper().startswith(('WITH', 'EXECUTE')):
            raise RuntimeError('Profile query identity could not be verified')
        return dict(**label, **metrics(data)), operator_rows(data, label)
    finally:
        con.execute('PRAGMA disable_profiling')


def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    return s[lo]+(s[min(lo+1,len(s)-1)]-s[lo])*(i-lo)


def stats(values):
    return dict(n=len(values), min_ms=min(values), median_ms=st.median(values),
                mean_ms=st.mean(values), stdev_ms=st.stdev(values) if len(values)>1 else 0,
                p95_ms=percentile(values,.95), p99_ms=percentile(values,.99), max_ms=max(values))


def summarize(out, samples):
    groups = defaultdict(list)
    pairs = defaultdict(dict)
    for s in samples:
        key = tuple(s[k] for k in ('threads','optimizer','method','variant'))
        for position in ('all', s['position']):
            groups[key+(position,)].append(s)
        pairs[(s['threads'],s['optimizer'],s['method'],s['round'],s['pose_id'])][s['variant']] = s['total_ms']
    summary = []
    for key, rows in sorted(groups.items()):
        summary.append(dict(zip(('threads','optimizer','method','variant','position'), key),
                            **stats([s['total_ms'] for s in rows]),
                            median_execute_ms=st.median(s['execute_ms'] for s in rows),
                            median_fetch_ms=st.median(s['fetch_ms'] for s in rows)))
    csv_out(out/'summary.csv', summary)
    comparisons = defaultdict(list)
    for key, values in pairs.items():
        for base, test in [('stable_raw','stable_normalized'),('stable_raw','late'),
                           ('stable_normalized','late'),('late','early')]:
            if base in values and test in values:
                a,b = values[base],values[test]
                comparisons[key[:3]+(base,test)].append((a,b))
    rows = []
    for key, values in sorted(comparisons.items()):
        a,b = zip(*values)
        rows.append(dict(zip(('threads','optimizer','method','baseline','candidate'),key),
                         paired_n=len(values), baseline_median_ms=st.median(a), candidate_median_ms=st.median(b),
                         median_paired_delta_ms=st.median(y-x for x,y in values),
                         median_paired_reduction_pct=st.median(100*(x-y)/x for x,y in values),
                         candidate_faster_pct=100*sum(y<x for x,y in values)/len(values)))
    csv_out(out/'paired_comparisons.csv', rows)
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db', type=Path, nargs='?', default=Path('duck_doom_test.db'))
    ap.add_argument('--sql-dir', type=Path, default=Path('sql'))
    ap.add_argument('--out-dir', type=Path, default=Path('benchmarks'))
    ap.add_argument('--map', default='E1M1')
    ap.add_argument('--skill', type=int, choices=range(5), default=2)
    ap.add_argument('--busy', nargs=4, type=float, default=(1104.4,-3323.2,41.0,84.0), metavar=('X','Y','Z','ANGLE'))
    ap.add_argument('--threads', nargs='+', type=int, default=[1,2,4,8])
    ap.add_argument('--optimizers', nargs='+', choices=OPTIMIZERS, default=list(OPTIMIZERS))
    ap.add_argument('--angles', type=int, default=36)
    ap.add_argument('--rounds', type=int, default=5)
    ap.add_argument('--warmup', type=int, default=8, help='Warmups per case per round')
    ap.add_argument('--seed', type=int, default=20261208)
    ap.add_argument('--memory-limit', default=None)
    ap.add_argument('--no-profiles', action='store_true')
    args = ap.parse_args()
    if min(args.threads+[args.angles,args.rounds]) < 1 or args.warmup < 0:
        ap.error('Threads, angles and rounds must be positive; warmup must be nonnegative')
    if len(set(args.threads)) != len(args.threads) or len(set(args.optimizers)) != len(args.optimizers):
        ap.error('Duplicate thread or optimizer settings')
    args.db = args.db.resolve()
    args.sql_dir = args.sql_dir.resolve()
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    out = (args.out_dir / f'f_b01_{stamp}').resolve()
    (out/'sql').mkdir(parents=True)
    (out/'profiles').mkdir()
    shutil.copy2(Path(__file__).resolve(), out/'benchmark_flat_retrieval.py')
    samples, prep, profiles, operators, errors, checks, stage_counts = [], [], [], [], [], [], []
    meta = dict(benchmark='F-B01', status='running', started_utc=datetime.now(timezone.utc).isoformat(),
                args=vars(args), python=sys.version, duckdb=duckdb.__version__, platform=platform.platform(),
                processor=platform.processor(), logical_cpus=os.cpu_count(),
                scope='Geometry prefix only; repeat on complete renderer',
                planned_samples=len(args.threads)*len(args.optimizers)*len(VARIANTS)*len(METHODS)*2*args.angles*args.rounds)
    rng = random.Random(args.seed)
    groups = [(t,o) for t in args.threads for o in args.optimizers]
    cases = [(v,m) for v in VARIANTS for m in METHODS]
    exit_code = 0
    try:
        dump(out/'metadata.json',meta)
        if not args.db.is_file():
            raise FileNotFoundError(args.db)
        stat = args.db.stat()
        meta.update(db_bytes=stat.st_size, db_mtime_ns=stat.st_mtime_ns)
        cpuinfo = Path('/proc/cpuinfo')
        if cpuinfo.is_file():
            meta['cpu_model'] = next((l.split(':',1)[1].strip() for l in cpuinfo.read_text().splitlines() if l.startswith('model name')), None)
        sources, queries = load_sql(args.sql_dir,out)
        meta['sql_sha256'] = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (out/'sql').glob('*.sql')}
        refs = {}
        with connect(args,1,'default') as con:
            meta['database_version'] = con.execute('SELECT version()').fetchone()[0]
            meta['settings'] = con.execute("SELECT name, value FROM duckdb_settings() WHERE name IN ('threads','memory_limit','disabled_optimizers','preserve_insertion_order','default_null_order') ORDER BY name").fetchall()
            world, poses = get_poses(con,sources['stable'],args)
            meta.update(world=world,poses=poses)
            for p in poses:
                schema, rows, _ = run(con,queries,'stable_raw','direct',params(world,p))
                if tuple(c[0] for c in schema) != RAW:
                    raise AssertionError(f'Unexpected stable schema: {schema}')
                raw = schema,canonical(rows)
                norm = normalize(*raw)
                refs[p['pose_id']] = {'stable_raw':raw, **{v:norm for v in VARIANTS if v!='stable_raw'}}
            for pos in ('spawn','busy'):
                if not any(refs[p['pose_id']]['stable_raw'][1] for p in poses if p['position']==pos):
                    raise AssertionError(f'No visible segments at any {pos} angle; verify camera pose')
        dump(out/'reference.json',{k:{'raw':v['stable_raw'],'normalized':v['late']} for k,v in refs.items()})
        dump(out/'metadata.json',meta)
        print(f"F-B01: {len(groups)*len(cases)} configurations, {meta['planned_samples']} timed queries",flush=True)
        # Randomize blocks across rounds, then interleave variants/methods per pose.
        for r in range(1,args.rounds+1):
            order = groups.copy(); rng.shuffle(order)
            for threads,opt in order:
                group = dict(threads=threads,optimizer=opt)
                print(f'Round {r}/{args.rounds} | {threads}t | {opt}',flush=True)
                with connect(args,threads,opt) as con:
                    prepare(con,queries,rng,prep,group,'timing',r)
                    if r==1:
                        for v,m in cases:
                            for p in poses:
                                schema,rows,_=run(con,queries,v,m,params(world,p))
                                verify(schema,rows,refs[p['pose_id']][v],f'validation {group} {v} {m} {p["pose_id"]}')
                            checks.append(dict(**group,variant=v,method=m,validated_poses=len(poses)))
                    for i in range(args.warmup):
                        p = rng.choice(poses); order_cases=cases.copy(); rng.shuffle(order_cases)
                        for v,m in order_cases:
                            schema,rows,_=run(con,queries,v,m,params(world,p))
                            verify(schema,rows,refs[p['pose_id']][v],f'warmup {group} {v} {m}')
                    order_poses=poses.copy(); rng.shuffle(order_poses)
                    for p in order_poses:
                        order_cases=cases.copy(); rng.shuffle(order_cases)
                        for v,m in order_cases:
                            schema,rows,times=run(con,queries,v,m,params(world,p))
                            verify(schema,rows,refs[p['pose_id']][v],f'timing {group} {v} {m} {p["pose_id"]}')
                            samples.append(dict(**group,round=r,sequence=len(samples)+1,variant=v,method=m,
                                                **p,segments=len(rows),**times))
                csv_out(out/'samples.csv',samples)
                csv_out(out/'prepare.csv',prep)
                csv_out(out/'validation.csv',checks)
        # Profile representative poses, including min/max segment cardinality.
        selected = {p['pose_id']:p for p in (poses[0],poses[args.angles],
                    min(poses,key=lambda p:len(refs[p['pose_id']]['late'][1])),
                    max(poses,key=lambda p:len(refs[p['pose_id']]['late'][1])))}
        meta['profile_poses']=list(selected)
        if not args.no_profiles:
            for threads,opt in groups:
                group=dict(threads=threads,optimizer=opt)
                print(f'Profiling | {threads}t | {opt}',flush=True)
                with connect(args,threads,opt) as con:
                    prepare(con,queries,rng,prep,group,'profile',0)
                    for v,m in cases:
                        for p in selected.values():
                            label=dict(**group,variant=v,method=m,pose_id=p['pose_id'],segments=len(refs[p['pose_id']][v][1]))
                            folder=out/'profiles'/f'{threads}t_{opt}_{v}_{m}_{p["pose_id"]}'
                            folder.mkdir()
                            par=params(world,p)
                            schema,rows,_=run(con,queries,v,m,par)
                            verify(schema,rows,refs[p['pose_id']][v],str(label))
                            try:
                                pr,ops=profile_one(con,queries,v,m,par,refs[p['pose_id']][v],folder,label)
                                profiles.append(pr); operators.extend(ops)
                            except AssertionError:
                                raise
                            except Exception as exc:
                                errors.append(dict(**label,phase='profile',error=repr(exc)))
                            try:
                                sql,bind=command(queries,v,m,par)
                                plan=con.execute('EXPLAIN '+sql,bind).fetchall() if bind is not None else con.execute('EXPLAIN '+sql).fetchall()
                                (folder/'explain.txt').write_text('\n\n'.join(f'{k}\n{val}' for k,val in plan),encoding='utf-8')
                            except Exception as exc:
                                errors.append(dict(**label,phase='explain',error=repr(exc)))
                csv_out(out/'profile_summary.csv',profiles)
                csv_out(out/'operators.csv',operators)
        # Logical stage counts are diagnostics, not timed or physical cardinalities.
        with connect(args,1,'default') as con:
            for v,source in sources.items():
                for p in selected.values():
                    for stage in MARKERS[3:]:
                        try:
                            count=con.execute(prefix(source,stage)+f'SELECT COUNT(*) FROM {stage}',params(world,p)).fetchone()[0]
                            stage_counts.append(dict(variant=v,pose_id=p['pose_id'],stage=stage,rows=count))
                        except Exception as exc:
                            errors.append(dict(variant=v,pose_id=p['pose_id'],stage=stage,phase='stage_count',error=repr(exc)))
        meta['status']='complete_with_diagnostic_warnings' if errors else 'complete'
    except BaseException as exc:
        exit_code=130 if isinstance(exc,KeyboardInterrupt) else 1
        meta['status']='interrupted' if exit_code==130 else 'failed'
        errors.append(dict(phase='fatal',error=repr(exc),traceback=traceback.format_exc()))
        traceback.print_exc()
    finally:
        meta.update(finished_utc=datetime.now(timezone.utc).isoformat(),actual_samples=len(samples),
                    validation_comparisons=sum(c['validated_poses'] for c in checks),
                    profile_count=len(profiles),diagnostic_errors=len(errors))
        dump(out/'metadata.json',meta)
        dump(out/'errors.json',errors)
        for name,rows in [('samples',samples),('prepare',prep),('validation',checks),
                          ('profile_summary',profiles),('operators',operators),('stage_counts',stage_counts)]:
            csv_out(out/f'{name}.csv',rows)
        summarize(out,samples)
        archive=shutil.make_archive(str(out),'zip',root_dir=out.parent,base_dir=out.name)
        print(f'\nStatus: {meta["status"]}\nTimed samples: {len(samples)}/{meta["planned_samples"]}\nZIP: {archive}',flush=True)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())

