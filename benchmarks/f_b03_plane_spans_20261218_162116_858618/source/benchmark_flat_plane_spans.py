#!/usr/bin/env python3
"""DoomDB F-B03: compare sector-interval and plane-span variants.
Run from the project root: python /path/to/benchmark_flat_plane_spans.py duck_doom_test.db
No game database writes; no WAD import. Automatically archives raw results.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import struct
import sys
import threading
import time
import traceback
from zipfile import ZipFile, ZIP_DEFLATED

import duckdb
from variants import VARIANTS, BASELINE, build, query, prefix
from profile_helpers import normalized_profile, plan_info

HERE = Path(__file__).resolve().parent
WIDTH, HEIGHT, SIZE = 320, 168, 53760
SPAN_NAMES = ('col_x','y_start','y_end','depth_numerator','stable_id','color')
PROFILE_POSES = ('spawn_00','busy_00','complex_00')


def dump(p, obj):
    p.write_text(json.dumps(obj, indent=2, default=str, allow_nan=False), encoding='utf-8')


def csv_out(p, rows):
    fields = list(dict.fromkeys(k for r in rows for k in r)) or ['status']
    with p.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(p):
    return p.read_text(encoding='utf-8-sig')


def qstr(s):
    return "'" + str(s).replace("'", "''") + "'"


def literal(v):
    if isinstance(v, int):
        return f'CAST({v} AS INTEGER)'
    if not math.isfinite(float(v)):
        raise ValueError(f'Nonfinite parameter: {v}')
    return f'CAST({float(v)!r} AS DOUBLE)'


def pose_params(world, p):
    return world + tuple(float(p[k]) for k in ('x','y','z','angle'))


class QueryTimeout(RuntimeError):
    pass


@contextmanager
def watchdog(con, seconds):
    fired = threading.Event()
    timer = None
    if seconds > 0:
        def interrupt():
            fired.set()
            con.interrupt()
        timer = threading.Timer(seconds, interrupt)
        timer.daemon = True
        timer.start()
    try:
        yield
    except Exception as exc:
        if fired.is_set():
            raise QueryTimeout(f'Query exceeded {seconds:g}s') from exc
        if 'query interrupted' in str(exc).lower() or type(exc).__name__ == 'InterruptException':
            raise KeyboardInterrupt('Query interrupted') from exc
        raise
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
    if fired.is_set():
        raise QueryTimeout(f'Query exceeded {seconds:g}s')


def run(con, sql, params, timeout):
    with watchdog(con, timeout):
        start = time.perf_counter_ns()
        cur = con.execute(sql, params) if params is not None else con.execute(sql)
        after_execute = time.perf_counter_ns()
        rows = cur.fetchall()
        end = time.perf_counter_ns()
    return rows, {'execute_ms': (after_execute-start)/1e6,
                  'fetch_ms': (end-after_execute)/1e6,
                  'total_ms': (end-start)/1e6}


def single(rows):
    if len(rows) != 1:
        raise AssertionError(f'Expected one result row, received {len(rows)}')
    return rows[0]


def frame_hash(frame):
    if not isinstance(frame, bytes) or len(frame) != SIZE:
        raise AssertionError('Expected exactly one 53760-byte wall BLOB')
    return sha(frame)


def normalize_result(rows, work, name):
    r = single(rows)
    if work == 'combined':
        if name == 'wall_control':
            assert len(r) == 1
            return (frame_hash(r[0]),)
        assert len(r) == 5
        return (frame_hash(r[0]), *map(int, r[1:]))
    assert len(r) == (4 if work == 'spans' else 3)
    return tuple(map(int, r))


def checked_spans(rows):
    row = single(rows)
    assert len(row) == 5
    spans = sorted(tuple(r[k] for k in SPAN_NAMES) for r in (row[0] or []))
    pixels = 0
    for col, lo, hi, n, sid, color in spans:
        assert 0 <= col < WIDTH and 0 <= lo <= hi < HEIGHT
        assert math.isfinite(n) and n != 0 and sid >= 1 << 40 and 0 <= color <= 255
        assert (hi < 84 if n < 0 else lo > 84)
        pixels += hi-lo+1
    digest = tuple(map(int, row[1:]))
    assert digest[:2] == (len(spans), pixels)
    return spans, digest


def checked_intervals(rows):
    row=single(rows)
    assert len(row)==4
    ints=sorted(tuple(r[k] for k in ('col_x','depth_near','depth_far','sector_id'))
                for r in (row[0] or []))
    for col,lo,hi,sec in ints:
        assert 0<=col<WIDTH and math.isfinite(lo) and math.isfinite(hi) and 0<lo<hi and sec is not None
    digest=tuple(map(int,row[1:]))
    assert digest[0]==len(ints)
    return ints,digest


def span_sha(rows):
    h = hashlib.sha256()
    for r in rows:
        h.update(struct.pack('<HBBdqB', *r))
    return h.hexdigest()


def interval_sha(rows):
    h = hashlib.sha256()
    for r in rows:
        h.update(struct.pack('<Hddi', *r))
    return h.hexdigest()


def differences(base, candidate):
    a, b = Counter(base), Counter(candidate)
    return sum((a-b).values()), sum((b-a).values())


def wall_keys(con, sql, params, timeout, frame):
    # Diagnostic only, never timed. Recover the exact wall winner depth/key
    # rather than comparing plane candidates whose pixels might be hidden.
    q = prefix(sql, 'wall_fragments') + """
