#!/usr/bin/env python3
"""P01: stock DuckDB prepared-plan diagnostics. In-memory data only."""
import argparse
import csv
import datetime as dt
import json
import platform
import random
import statistics
import sys
import time
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import duckdb

CASES = {
    "constant": ("SELECT 42::BIGINT", False),
    "parameter": ("SELECT $1::BIGINT + 1", True),
    "table_aggregate": ("SELECT sum(i) FROM a", False),
    "table_filter": ("SELECT count(*) FROM a WHERE i < $1::BIGINT", True),
    "table_join": (
        "SELECT count(*) FROM a JOIN b USING (i) WHERE a.i < $1::BIGINT",
        True,
    ),
}
VALUES = (1, 100, 9999, -1, 5000, 10001, 1)
MODES = ("direct_literal", "sql_prepared")


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str) + "\n")


def timed(con, sql):
    start = time.perf_counter_ns()
    rows = con.execute(sql).fetchall()
    return (time.perf_counter_ns() - start) / 1e6, rows


def sql_for(query, parameterized, mode, value):
    if mode == "direct_literal":
        return query.replace("$1", f"({value})") if parameterized else query
    return f"EXECUTE p({value}::BIGINT)" if parameterized else "EXECUTE p"


def expected(case, value):
    return {
        "constant": 42,
        "parameter": value + 1,
        "table_aggregate": 49_995_000,
        "table_filter": max(0, min(value, 10_000)),
        "table_join": (max(0, min(value, 10_000)) + 1) // 2,
    }[case]


