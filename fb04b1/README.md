# DoomDB F-B04b.1 — exact depth resolution

## Run
Extract this ZIP to a new benchmark directory. Do not overwrite the project
renderer. Stop the game and close all database writers before running from the
project root:

    python /path/to/fb04b1/benchmark_depth_resolution.py --db duck_doom_test.db

A short optional check (same matrix, only five poses and one timed round):

    python /path/to/fb04b1/benchmark_depth_resolution.py --db duck_doom_test.db --quick --rounds 1

Use the full run for conclusions. The default may take 20–40 minutes or longer
depending on hardware, database size and variants; progress appears regularly
and worker logs are retained. Ensure adequate free disk space for export,
rebuilt databases and private read-only connection copies (up to 14 copies
per rebuilt version, removed after each layout). No changes to the source
database or installed DuckDB; wheels are installed into temporary venvs.
An existing pinned interpreter can be passed via --python VERSION=PATH.
See --help for additional options. The result ZIP is written to benchmarks/
automatically; send that ZIP back.

## What changes?
Only the resolved_pixels CTE changes. Frozen world CTEs, pixel_id, colors,
serialization, camera parameters and output resolution are identical.
All variants must preserve the lexicographic winner (depth, stable_id, color).
No depth quantization or approximated visibility is permitted.

| Variant | Mechanism |
| --- | --- |
| struct_argmin | Current control: ARG_MIN(color, STRUCT(depth, stable_id, color)) |
| packed_tail_argmin | Combine stable_id and color in a BIGINT, keep DOUBLE depth exact |
| struct_min | MIN of the full lexicographic struct, extract color |
| packed_tail_min | MIN of depth and packed tail; extract low byte |
| sortkey_argmin | DuckDB's create_sort_key encodes the ordered tuple |
| ordered_argmin | ARG_MIN with explicit ordering for deterministic ties |
| distinct_on | DISTINCT ON pixel_id with explicit winner ordering |
| window_rank | ROW_NUMBER with PARTITION BY pixel_id |
| min_depth_join | First MIN(depth); join exact ties and resolve remaining fields |
| two_stage | Resolve wall and plane streams separately, then merge exact winners |

Packed tail is lossless for nonnegative stable IDs below 2^55, with 8-bit
colors. That bound holds for the frozen renderer. All use exact DOUBLE depth.

## Matrix
- DuckDB 2.0.1 native baseline at threshold 12; 2.0.1 and 1.5.0 rebuilt
  from the same full schema/data (compare versions on the rebuilt layout).
- Threads 1 and 2, both direct and prepared. Optimizer enabled.
- Current resolver: perfect_ht_threshold 0, 12, 14, 16, 17, 18, 20.
  Other resolvers: 12 and 18. Increasing the threshold is a hypothesis,
  not a guarantee of choosing PERFECT_HASH_GROUP_BY.
- 73 fixed E1M1 poses, identical to F-B04a, three shuffled timing rounds.
- 204 configurations, 14,892 initial validations, 44,676 timed frames,
  up to 612 separate profiles and EXPLAIN plans. Reference adds 73 frames.
- All rendered bytes checked against fresh native 2.0.1 reference frames.
  Six adversarial exact resolver tests per variant/threshold/layout cover
  exact ties, adjacent doubles, duplicates, opaque black, large stable IDs,
  zero and maximal pixel IDs, and missing streams.
- Each thread/threshold setting uses its own private read-only database copy
  and persistent connection. Variants with identical settings share that
  connection and are run sequentially with randomized config/pose order.
  Warm-cache timing; execute plus fetchall, excluding prepare, verification,
  profile collection, setup, import, and all UI/gameplay. Versions/layouts
  are sequential blocks, not interleaved. This is query throughput, not FPS
  measured in the game loop.

## Output
- summary.csv: median, mean, p95/p99, equivalent median FPS, 35 FPS budget
  misses; all poses and each position group. Lower mean matters as much as
  median; the pose mix is not a measured distribution of gameplay.
- paired_speedups.csv: matched pose/round comparisons overall and by
  position; mean/median delta, aggregate time ratio, number of wins.
- by_pose.csv: per-pose distributions and budget misses.
- candidate_operator_rows.csv: broad filter of aggregation, sort and
  window operators from profiles (not an automatic identification of the
  depth resolver). Inspect raw profile/EXPLAIN and aggregate expressions
  to identify the actual final resolver and check HASH_GROUP_BY versus
  PERFECT_HASH_GROUP_BY. Operator times are reported CPU/operator metrics,
  not necessarily wall-clock contributions.
- profile_summary.csv: engine phase medians; missing metrics remain blank.
- Per-version/layout raw samples, adversarial results, byte validation,
  config status, detailed profiles, full flattened operators and errors.
- run_status.json, version_status.json, layout_status.csv show completeness.
  Invalid or incomplete configs are excluded from valid timing summaries;
  profile-only diagnostics remain explicit. No claim of plan reuse.
- Exact SQL, benchmark code, source catalog, pose list and reference hashes.
  No source DB, venv, exported data or reference frame bytes in ZIP.

This is F-B04b.1 only: it isolates resolution, not early occlusion. The
next benchmark (F-B04b.2) will compare early rejection strategies after
selecting the fastest correct resolver. Overdraw is an opportunity, not
guaranteed savings.
