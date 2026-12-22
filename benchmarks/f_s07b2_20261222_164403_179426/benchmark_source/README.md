# DoomDB — F-S07b2: sprite precomputation and physical representation

This is a benchmark, not a renderer upgrade. It uses the frozen F-S06 full
renderer and F-S07b1 independent Python reference (included). Do not replace
your project renderer, setup SQL, or tests with the snapshot files.

## Start here

Extract into the project directory (keeping the fs07b2 folder). Close
preview/game/DB writers. Use the already populated database; no WAD reload.

    python fs07b2/benchmark_sprite_precomputation.py --db duck_doom_test.db --quick --native-only

This is a small integration smoke sweep, not the measurements to use for a
conclusion. It uses five real poses, height step 4, cap 1, six representations,
one thread configuration, two layouts and default row groups. Some
representations can still exceed the bound; the skip is reported.

Then:

    python fs07b2/benchmark_sprite_precomputation.py --db duck_doom_test.db

The default is large: **896** representation/quantization/cap candidates per
engine, plus selected layout and full-frame measurements. Capacity skips are
expected. Allow substantial time and free disk space. Progress at every timed
case and heartbeat from the parent every 20 seconds. Exact duration is not
known and depends heavily on your machine, data, capacity skips and candidates.

Optional full factorial (can take days or longer):

    python fs07b2/benchmark_sprite_precomputation.py --db duck_doom_test.db --exhaustive

This takes all capacity-feasible candidates through every layout/method/row
group and every successful layout into the complete frame timing matrix.
Do not start this until quick mode works. The normal staged sweep is already
substantial and retains best candidates per representation/phase, policy,
step and cap. It does NOT claim to exhaustively time all combinations on all
poses by default.

### Useful options

- `--max-rows 100000000 --max-keys 4000000`: raise per-materialization conservative
  capacity limits (default 20 million raw rows, two million possible keys).
  This does not guarantee a build fits available disk or memory.
- `--memory-limit 8GB --build-threads 4`: adjust memory and construction threads.
  Default 4GB, 4 build threads; DuckDB can spill to its scratch storage.
- `--policies global height extent adaptive --steps 1 2 4 8 --caps 1 2 4 8`:
  restrict the candidate matrix if desired. All listed values are defaults.
- `--threads 2 1 4 --rounds 3`: timing settings. First thread count screens
  candidates, all counts used in final cases. Direct and prepared execution.
- `--row-groups 0 16384`: default persistent row group size vs 16K rows;
  zero means engine default. If an engine doesn't support attach row-group
  configuration, explicit error, not silent substitution.
- `--native-only`: use only your installed DuckDB on a native private copy,
  no network or virtual environments.
- By default use installed DuckDB (expected 2.0.1) and 1.5.0. Both engines use
  EXPORT/IMPORT rebuilt private databases to control construction layout;
  native-only uses a copy without import. This prevents attributing native
  versus rebuilt storage effects to version alone. Override versions with
  `--versions 1.5.0` or use `--python 1.5.0=/path/to/python`. Automatic version
  setup uses temporary venvs and pinned binary wheels, no change to the project.
- `--no-profiles`: skip EXPLAIN, profiling and isolated fragment queries.
- `--poses custom_poses.json`: use additional real workloads; same pose
  schema as flat_poses.json.
- Resume after an interruption with identical arguments and
  `--resume benchmarks/f_s07b2_<timestamp>` (the **directory**, not ZIP).
  Source DB hash, code hashes, pose hash and experiment options must match.
  Completed cases, including skips/failures, are retained; unfinished cases
  rebuild their private lookup. To retry a failed configuration after a fix
  or raise limits, use a fresh run (do not mix changed conditions).
- `--worker-timeout 259200`: default 72h per version worker; increase if needed.

Results ZIP is produced automatically, including on ordinary interruption
or failure. Send that archive. The script never writes your real database.
It verifies source file hashes and refuses an active source WAL. Temporary
DBs, lookup tables, exports and venvs are removed after the run. Only
diagnostics and SQL/script snapshots go into the ZIP. A hard machine crash
will not run cleanup; the completed-case JSONL remains in the output folder.

## What gets precomputed

Use all metadata variants accessible through sprite_rotation_lookup, not
just sprite rotations seen at the five screening poses. Source opacity is
derived from the existing vertical run table. No original sprite art or DB
is distributed in this package.

Calculate exact camera-space depth and world-anchor position first. Scale
quantization uses the F-S07b1 policies: global extent, per-sprite height,
per-sprite extent, adaptive height. Adaptive bins include all applicable
step tiers (a conservative superset of possible queries). Intervals 1/2/4/8
are geometric pixel intervals, not guaranteed maximum silhouette errors.

- Scale cap 1/2/4/8: exact scale above the cap OR zero nearest bin means use
  existing run-based scaling, with the selected anchor precision.
- Two continuous representations (flat floating-point rectangles and grouped
  lists). One record per source vertical run, storing scaled horizontal and
  vertical boundaries relative to the anchor; exact fractional positioning.
  Source indices retained for inverse-sampling correction.
