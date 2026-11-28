
import argparse
import platform
import random
import re
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import duckdb

ROOT = Path(__file__).resolve().parent.parent
MARKER = "-- @test-cut: inputs"
PARAM = re.compile(r"\$(\d+)\b")
NAMES = ("map_id", "player_id", "skill", "camera_x", "camera_y", "camera_z", "camera_angle")
WORLD = (1, 42, 2)


def load_query(path):
    body = path.read_text(encoding="utf-8")
    if body.count(MARKER) != 1:
        raise ValueError(f"Expected exactly one {MARKER!r} in {path}")
    prefix = body.split(MARKER, 1)[0].rstrip()
    return prefix + "\nSELECT * FROM render_context CROSS JOIN pos;"


def literal(value):
    # Only internally generated finite int/float values are used here.
    # This is deliberately NOT a general-purpose SQL escaping function.
    return repr(value)


def make_inputs(count, seed):
    rng = random.Random(seed)
    # Binary-exact fractions also make result equality unambiguous.
    return [WORLD + (rng.randint(-24000, 24000) / 8,
                     rng.randint(-24000, 24000) / 8,
                     rng.randint(8, 1024) / 8,
                     rng.randint(0, 2879) / 8)
            for _ in range(count)]


def expected(params):
    m, p, skill, x, y, z, angle = params
    bit = (1, 1, 2, 4, 4)[skill]
    return [(m, p, skill, bit, x, y, z, angle)]


def verify(label, params, rows):
    want = expected(params)
    if rows != want:
        raise AssertionError(f"{label}: params={params!r}; got={rows!r}; expected={want!r}")


@dataclass
class Method:
    name: str
    run: Callable
    prepare_ms: float | None = None
    optional: bool = False


def build_methods(con, query):
    # Transform only the trusted, known input-CTE prefix for this benchmark.
    # All production SQL and all runtime bound parameters remain untouched.
    indices = [int(m.group(1)) - 1 for m in PARAM.finditer(query)]
    if set(indices) != set(range(7)):
        raise ValueError("The input stage must contain exactly parameter IDs $1 through $7")
    qmarks = PARAM.sub("?", query)
    named = PARAM.sub(lambda m: "$" + NAMES[int(m.group(1)) - 1], query)

    def fold(m):
        i = int(m.group(1))
        return literal(WORLD[i - 1]) if i <= 3 else f"${i - 3}"

    folded = PARAM.sub(fold, query)

    def execute(sql, params=None):
        if params is None:
            return con.execute(sql).fetchall()
        return con.execute(sql, params).fetchall()

    methods = [
        Method("Numbered $1..$7", lambda p: execute(query, p)),
        Method("Question marks ?", lambda p: execute(qmarks, tuple(p[i] for i in indices))),
        Method("Named $name", lambda p: execute(named, dict(zip(NAMES, p)))),
        Method("Inline all literals", lambda p: execute(PARAM.sub(
            lambda m: literal(p[int(m.group(1)) - 1]), query))),
        Method("Folded + direct bind", lambda p: execute(folded, p[3:])),
    ]
    skipped = []

    for name, sql, count, take, label in (
        ("bench_full", query, 7, lambda p: p, "PREPARE full"),
        ("bench_folded", folded, 4, lambda p: p[3:], "PREPARE folded"),
    ):
        start = time.perf_counter_ns()
        try:
            con.execute(f"PREPARE {name} AS {sql}").fetchall()
        except duckdb.Error as exc:
            skipped.append((label, str(exc)))
            continue
        prepare_ms = (time.perf_counter_ns() - start) / 1e6
        bound_sql = f"EXECUTE {name}({', '.join(['?'] * count)})"

        def run_bound(p, stmt=bound_sql, select=take):
            return execute(stmt, select(p))

        def run_literal(p, stmt_name=name, select=take):
            # Prepare the query once; format ONLY the short EXECUTE call.
            args = ", ".join(literal(value) for value in select(p))
            return execute(f"EXECUTE {stmt_name}({args})")

        methods.append(Method(label + " / bound", run_bound, prepare_ms, True))
        methods.append(Method(label + " / literals", run_literal, prepare_ms, True))

    return methods, skipped


