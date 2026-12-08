"""DoomDB B08b: fragment resolution benchmark (one standalone script).

Place next to wall_preview.py, then run in your normal DuckDB environment:
    python benchmark_fragment_resolution.py duck_doom_test.db
    python benchmark_fragment_resolution.py duck_doom_test.db --quick

Reads sql/renderer.sql, sql/wall_preview.sql, sql/renderer_helpers.sql.
No Pygame, WAD reimport, renderer edits or persistent benchmark tables.
Creates a timestamped results directory and a ZIP archive.
"""

import argparse
import csv
import hashlib
import json
import math
import platform
import random
import re
import shutil
import statistics
import sys
import traceback
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import duckdb

ROOT = Path(__file__).resolve().parent
ALGORITHMS = ("window", "packed_min", "struct_min", "arg_min")
PHASES = ("isolated", "full")
SCREENSHOT_POSE = (1104.4, -3323.2, 41.0, 84.0)
WIDTH, HEIGHT = 320, 168
FRAME_BYTES = WIDTH * HEIGHT * 3
SEED = 8082026

# Lukas's original depth / stable-ID fields. Surface priority is constant
# for wall-only input, and source priority is zero, so both bit fields are 0.
DEPTH_Q = "(GREATEST(0.0::DOUBLE, LEAST(depth, 131071.0))*4096)::BIGINT"
STABLE_Q = "LEAST(65535::BIGINT, GREATEST(0::BIGINT, stable_id::BIGINT + 32768))"

PACKED = f"""
, preview_ranked AS (
    SELECT y::BIGINT * rs.screen_w + x AS pix,
           (({DEPTH_Q}) << 34)
           | (({STABLE_Q}) << 14)
           | (light_index::BIGINT << 8)
           | palette_index::BIGINT AS winner_key
    FROM colored
    CROSS JOIN render_settings rs
)
, preview_resolved AS (
    SELECT (w.pix % rs.screen_w)::INT AS x,
           (w.pix // rs.screen_w)::INT AS y,
           ((w.winner_key >> 8) & 63)::INT AS light_index,
           (w.winner_key & 255)::INT AS palette_index
    FROM (
        SELECT pix, MIN(winner_key) AS winner_key
        FROM preview_ranked GROUP BY pix
    ) w
    CROSS JOIN render_settings rs
)
"""

STRUCT = """
, preview_resolved AS (
    SELECT x, y, winner.light_index AS light_index,
           winner.palette_index AS palette_index
    FROM (
        SELECT x, y, MIN(struct_pack(
            depth := depth,
            stable_id := stable_id,
            light_index := light_index,
            palette_index := palette_index
        )) AS winner
        FROM colored GROUP BY x, y
    ) w
)
"""

ARG = """
, preview_resolved AS (
    SELECT x, y, winner.light_index AS light_index,
           winner.palette_index AS palette_index
    FROM (
        SELECT x, y, ARG_MIN(
            struct_pack(light_index := light_index,
                        palette_index := palette_index),
            struct_pack(depth := depth, stable_id := stable_id,
                        light_index := light_index,
                        palette_index := palette_index)
        ) AS winner
        FROM colored GROUP BY x, y
    ) w
)
"""

# Independent ordering reference for the packed algorithm, without bit packing.
QUANTIZED_WINDOW = f"""
, preview_resolved AS (
    SELECT x, y, light_index, palette_index
    FROM colored
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY x, y
        ORDER BY {DEPTH_Q}, {STABLE_Q}, light_index, palette_index
    ) = 1
)
"""

ISOLATED_PREFIX = f"""
WITH colored AS (SELECT * FROM b08_fragments),
render_settings AS (SELECT {WIDTH} AS screen_w, {HEIGHT} AS screen_h)
"""

ROWS_TAIL = """
SELECT x, y, light_index, palette_index
FROM preview_resolved ORDER BY y, x
"""

# Avoid fetching tens of thousands of Python tuples inside the timed interval.
# Identical scalar checksum work is included in all isolated timings.
# Exact row equality is checked separately, outside the measured interval.
CHECKSUM_TAIL = """
SELECT COUNT(*), BIT_XOR(HASH(x::BIGINT, y::BIGINT,
                            light_index::BIGINT, palette_index::BIGINT))
FROM preview_resolved
"""


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf-8")