- Twelve finite representations: flat integer runs, flat individual pixels,
  grouped integer runs, grouped pixels; each whole, half, quarter-pixel
  anchors (1/4/16 phase combinations per scale).
- Exact scale and depth are never confused. Depth, tie priority, color,
  sector light and world geometry are unchanged by every policy.
- Grouped representations use list-of-struct records with UNNEST; not BLOBs
  or compressed bit masks (separate future representations if warranted).

**Important precision correction:** the actual current renderer samples
integer screen coordinates with floor/ceil edge clamping, not pixel centers.
Preserve that rule. Finite phase lookup is generated in lookup-local
coordinates, translated by integer anchors and clipped afterward. The Python
reference calculates independent inverse samples in those same local
coordinates. This avoids treating floating-point translation non-associativity
as a failed implementation. Continuous runs instead use direct projected
coordinates and inverse-boundary correction. Both are compared with the
original exact renderer. The finite phase result is not claimed to be
identical to a differently ordered floating-point rasterization.

## Physical layout

Tables are materialized in a separate attached persistent database; each
layout is checkpointed and removed before another is built. Report actual
DB file bytes (includes allocation/catalog overhead, not just payload).
A raw temporary table serves as the source for layout construction, so
raw construction and persistent layout time are measured independently.

Store component key columns plus a collision-free numeric key for these
tested bounds. Sort sprite-first, scale-bin-first, composite-key-first,
or deterministic hash order (a reproducible deliberately poor locality
control, not naturally unsorted ingestion). Sprite-first and numeric-key
order are equivalent by construction; useful control for column key
vs integer key, not independent spatial orderings.

Retrieval: numeric equality join, component equality join, explicit
semijoin-filtered scan + numeric join, numeric join after ART index
creation. Indexed does not guarantee DuckDB actually chooses an index
scan; inspect plan/profile. No per-entity Python lookups in timed renderer.
Report actual scan/cardinality counters where engine profiling exposes them.
Storage info is attempted; versions may differ in attached-table support.

## Staging and correctness

1. Exact reference: all included poses; independent Python inverse sprite
   masks, depth/color and depth-priority composition checked against exact SQL.
2. Screen each candidate at same five camera poses (or first five custom
   poses), one thread choice, one direct repetition, lookup-key layout.
   Raw row upper bound estimated analytically before any materialization.
3. For finalists (or all feasible candidates with --exhaustive), screen all
   physical layouts, methods and row groups; select fastest valid layout per
   retrieval method for full-frame testing. Also include reference engine
   finalists and its successful full layouts in alternate engine where viable.
4. Quantized runtime-only control on screening poses for finalists:
   same policy/cap/anchor, but no precomputed lookup.
5. Full real pose matrix for selected layouts, direct/prepared, thread counts
   and repeated shuffled pose order; exact baseline matched by pose, thread,
   mode and repetition. Timings are execute + fetchall; prepare, check,
   construction and profiling outside the timer. Baseline measured once
   before candidate sweeps: long-run thermal/caching drift remains possible.
6. Profile selected poses, inspect physical plans and measure separate direct
   sprite-fragment aggregate latency (not subtractable from full-frame time).
   The isolated consumer differs from framebuffer resolution.

All candidate frames AND per-entity fragment masks, depth and color must
match their policy-specific independent reference before timings are eligible.
Every timed frame is checked again. Extra approximation against original
exact renderer is recorded separately as pixel changes and silhouette IoU.
No automatically imposed quality cutoff. Unexpected validation failures
are recorded, not silently counted as approximate success. Cross-engine
exact frame hashes checked separately.

The existing 73 real views include differing complexity and sprite depth;
pose_workload.csv records eligible sprites, nonempty sprites, opaque
fragments and min depth. This package does not spawn synthetic enemies or
modify gameplay state. More populated maps or custom sprite-heavy poses
are valuable follow-ups. Scope is renderer timing, not whole game FPS.

## Outputs
- summary.csv: case status, mean/median/p95/max, matched baseline speedup,
  policy error/pixel overlap and hit/fallback counts where applicable.
- materialization.csv: raw row counts, nonempty keys, actual persisted rows,
  database bytes, construction time, index time, capacity/error evidence.
- timings.csv, validation.csv, profiles.csv, sprite_isolation.csv.
- per-version cases.jsonl, materialization.jsonl: resumable raw checkpoints,
  matrix.json, finalists.json, pose_workload.csv, source_reference.json.
- per-version sql/: exact generated SQL; profiles/: full JSON, plan text,
  operator CSV and physical storage_info where available.
- manifest.json, run_status.json, version_status.json, worker logs.
- benchmark_source/: exact sources for reproducibility.

The run_status distinguishes completed matrix from fully valid results.
Capacity skips are explicit and a valid run does not mean every
configuration could be materialized. Compare only matched workloads.
The reported FPS is reciprocal mean render latency, not game FPS.

Development checks: Python syntax, CLI help and generated SQL marker/
composition structure verified. No DuckDB execution or local benchmark
was performed, per user preference; quick run is recommended first.
