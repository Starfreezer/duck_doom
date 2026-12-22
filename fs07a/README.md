# DoomDB — F-S07a: sprite integration performance diagnosis

The preview went from approximately 30 FPS to 22 FPS after F-S06, or
33.3 to 45.5 ms/frame (+12.1 ms, approximately +36% frame time). These
are observed preview estimates, not controlled benchmark measurements.
We do not yet know how much is planning, execution, or preview overhead.

## Run

Extract this directory into your project (or any convenient directory).
Run from the project root, pointing at your already populated E1M1 test
database. Close preview/game/database writers before starting. Do not
rebuild the WAD database just for this benchmark.

    python fs07a/benchmark_sprite_integration.py --db duck_doom_test.db

Quick check first, if desired:

    python fs07a/benchmark_sprite_integration.py --db duck_doom_test.db --quick --threads 2 --rounds 1

If you extracted the files directly into the project root, omit fs07a/.
The default benchmark is substantial: 73 E1M1 camera poses, three
randomized repetitions, 3 thread counts (1, 2, 4), 2 execution modes,
3 SQL variants, 3 engine/layout combinations = 11,826 unprofiled
measurements, plus validation, profiling and diagnostic queries.
Expect many minutes or longer depending on machine, disk and engine.
A progress heartbeat writes the last worker log line every 20 seconds.

The script uses a temporary venv for each engine if needed, installs
pinned wheels, and removes those temporary environments afterwards. It
reuses the current interpreter if it already has reference version 2.0.1.
Use existing interpreters with e.g.:

    python fs07a/benchmark_sprite_integration.py --db duck_doom_test.db --python 2.0.1=/path/to/python --python 1.5.0=/path/to/python

If network access or version installation is unavailable, test the native
reference engine only:

    python fs07a/benchmark_sprite_integration.py --db duck_doom_test.db --native-only

Other options: --threads 1 2 4 8, --rounds 5, --no-profiles,
--no-cardinalities, --no-isolation, --worker-timeout 10800.
Reference engine must be able to read the supplied DB. The default assumes
our previous 2.0.1 native database; a newer unreadable storage format will
fail with a logged error, not silently use a different input.

The benchmark does not replace project renderer/setup/test files. It
uses a verified snapshot and private read-only copies; cross-version
runs use EXPORT DATABASE (Parquet) and IMPORT DATABASE into per-version
databases. Source checksum is verified again at the end. Temporary
files and exported DB data are not included in the results archive.
Leave adequate disk space for the export, snapshots and multiple copies.
All three setup SQL scripts run once per connection, outside timed frames.

The results are automatically zipped to
benchmarks/f_s07a_<timestamp>.zip (also on most failures or interruption).
Send us this ZIP rather than copying the console. Inspect run_status.json
and worker logs if anything fails.

## Experiment design

### Three exact frozen renderers

- static: last static-world checkpoint, no sprite CTEs.
- unused: F-S05c, all seven sprite CTEs present, but not referenced
  by the final framebuffer. The world SQL is identical to static.
- full: F-S06 (only difference vs unused is third UNION ALL branch).

The static-vs-unused comparison isolates unused SQL overhead.
Full-vs-unused isolates the effect of consuming sprites, including possible
global plan changes. Full-vs-static gives the entire integration cost.

The direct path executes SQL with bound parameters; prepared uses one
PREPARE per config and EXECUTE with changing poses. Preparation time is
reported separately. We cannot assume PREPARE implies actual plan reuse.
All timings include execute and fetchall of the single 53,760-byte frame;
validation, hashes, EXPLAIN, profiling and setup occur outside timed spans.
Variants share a connection per thread setting; actual runs are sequential,
with pose and config order randomized per round. Each config is warmed
through full validation first. This is warm-frame latency, not cold start
or game update performance.

Default storage/version matrix: 2.0.1 native, 2.0.1 rebuilt, 1.5.0
rebuilt. Compare the rebuilt versions to control for import/layout effects;
compare native and rebuilt 2.0.1 to estimate the layout effect.

### Correctness

A Python lexicographic depth/stable-ID/color resolver independently
combines world and sprite candidates at every pose on the reference engine.
This checks composition, not the correctness of independently generating
the wall/plane/sprite fragments. Each version/variant/frame must match its
own reference BLOB bit-for-bit. Static and unused must match one another;
full must match the sprite-composite reference. Invalid configurations
are excluded from eligible summary and paired speedups. Visible sprite
winners are counted separately from visually changed color pixels because
flat grayscale can hide a winning sprite.

### Diagnosing where the cost originates

- Three repeated detailed JSON profiles and physical EXPLAINs for three
  representative poses, per eligible configuration. Normalize phase
  measurements where supported, preserve missing metrics as missing,
  retain raw JSON and operator timings/cardinalities.
- Count rows in the seven sprite stages and nine world/combined stages.
  Track world/sprite fragment counts, overlap, winners, and changed pixels.
  COUNT queries have different plan shapes and are never timed as renderer.
- Separate direct t1 prefix profiles on the same three representative
  poses, three repeats, returning actual rows for each sprite stage:
  entities, viewspace, variants, projected, screen columns, spans, fragments.
  Prefix costs are cumulative but subtracting them is not exact per-CTE
  attribution: changing the terminal output changes the optimizer plan.
  Python row fetch overhead is recorded separately.
- Separate direct t1 diagnostic split: materialize current-pose sprite
  fragments into a temp table, then run static-world SQL plus those
  fragments in its final union. Compare to inline full and static output
  for that same pose. Record build time, frame time, sum and correctness.
  This changes the plan and uses fixed ordering; results are exploratory,
  not a production recommendation or clean causal timing subtraction.

## Files to examine first

- run_status.json / version_status.json / layout_status.csv
- summary.csv: median, mean, p95/p99, equivalent median FPS, 35 Hz budget
- paired_speedups.csv / paired_by_pose.csv: matched pose+round deltas
  (positive delta means candidate slower)
- profile_summary.csv: median optimizer, binding/planner, physical
  planner, latency and CPU metrics with sample counts
- reference_frames.csv: sprite candidates, unique sprite pixels,
  sprite winners, changed colors, SHA256s
- versions/<version>/<layout>/cardinalities.csv
- versions/<version>/<layout>/isolation.csv
- versions/<version>/<layout>/sprite_prefix_metrics.csv
- versions/<version>/<layout>/profile_operators.csv and raw profiles/
- setup_times.csv, storage reports, catalog comparison and errors.json
  in each layout folder

Do not sum overlapping phase totals or interpret summed parallel operator
CPU times as elapsed milliseconds. Stable plan shape is not proof of
plan reuse. Compare eligible matched samples, not average FPS alone.
This benchmark is deliberately stock-engine and diagnostic; no new
renderer optimizations are applied.

Static Python syntax, SQL checkpoint equivalence, cut markers and ZIP
integrity checked before delivery; no local SQL/tests/benchmark run.