def csv_out(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def sql_sha(sql):
    return sha(sql.encode("utf-8"))


def prefix_at(source, stage):
    marker = f"-- @test-cut: {stage}"
    lines = source.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == marker]
    if len(hits) != 1:
        raise ValueError(f"Expected exactly one {marker!r}, found {len(hits)}")
    return "\n".join(lines[:hits[0]]) + "\n"


def make_variants(preview):
    # Only replace the top-level preview_resolved CTE. Keep the actual
    # preview's RGB lookup, screen-grid join and aggregation untouched.
    start = list(re.finditer(r"(?im)^\s*,\s*preview_resolved\s+AS\s*\(", preview))
    end = list(re.finditer(r"(?im)^\s*,\s*preview_colored\s+AS\s*\(", preview))
    if len(start) != 1 or len(end) != 1 or start[0].start() >= end[0].start():
        raise ValueError("Could not isolate preview_resolved in wall_preview.sql")
    a, b = start[0].start(), end[0].start()
    original = preview[a:b]
    if not re.search(r"(?i)ROW_NUMBER\s*\(", original):
        raise ValueError("Expected the existing ROW_NUMBER wall-preview baseline")
    variants = dict(window=original, packed_min=PACKED,
                    struct_min=STRUCT, arg_min=ARG)
    tails = {k: preview[:a] + v + "\n" + preview[b:]
             for k, v in variants.items()}
    tails["window"] = preview  # Exact original bytes, not a reconstruction.
    return variants, tails


def temp_helpers(source):
    # Our viewer may load persistent macros. Make only the benchmark's
    # in-memory copy temporary; do not edit the source or stored macros.
    sql, n = re.subn(
        r"(?im)^([ \t]*)CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?MACRO\b",
        r"\1CREATE OR REPLACE TEMP MACRO", source,
    )
    if n < 2:
        raise ValueError("Expected at least the two renderer lighting macros")
    return sql


