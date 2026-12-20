# DoomDB F-B04b.3 — branch-preserving occlusion

## Run
Extract into a separate directory; no production renderer replacement.
Close the game and database writers, then from the repository root:

    python fb04b3/benchmark_branch_occlusion.py --db duck_doom_test.db

Quick check (same matrix, fewer poses/rounds):

    python fb04b3/benchmark_branch_occlusion.py --db duck_doom_test.db --quick --rounds 1

The result ZIP is written automatically in benchmarks/. Send it back.
Progress appears approximately every 20 seconds. The full benchmark can
take tens of minutes (allow 20–45 minutes or longer, depending on hardware).
The driver creates temporary pinned DuckDB environments, copies the closed
database, imports rebuilt copies, and verifies the source bytes unchanged.
Use --python VERSION=PATH for an existing interpreter. No working renderer,
database, or installed DuckDB will be changed.

## Hypothesis
F-B04b.2 removed 99.92% of original overdraw but slowed our renderer.
Its no-filter unified-span control was also slower; two-thread scaling
largely disappeared. This benchmark retains separate wall and plane
rasterization branches with their original per-fragment depth expressions
and final UNION ALL / struct ARG_MIN. It varies only filtering and placement.

## Matrix of strategies

| Variant | Wall targets occluded by | Plane targets occluded by | Method |
|---|---|---|---|
| struct_argmin | none | none | frozen original control |
| split_control | none | none | original rasterizers, moved plane expansion after wall spans |
| wall_local_whole | walls | none | whole-span |
| plane_local_whole | none | planes | whole-span |
| local_whole | walls | planes | whole-span |
| walls_cover_planes | none | walls | whole-span |
| planes_cover_walls | planes | none | whole-span |
| cross_whole | planes | walls | whole-span |
| solid_whole | solid wall spans | solid wall spans | whole-span |
| all_whole | both | both | typed whole-span predicates |
| all_whole_unified_occluder | both | both | unified occluder relation, separate targets |
| local_edges | walls | planes | edge clipping |
| all_edges | both | both | typed edge overlap predicates |
| all_edges_unified_occluder | both | both | unified occluder relation, separate targets |
| all_mask | both | both | interval union with 3x56-bit masks per target |
| unified_control | none | none | exact F-B04b.2 unified target control |
| unified_edges | both | both | exact F-B04b.2 unified target clipping |

Local treatments preserve even original CTE order when there is no wall
dependency for the plane branch. Cross-branch treatments needing wall
geometry for plane filtering necessarily delay plane expansion; split_control
isolates that change. Typed variants never UNION wall and plane target spans,
and use their original depth formulas directly. Unified-occluder variants
combine only the candidate occluders, not the target/rasterization streams.
Previous unified controls remain byte-for-byte identical SQL from F-B04b.2
and allow a same-run comparison, rather than inferring performance across
different benchmark sessions.

No equality shortcuts: for a covered row interval, only prune when
maximum occluder depth < minimum target depth. Wall depth is constant;
plane depth is monotone on either side of excluded horizon. Strict
comparison leaves ties intact, including adjacent floating-point values.
Whole rejection requires full coverage. Edges only trim proven overlap
touching a boundary; mask unions all proven overlaps. Mask checks are
performed before emitting fragments, not necessarily before joining rows.
This is conservative, not maximal clipping, and uses the static-world
opaque wall/plane assumptions of the existing renderer. No sprite changes.

## Default run

17 strategies x 2 threads (1,2) x 2 execution modes x 3 version/layout blocks
(2.0.1 native, 2.0.1 rebuilt, 1.5.0 rebuilt) = 204 configs.
73 frozen E1M1 poses x 3 shuffled timed rounds = 44,676 timed frames.
14,892 initial validations, up to 612 separate profiles/EXPLAINs.
Threshold 12 fixed for all to isolate the occlusion structure.
Optional --thresholds 12 18 --variant-thresholds 12 18 for interaction with
perfect hashing, preferably after screening winners. Use --variants with
struct_argmin as required baseline to narrow tests. Within each layout
configs and poses are randomized. Version/layout blocks are sequential.
Compare versions on rebuilt layout, not native-vs-rebuilt alone.

All frame bytes must match reference. Ten adversarial span sets per
variant/threshold/layout compare exact covered pixels and colors to an
independent Python oracle (including interior holes, duplicates, ties,
opaque black, horizon, high/low row, and adjacent doubles). After timings,
separate diagnostic queries check coverage/color digests for every pose
and count input/emitted fragments per branch. No missing or excessive
branch counts allowed. A failed/incomplete diagnostic invalidates the
variant for that layout. --no-cardinalities skips the additional check.

## Outputs
- summary.csv: per config and pose group mean, median, P95/P99, 35 FPS
  budget misses, throughput equivalent, execute/fetch, prepare.
- paired_speedups.csv: pose/round comparisons to original, moved control,
  unified control, unified clipping, thread/mode and version controls.
- occlusion_summary.csv and per-layout occlusion_cardinalities.csv:
  emitted/removed fragments for walls and planes separately, remaining
  overdraw, percentage of original overdraw removed, coverage digest checks.
  Unified controls use a diagnostic-only kind column to split branch counts;
  the timed queries are unchanged.
- by_pose.csv, profile_summary.csv, candidate_operator_rows.csv, full
  profile JSON/operator rows/EXPLAIN, status, errors, exact SQL and metadata.

Profiles and cardinality diagnostics are untimed independent queries; raw
operator times need not equal wall time. Compare full query time, not
just fragment reductions. Same pose set as previous runs; complex category
contains only a single pose, so don't generalize its P95. Query throughput
is not full in-game FPS. No game assets or source DB in results archive.
