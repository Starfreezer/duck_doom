"""Benchmark the existing DoomDB wireframe SQL (no Pygame window).
Place next to wireframe.py. Run with the same Python environment as the viewer.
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
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import duckdb
from wireframe import get_spawn, load_wireframe_sql

PARAM = re.compile(r"\$(\d+)\b")


def percentile(values, p):
    ordered = sorted(values)
    i = (len(ordered) - 1) * p
    lo = int(i)
    return ordered[lo] + (ordered[min(lo + 1, len(ordered) - 1)] - ordered[lo]) * (i - lo)


def fold_world(sql, world):
    # Replace only the known numbered input parameters, in one pass.
    if {int(m.group(1)) for m in PARAM.finditer(sql)} != set(range(1, 8)):
        raise ValueError("Expected wireframe parameters $1 through $7")
    return PARAM.sub(lambda m: str(int(world[int(m.group(1)) - 1]))
                     if int(m.group(1)) <= 3 else f"${int(m.group(1)) - 3}", sql)


def check_rows(actual, expected, label):
    # The wireframe tail orders by seg_id. Compare IDs and NULLs exactly.
    if len(actual) != len(expected):
        raise AssertionError(f"{label}: row count {len(actual)} != {len(expected)}")
    for a, b in zip(actual, expected):
        if len(a) != len(b) or a[0] != b[0]:
            raise AssertionError(f"{label}: row identity differs: {a!r} vs {b!r}")
        for x, y in zip(a[1:], b[1:]):
            ok = (x is y) if x is None or y is None else math.isclose(x, y, rel_tol=1e-10, abs_tol=1e-8)
            if not ok:
                raise AssertionError(f"{label}: geometry differs: {a!r} vs {b!r}")


def build_methods(con, sql, folded):
    # Prepared EXECUTE uses numeric literals, as in our earlier parameter test.
    # Only internally generated finite numbers are formatted into SQL.
    def direct(p):
        return con.execute(sql, p)

    def direct_folded(p):
        return con.execute(folded, p[3:])

    methods = {"numbered": direct, "folded": direct_folded}
    prep = {"numbered": None, "folded": None}
    skipped = {}
    for name, stmt, start in (("prepared_full", sql, 0), ("prepared_folded", folded, 3)):
        try:
            t = perf_counter_ns()
            con.execute(f"PREPARE {name} AS {stmt}").fetchall()
            prep[name] = (perf_counter_ns() - t) / 1e6
        except duckdb.Error as exc:
            skipped[name] = str(exc)
            continue

        def run(p, n=name, first=start):
            args = ", ".join(repr(v) for v in p[first:])
            return con.execute(f"EXECUTE {n}({args})")

        methods[name] = run
    return methods, prep, skipped


def write_csv(path, rows):
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def save_profiles(con, sql, params, base):
    # Profile outside measured samples. A failed optional profile is reported.
    errors = []
    try:
        rows = con.execute("EXPLAIN ANALYZE " + sql, params).fetchall()
        base.with_suffix(".txt").write_text("\n".join(str(r[-1]) for r in rows), encoding="utf-8")
    except duckdb.Error as exc:
        errors.append(f"EXPLAIN ANALYZE: {exc}")
    try:
        path = str(base.with_suffix(".json").resolve()).replace("'", "''")
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET enable_profiling = 'json'")
        con.execute(f"SET profiling_output = '{path}'")
        con.execute(sql, params).fetchall()
    except duckdb.Error as exc:
        errors.append(f"JSON profiling: {exc}")
    finally:
        # Do not let profiling leak into later executions.
        try:
            con.execute("PRAGMA disable_profiling")
        except duckdb.Error as exc:
            errors.append(f"Disable profiling: {exc}")
        for setting in ("profiling_mode", "profiling_output"):
            try:
                con.execute(f"RESET {setting}")
            except duckdb.Error as exc:
                errors.append(f"Reset {setting}: {exc}")
    if not base.with_suffix(".json").is_file():
        errors.append("JSON profile file not produced")
    return errors


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("db", type=Path)
    ap.add_argument("--map", default="E1M1")
    ap.add_argument("--skill", type=int, choices=range(5), default=2)
    ap.add_argument("--threads", nargs="+", type=int, default=[1, 2, 4, 8])
    ap.add_argument("--iterations", type=int, default=240, help="Measured frames per method/workload/thread count")
    ap.add_argument("--warmup", type=int, default=36)
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--seed", type=int, default=20261203)
    ap.add_argument("--output", type=Path, default=None)
    ap.add_argument("--no-profiles", action="store_true")
    args = ap.parse_args()
    if not args.db.is_file():
        ap.error(f"Database not found: {args.db}")
    if not (args.iterations >= args.rounds >= 1 and args.warmup >= 1 and min(args.threads) >= 1):
        ap.error("Require iterations >= rounds >= 1, warmup >= 1, threads >= 1")
    if len(set(args.threads)) != len(args.threads):
        ap.error("Thread counts must be unique")
    out = args.output or Path("benchmarks") / datetime.now().strftime("wireframe_%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True, exist_ok=False)
    sql = load_wireframe_sql()
    (out / "wireframe.sql").write_text(sql, encoding="utf-8")
    with duckdb.connect(str(args.db), read_only=True, config={"threads": "1"}) as con:
        map_id, player_id, spawn = get_spawn(con, args.map, args.skill)
        world = (int(map_id), int(player_id), args.skill)
        spawn = tuple(float(v) for v in spawn)
        if not all(math.isfinite(v) for v in spawn):
            raise ValueError("Non-finite spawn pose")
        x, y, z, angle = spawn
        poses = [(x, y, z, (angle + i * 10.0) % 360.0) for i in range(36)]
        # Keep the actual spawn pose too (angle normalization is not assumed).
        reference = {p: con.execute(sql, world + p).fetchall() for p in dict.fromkeys([spawn, *poses])}
    if not reference[spawn] or not any(reference.values()):
        raise RuntimeError("Empty spawn wireframe; check database and renderer before benchmarking")
    folded = fold_world(sql, world)
    (out / "wireframe_folded.sql").write_text(folded, encoding="utf-8")
    busy = max(poses, key=lambda p: len(reference[p]))
    rng = random.Random(args.seed)
    # Cycle through the same shuffled rotation sequence for every configuration.
    order = poses[:]
    rng.shuffle(order)
    workloads = {"fixed": [spawn] * (args.warmup + args.iterations),
                 "rotating": [order[i % len(order)] for i in range(args.warmup + args.iterations)]}
    metadata = {"duckdb": duckdb.__version__, "python": platform.python_version(),
                "platform": platform.platform(), "cpu": platform.processor(), "logical_cpus": os.cpu_count(),
                "db": str(args.db.resolve()), "db_bytes": args.db.stat().st_size,
                "map": args.map.upper(), "world": world, "spawn": spawn, "busy_pose": busy,
                "sql_sha256": hashlib.sha256(sql.encode()).hexdigest(), "threads": args.threads,
                "iterations": args.iterations, "warmup": args.warmup, "rounds": args.rounds,
                "seed": args.seed, "rotation_order": order, "skipped": {}, "profile_errors": {}}
    print(f"DuckDB {duckdb.__version__} | Python {platform.python_version()} | {os.cpu_count()} logical CPUs", flush=True)
    print(f"Map: {args.map.upper()} | world={world} | spawn={spawn} | threads={args.threads}", flush=True)
    print(f"\nOutput: {out}\nReference segments: spawn={len(reference[spawn])}, busiest rotation={len(reference[busy])}", flush=True)
    samples, summary = [], []
    for threads in args.threads:
        with duckdb.connect(str(args.db), read_only=True, config={"threads": str(threads)}) as con:
            con.execute("SELECT 1").fetchall()
            methods, prep, skipped = build_methods(con, sql, folded)
            # Probe every method before timing. Only optional PREPARE failures are skipped.
            for name in list(methods):
                try:
                    rows = methods[name](world + spawn).fetchall()
                except duckdb.Error as exc:
                    if not name.startswith("prepared_"):
                        raise
                    skipped[name] = str(exc)
                    del methods[name]
                    continue
                check_rows(rows, reference[spawn], name)
            metadata["skipped"][str(threads)] = skipped
            for name, reason in skipped.items():
                print(f"SKIPPED {threads} threads {name}: {reason}", flush=True)
            configs = [(name, workload) for name in methods for workload in workloads]
            for name, workload in configs:
                for pose in workloads[workload][:args.warmup]:
                    check_rows(methods[name](world + pose).fetchall(), reference[pose], name)
            random.Random(args.seed).shuffle(configs)
            for r in range(args.rounds):
                start = r * args.iterations // args.rounds
                end = (r + 1) * args.iterations // args.rounds
                offset = r % len(configs)
                for name, workload in configs[offset:] + configs[:offset]:
                    for i in range(start, end):
                        pose = workloads[workload][args.warmup + i]
                        t0 = perf_counter_ns()
                        cursor = methods[name](world + pose)
                        t1 = perf_counter_ns()
                        rows = cursor.fetchall()
                        t2 = perf_counter_ns()
                        check_rows(rows, reference[pose], f"{threads}/{name}/{workload}/{i}")
                        samples.append(dict(threads=threads, method=name, workload=workload, frame=i,
                                            x=pose[0], y=pose[1], z=pose[2], angle=pose[3], segments=len(rows),
                                            execute_ms=(t1-t0)/1e6, fetch_ms=(t2-t1)/1e6, total_ms=(t2-t0)/1e6))
                print(f"{threads} threads: round {r+1}/{args.rounds} complete", flush=True)
            for name, workload in sorted(configs):
                group = [s for s in samples if (s['threads'], s['method'], s['workload']) == (threads, name, workload)]
                times = [s['total_ms'] for s in group]
                mean = statistics.mean(times)
                row = dict(threads=threads, method=name, workload=workload, frames=len(times),
                           mean_ms=mean, median_ms=statistics.median(times), p95_ms=percentile(times,.95),
                           p99_ms=percentile(times,.99), max_ms=max(times), query_fps=1000/mean,
                           over_35fps_budget_pct=100*sum(t>1000/35 for t in times)/len(times),
                           median_execute_ms=statistics.median(s['execute_ms'] for s in group),
                           median_fetch_ms=statistics.median(s['fetch_ms'] for s in group),
                           mean_segments=statistics.mean(s['segments'] for s in group), prepare_ms=prep[name])
                summary.append(row)
                print(f"{threads:2} {name:17} {workload:8} median {row['median_ms']:7.3f} ms  "
                      f"p95 {row['p95_ms']:7.3f}  p99 {row['p99_ms']:7.3f}  query FPS {row['query_fps']:6.1f}", flush=True)
            write_csv(out / "samples.csv", samples)
            write_csv(out / "summary.csv", summary)
            if not args.no_profiles:
                for workload, pose in (("fixed", spawn), ("busy_rotation", busy)):
                    for name, stmt, params in (("numbered", sql, world+pose), ("folded", folded, pose)):
                        label = f"t{threads}_{name}_{workload}"
                        errors = save_profiles(con, stmt, params, out / label)
                        if errors:
                            metadata['profile_errors'][label] = errors
                            print(f"Profile warning {label}: {errors}", flush=True)
            (out / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"\nAll measured results matched the reference. Results saved to {out}")
    print("Query FPS excludes drawing, input, gameplay and correctness checks. Execute time is not planning-only time.")


if __name__ == "__main__":
    main()

