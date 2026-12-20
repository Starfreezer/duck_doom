# DoomDB — P03b: real renderer queries across DuckDB versions

Run from the DoomDB repository root after extracting this folder (use the path to
the extracted script):

    python3 /path/to/doomdb_p03b/benchmark_renderer_versions.py --db duck_doom_test.db

A shorter diagnostic run:

    python3 /path/to/doomdb_p03b/benchmark_renderer_versions.py --db duck_doom_test.db --quick --rounds 1

Use the full run for performance conclusions. The default tests 2.0.1, 2.0.0,
1.5.0, 1.4.5, 1.3.2, three rounds and 73 camera poses (maximum 7,665 samples).
By default, three distinct poses also receive separate detailed profiles. The
runner makes isolated Python virtual environments, installs pinned binary wheels,
and automatically packages results under benchmarks/p03b_*.zip. The game database
is opened read-only by DuckDB 2.0.1. Stop other processes which write to it first.
No existing Python environment is changed. Internet access to install wheels
is required. Each version has a 30-minute worker timeout, adjustable with
--worker-timeout. Output logs and partial results are retained on errors.
--no-profiles skips profiling; --versions can restrict the sweep (2.0.1 is always
run first as the reference).

## Exact renderer snapshots

- Flat fully-linear/threshold 12, direct parameterized or SQL PREPARE/EXECUTE;
  original flat PRINTF control, direct. All from F-B02b.2, 320x168 grayscale.
- Textured reference window query, direct or prepared, one thread.
- B09–B14 combined winner, direct or prepared, four threads (the original winning
  configuration), join_order and build_side_probe_side disabled. Includes all
  three statements per frame: clear, write BSP order, produce RGB framebuffer.
- All snapshots are wall-only, not complete rendering or game FPS. No new
  renderer optimizations or changes to query semantics are introduced; parameter
  compaction only renumbers the existing parameters if necessary.

## Validity and interpretation

The first worker exports the 13 required source tables locally to temporary
Parquet and obtains independent exact framebuffer hashes (from the original
read-only DB, using the reference queries). Historical hashes are also checked
where available; they may differ if the DB has changed since the old benchmark.
Every configuration must match the fresh reference at every pose before it is
timed, and every timed frame is checked again. Any mismatch disqualifies the
entire configuration, including earlier timings. Profile-frame mismatches also
disqualify it. This guards against the stale-plan issue found in P03a.
The 73rd pose was not in the older textured benchmark, so it only has a fresh
reference. A profile failure by itself does not invalidate a correct timing run.

Older engines may not open a database written by a newer release. Each
configuration therefore imports the same Parquet files into its own in-memory
DuckDB instance, restoring the original column types and checking row counts.
This also isolates thread and optimizer settings between configurations. Original
indexes, constraints, storage statistics and physical storage layout are not
preserved, so use the results as a controlled engine-version comparison, not
an exact prediction of production FPS. Multiple in-memory copies coexist;
if memory pressure is severe, stop the run and report it. Temporary exports and
virtual environments are excluded from the result archive and deleted at exit.
Do not compare the original-reference cold timings to the main timed results.

The elapsed measurement includes Python execute, fetch and all pipeline
statements, but not hashing, setup, warm-up/validation, prepare time or profiling.
Configuration and pose order are randomized within each timed round, with the
same seed across versions. Prepared execution here does not assume plan reuse.
Profile phase fields are normalized when possible, missing phase metrics stay
blank, and raw profiles are retained. The plan signature is a diagnostic only,
not evidence that a plan was or was not reused. Only compare timings across
versions for the same configuration. The textured reference and winner use
different thread counts and query structure.

## Return

Send the automatically generated ZIP. It contains source SQL hashes, query
snapshots, environment metadata, configuration status, samples, summaries,
reference hashes, diagnostic profiles, and error/install/worker logs.
It does not contain the source game database, Parquet data or framebuffer images.
