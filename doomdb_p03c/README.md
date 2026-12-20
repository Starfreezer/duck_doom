# DoomDB P03c — physical storage/layout and version benchmark

Extract this directory into the repository, stop the game and any database
writers, then run from the repository root:

    python3 doomdb_p03c/benchmark_physical_layout.py --db duck_doom_test.db

Quick smoke run (five poses, one round):

    python3 doomdb_p03c/benchmark_physical_layout.py --db duck_doom_test.db --quick --rounds 1

Focused full sweep of current vs best previous release:

    python3 doomdb_p03c/benchmark_physical_layout.py --db duck_doom_test.db --versions 2.0.1 1.5.0

## Design

Exactly the same seven renderer configurations, 73 poses, 3 rounds, thread
counts, optimizer settings, frame output, seed and SQL snapshots as P03b.
Default versions: 2.0.1, 2.0.0, 1.5.0, 1.4.5, 1.3.2. The reference version
2.0.1 is always run first. Four layouts per version:

* native: byte-identical copy of the original closed database; opened read-only
  with each engine directly, if supported. No export/rewrite/recompression.
* rebuilt_schema: import the latest engine's full EXPORT DATABASE (Parquet)
  into a fresh native database of each target version, checkpoint, reopen
  read-only. Logical catalog preservation is intended and audited; physical
  storage can differ. This is a separate condition, not an exact native copy.
* disk_ctas: the same thirteen typed Parquet-exported tables as P03b, created
  persistently, checkpointed, reopened read-only. No original constraints or
  indexes. Control for persistence without the original logical catalog.
* memory_ctas: the same typed thirteen tables imported in memory as in P03b.
  Same-session control for comparisons with persistent CTAS.

Each layout/configuration gets an independent DuckDB instance, including
private byte-identical copies of its persistent file, so global optimizer
settings cannot interfere. The game database is never opened for writing;
the runner copies and hashes the closed database before opening the snapshot.
If a source WAL exists or source bytes change during snapshot creation, it
stops rather than risk an inconsistent snapshot. The final source hash check
is diagnostic only (external writers should remain stopped).

Full export/import may fail on older versions due to storage or DDL support:
report the failed layout as unavailable, never silently substitute a different
layout. Native file incompatibility is itself a finding. For rebuilt schemas
catalog equality is reported for tables, columns/defaults, views, indexes and
constraints; textual representations can differ across versions, so review
any mismatch instead of assuming exact equivalence or automatically excluding
correct render timings. Required source tables are checked for matching row
counts/types on each layout. All timed and validation frame hashes must match
the fresh original-snapshot reference. Historical hashes are also checked
where available. A profile-frame mismatch invalidates the run; profile errors
alone are diagnostic.

The timing protocol is the same as P03b within each layout: validation warms
each configuration at all poses, then randomize configurations within each
pose/round. Layouts are run in blocks, with order rotated by version; they are
not simultaneous/interleaved across layouts. The comparison is warm-state,
not a cold disk-I/O latency benchmark. OS page cache is not flushed. Reported
frame times include every pipeline statement and Python fetch, not database
copy/import, connection setup, initial prepare, reference hashing or profiles.
The same configuration is the comparison unit; the optimized textured
renderer uses four threads, the other renderers use one.

The complete sweep may yield 30,660 timed frames and 660 profile statements.
It may take several tens of minutes, depending on engine and hardware. Use
--layouts native rebuilt_schema disk_ctas memory_ctas to select layouts, or
--versions to narrow the version sweep. --no-profiles skips profiles.
--worker-timeout defaults to 3600 seconds per engine and can be increased.
Temporary files and isolated pip environments are stored under the benchmark
output directory's parent filesystem, deleted on normal exit; disk space for
seven copies of the largest active layout plus export, source copy and venv
is required. Stop if memory/disk pressure is severe. A hard kill or power
failure may leave a temporary doomdb_p03c_* folder; it is not the result ZIP.

## Results

Return the automatically created benchmarks/p03c_*.zip. It contains:
- raw timing samples, validity and paired speedup summaries
- profile JSON and normalized phase metrics (missing metrics stay blank)
- per-layout catalog parity and original/target database file sizes and hashes
- PRAGMA storage_info for the renderer tables (row groups, segments,
  compression, stats, block IDs where available)
- source metadata and exact SQL snapshots; install/worker/error logs

The ZIP excludes the original database, rebuilt databases, Parquet exports,
and framebuffer images. Storage diagnostics do contain table/column metadata
and segment statistics. Plan fingerprints do not prove physical plan reuse.
All timings are wall-only, not complete game FPS.