def profile(con, sql, path):
    # Enable JSON before configuring its output extension. Capture bytes
    # immediately after the target, before any subsequent SQL can overwrite.
    capture = path.with_suffix(".capture.json").resolve()
    capture.unlink(missing_ok=True)
    error = None
    rows = None
    raw = None
    try:
        con.execute("SET enable_profiling = 'json'")
        con.execute("SET profiling_mode = 'detailed'")
        escaped = str(capture).replace("'", "''")
        con.execute(f"SET profiling_output = '{escaped}'")
        # A SET may itself produce output; do not mistake it for the target.
        capture.unlink(missing_ok=True)
        rows = con.execute(sql).fetchall()
        if capture.exists():
            raw = capture.read_bytes()
        else:
            error = "No profile file produced by target query"
    except Exception as exc:
        error = repr(exc)
    finally:
        try:
            con.execute("PRAGMA disable_profiling")
        except Exception as exc:
            error = (error or "") + "; disable profiling: " + repr(exc)
        capture.unlink(missing_ok=True)
    if raw is not None:
        path.write_bytes(raw)
        try:
            obj = json.loads(raw)
            return rows, {
                "file": path.name,
                "error": error,
                "reported_query": obj.get("query_name"),
                "top_level_scalars": {
                    k: v for k, v in obj.items()
                    if isinstance(v, (int, float, str, bool)) or v is None
                },
            }
        except Exception as exc:
            error = repr(exc)
    return rows, {"file": path.name if raw else None, "error": error}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--out-dir", type=Path, default=Path("benchmarks"))
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    root = args.out_dir / f"p01_{stamp}"
    root.mkdir(parents=True)
    profiles = root / "profiles"
    profiles.mkdir()
    rng = random.Random(20261210)
    samples, preparation, diagnostics, errors = [], [], [], []
    metadata = {
        "duckdb_python": duckdb.__version__,
        "duckdb_module": duckdb.__file__,
        "python": sys.version,
        "executable": sys.executable,
        "platform": platform.platform(),
        "rounds": args.rounds,
        "values": VALUES,
        "cases": CASES,
        "threads": 1,
        "note": "Synthetic in-memory workload; timings include Python fetch. "
                "Profile phase fields are diagnostic, not plan-cache counters.",
    }
    with duckdb.connect(":memory:") as con:
        metadata["pragma_version_columns"] = [
            d[0] for d in con.execute("PRAGMA version").description
        ]
        metadata["pragma_version"] = con.fetchall()
        metadata["settings"] = con.execute(
            "SELECT name, value FROM duckdb_settings() WHERE name IN " 
            "('threads','enable_optimizer','disabled_optimizers','perfect_ht_threshold',"
            "'memory_limit','profiling_mode','enable_profiling','preserve_insertion_order') ORDER BY name"
        ).fetchall()
    dump(root / "metadata.json", metadata)

    for optimizer in (True, False):
        for case, (query, parameterized) in CASES.items():
            label = f"{case}_{'on' if optimizer else 'off'}"
            print(label, flush=True)
            try:
                with duckdb.connect(":memory:") as con:
                    con.execute("SET threads=1")
                    con.execute("CREATE TABLE a AS SELECT i FROM range(10000) r(i)")
                    con.execute("CREATE TABLE b AS SELECT i FROM range(0,10000,2) r(i)")
                    con.execute(f"SET enable_optimizer={'true' if optimizer else 'false'}")
                    t, _ = timed(con, f"PREPARE p AS {query}")
                    preparation.append({"case": case, "optimizer": optimizer, "ms": t})
                    vals = VALUES if parameterized else (0,)
                    # First EXECUTE measured separately from warmed timing.
                    elapsed, rows = timed(con, sql_for(query, parameterized, "sql_prepared", vals[0]))
                    assert rows == [(expected(case, vals[0]),)], rows
                    preparation[-1]["first_execute_ms"] = elapsed
                    for value in vals:
                        for mode in MODES:
                            _, rows = timed(con, sql_for(query, parameterized, mode, value))
                            assert rows == [(expected(case, value),)], (label, mode, value, rows)
                    for round_id in range(args.rounds):
                        value = vals[round_id % len(vals)]
                        modes = list(MODES)
                        rng.shuffle(modes)
                        for mode in modes:
                            sql = sql_for(query, parameterized, mode, value)
                            elapsed, rows = timed(con, sql)
                            assert rows == [(expected(case, value),)], (label, mode, value, rows)
                            samples.append(dict(case=case, optimizer=optimizer, round=round_id,
                                                mode=mode, value=value, ms=elapsed))
                    # Repeat PREPARE: independent profiled first/steady EXECUTEs.
                    con.execute("DEALLOCATE p")
                    con.execute(f"PREPARE p AS {query}")
                    for j, value in enumerate(vals[:3] if parameterized else (0, 0, 0)):
                        for mode in MODES:
                            sql = sql_for(query, parameterized, mode, value)
                            rows, report = profile(con, sql, profiles / f"{label}_{mode}_{j}.json")
                            report.update(case=case, optimizer=optimizer, mode=mode,
                                          value=value, ordinal=j, sql=sql,
                                          result=rows, correct=rows == [(expected(case, value),)])
                            diagnostics.append(report)
                            if rows is not None:
                                assert report["correct"], report
            except Exception as exc:
                errors.append({"case": case, "optimizer": optimizer, "error": repr(exc)})
                print("ERROR:", repr(exc), flush=True)

    def write_csv(name, rows, fields):
        with (root / name).open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)

    write_csv("samples.csv", samples, ["case", "optimizer", "round", "mode", "value", "ms"])
    write_csv("preparation.csv", preparation, ["case", "optimizer", "ms", "first_execute_ms"])
    summary = []
    for case in CASES:
        for optimizer in (True, False):
            for mode in MODES:
                times = [r["ms"] for r in samples if
                         (r["case"], r["optimizer"], r["mode"]) == (case, optimizer, mode)]
                if times:
                    summary.append(dict(case=case, optimizer=optimizer, mode=mode,
                                        samples=len(times), median_ms=statistics.median(times),
                                        mean_ms=statistics.mean(times), max_ms=max(times)))
    write_csv("summary.csv", summary,
              ["case", "optimizer", "mode", "samples", "median_ms", "mean_ms", "max_ms"])
    dump(root / "diagnostics.json", diagnostics)
    dump(root / "errors.json", errors)
    metadata.update(actual_samples=len(samples), expected_samples=20 * args.rounds,
                    profile_attempts=len(diagnostics),
                    profile_errors=sum(bool(x.get("error")) for x in diagnostics),
                    case_errors=len(errors))
    dump(root / "metadata.json", metadata)
    (root / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
    archive = root.with_suffix(".zip")
    with ZipFile(archive, "w", ZIP_DEFLATED) as z:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                z.write(path, path.relative_to(root.parent))
    print(f"Archive: {archive.resolve()}")
    print(f"Samples: {len(samples)}/{20 * args.rounds}; errors: {len(errors)}; "
          f"profile errors: {metadata['profile_errors']}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())