def get_spawn(con, renderer, map_name, skill):
    row = con.execute("SELECT map_id FROM maps WHERE name = ?",
                      (map_name.upper(),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown map: {map_name}")
    map_id = int(row[0])
    player = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle
        FROM things WHERE map_id = ? AND type = 1
        ORDER BY id LIMIT 1
    """, (map_id,)).fetchone()
    if player is None:
        raise ValueError("No player spawn found")
    pid, x, y, angle = player
    world = (map_id, int(pid), skill)
    floor = con.execute(prefix_at(renderer, "player_sector") +
                        "SELECT floor_height FROM player_sector",
                        world + (float(x), float(y), 0.0, float(angle))).fetchone()
    if floor is None or floor[0] is None:
        raise ValueError("Could not resolve spawn floor")
    return world, (float(x), float(y), float(floor[0]) + 41.0, float(angle))


def make_poses(spawn, second, angles):
    poses = []
    for name, p in (("spawn", spawn), ("screenshot", second)):
        for i in range(angles):
            poses.append(dict(pose_id=f"{name}_{i:02d}", position=name,
                              x=p[0], y=p[1], z=p[2],
                              angle=(p[3] + i*360.0/angles) % 360.0))
    return poses


def pose_params(world, p):
    return world + tuple(p[k] for k in ("x", "y", "z", "angle"))


def load_fragments(con, prefix, params):
    # Materialization is outside both timed and profiled isolated queries.
    # The table belongs only to this connection.
    con.execute("CREATE OR REPLACE TEMP TABLE b08_fragments AS\n" + prefix +
                "SELECT x, y, depth, light_index, palette_index, stable_id FROM colored", params)


def fragment_stats(con):
    n, invalid = con.execute(f"""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE
            x IS NULL OR y IS NULL OR x < 0 OR x >= {WIDTH}
            OR y < 0 OR y >= {HEIGHT}
            OR depth IS NULL OR NOT isfinite(depth)
            OR stable_id IS NULL
            OR light_index IS NULL OR light_index NOT BETWEEN 0 AND 63
            OR palette_index IS NULL OR palette_index NOT BETWEEN 0 AND 255)
        FROM b08_fragments
    """).fetchone()
    if invalid:
        raise AssertionError(f"{invalid} fragments outside supported key domain")
    return n


def sorted_rows(con, sql):
    return con.execute(sql).fetchall()


def require_equal(actual, expected, label):
    if actual != expected:
        raise AssertionError(f"{label}: results differ")


def rows_to_frame(rows, palette):
    # Validation only, never included in the benchmark timing.
    frame = bytearray(FRAME_BYTES)
    for x, y, light, index in rows:
        off = (y*WIDTH+x)*3
        frame[off:off+3] = palette.get((light, index), b"\x00\x00\x00")
    return bytes(frame)


def pixel_diff(a, b):
    if len(a) != len(b) or len(a) % 3:
        raise AssertionError("Cannot compare different-sized RGB frames")
    return sum(a[i:i+3] != b[i:i+3] for i in range(0, len(a), 3))


def row_diff(a, b):
    da = {(x, y): (l, p) for x, y, l, p in a}
    db = {(x, y): (l, p) for x, y, l, p in b}
    if len(da) != len(a) or len(db) != len(b):
        raise AssertionError("Resolver returned duplicate pixels")
    return sum(da.get(k) != db.get(k) for k in da.keys() | db.keys())


def check_frame(frame, label):
    if not isinstance(frame, bytes) or len(frame) != FRAME_BYTES:
        raise AssertionError(f"{label}: invalid framebuffer type/size")


def synthetic_tests(con, variants, out):
    """Independent exact reference plus quantized reference and edge cases."""
    con.execute("""CREATE OR REPLACE TEMP TABLE b08_fragments (
        x BIGINT, y BIGINT, depth DOUBLE, light_index INT,
        palette_index UTINYINT, stable_id BIGINT)""")
    cases = {
        "empty": [],
        "edge_cases": [
            # Nearest wins even if its ID is greater.
            (0,0,9.,12,1,100), (0,0,4.,12,2,900),
            # ID, then light, then palette are tie-breaks.
            (1,0,4.,12,1,801), (1,0,4.,12,2,800),
            (2,0,4.,12,1,800), (2,0,4.,11,9,800),
            (3,0,4.,12,255,800), (3,0,4.,12,0,800),
            # Close but unequal depths collide after quantization.
            (4,0,40.00001,12,1,900), (4,0,40.00002,12,2,100),
            # Stable IDs outside the packed field saturate.
            (5,0,40.,12,255,32768), (5,0,40.,12,0,32769),
            (6,0,40.,12,255,-32770), (6,0,40.,12,0,-32769),
            # Depths beyond Lukas's upper limit saturate.
            (7,0,131072.,12,1,900), (7,0,131073.,12,2,100),
            # Lower depth clamp, plus both ends of screen indexing.
            (8,0,-1.,12,1,900), (8,0,0.,12,2,100),
            (319,167,131071.,32,255,32767),
            # Completely identical tuple duplicates are harmless.
            (0,1,1.,0,0,0), (0,1,1.,0,0,0),
        ],
    }
    rng = random.Random(SEED)
    for overdraw in (1, 2, 8, 32):
        rows = []
        for i in range(512):
            x, y = i % WIDTH, i // WIDTH
            for j in range(overdraw):
                rows.append((x, y, rng.randint(1,4096)/8.0,
                             rng.randrange(33), rng.randrange(256),
                             rng.randint(-32000,32000)))
        rng.shuffle(rows)
        cases[f"overdraw_{overdraw}"] = rows

    report = []
    for name, rows in cases.items():
        con.execute("DELETE FROM b08_fragments")
        if rows:
            con.executemany("INSERT INTO b08_fragments VALUES (?,?,?,?,?,?)", rows)
        fragment_stats(con)
        winners = {}
        for x, y, d, l, p, sid in rows:
            key = (d, sid, l, p)
            if (x,y) not in winners or key < winners[x,y]:
                winners[x,y] = key
        exact = [(x,y,key[2],key[3]) for (x,y),key in
                 sorted(winners.items(), key=lambda item:(item[0][1],item[0][0]))]
        quant = sorted_rows(con, ISOLATED_PREFIX + QUANTIZED_WINDOW + ROWS_TAIL)
        for algo in ALGORITHMS:
            actual = sorted_rows(con, ISOLATED_PREFIX + variants[algo] + ROWS_TAIL)
            require_equal(actual, quant if algo == "packed_min" else exact,
                          f"synthetic {name}/{algo}")
            differences = row_diff(actual, exact)
            if name == "edge_cases" and algo == "packed_min":
                require_equal(differences, 5, "expected quantization/clamp cases")
            report.append(dict(case=name, algorithm=algo, fragments=len(rows),
                               resolved=len(actual), differs_from_exact=differences,
                               matches_own_reference=True))
    dump(out / "synthetic_correctness.json", report)
    con.execute("DROP TABLE b08_fragments")
    print(f"Synthetic correctness: {len(report)} checks passed", flush=True)


def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    return s[lo]+(s[min(lo+1,len(s)-1)]-s[lo])*(i-lo)


def summarize(samples):
    result = []
    for phase in PHASES:
        base = [r["total_ms"] for r in samples if r["phase"]==phase and r["algorithm"]=="window"]
        for algo in ALGORITHMS:
            vals = [r["total_ms"] for r in samples if r["phase"]==phase and r["algorithm"]==algo]
            if not vals:
                continue
            med = statistics.median(vals)
            result.append(dict(phase=phase, algorithm=algo, samples=len(vals),
                               median_ms=med, mean_ms=statistics.mean(vals),
                               min_ms=min(vals), p95_ms=percentile(vals,.95),
                               p99_ms=percentile(vals,.99), max_ms=max(vals),
                               median_speedup_vs_window=statistics.median(base)/med if base and med else None,
                               above_35fps_budget_pct=100*sum(v>1000/35 for v in vals)/len(vals) if phase=="full" else None))
    return result


def profile_metrics(data):
    def get(group, key, fallback=None):
        obj = data.get(group, {})
        val = obj.get(key) if isinstance(obj, dict) else None
        return val if isinstance(val,(int,float)) else data.get(fallback) if fallback else None
    def ms(v):
        return v*1000 if isinstance(v,(int,float)) else None
    result = dict(
        latency_ms=ms(get("query","total_time","latency")),
        planner_ms=ms(get("planner","total_time","planner_time")),
        optimizer_ms=ms(get("optimizer","total_time","all_optimizers")),
        physical_planner_ms=ms(get("physical_planner","total_time","physical_planner")),
        operator_cpu_ms=ms(get("query","cpu_time","cpu_time")),
        intermediate_rows=get("query","total_intermediate_rows","cumulative_cardinality"),
        intermediate_bytes=get("query","total_intermediate_size_bytes"),
        scanned_rows=get("query","total_rows_scanned","cumulative_rows_scanned"),
        peak_buffer_bytes=get("system","peak_buffer_memory","system_peak_buffer_memory"),
        peak_temp_bytes=get("system","peak_temp_dir_size","system_peak_temp_dir_size"),
        bytes_spilled=get("system","total_bytes_spilled"),
    )
    parts = [result[k] for k in ("planner_ms","optimizer_ms","physical_planner_ms")]
    result["preparation_ms"] = sum(parts) if all(v is not None for v in parts) else None
    return result


def capture_profile(con, sql, params, expected, target):
    # JSON format must be selected BEFORE a .json output filename.
    # DuckDB 2.x already emits detailed metrics; older versions may accept
    # profiling_mode=detailed. Do not treat unavailable metrics as zero.
    try:
        con.execute("SET profiling_mode = 'detailed'")
    except duckdb.Error:
        pass
    try:
        con.execute("PRAGMA enable_profiling = 'json'")
        path = str(target.resolve()).replace("'", "''")
        con.execute(f"SET profiling_output = '{path}'")
        target.unlink(missing_ok=True)
        actual = con.execute(sql, params).fetchone()
        require_equal(actual, expected, f"profile {target.name}")
    finally:
        con.execute("PRAGMA disable_profiling")
    data = json.loads(target.read_text(encoding="utf-8"))
    q = data.get("query", {})
    observed = q.get("sql") if isinstance(q,dict) else None
    observed = observed or data.get("query_name")
    if observed and observed.strip().rstrip(";") != sql.strip().rstrip(";"):
        raise AssertionError(f"Profile does not contain expected SQL: {target.name}")
    return profile_metrics(data)


def run(args, out, samples, checks, profiles, profile_errors):
    renderer = (ROOT / "sql" / "renderer.sql").read_text(encoding="utf-8")
    preview = (ROOT / "sql" / "wall_preview.sql").read_text(encoding="utf-8")
    helpers = (ROOT / "sql" / "renderer_helpers.sql").read_text(encoding="utf-8")
    helper_sql = temp_helpers(helpers)
    prefix = prefix_at(renderer,"colored")
    variants, tails = make_variants(preview)
    full = {k: prefix + "\n" + tails[k] for k in ALGORITHMS}
    isolated = {k: ISOLATED_PREFIX + variants[k] + CHECKSUM_TAIL for k in ALGORITHMS}
    sql_dir = out / "sql"
    sql_dir.mkdir()
    for name, sql in (("renderer_source",renderer),("wall_preview_source",preview),
                      ("renderer_helpers_source",helpers),("renderer_helpers_used",helper_sql),
                      ("colored_prefix",prefix),("quantized_window",ISOLATED_PREFIX+QUANTIZED_WINDOW+ROWS_TAIL)):
        (sql_dir / f"{name}.sql").write_text(sql,encoding="utf-8")
    for algo in ALGORITHMS:
        (sql_dir / f"full_{algo}.sql").write_text(full[algo],encoding="utf-8")
        (sql_dir / f"isolated_{algo}.sql").write_text(isolated[algo],encoding="utf-8")
        (sql_dir / f"rows_{algo}.sql").write_text(ISOLATED_PREFIX+variants[algo]+ROWS_TAIL,encoding="utf-8")

    db = args.db.resolve()
    if not db.is_file():
        raise FileNotFoundError(db)
    # Writable connection for compatibility with the current viewer's setup;
    # only temporary macros/tables are created by this benchmark.
    con = duckdb.connect(str(db), config={"threads":"1"})
    try:
        con.execute("RESET disabled_optimizers")
        con.execute(helper_sql)
        world, spawn = get_spawn(con,renderer,args.map,args.skill)
        dims = con.execute(prefix + "SELECT screen_w, screen_h FROM render_settings",
                           world+spawn).fetchone()
        require_equal(dims,(WIDTH,HEIGHT),"screen dimensions")
        poses = make_poses(spawn,tuple(args.second_pose),args.angles)
        palette = {(l,p):rgb for l,p,rgb in con.execute("SELECT level,palette_index,rgb FROM colormap_rgb WHERE pal=0").fetchall()}
        if not palette or any(not isinstance(v,bytes) or len(v)!=3 for v in palette.values()):
            raise AssertionError("Invalid/missing base colormap RGB bytes")
        config = dict(experiment="B08b", db=str(db), db_size_bytes=db.stat().st_size,
                      duckdb_version=duckdb.__version__, python_version=sys.version,
                      platform=platform.platform(), world=world, poses=poses,
                      map=args.map, skill=args.skill, threads=con.execute("SELECT current_setting('threads')").fetchone()[0],
                      disabled_optimizers=con.execute("SELECT current_setting('disabled_optimizers')").fetchone()[0],
                      rounds=args.rounds, angles_per_position=args.angles, warmup_per_algorithm_per_phase=args.warmup,
                      seed=args.seed, width=WIDTH,height=HEIGHT, frame_bytes=FRAME_BYTES,
                      isolated_output="count plus bit_xor of typed row hashes; exact rows checked separately",
                      full_output="one RGB BLOB; exact equality checked outside timing",
                      connection="writable, temp macros and temp fragment table only",
                      sql_hashes={p.name:sql_sha(p.read_text(encoding="utf-8")) for p in sql_dir.glob("*.sql")},
                      expected_samples=2*4*len(poses)*args.rounds, profiles_enabled=not args.no_profiles)
        dump(out/"metadata.json",config)
        print(f"B08b: {len(poses)} poses, {args.rounds} rounds, {config['expected_samples']} measured executions",flush=True)
        synthetic_tests(con,variants,out)

        # All poses must pass correctness before timing. A packed-key
        # difference from the exact baseline is reported, not silently ignored.
        refs = {}
        nfrags = {}
        for i,p in enumerate(poses):
            pid = p["pose_id"]
            params = pose_params(world,p)
            load_fragments(con,prefix,params)
            nfrags[pid] = fragment_stats(con)
            baseline = sorted_rows(con,ISOLATED_PREFIX+variants["window"]+ROWS_TAIL)
            quant = sorted_rows(con,ISOLATED_PREFIX+QUANTIZED_WINDOW+ROWS_TAIL)
            base_frame = rows_to_frame(baseline,palette)
            for algo in ALGORITHMS:
                rows = sorted_rows(con,ISOLATED_PREFIX+variants[algo]+ROWS_TAIL)
                require_equal(rows,quant if algo=="packed_min" else baseline,f"real {pid}/{algo} resolved")
                expected_frame = rows_to_frame(rows,palette)
                frame = con.execute(full[algo],params).fetchone()[0]
                check_frame(frame,f"{pid}/{algo}")
                require_equal(frame,expected_frame,f"real {pid}/{algo} frame vs isolated pixels")
                checksum = con.execute(isolated[algo]).fetchone()
                require_equal(checksum[0],len(rows),f"{pid}/{algo} checksum count")
                refs[pid,algo] = (checksum,(frame,))
                checks.append(dict(pose_id=pid,algorithm=algo,fragments=nfrags[pid],
                                   resolved_pixels=len(rows),overdraw=nfrags[pid]-len(rows),
                                   different_resolved_pixels=row_diff(rows,baseline),
                                   different_rgb_pixels=pixel_diff(frame,base_frame),
                                   matches_own_reference=True, frame_sha256=sha(frame),
                                   baseline_frame_sha256=sha(base_frame),
                                   checksum=checksum[1]))
            if (i+1)%12==0 or i+1==len(poses):
                print(f"Validated {i+1}/{len(poses)} camera poses",flush=True)
        csv_out(out/"correctness.csv",checks)
        packed_diffs = [r for r in checks if r["algorithm"]=="packed_min" and r["different_resolved_pixels"]]
        print(f"Packed ordering differs from exact baseline at {len(packed_diffs)}/{len(poses)} poses",flush=True)

        def invoke(phase,algo,p):
            query = isolated[algo] if phase=="isolated" else full[algo]
            params = () if phase=="isolated" else pose_params(world,p)
            return con.execute(query,params).fetchone()

        # Same shuffled pose order for all algorithms, rotate variant order
        # deterministically per pose. Materialization and validation excluded.
        for phase_idx,phase in enumerate(PHASES):
            rng = random.Random(args.seed+phase_idx*10000)
            order = poses[:]
            rng.shuffle(order)
            for i in range(args.warmup):
                p = order[i%len(order)]
                if phase=="isolated":
                    load_fragments(con,prefix,pose_params(world,p))
                algos=list(ALGORITHMS); rng.shuffle(algos)
                for algo in algos:
                    require_equal(invoke(phase,algo,p),refs[p["pose_id"],algo][phase_idx],"warmup")
            for r in range(args.rounds):
                order=poses[:]; rng.shuffle(order)
                for i,p in enumerate(order):
                    pid=p["pose_id"]
                    if phase=="isolated":
                        load_fragments(con,prefix,pose_params(world,p))
                    algos=list(ALGORITHMS); rng.shuffle(algos)
                    for j,algo in enumerate(algos):
                        query=isolated[algo] if phase=="isolated" else full[algo]
                        params=() if phase=="isolated" else pose_params(world,p)
                        t=perf_counter_ns()
                        cur=con.execute(query,params)
                        mid=perf_counter_ns()
                        result=cur.fetchone()
                        end=perf_counter_ns()
                        require_equal(result,refs[pid,algo][phase_idx],f"timed {phase}/{pid}/{algo}")
                        samples.append(dict(phase=phase,algorithm=algo,round=r+1,pose_order=i+1,
                                            variant_order=j+1,**p,fragments=nfrags[pid],
                                            execute_ms=(mid-t)/1e6,fetch_ms=(end-mid)/1e6,total_ms=(end-t)/1e6))
                csv_out(out/"samples.csv",samples)
                print(f"{phase}: round {r+1}/{args.rounds} finished",flush=True)

        # Profile actual timed query forms at spawn and max-fragment pose.
        # If both coincide, use the busiest other pose.
        if not args.no_profiles:
            busy=max(poses[1:],key=lambda p:nfrags[p["pose_id"]])
            folder=out/"profiles";folder.mkdir()
            for phase_idx,phase in enumerate(PHASES):
                for label,p in (("spawn",poses[0]),("busy",busy)):
                    pid=p["pose_id"]
                    if phase=="isolated":
                        load_fragments(con,prefix,pose_params(world,p))
                    for algo in ALGORITHMS:
                        query=isolated[algo] if phase=="isolated" else full[algo]
                        params=() if phase=="isolated" else pose_params(world,p)
                        target=folder/f"{phase}_{algo}_{label}.json"
                        try:
                            metrics=capture_profile(con,query,params,refs[pid,algo][phase_idx],target)
                            profiles.append(dict(phase=phase,algorithm=algo,observation=label,
                                                 pose_id=pid,fragments=nfrags[pid],file=target.name,**metrics))
                        except Exception as exc:
                            profile_errors.append(dict(phase=phase,algorithm=algo,pose_id=pid,error=repr(exc)))
                            print(f"Profile error {target.name}: {exc}",flush=True)
        require_equal(len(samples),config["expected_samples"],"sample count")
    finally:
        con.close()


def main():
    ap=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db",type=Path,nargs="?",default=ROOT/"duck_doom_test.db")
    ap.add_argument("--map",default="E1M1")
    ap.add_argument("--skill",type=int,default=2)
    ap.add_argument("--second-pose",type=float,nargs=4,default=SCREENSHOT_POSE,metavar=("X","Y","Z","ANGLE"))
    ap.add_argument("--angles",type=int,default=36,help="angles per position")
    ap.add_argument("--rounds",type=int,default=3)
    ap.add_argument("--warmup",type=int,default=12,help="warmups per algorithm and phase")
    ap.add_argument("--seed",type=int,default=SEED)
    ap.add_argument("--no-profiles",action="store_true")
    ap.add_argument("--quick",action="store_true",help="smoke run: 4 angles per position, 1 round, 2 warmups")
    ap.add_argument("--output",type=Path,default=ROOT/"benchmarks")
    args=ap.parse_args()
    if args.quick:
        args.angles,args.rounds,args.warmup=4,1,2
    if args.angles<1 or args.rounds<1 or args.warmup<0 or not all(math.isfinite(v) for v in args.second_pose):
        ap.error("angles/rounds must be positive, warmup nonnegative, pose finite")
    if args.map.upper()!="E1M1" and tuple(args.second_pose)==SCREENSHOT_POSE:
        ap.error("Supply --second-pose for a map other than E1M1")
    out=args.output.resolve()/f"b08b_resolution_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
    out.mkdir(parents=True)
    shutil.copy2(Path(__file__),out/"benchmark_fragment_resolution.py")
    samples,checks,profiles,profile_errors=[],[],[],[]
    error=None
    try:
        run(args,out,samples,checks,profiles,profile_errors)
    except BaseException:
        error=traceback.format_exc()
        (out/"error.txt").write_text(error,encoding="utf-8")
        print(error,file=sys.stderr)
    finally:
        csv_out(out/"samples.csv",samples)
        csv_out(out/"correctness.csv",checks)
        csv_out(out/"profiles_summary.csv",profiles)
        dump(out/"profile_errors.json",profile_errors)
        summary=summarize(samples)
        csv_out(out/"summary.csv",summary)
        dump(out/"status.json",dict(completed=error is None,samples=len(samples),
                                     correctness_checks=len(checks),profiles=len(profiles),
                                     profile_errors=len(profile_errors),error=error))
        for row in summary:
            print(f"{row['phase']:8s} {row['algorithm']:12s} n={row['samples']:3d} "
                  f"median={row['median_ms']:8.3f} ms p95={row['p95_ms']:8.3f} ms "
                  f"p99={row['p99_ms']:8.3f} ms",flush=True)
        archive=shutil.make_archive(str(out),"zip",root_dir=out.parent,base_dir=out.name)
        print(f"Results: {out}\nArchive: {archive}",flush=True)
    return 1 if error is not None or profile_errors else 0


if __name__=="__main__":
    sys.exit(main())

