"""DoomDB B06/B07: optimizer ablations, unused CTEs and materialization.
Place alongside wireframe.py. Run with the same DuckDB/Pygame environment.
Only read-only connections; no renderer edits. Each case is a subprocess.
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
import statistics
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import duckdb
from wireframe import get_spawn, load_wireframe_sql

PASSES = ('join_order', 'expression_rewriter', 'projection_pullup',
          'statistics_propagation', 'unused_columns', 'common_subplan',
          'filter_pushdown', 'cte_inlining', 'build_side_probe_side')
UNUSED = ('sectors_lit', 'weapon_runtime', 'player_sector')


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding='utf-8')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def csv_out(path, rows):
    if rows:
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with path.open('w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)


def pct(values, p):
    s = sorted(values)
    i = (len(s) - 1) * p
    lo = int(i)
    return s[lo] + (s[min(lo+1, len(s)-1)] - s[lo]) * (i-lo)


def check_rows(actual, expected, label):
    if len(actual) != len(expected):
        raise AssertionError(f'{label}: {len(actual)} rows, expected {len(expected)}')
    for a, b in zip(actual, expected):
        if len(a) != len(b) or a[0] != b[0]:
            raise AssertionError(f'{label}: row identity differs: {a!r} vs {b!r}')
        for x, y in zip(a[1:], b[1:]):
            ok = x is y if x is None or y is None else (
                math.isfinite(x) and math.isfinite(y) and
                math.isclose(x, y, rel_tol=1e-10, abs_tol=1e-8))
            if not ok:
                raise AssertionError(f'{label}: geometry differs: {a!r} vs {b!r}')


def trim_sql(sql):
    # Use the exact top-level CTE headers and test-cut markers in our renderer.
    # Never attempt a general SQL parser or remove dependencies blindly.
    for name in UNUSED:
        pattern = rf'(?ms)^,\s*{name}\s+AS\s*\(.*?^-- @test-cut: {name}[ \t]*\r?$\n?'
        sql, n = re.subn(pattern, '', sql)
        if n != 1:
            raise ValueError(f'Expected exactly one marked CTE: {name}; found {n}')
    body = re.sub(r'--[^\n]*', '', sql)
    for name in UNUSED:
        if re.search(rf'\b{name}\b', body, re.I):
            raise ValueError(f'Remaining reference to {name}; refusing trimmed variant')
    return sql


def hint_sql(sql, hints):
    for name, hint in hints.items():
        if hint not in ('MATERIALIZED', 'NOT MATERIALIZED'):
            raise ValueError(hint)
        pattern = rf'(?m)^(,\s*{re.escape(name)}\s+AS)\s*\('
        sql, n = re.subn(pattern, rf'\g<1> {hint} (', sql)
        if n != 1:
            raise ValueError(f'Expected one CTE header: {name}; got {n}')
    return sql


def case(name, *, disabled=(), trim=False, hints=None, method='numbered', phase='screen'):
    return dict(name=name, disabled=list(disabled), trim=trim, hints=hints or {},
                method=method, phase=phase)


def sql_for(sql, cfg):
    return hint_sql(trim_sql(sql) if cfg['trim'] else sql, cfg['hints'])


def connect(meta):
    return duckdb.connect(meta['db'], read_only=True,
                          config={'threads': '1', 'memory_limit': meta['memory_limit']})


def configure(con, cfg):
    con.execute('RESET disabled_optimizers')
    if cfg['disabled']:
        names = ','.join(cfg['disabled'])
        if not re.fullmatch(r'[a-z_,]+', names):
            raise ValueError('Unsafe optimizer name')
        con.execute(f"SET disabled_optimizers = '{names}'")
    actual = con.execute("SELECT current_setting('disabled_optimizers')").fetchone()[0]
    if set(filter(None, actual.split(','))) != set(cfg['disabled']):
        raise RuntimeError(f'Optimizer setting mismatch: {actual!r}')
    return actual


def execute(con, sql, method, params):
    if method == 'numbered':
        return con.execute(sql, params)
    # Only internally generated finite numeric inputs, never user SQL strings.
    if any(type(v) is not int for v in params[:3]) or not all(math.isfinite(v) for v in params[3:]):
        raise ValueError('Invalid renderer parameters')
    literals = ', '.join(str(v) for v in params[:3]) + ', ' + ', '.join(repr(float(v)) for v in params[3:])
    return con.execute(f'EXECUTE bench_render({literals})')


def profile_metrics(data):
    def first(*xs):
        return next((v for v in xs if isinstance(v, (int, float))), None)
    def obj(key):
        v = data.get(key, {})
        return v if isinstance(v, dict) else {}
    def ms(v):
        return None if v is None else 1000*v
    q, o, p, ph = (obj(k) for k in ('query', 'optimizer', 'planner', 'physical_planner'))
    system = obj('system')
    result = dict(
        latency_ms=ms(first(q.get('total_time'), data.get('latency'))),
        planner_ms=ms(first(p.get('total_time'), data.get('planner_time'))),
        binding_ms=ms(first(p.get('binding_time'), data.get('planner_binding'))),
        optimizer_ms=ms(first(o.get('total_time'), data.get('all_optimizers'))),
        physical_planner_ms=ms(first(ph.get('total_time'), data.get('physical_planner'))),
        cpu_ms=ms(first(q.get('cpu_time'), data.get('cpu_time'))),
        rows_scanned=first(q.get('total_rows_scanned'), data.get('cumulative_rows_scanned')),
        intermediate_rows=first(q.get('total_intermediate_rows'), data.get('cumulative_cardinality')),
        peak_buffer_bytes=first(system.get('peak_buffer_memory'), data.get('system_peak_buffer_memory')),
        peak_temp_bytes=first(system.get('peak_temp_dir_size'), data.get('system_peak_temp_dir_size')),
    )
    for k in PASSES:
        result['opt_'+k+'_ms'] = ms(first(o.get(k), data.get('optimizer_'+k)))
    return result


def profile_case(con, cfg, sql, world, poses, refs, folder):
    # Separate from timed execution. Profile the actual method, not EXPLAIN.
    profiles, errors = [], []
    target = folder / 'capture.json'
    try:
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        con.execute("SET enable_profiling = 'json'")
        path = str(target.resolve()).replace("'", "''")
        con.execute(f"SET profiling_output = '{path}'")
        for label, i in [('spawn', 0), ('busy', max(range(len(refs)), key=lambda n:len(refs[n])))]:
            try:
                target.unlink(missing_ok=True)
                rows = execute(con, sql, cfg['method'], world+poses[i]).fetchall()
                check_rows(rows, refs[i], 'profile '+label)
                data = read(target)
                query = data.get('query', {})
                q = query.get('sql', data.get('query_name')) if isinstance(query, dict) else data.get('query_name')
                if q is not None and not str(q).lstrip().upper().startswith(('WITH', 'EXECUTE', 'SELECT')):
                    raise RuntimeError(f'Unexpected profiled query: {str(q)[:100]}')
                dump(folder / f'{label}.json', data)
                profiles.append(dict(case=cfg['name'], observation=label, angle=poses[i][3],
                                     segments=len(rows), **profile_metrics(data)))
            except Exception as exc:
                errors.append(f'{label}: {type(exc).__name__}: {exc}')
    except Exception as exc:
        errors.append(f'profile setup: {type(exc).__name__}: {exc}')
    finally:
        try:
            con.execute('PRAGMA disable_profiling')
        except duckdb.Error as exc:
            errors.append(str(exc))
        target.unlink(missing_ok=True)
    return profiles, errors


def worker(root, folder):
    meta = read(root / 'metadata.json')
    cfg = read(folder / 'case.json')
    world = tuple(meta['world'])
    poses = [tuple(p) for p in meta['poses']]
    refs = read(root / 'reference.json')
    sql = (folder / 'query.sql').read_text(encoding='utf-8')
    with connect(meta) as con:
        setting = configure(con, cfg)
        prepare_ms = None
        if cfg['method'] == 'prepared_full':
            t = perf_counter_ns()
            con.execute('PREPARE bench_render AS ' + sql).fetchall()
            prepare_ms = (perf_counter_ns()-t)/1e6
        # All poses must pass correctness before timing, even for a short smoke run.
        for i, pose in enumerate(poses):
            check_rows(execute(con, sql, cfg['method'], world+pose).fetchall(), refs[i], f'validation {i}')
        samples = []
        for r in range(meta['rounds']):
            order = list(range(len(poses)))
            random.Random(meta['seed']+r).shuffle(order)
            for i in range(meta['warmup']):
                n = order[i % len(order)]
                execute(con, sql, cfg['method'], world+poses[n]).fetchall()
            for i in range(meta['iterations']):
                n = order[i % len(order)]
                t = perf_counter_ns()
                cur = execute(con, sql, cfg['method'], world+poses[n])
                mid = perf_counter_ns()
                rows = cur.fetchall()
                end = perf_counter_ns()
                check_rows(rows, refs[n], f'timing {r}/{i}')
                samples.append(dict(case=cfg['name'], round=r+1, frame=i+1, angle=poses[n][3],
                                    segments=len(rows), execute_ms=(mid-t)/1e6,
                                    fetch_ms=(end-mid)/1e6, total_ms=(end-t)/1e6))
        vals = [s['total_ms'] for s in samples]
        summary = dict(case=cfg['name'], phase=cfg['phase'], method=cfg['method'], trim=cfg['trim'],
                       disabled=setting, hints=json.dumps(cfg['hints'], sort_keys=True),
                       samples=len(vals), median_ms=statistics.median(vals), mean_ms=statistics.mean(vals),
                       p95_ms=pct(vals,.95), p99_ms=pct(vals,.99), max_ms=max(vals),
                       over_budget_pct=100*sum(v>1000/35 for v in vals)/len(vals),
                       prepare_ms=prepare_ms, validated_poses=len(poses))
        csv_out(folder/'samples.csv', samples)
        dump(folder/'summary.json', summary)
        if not meta['no_profiles']:
            profiles, errors = profile_case(con, cfg, sql, world, poses, refs, folder)
            dump(folder/'profiles.json', profiles)
            dump(folder/'profile_errors.json', errors)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db', type=Path)
    ap.add_argument('--map', default='E1M1')
    ap.add_argument('--skill', type=int, choices=range(5), default=2)
    ap.add_argument('--iterations', type=int, default=72, help='Measured queries per round per case')
    ap.add_argument('--rounds', type=int, default=2)
    ap.add_argument('--warmup', type=int, default=12, help='Warmup queries per round')
    ap.add_argument('--poses', type=int, default=36)
    ap.add_argument('--seed', type=int, default=20261203)
    ap.add_argument('--case-timeout', type=float, default=90, help='Seconds per case process, including validation and profiling')
    ap.add_argument('--memory-limit', default='1GB')
    ap.add_argument('--output', type=Path)
    ap.add_argument('--no-profiles', action='store_true')
    ap.add_argument('--no-combinations', action='store_true')
    ap.add_argument('--passes', nargs='+', default=list(PASSES), help='Override optimizer ablations; names checked at runtime')
    args = ap.parse_args()
    if not args.db.is_file(): ap.error('Database not found')
    if min(args.iterations,args.rounds,args.warmup,args.poses) < 1 or args.case_timeout <= 0: ap.error('Positive counts required')
    out = (args.output or Path('benchmarks') / datetime.now().strftime('optimizer_%Y%m%d_%H%M%S_%f')).resolve()
    out.mkdir(parents=True, exist_ok=False)
    sql = load_wireframe_sql()
    meta = dict(db=str(args.db.resolve()), map=args.map.upper(), skill=args.skill,
                duckdb=duckdb.__version__, python=platform.python_version(), platform=platform.platform(),
                logical_cpus=os.cpu_count(), threads=1, memory_limit=args.memory_limit,
                iterations=args.iterations, rounds=args.rounds, warmup=args.warmup,
                seed=args.seed, case_timeout=args.case_timeout, no_profiles=args.no_profiles,
                sql_sha256=hashlib.sha256(sql.encode()).hexdigest(), db_bytes=args.db.stat().st_size)
    with connect(meta) as con:
        configure(con,case('baseline'))
        available = sorted(r[0] for r in con.execute('SELECT name FROM duckdb_optimizers()').fetchall())
        map_id, player_id, spawn = get_spawn(con,args.map,args.skill)
        world = (int(map_id), int(player_id), args.skill)
        x,y,z,a = map(float,spawn)
        poses = [(x,y,z,(a+i*360/args.poses)%360) for i in range(args.poses)]
        refs = [con.execute(sql,world+p).fetchall() for p in poses]
    if not refs[0]: raise RuntimeError('Empty spawn reference')
    meta.update(world=world, poses=poses, available_optimizers=available,
                requested_optimizers=args.passes, no_combinations=args.no_combinations)
    dump(out/'metadata.json',meta)
    dump(out/'reference.json',refs)
    (out/'original.sql').write_text(sql,encoding='utf-8')
    chosen = list(dict.fromkeys(p for p in args.passes if p in available))
    skipped = [dict(case='off_'+p, status='unsupported_optimizer', detail=p) for p in args.passes if p not in available]
    cases = [case('baseline'),case('trim_unused')]
    cases += [case('off_'+p,disabled=[p]) for p in chosen]
    if {'join_order','build_side_probe_side'} <= set(chosen):
        cases.append(case('off_join_pair',disabled=['join_order','build_side_probe_side']))
    cases += [case('mat_'+n,hints={n:'MATERIALIZED'}) for n in ('bsp_order','viewspace','projected')]
    cases += [case('mat_inputs',hints={n:'MATERIALIZED' for n in ('cam','render_settings')}),
              case('inline_inputs',hints={n:'NOT MATERIALIZED' for n in ('cam','render_settings')})]
    summaries, statuses = [], skipped[:]
    def run(cfg):
        name = cfg['name']
        folder = out/name
        folder.mkdir()
        dump(folder/'case.json',cfg)
        detail = ''
        try:
            (folder/'query.sql').write_text(sql_for(sql,cfg),encoding='utf-8')
            with (folder/'worker.log').open('w',encoding='utf-8') as log:
                proc = subprocess.run([sys.executable,str(Path(__file__).resolve()),'--worker',str(out),str(folder)],
                                      stdout=log,stderr=subprocess.STDOUT,timeout=args.case_timeout)
            status = 'ok' if proc.returncode == 0 else 'worker_failed'
            if proc.returncode: detail = f'exit {proc.returncode}; see worker.log'
        except subprocess.TimeoutExpired:
            status,detail = 'timeout',f'Exceeded {args.case_timeout}s process budget'
        except Exception as exc:
            status,detail = 'setup_failed',str(exc)
        if (folder/'summary.json').is_file():
            summary = read(folder/'summary.json')
            summaries.append(summary)
            if status != 'ok': status = 'timing_ok_profile_incomplete'
            elif (folder/'profile_errors.json').is_file() and read(folder/'profile_errors.json'):
                status,detail = 'timing_ok_profile_warning', 'See profile_errors.json'
            print(f"{name:35s} median {summary['median_ms']:8.3f} ms  p95 {summary['p95_ms']:8.3f}  {status}",flush=True)
        else:
            print(f'{name:35s} {status}: {detail}',flush=True)
        statuses.append(dict(case=name,status=status,detail=detail))
        csv_out(out/'summary.csv',summaries)
        csv_out(out/'status.csv',statuses)
    run(cases[0])
    if not summaries: raise RuntimeError('Baseline failed; inspect baseline/worker.log')
    baseline = summaries[0]['median_ms']
    others = cases[1:]
    random.Random(args.seed).shuffle(others)
    for cfg in others: run(cfg)
    if not args.no_combinations:
        by_name = {c['name']:c for c in cases}
        eligible = sorted((s for s in summaries if s['case']!='baseline'),key=lambda s:s['median_ms'])
        opt = [s for s in eligible if by_name[s['case']]['disabled']]
        single = [s for s in opt if len(by_name[s['case']]['disabled'])==1 and s['median_ms']<baseline*.98]
        follow = [case('prepared_baseline',method='prepared_full',phase='confirm')]
        # Cross the best optimizer settings with trimming; test a pair of individually beneficial passes.
        for s in opt[:2]:
            c = by_name[s['case']]
            follow.append(case('trim_'+c['name'],disabled=c['disabled'],trim=True,phase='combine'))
        if len(single)>=2:
            follow.append(case('off_best_two',disabled=[by_name[s['case']]['disabled'][0] for s in single[:2]],phase='combine'))
        for cfg in follow: run(cfg)
        # Re-test the two fastest nonbaseline numbered variants with preparation, regardless of type.
        ranked = sorted((s for s in summaries if s['method']=='numbered' and s['case']!='baseline'),key=lambda s:s['median_ms'])
        for s in ranked[:2]:
            c = read(out/s['case']/'case.json')
            run(case('prepared_'+c['name'],disabled=c['disabled'],trim=c['trim'],hints=c['hints'],method='prepared_full',phase='confirm'))
    run(case('baseline_end',phase='drift_check'))
    for s in summaries:
        s['change_vs_initial_baseline_pct'] = 100*(s['median_ms']/baseline-1)
    csv_out(out/'summary.csv',sorted(summaries,key=lambda s:s['median_ms']))
    profiles=[]; all_samples=[]
    for s in summaries:
        folder=out/s['case']
        with (folder/'samples.csv').open(newline='',encoding='utf-8') as f: all_samples.extend(csv.DictReader(f))
        if (folder/'profiles.json').is_file(): profiles.extend(read(folder/'profiles.json'))
    csv_out(out/'samples.csv',all_samples)
    csv_out(out/'profile_summary.csv',profiles)
    print(f'\nResults: {out}',flush=True)


if __name__ == '__main__':
    if len(sys.argv)==4 and sys.argv[1]=='--worker':
        worker(Path(sys.argv[2]),Path(sys.argv[3]))
    else:
        main()

