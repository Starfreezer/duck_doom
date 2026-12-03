"""DoomDB: investigate repeated planning of the existing wireframe query.
Place beside wireframe.py; run in the same environment as the viewer.
No persistent database writes, no Pygame window, no renderer file edits.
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
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import duckdb
from wireframe import get_spawn, load_wireframe_sql

PARAM = re.compile(r"\$(\d+)\b")
TYPES = ("INTEGER",) * 3 + ("DOUBLE",) * 4
TABLE = "doomdb_bench_frame_inputs"
UPDATE = f"UPDATE temp.main.{TABLE} SET x = ?, y = ?, z = ?, angle = ?"
MODES = ("numbered", "prepared_full", "prepared_typed", "direct_constant",
         "prepared_constant", "direct_table", "prepared_table")
CONSTANT = {"direct_constant", "prepared_constant"}
TABLE_MODES = {"direct_table", "prepared_table"}


def ms(start, end):
    return (end - start) / 1e6


def literals(params, typed=False):
    if len(params) != 7:
        raise ValueError("Expected seven inputs")
    result = []
    for i, value in enumerate(params):
        if i < 3:
            if type(value) is not int:
                raise ValueError("Expected integer map/player/skill")
            v = str(value)
        else:
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("Non-finite camera coordinate")
            v = repr(value)
        result.append(f"CAST({v} AS {TYPES[i]})" if typed else v)
    return result


def variants(sql, params):
    if {int(m.group(1)) for m in PARAM.finditer(sql)} != set(range(1, 8)):
        raise ValueError("Expected $1 through $7 in wireframe SQL")
    # The archived production query defines all seven parameters in its input CTEs.
    # Require the known marker and verify no later parameter references before rewriting.
    lines = sql.splitlines(keepends=True)
    markers = [i for i, line in enumerate(lines) if line.strip() == "-- @test-cut: inputs"]
    if len(markers) != 1:
        raise ValueError("Expected exactly one -- @test-cut: inputs marker")
    i = markers[0]
    prefix, suffix = "".join(lines[:i]), "".join(lines[i:])
    if PARAM.search(suffix) or not re.match(r"\s*WITH\s+RECURSIVE\s+render_context\s+AS\s*\(", prefix, re.I):
        raise ValueError("Unexpected renderer input structure; don't rewrite automatically")
    # For constants, replace only numbered inputs in their original expressions.
    # Keep all casts, CASE expressions and aliases.
    vals = literals(params, typed=True)
    constant = PARAM.sub(lambda m: vals[int(m.group(1)) - 1], prefix) + suffix
    # Replace the two input definitions explicitly rather than executing seven scalar
    # subqueries. All renderer CTEs after the marker remain byte-for-byte identical.
    table_prefix = f"""WITH RECURSIVE render_context AS (
    SELECT map_id::int AS map_id, player_thing_id::int AS player_thing_id,
           skill::int AS skill,
           CASE WHEN skill <= 1 THEN 1 WHEN skill = 2 THEN 2 ELSE 4 END AS skill_bit
    FROM temp.main.{TABLE}
), pos AS (
    SELECT x::float8 AS x, y::float8 AS y, z::float8 AS z, angle::float8 AS angle
    FROM temp.main.{TABLE}
)
"""
    return constant, table_prefix + suffix


def check_rows(actual, expected, label):
    if len(actual) != len(expected):
        raise AssertionError(f"{label}: row count {len(actual)} != {len(expected)}")
    for a, b in zip(actual, expected):
        if len(a) != len(b) or a[0] != b[0]:
            raise AssertionError(f"{label}: row identity differs: {a!r} vs {b!r}")
        for x, y in zip(a[1:], b[1:]):
            ok = x is y if x is None or y is None else (
                math.isfinite(x) and math.isfinite(y) and
                math.isclose(x, y, rel_tol=1e-10, abs_tol=1e-8))
            if not ok:
                raise AssertionError(f"{label}: geometry differs: {a!r} vs {b!r}")


def percentile(values, p):
    ordered = sorted(values)
    i = (len(ordered) - 1) * p
    lo = int(i)
    return ordered[lo] + (ordered[min(lo + 1, len(ordered) - 1)] - ordered[lo]) * (i - lo)


def write_csv(path, rows):
    if rows:
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


class Runner:
    def __init__(self, con, mode, sql, constant, table, initial):
        self.con, self.mode = con, mode
        self.sql = constant if mode in CONSTANT else table if mode in TABLE_MODES else sql
        self.prepare_ms = None
        self.setup_ms = None
        if mode in TABLE_MODES:
            start = perf_counter_ns()
            con.execute(f"""CREATE TEMP TABLE {TABLE} (
                map_id INTEGER NOT NULL, player_thing_id INTEGER NOT NULL,
                skill INTEGER NOT NULL, x DOUBLE NOT NULL, y DOUBLE NOT NULL,
                z DOUBLE NOT NULL, angle DOUBLE NOT NULL)""")
            con.execute(f"INSERT INTO temp.main.{TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)", initial)
            self.setup_ms = ms(start, perf_counter_ns())
        if mode.startswith("prepared_"):
            start = perf_counter_ns()
            con.execute("PREPARE bench_render AS " + self.sql).fetchall()
            self.prepare_ms = ms(start, perf_counter_ns())

    def update(self, params):
        if self.mode in TABLE_MODES:
            self.con.execute(UPDATE, params[3:]).fetchall()

    def render(self, params):
        if self.mode in ("prepared_full", "prepared_typed"):
            args = ", ".join(literals(params, typed=self.mode == "prepared_typed"))
            return self.con.execute(f"EXECUTE bench_render({args})")
        if self.mode.startswith("prepared_"):
            return self.con.execute("EXECUTE bench_render")
        if self.mode == "numbered":
            return self.con.execute(self.sql, params)
        return self.con.execute(self.sql)

    def run(self, params):
        start = perf_counter_ns()
        self.update(params)
        updated = perf_counter_ns()
        cursor = self.render(params)
        executed = perf_counter_ns()
        rows = cursor.fetchall()
        end = perf_counter_ns()
        return rows, dict(update_ms=ms(start, updated) if self.mode in TABLE_MODES else 0.0,
                          render_execute_ms=ms(updated, executed), fetch_ms=ms(executed, end),
                          render_ms=ms(updated, end), total_ms=ms(start, end))


def profile_series(runner, world, series, reference, out):
    """Profile actual SELECT / EXECUTE with one setup per series.
    Temp UPDATE happens before each capture; delete its profile before rendering.
    No profiling settings are changed between consecutive renderer executions.
    """
    con = runner.con
    target = out / f"{runner.mode}.capture.json"
    results, errors = [], {}
    try:
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        # Format FIRST (fix from previous benchmark).
        con.execute("SET enable_profiling = 'json'")
        escaped = str(target.resolve()).replace("'", "''")
        con.execute(f"SET profiling_output = '{escaped}'")
        for label, pose in series:
            name = f"{runner.mode}_{label}"
            try:
                params = world + pose
                runner.update(params)
                target.unlink(missing_ok=True)
                rows = runner.render(params).fetchall()
                check_rows(rows, reference[pose], f"profile {name}")
                if not target.is_file():
                    raise RuntimeError("No JSON profile produced for this execution")
                raw = target.read_bytes()
                data = json.loads(raw)
                (out / f"{name}.json").write_bytes(raw)
                metrics = profile_metrics(data)
                q = metrics.pop("profile_query")
                if q is not None and not str(q).lstrip().upper().startswith(("WITH", "SELECT", "EXECUTE")):
                    raise RuntimeError(f"Unexpected profiled SQL: {str(q)[:150]}")
                results.append(dict(method=runner.mode, observation=label, angle=pose[3],
                                    profile_sql_start=str(q)[:150] if q is not None else None, **metrics))
            except (duckdb.Error, OSError, ValueError, RuntimeError, AssertionError) as exc:
                errors[name] = str(exc)
    except (duckdb.Error, OSError) as exc:
        errors[f"{runner.mode}_setup"] = str(exc)
    finally:
        try:
            con.execute("PRAGMA disable_profiling")
        except duckdb.Error as exc:
            errors[f"{runner.mode}_disable"] = str(exc)
        for setting in ("profiling_output", "profiling_coverage", "profiling_mode"):
            try:
                con.execute(f"RESET {setting}")
            except duckdb.Error as exc:
                errors[f"{runner.mode}_reset_{setting}"] = str(exc)
        target.unlink(missing_ok=True)
    return results, errors


def profile_metrics(data):
    # DuckDB 2.x uses nested query/optimizer objects; older releases use flat keys.
    # Preserve missing metrics as None, not zero. Raw profiles are authoritative.
    query = data.get("query", {})
    optimizer = data.get("optimizer", {})
    planner = data.get("planner", {})
    physical = data.get("physical_planner", {})
    planner_nested = planner if isinstance(planner, dict) else {}
    physical_nested = physical if isinstance(physical, dict) else {}
    if not isinstance(query, dict):
        query = {}
    if not isinstance(optimizer, dict):
        optimizer = {}
    def first(*values):
        return next((v for v in values if isinstance(v, (int, float))), None)
    def millis(v):
        return None if v is None else v * 1000
    return {
        "profile_query": query.get("sql", data.get("query_name")),
        "latency_ms": millis(first(query.get("total_time"), data.get("latency"))),
        "planner_ms": millis(first(planner_nested.get("total_time"), query.get("planner_time"), planner, data.get("planner_time"))),
        "optimizer_ms": millis(first(optimizer.get("total_time"), query.get("optimizer_time"), data.get("all_optimizers"))),
        "physical_planner_ms": millis(first(physical_nested.get("total_time"), query.get("physical_planner_time"), physical)),
        "cpu_ms": millis(first(query.get("cpu_time"), data.get("cpu_time"))),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("db", type=Path)
    ap.add_argument("--map", default="E1M1")
    ap.add_argument("--skill", type=int, choices=range(5), default=2)
    ap.add_argument("--iterations", type=int, default=144, help="Measured frames per method/workload")
    ap.add_argument("--warmup", type=int, default=36)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261203)
    ap.add_argument("--output", type=Path)
    ap.add_argument("--no-profiles", action="store_true")
    args = ap.parse_args()
    if not args.db.is_file():
        ap.error(f"Database not found: {args.db}")
    if not (args.iterations >= args.rounds >= 1 and args.warmup >= 1):
        ap.error("Require iterations >= rounds >= 1 and warmup >= 1")
    out = args.output or Path("benchmarks") / datetime.now().strftime("replanning_%Y%m%d_%H%M%S_%f")
    out.mkdir(parents=True, exist_ok=False)
    sql = load_wireframe_sql()
    def connect():
        return duckdb.connect(str(args.db), read_only=True, config={"threads": "1"})
    with connect() as con:
        map_id, player_id, pose = get_spawn(con, args.map, args.skill)
        world = (int(map_id), int(player_id), args.skill)
        spawn = tuple(float(v) for v in pose)
        literals(world + spawn)
        x, y, z, angle = spawn
        poses = [(x, y, z, (angle + i * 10.0) % 360.0) for i in range(36)]
        reference = {p: con.execute(sql, world + p).fetchall() for p in dict.fromkeys([spawn, *poses])}
    if not reference[spawn]:
        raise RuntimeError("Empty spawn reference")
    # Choose a changed angle that actually changes the result if possible.
    changed = next((p for p in poses if reference[p] != reference[spawn]), poses[1])
    constant, table = variants(sql, world + spawn)
    for name, stmt in (("numbered", sql), ("constant", constant), ("table", table)):
        (out / f"{name}.sql").write_text(stmt, encoding="utf-8")
    order = poses[:]
    random.Random(args.seed).shuffle(order)
    workloads = {"fixed": [spawn] * (args.warmup + args.iterations),
                 "rotating": [order[i % len(order)] for i in range(args.warmup + args.iterations)]}
    metadata = dict(duckdb=duckdb.__version__, python=platform.python_version(), platform=platform.platform(),
                    logical_cpus=os.cpu_count(), db=str(args.db.resolve()), db_bytes=args.db.stat().st_size,
                    threads=1, map=args.map.upper(), world=world, spawn=spawn, changed=changed,
                    rotation_order=order, iterations=args.iterations, warmup=args.warmup, rounds=args.rounds,
                    seed=args.seed, sql_sha256=hashlib.sha256(sql.encode()).hexdigest(),
                    skipped={}, profile_errors={}, preparation={})
    def save_metadata():
        (out / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    save_metadata()
    print(f"DuckDB {duckdb.__version__} | one thread | {args.map.upper()} | {out}", flush=True)
    samples, summary, profiles = [], [], []
    with ExitStack() as stack:
        runners = {}
        for mode in MODES:
            con = stack.enter_context(connect())
            try:
                runner = Runner(con, mode, sql, constant, table, world + spawn)
                # Probe before timing, including a changed pose wherever supported.
                for p in ([spawn] if mode in CONSTANT else [spawn, changed, spawn]):
                    rows, _ = runner.run(world + p)
                    check_rows(rows, reference[p], f"probe {mode} {p}")
            except (duckdb.Error, AssertionError) as exc:
                metadata["skipped"][mode] = str(exc)
                save_metadata()
                if mode == "numbered":
                    raise
                print(f"SKIPPED {mode}: {exc}", flush=True)
                continue
            runners[mode] = runner
            metadata["preparation"][mode] = dict(prepare_ms=runner.prepare_ms, setup_ms=runner.setup_ms)
        configs = [(m, w) for m in runners for w in workloads if m not in CONSTANT or w == "fixed"]
        # Correctness-check all warmups. Each method sees exactly the same poses.
        for mode, workload in configs:
            for p in workloads[workload][:args.warmup]:
                rows, _ = runners[mode].run(world + p)
                check_rows(rows, reference[p], f"warmup {mode}/{workload}")
        rng = random.Random(args.seed)
        for r in range(args.rounds):
            sequence = configs[:]
            rng.shuffle(sequence)
            begin, end = r * args.iterations // args.rounds, (r + 1) * args.iterations // args.rounds
            for mode, workload in sequence:
                for i in range(begin, end):
                    p = workloads[workload][args.warmup + i]
                    rows, timings = runners[mode].run(world + p)
                    check_rows(rows, reference[p], f"{mode}/{workload}/{i}")
                    samples.append(dict(method=mode, workload=workload, round=r+1, frame=i,
                                        x=p[0], y=p[1], z=p[2], angle=p[3], segments=len(rows), **timings))
            write_csv(out / "samples.csv", samples)
            print(f"Round {r+1}/{args.rounds} complete", flush=True)
        for mode, workload in configs:
            group = [s for s in samples if (s['method'], s['workload']) == (mode, workload)]
            times = [s['total_ms'] for s in group]
            mean = statistics.mean(times)
            row = dict(method=mode, workload=workload, frames=len(times), mean_ms=mean,
                       median_ms=statistics.median(times), p95_ms=percentile(times,.95),
                       p99_ms=percentile(times,.99), max_ms=max(times), query_fps=1000/mean,
                       median_update_ms=statistics.median(s['update_ms'] for s in group),
                       median_render_ms=statistics.median(s['render_ms'] for s in group),
                       median_fetch_ms=statistics.median(s['fetch_ms'] for s in group),
                       prepare_ms=runners[mode].prepare_ms, setup_ms=runners[mode].setup_ms)
            summary.append(row)
            print(f"{mode:18} {workload:8} median {row['median_ms']:7.3f} ms  "
                  f"p95 {row['p95_ms']:7.3f}  update {row['median_update_ms']:6.3f}  "
                  f"render {row['median_render_ms']:7.3f}", flush=True)
        write_csv(out / "summary.csv", summary)
        save_metadata()
        if not args.no_profiles:
            for mode, runner in runners.items():
                # All profile calls occur outside measured samples. Warm the fixed pose
                # first, then repeat it, then change angle and repeat the new value.
                for _ in range(3):
                    rows, _ = runner.run(world + spawn)
                    check_rows(rows, reference[spawn], f"profile warmup {mode}")
                series = [("same_1", spawn), ("same_2", spawn)]
                if mode not in CONSTANT:
                    series += [("changed_1", changed), ("changed_2", changed)]
                result, errors = profile_series(runner, world, series, reference, out)
                profiles.extend(result)
                metadata["profile_errors"].update(errors)
                for name, error in errors.items():
                    print(f"Profile warning {name}: {error}", flush=True)
                write_csv(out / "profile_summary.csv", profiles)
                save_metadata()
    print(f"\nAll measured results matched the reference. Results saved to {out}")
    print("Total time includes temporary input update where applicable; profiling excludes it.")
    print("Missing profile metrics are blank, not zero. Profile settings can affect plan reuse.")


if __name__ == "__main__":
    main()