SELECT pixel_id,
       ARG_MIN(STRUCT_PACK(depth := depth, stable_id := stable_id, color := color),
               STRUCT_PACK(depth := depth, stable_id := stable_id, color := color)) AS winner
FROM wall_fragments GROUP BY pixel_id
"""
    r, _ = run(con, q, params, timeout)
    keys = [None] * SIZE
    for i, win in r:
        keys[i] = (win['depth'], win['stable_id'], win['color'])
    reconstructed = bytes(k[2] if k is not None else 0 for k in keys)
    assert reconstructed == frame, 'Wall keys do not reconstruct wall control'
    return keys


def composite(keys, spans):
    # Approximation of future plane_fragments + ARG_MIN, no sky handling,
    # no extra geometry/portal clipping. Used only outside timed queries.
    out = keys.copy()
    for col, lo, hi, n, sid, color in spans:
        for y in range(lo, hi+1):
            idx = y * WIDTH + col
            key = n/(y-84), sid, color
            if out[idx] is None or key < out[idx]:
                out[idx] = key
    return bytes(k[2] if k is not None else 0 for k in out)


def percentile(values, p):
    ordered = sorted(values)
    rank = (len(ordered)-1)*p
    i = int(rank)
    return ordered[i] + (ordered[min(i+1, len(ordered)-1)]-ordered[i])*(rank-i)


def stats(values):
    return dict(n=len(values), median_ms=statistics.median(values),
                mean_ms=statistics.mean(values), p95_ms=percentile(values,.95),
                p99_ms=percentile(values,.99), min_ms=min(values), max_ms=max(values),
                stdev_ms=statistics.stdev(values) if len(values)>1 else 0,
                over_28_57ms=sum(v>1000/35 for v in values))


def profile_ops(obj):
    counts = Counter()
    def walk(n):
        if not isinstance(n, dict):
            return
        op = n.get('operator_type') or n.get('operator_name') or n.get('name')
        if op:
            counts[str(op)] += 1
        for c in n.get('children', []):
            walk(c)
    roots = obj.get('operator') or obj.get('children') or []
    if isinstance(roots, dict):
        roots = [roots]
    for n in roots:
        walk(n)
    return json.dumps(dict(counts), sort_keys=True)


def parse_list(s, allowed):
    vals = list(dict.fromkeys(v.strip() for v in s.split(',') if v.strip()))
    if not vals or any(v not in allowed for v in vals):
        raise argparse.ArgumentTypeError(f'Choose from: {", ".join(allowed)}')
    return vals


def args_parse():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('database', nargs='?', default='duck_doom_test.db', type=Path)
    p.add_argument('--db', type=Path, help='Alternative to positional database path')
    p.add_argument('--renderer', type=Path, default=HERE/'renderer_flat_late.sql')
    p.add_argument('--setup', type=Path, default=HERE/'renderer_flat_setup.sql')
    p.add_argument('--poses', type=Path, default=HERE/'flat_poses.json')
    p.add_argument('--map', default='E1M1')
    p.add_argument('--threads', type=int, default=1)
    p.add_argument('--perfect-ht-threshold', type=int, default=12)
    p.add_argument('--rounds', type=int)
    p.add_argument('--quick', action='store_true', help='Five poses and one round unless overridden')
    p.add_argument('--variants', type=lambda x: parse_list(x,VARIANTS), default=list(VARIANTS))
    p.add_argument('--workloads', type=lambda x: parse_list(x,['combined','spans','intervals']),
                   default=['combined','spans'])
    p.add_argument('--modes', type=lambda x: parse_list(x,['direct','prepared']),
                   default=['direct','prepared'])
    p.add_argument('--timeout', type=float, default=30, help='Per-query timeout in seconds (0 disables)')
    p.add_argument('--no-profiles', action='store_true')
    p.add_argument('--no-visual-diff', action='store_true', help='Skip unmeasured approximate composite')
    p.add_argument('--seed', type=int, default=1803)
    p.add_argument('--out', type=Path, default=Path('benchmarks'))
    a = p.parse_args()
    a.db = (a.db or a.database).resolve()
    if a.rounds is None:
        a.rounds=1 if a.quick else 3
    if a.rounds<1 or a.threads<1 or a.timeout<0:
        p.error('Positive rounds/threads and nonnegative timeout required')
    a.variants = list(dict.fromkeys(['wall_control',BASELINE,*a.variants]))
    if a.map != 'E1M1' and a.poses.resolve() == (HERE/'flat_poses.json').resolve():
        p.error('Bundled poses are E1M1 only; supply an appropriate --poses file')
    return a


def archive(root):
    target = root.with_suffix('.zip')
    with ZipFile(target,'w',ZIP_DEFLATED) as z:
        for p in sorted(root.rglob('*')):
            if p.is_file():
                z.write(p,p.relative_to(root))
    with ZipFile(target) as z:
        if z.testzip() is not None:
            raise RuntimeError('ZIP CRC verification failed')
    return target


def main():
    a = args_parse()
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    root = (a.out / ('f_b03_plane_spans_' + stamp)).resolve()
    root.mkdir(parents=True, exist_ok=False)
    (root/'source').mkdir()
    (root/'queries').mkdir()
    (root/'profiles').mkdir()
    errors, validations, samples, profiles, statuses = [], [], [], [], {}
    variants, queries, expects, prepared = {}, {}, {}, {}
    config_state = {}
    con = None
    aborted = False

    def error(kind, name, pose, exc, **extra):
        r = dict(stage=kind,variant=name,pose_id=pose,error=repr(exc),
                 traceback=traceback.format_exc(),**extra)
        errors.append(r)
        print(f'  ERROR {kind} {name} {pose}: {exc}', flush=True)

    def evaluate(cfg, p):
        name, work, mode = cfg
        params = pose_params(world,p)
        if mode == 'prepared':
            sql = 'EXECUTE ' + prepared[cfg] + '(' + ','.join(map(literal,params)) + ')'
            return run(con,sql,None,a.timeout)
        return run(con,queries[name,work],params,a.timeout)

    try:
        for p in (a.renderer,a.setup,a.poses,HERE/'variants.py',HERE/'profile_helpers.py',Path(__file__)):
            shutil.copyfile(p,root/'source'/p.name)
        source = read(a.renderer)
        setup = read(a.setup)
        meta = json.loads(read(a.poses))
        poses = meta['poses'] if isinstance(meta,dict) else meta
        if a.quick and len(poses)>5:
            selected = {'spawn_00','spawn_17','busy_00','busy_28','complex_00'}
            quick = [p for p in poses if p['pose_id'] in selected]
            poses = quick if quick else poses[:5]
        assert poses and len({p['pose_id'] for p in poses})==len(poses)
        assert all(math.isfinite(float(p[k])) for p in poses for k in ('x','y','z','angle'))
        dump(root/'poses.json',poses)
        if not a.db.is_file():
            raise FileNotFoundError(a.db)
        con=duckdb.connect(str(a.db),read_only=True,config={'threads':str(a.threads)})
        con.execute("SET disabled_optimizers=''")
        con.execute(f"SET perfect_ht_threshold={a.perfect_ht_threshold}")
        con.execute(setup)
        assert con.execute("SELECT COUNT(*),COUNT(DISTINCT pixel_id),MIN(pixel_id),MAX(pixel_id) FROM flat_pixel_grid").fetchone()==(SIZE,SIZE,0,SIZE-1)
        assert con.execute("SELECT hex_colors FROM flat_color_lut").fetchone()[0]==[f'{i:02x}' for i in range(256)]
        map_id,=con.execute("SELECT map_id FROM maps WHERE name=?",[a.map]).fetchone()
        player,=con.execute("SELECT id FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1",[map_id]).fetchone()
        world=(int(map_id),int(player),2)
        metadata=dict(arguments=vars(a),duckdb=duckdb.__version__,python=sys.version,
                      platform=platform.platform(),processor=platform.processor(),cpu_count=os.cpu_count(),
                      database_size_bytes=a.db.stat().st_size,world=world,
                      settings=con.execute("""SELECT name,value FROM duckdb_settings()
                         WHERE name IN ('threads','perfect_ht_threshold','disabled_optimizers','memory_limit','preserve_insertion_order')""").fetchall(),
                      source_sha256={p.name:sha(p.read_bytes()) for p in (a.renderer,a.setup,a.poses)},
                      variants={v:VARIANTS[v] for v in a.variants},
                      timing='execute + fetchall; hashing, validation, preparation, profiles excluded')
        dump(root/'metadata.json',metadata)
        for name in a.variants:
            statuses[name]=dict(variant=name,interval_method=VARIANTS[name][0],
                                plane_method=VARIANTS[name][1],intent=VARIANTS[name][2],
                                validation_ok=False,exact_spans=None,exact_intervals=None,
                                differing_poses=0,approx_changed_pixels=0,visual_diff_evaluated_poses=0,generated_ok=False)
            try:
                variants[name]=build(source,name)
                (root/'queries'/(name+'.sql')).write_text(variants[name],encoding='utf-8')
                for work in a.workloads:
                    if name=='wall_control' and work!='combined':
                        continue
                    queries[name,work]=query(variants[name],work,name=='wall_control')
                    (root/'queries'/(name+'__'+work+'.sql')).write_text(queries[name,work],encoding='utf-8')
                statuses[name]['generated_ok']=True
            except Exception as exc:
                error('generate',name,'',exc)
        if BASELINE not in variants or 'wall_control' not in variants:
            raise RuntimeError('Failed to generate reference queries')
        # Validation interleaved by pose. Baseline first, then compare every
        # exact ordered tuple multiset; variance in span counts is not hidden.
        valid={name for name in variants if statuses[name]['generated_ok']}
        exact_span={name:True for name in valid}
        exact_interval={name:True for name in valid}
        for idx,p in enumerate(poses,1):
            pid=p['pose_id']; params=pose_params(world,p)
            print(f'Validate {idx}/{len(poses)}: {pid}',flush=True)
            control,_=run(con,variants['wall_control'],params,a.timeout)
            frame=single(control)[0]; wh=frame_hash(frame)
            expects['wall_control','combined',pid]=(wh,)
            raw,_=run(con,query(variants[BASELINE],'raw_spans'),params,a.timeout)
            base_spans,base_digest=checked_spans(raw)
            int_rows,_=run(con,query(variants[BASELINE],'raw_intervals'),params,a.timeout)
            base_intervals,base_int_digest=checked_intervals(int_rows)
            if not base_spans and idx==1:
                print('  WARNING: first baseline pose has zero spans; check camera poses/map',flush=True)
            base_span_hash=span_sha(base_spans); base_interval_hash=interval_sha(base_intervals)
            wk=base_composite=None
            interval_cache={VARIANTS[BASELINE][0]:(base_intervals,base_int_digest)}
            for name in a.variants:
                if name=='wall_control' or name not in valid:
                    continue
                try:
                    v=variants[name]; method=VARIANTS[name][0]
                    if name==BASELINE:
                        spans,digest,ints,int_digest=base_spans,base_digest,base_intervals,base_int_digest
                    else:
                        rows,_=run(con,query(v,'raw_spans'),params,a.timeout)
                        spans,digest=checked_spans(rows)
                        if method not in interval_cache:
                            interval_cache[method]=checked_intervals(run(con,query(v,'raw_intervals'),params,a.timeout)[0])
                        ints,int_digest=interval_cache[method]
                    sh,ih=span_sha(spans),interval_sha(ints)
                    smatch=spans==base_spans; imatch=ints==base_intervals
                    exact_span[name] &= smatch; exact_interval[name] &= imatch
                    removed,added=differences(base_spans,spans) if not smatch else (0,0)
                    ir,ia=differences(base_intervals,ints) if not imatch else (0,0)
                    changed=None
                    if smatch:
                        changed=0
                    elif not a.no_visual_diff:
                        if wk is None:
                            wk=wall_keys(con,variants[BASELINE],params,a.timeout,frame)
                            base_composite=composite(wk,base_spans)
                        comp=composite(wk,spans)
                        changed=sum(x!=y for x,y in zip(base_composite,comp))
                    if not smatch:
                        statuses[name]['differing_poses']+=1
                    if changed is not None:
                        statuses[name]['approx_changed_pixels']+=changed
                        statuses[name]['visual_diff_evaluated_poses']+=1
                    record=dict(variant=name,pose_id=pid,position=p.get('position',''),
                                interval_count=len(ints),interval_sha256=ih,
                                baseline_interval_sha256=base_interval_hash,intervals_exact=imatch,
                                intervals_removed=ir,intervals_added=ia,
                                span_count=digest[0],candidate_pixels=digest[1],span_sha256=sh,
                                baseline_span_sha256=base_span_hash,spans_exact=smatch,
                                spans_removed=removed,spans_added=added,
                                approximate_changed_pixels=changed,wall_sha256=wh,
                                span_hash_sum=str(digest[2]),span_hash_xor=str(digest[3]))
                    validations.append(record)
                    if VARIANTS[name][2]=='exact' and not (smatch and imatch):
                        # Keep diagnostics; do not time an intended-equivalent variant
                        # that differs even once.
                        raise AssertionError('Intended-equivalent variant differs from reference')
                    for work in a.workloads:
                        rows,_=run(con,queries[name,work],params,a.timeout)
                        actual=normalize_result(rows,work,name)
                        if work=='combined':
                            expected=(wh,*digest)
                        elif work=='spans':
                            expected=digest
                        else:
                            expected=int_digest
                        if actual!=expected:
                            raise AssertionError(f'{work}: digest or wall output differs from raw validation')
                        expects[name,work,pid]=expected
                except Exception as exc:
                    error('validate',name,pid,exc)
                    valid.discard(name)
                    if name==BASELINE:
                        raise
            if idx%5==0:
                csv_out(root/'validation.csv',validations)
        if not any(r['variant']==BASELINE and r['span_count'] for r in validations):
            raise AssertionError('All baseline poses produced zero plane spans: invalid workload')
        for name in valid:
            statuses[name]['validation_ok']=True
            if name!='wall_control':
                statuses[name]['exact_spans']=exact_span[name]
                statuses[name]['exact_intervals']=exact_interval[name]
        # Prepare every eligible config once. Warm one pose per config; the
        # first and last pose differ to detect stale parameter binding early.
        for (name,work),sql in queries.items():
            if name not in valid:
                continue
            for mode in a.modes:
                cfg=(name,work,mode)
                state=dict(variant=name,workload=work,mode=mode,eligible=True,
                           prepare_ms=None,warmup_ok=False,expected_samples=a.rounds*len(poses),error=None)
                config_state[cfg]=state
                try:
                    if mode=='prepared':
                        stmt='f_b03_'+str(len(prepared))
                        t=time.perf_counter_ns()
                        with watchdog(con,a.timeout):
                            con.execute('PREPARE '+stmt+' AS '+sql)
                        state['prepare_ms']=(time.perf_counter_ns()-t)/1e6
                        prepared[cfg]=stmt
                    for p in (poses[0],poses[-1]):
                        rows,_=evaluate(cfg,p)
                        if normalize_result(rows,work,name)!=expects[name,work,p['pose_id']]:
                            raise AssertionError('Warmup output differs from direct validation')
                    state['warmup_ok']=True
                except Exception as exc:
                    state.update(eligible=False,error=repr(exc))
                    error('prepare/warmup',name,'',exc,workload=work,mode=mode)
        # Randomize order independently by round, not profiles or validation.
        rng=random.Random(a.seed)
        for round_id in range(1,a.rounds+1):
            jobs=[(cfg,p) for cfg,s in config_state.items() if s['eligible'] for p in poses]
            rng.shuffle(jobs)
            print(f'Round {round_id}/{a.rounds}: {len(jobs)} timed queries',flush=True)
            for ix,(cfg,p) in enumerate(jobs,1):
                state=config_state[cfg]
                if not state['eligible']:
                    continue
                name,work,mode=cfg; pid=p['pose_id']
                try:
                    rows,timing=evaluate(cfg,p)
                    observed=normalize_result(rows,work,name)
                    if observed!=expects[name,work,pid]:
                        raise AssertionError(f'Output changed: {observed} vs {expects[name,work,pid]}')
                    samples.append(dict(variant=name,workload=work,mode=mode,round=round_id,
                                        pose_id=pid,position=p.get('position',''),**timing,
                                        digest=json.dumps(observed),correct=True))
                except Exception as exc:
                    state.update(eligible=False,error=repr(exc))
                    error('timing',name,pid,exc,workload=work,mode=mode)
                if ix%100==0 or ix==len(jobs):
                    print(f'  {ix}/{len(jobs)} completed',flush=True)
                    csv_out(root/'samples.csv',samples)
        # Profile separate executions; no instrumentation contaminates timings.
        if not a.no_profiles:
            selected=[p for p in poses if p['pose_id'] in PROFILE_POSES] or poses[:3]
            print(f'Profiles: {len(selected)} poses per eligible config',flush=True)
            for cfg,state in config_state.items():
                if not state['eligible']:
                    continue
                name,work,mode=cfg
                for pj,p in enumerate(selected):
                    pid=p['pose_id']
                    path=(root/'profiles'/f'{name}__{work}__{mode}__{pj}.json').resolve()
                    rec=dict(variant=name,workload=work,mode=mode,pose_id=pid,
                             path=str(path.relative_to(root)),error=None)
                    try:
                        con.execute("SET enable_profiling='json'")
                        con.execute("SET profiling_mode='detailed'")
                        con.execute("SET profiling_output="+qstr(path))
                        path.unlink(missing_ok=True)
                        rows,_=evaluate(cfg,p)
                        if normalize_result(rows,work,name)!=expects[name,work,pid]:
                            rec['correct']=False
                            state.update(eligible=False,error='profile output mismatch')
                            raise AssertionError('Profile output differs from validation')
                        rec['correct']=True
                        if not path.exists():
                            raise RuntimeError('No profile JSON emitted')
                        obj=json.loads(read(path))
                        rec.update(normalized_profile(obj))
                        rec['plan_signature'],rec['filters']=plan_info(obj)
                        rec['operator_counts']=profile_ops(obj)
                    except Exception as exc:
                        rec['error']=repr(exc)
                        error('profile',name,pid,exc,workload=work,mode=mode)
                    finally:
                        try:
                            con.execute('PRAGMA disable_profiling')
                        except Exception:
                            pass
                    profiles.append(rec)
        print('Finished benchmark queries.',flush=True)
    except KeyboardInterrupt:
        aborted=True
        print('Interrupted; creating partial archive.',flush=True)
    except Exception as exc:
        aborted=True
        error('fatal','','',exc)
    finally:
        if con is not None:
            con.close()
        # Exclude EVERY sample of a config that ever failed, and incomplete
        # runs from ranked/paired summaries. Raw samples remain available.
        groups=defaultdict(list)
        for r in samples:
            groups[r['variant'],r['workload'],r['mode']].append(r)
        summaries=[]; positions=[]; pairs=[]; per_pose=[]
        valid_groups={}
        for cfg,state in config_state.items():
            rows=groups[cfg]
            state['actual_samples']=len(rows)
            complete=state['eligible'] and len(rows)==state['expected_samples']
            state['complete']=complete
            name,work,mode=cfg
            state['exact_spans']=statuses[name]['exact_spans']
            state['exact_intervals']=statuses[name]['exact_intervals']
            if not complete:
                continue
            valid_groups[cfg]=rows
            base=dict(variant=name,workload=work,mode=mode,intent=statuses[name]['intent'],
                      exact_spans=statuses[name]['exact_spans'],
                      exact_intervals=statuses[name]['exact_intervals'])
            summaries.append({**base,**stats([r['total_ms'] for r in rows])})
            for group_key,target,keyname in [('position',positions,'position'),('pose_id',per_pose,'pose_id')]:
                by=defaultdict(list)
                for r in rows:
                    by[r[group_key]].append(r['total_ms'])
                for key,vals in by.items():
                    target.append({**base,keyname:key,**stats(vals)})
        for cfg,rows in valid_groups.items():
            name,work,mode=cfg
            refcfg=(BASELINE,work,mode)
            if refcfg not in valid_groups:
                continue
            ref={(r['round'],r['pose_id']):r['total_ms'] for r in valid_groups[refcfg]}
            matched=[(r['total_ms'],ref[r['round'],r['pose_id']]) for r in rows]
            pairs.append(dict(variant=name,workload=work,mode=mode,
                              exact_spans=statuses[name]['exact_spans'],exact_intervals=statuses[name]['exact_intervals'],
                              pairs=len(matched),median_delta_ms=statistics.median(x-y for x,y in matched),
                              median_speedup=statistics.median(y/x for x,y in matched),
                              median_candidate_ms=statistics.median(x for x,y in matched),
                              median_baseline_ms=statistics.median(y for x,y in matched)))
        prof_summary=[]
        for cfg,state in config_state.items():
            rows=[r for r in profiles if (r['variant'],r['workload'],r['mode'])==cfg and not r['error']]
            if not rows:
                continue
            rec=dict(variant=cfg[0],workload=cfg[1],mode=cfg[2],n=len(rows),
                     complete=state.get('complete',False))
            for k in ('planner_us','binding_us','optimizer_us','physical_planner_us','physical_create_us','latency_us','cpu_us'):
                vals=[r[k] for r in rows if isinstance(r.get(k),(float,int))]
                rec[k+'_median']=statistics.median(vals) if vals else None
                rec[k+'_n']=len(vals)
            prof_summary.append(rec)
        csv_out(root/'validation.csv',validations)
        csv_out(root/'variant_status.csv',list(statuses.values()))
        csv_out(root/'config_status.csv',list(config_state.values()))
        csv_out(root/'samples.csv',samples)
        csv_out(root/'summary.csv',summaries)
        csv_out(root/'by_position.csv',positions)
        csv_out(root/'by_pose.csv',per_pose)
        csv_out(root/'paired_speedups.csv',pairs)
        csv_out(root/'profile_metrics.csv',profiles)
        csv_out(root/'profile_summary.csv',prof_summary)
        dump(root/'errors.json',errors)
        dump(root/'run_status.json',dict(aborted=aborted,validation_rows=len(validations),
                                        timing_rows=len(samples),complete_configs=len(valid_groups),
                                        profile_rows=len(profiles),errors=len(errors)))
        target=archive(root)
        print(f'\nResult ZIP: {target}\nComplete configs: {len(valid_groups)}; errors: {len(errors)}',flush=True)
    return 1 if aborted else 0


if __name__=='__main__':
    raise SystemExit(main())
