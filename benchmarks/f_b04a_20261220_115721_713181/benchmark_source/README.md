# DoomDB F-B04a — static world benchmark

Frozen SQL from the user-tested 18 December static world milestone.
**No renderer optimization or source change is included.** Extract the ZIP
into a new directory (do not overwrite the project's SQL). Stop the game
and all database writers, then from the repository root run:

    python /path/to/fb04a/benchmark_static_world.py --db duck_doom_test.db

For a first, short check:

    python /path/to/fb04a/benchmark_static_world.py --db duck_doom_test.db --quick --rounds 1 --threads 1 4

Optional current-version-only check (no DB rebuild):

    python /path/to/fb04a/benchmark_static_world.py --db duck_doom_test.db --native-only

The default automatically creates isolated Python virtual environments,
installs pinned DuckDB 2.0.1 and 1.5.0 wheels with pip, copies the closed DB,
exports the full schema/data with 2.0.1, and rebuilds fresh 2.0.1 and 1.5.0
databases. The game DB itself is never opened for writing or modified.
Internet access to the package index and compatible Python wheels are
required for automated version setup. Existing isolated interpreters can
be provided with --python VERSION=PATH (repeatable); version is verified
in each worker. No in-place downgrade. A source WAL or changed snapshot
aborts the run. Stop writers for the entire run.

## Default matrix

| Engine | Layout | Threads | Mode |
|---|---|---|---|
| 2.0.1 | native copy | 1, 2, 4, 8 | direct, prepared |
| 2.0.1 | full-schema rebuilt | 1, 2, 4, 8 | direct, prepared |
| 1.5.0 | full-schema rebuilt | 1, 2, 4, 8 | direct, prepared |

Exactly 73 previously used E1M1 camera poses, three timing rounds:
24 configurations, 1,752 validation renders, 5,256 timed frames and up to
72 separate detailed profiles + 72 EXPLAIN plans. Reference creation
adds 73 frames. All return the actual 53,760-byte static world BLOB;
the timed result is checked byte-for-byte against fresh reference bytes
from native 2.0.1, one thread, direct. Hashes and mismatch counts (not
individual pixel data) are recorded. No F-B03 span digest substitution.
The pose list and SQL snapshots are bundled, not taken from local
working files. Override --map and --poses together for other fixtures.

Identical optimizer settings (enabled; perfect_ht_threshold=12).
The complete framebuffer query is unchanged. Each configuration has
its own persistent read-only file copy and connection to isolate settings.
Validation of all poses warms it. Within each layout, shuffle poses and
configuration order each round using a fixed seed; version/layout runs
are sequential blocks, not interleaved. Warm cache measurements, no
cold-cache claim. Execute + fetchall measured; initial PREPARE is reported
separately. Validation, hashing, diagnostics, profiles, DB migration,
and any UI/gameplay work are excluded. Compare engine versions on the
same rebuilt layout; native 2.0.1 vs rebuilt 1.5.0 is a practical but
confounded comparison.

The source is snapshotted and SHA-256 checked before and after the run.
Logical schema/catalog and required table types/counts are audited after
rebuild (textual default/constraint representation may differ). These
checks plus actual frames do not prove complete state/dynamic-write
equivalence. Failed installs or migration/reporting conditions remain
explicitly marked; no silent layout substitutions. A config is eligible
only if every expected (pose,round) is present once and correct and its
status is complete. A profiled frame mismatch also invalidates it.
Profile/EXPLAIN failures without a correctness mismatch are diagnostic;
missing profile fields stay blank. Outer SQL EXECUTE may still plan;
fingerprints/profiles do not prove physical plan reuse.

## Outputs

Send back the automatically generated benchmarks/f_b04a_*.zip.
- summary.csv: per config and position group, median/mean, p95/p99,
  median equivalent throughput, budget misses, execute/fetch, prepare.
- by_pose.csv: per-pose medians, tails and budget misses.
- paired_speedups.csv: same pose/round comparisons of version, layout,
  thread scaling and prepared vs direct; lower delta is better.
- run_status.json / layout_status.csv / version_status.json: completion.
- versions/<version>/<layout>/: raw samples/validation, config statuses,
  errors, catalog/storage diagnostics, profile JSON, normalized phase
  metrics, flattened operator rows, and EXPLAIN text.
- profile_summary.csv: phase medians across the successful profiled poses.
- native 2.0.1 cardinalities.csv: separate untimed SQL diagnostic on
  every pose, wall/plane/combined counts, resolved counts, discarded
  candidates, uncovered pixels. Not a timing decomposition. A positive
  discarded count is potential opportunity, not proof pruning is cheaper.
- exact source snapshot, pose list, reference hashes, version/platform
  metadata and install/worker logs.

Output ZIP excludes DBs, Parquet export, reference frame bytes and venvs.
Storage diagnostics include catalog metadata and segment statistics.
Worker logs are visible in their output directories during execution.
A worker timeout or interruption packages partial results where possible.
Default worker timeout 3600s per version; --worker-timeout adjusts.
Temporary files/venvs are cleaned on normal exit; hard kills may leave a
temporary doomdb_fb04a_* directory. Need disk space for export, source
copy, rebuilt DB and eight private copies of the active layout, plus venv.
Use --threads / --rounds / --quick to constrain runtime and disk use.
--no-profiles and --no-cardinalities disable diagnostics if required.

## Local verification and limitations

The frozen renderer hash matches the static-world checkpoint. A complete
synthetic smoke run in the available DuckDB 2.0.1 environment validated
native and rebuilt layouts, 1/2/4/8 threads, both modes, 3 poses, 2 rounds:
96/96 timings, 48/48 profiles and EXPLAIN plans, no errors; cardinalities
matched known synthetic data. Original file hash unchanged. The actual
E1M1 database and DuckDB 1.5.0 are not available in the local environment;
the full real-map/version comparison must be run on the user's machine.
Synthetic timings are not performance evidence for the real project.