def percentile(sorted_values, fraction):
    position = (len(sorted_values) - 1) * fraction
    lo = int(position)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (position - lo)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--renderer", type=Path, default=ROOT / "sql" / "renderer.sql")
    parser.add_argument("--iterations", type=int, default=5000, help="Measured executions per method")
    parser.add_argument("--warmup", type=int, default=100, help="Warmup executions per method")
    parser.add_argument("--rounds", type=int, default=5, help="Interleaved measurement blocks")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--seed", type=int, default=20261128)
    args = parser.parse_args()
    if not (args.iterations >= args.rounds >= 1 and args.warmup >= 1 and args.threads >= 1):
        parser.error("Require iterations >= rounds >= 1, warmup >= 1 and threads >= 1")

    query = load_query(args.renderer)
    inputs = make_inputs(args.warmup + args.iterations, args.seed)
    warmup = inputs[:args.warmup]
    measured = inputs[args.warmup:]

    print(f"DuckDB: {duckdb.__version__} | Python: {platform.python_version()}")
    print(f"Platform: {platform.platform()} | threads: {args.threads}")
    print(f"World (map, player, skill): {WORLD} | seed: {args.seed}")
    print(f"Warmup: {args.warmup} | measured/method: {args.iterations} | rounds: {args.rounds}")
    print(f"Renderer: {args.renderer}", flush=True)

    with duckdb.connect(":memory:", config={"threads": str(args.threads)}) as con:
        # Initialize Python binding/connection machinery before timing PREPARE.
        con.execute("SELECT $1::INTEGER", [1]).fetchall()
        methods, skipped = build_methods(con, query)
        active = []
        for method in methods:
            try:
                rows = method.run(warmup[0])
            except duckdb.Error as exc:
                if not method.optional:
                    raise
                skipped.append((method.name, str(exc)))
                continue
            verify(method.name, warmup[0], rows)
            active.append(method)

        # All active methods see the exact same warmup poses.
        for method in active:
            for p in warmup:
                verify(method.name, p, method.run(p))

        print("\nAll active methods passed warmup result checks.", flush=True)
        for name, reason in skipped:
            print(f"SKIPPED {name}: {reason}", flush=True)

        timings = {m.name: [] for m in active}
        # Rotate the method order each round to reduce systematic order bias.
        random.Random(args.seed).shuffle(active)
        for r in range(args.rounds):
            start = r * args.iterations // args.rounds
            stop = (r + 1) * args.iterations // args.rounds
            block = measured[start:stop]
            offset = r % len(active)
            for method in active[offset:] + active[:offset]:
                samples = timings[method.name]
                for p in block:
                    t0 = time.perf_counter_ns()
                    rows = method.run(p)
                    elapsed_us = (time.perf_counter_ns() - t0) / 1000
                    # The expected-result computation is outside the timer.
                    verify(method.name, p, rows)
                    samples.append(elapsed_us)
            print(f"Round {r + 1}/{args.rounds} complete", flush=True)

        baseline = statistics.median(timings["Numbered $1..$7"])
        print("\nEnd-to-end per execution: parameter packaging + execute + fetchall (microseconds)")
        print(f"{'Method':<32} {'Mean':>9} {'Median':>9} {'P95':>9} {'P99':>9} {'vs $1':>9} {'Prep ms':>9}")
        print("-" * 92)
        for method in sorted(active, key=lambda m: statistics.median(timings[m.name])):
            values = sorted(timings[method.name])
            median = statistics.median(values)
            prep = "-" if method.prepare_ms is None else f"{method.prepare_ms:.3f}"
            print(f"{method.name:<32} {statistics.mean(values):9.2f} {median:9.2f} "
                  f"{percentile(values, .95):9.2f} {percentile(values, .99):9.2f} "
                  f"{median / baseline:8.3f}x {prep:>9}")
        print("\nvs $1: median latency / numbered-parameter median (lower is better).")
        print("Prep ms: one SQL PREPARE, shared by its bound/literal EXECUTE variants;")
        print("         excludes one-time source transformations and measured frame calls.")
        print("Every warmup and measured result matched the expected row.")
        print("These timings describe input-query overhead, not complete renderer FPS.")


if __name__ == "__main__":
    main()

