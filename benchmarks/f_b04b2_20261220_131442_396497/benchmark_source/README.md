# DoomDB F-B04b.2 — conservative early span occlusion

## Run
Extract into a separate directory; no project renderer replacement is needed.
Close the game and all database writers. From your project root:

    python fb04b2/benchmark_occlusion.py --db duck_doom_test.db

Quick check:

    python fb04b2/benchmark_occlusion.py --db duck_doom_test.db --quick --rounds 1

The result ZIP is written automatically in benchmarks/. Send it back.
Progress is printed every 20 seconds while workers run. Default runtime
depends on CPU/DB; allow 10–30 minutes or longer. The driver installs pinned
DuckDB 2.0.1 and 1.5.0 in temporary environments, snapshots the closed DB and
rebuilds copies; source bytes are verified unchanged. Use --python VERSION=PATH
for existing pinned interpreters. No changes to the production renderer.

## Candidates

All use our existing exact struct ARG_MIN winner and retain equal-depth
candidates for deterministic tie-breaking. No global setting changes beyond
the explicit benchmark knobs.

- struct_argmin: unchanged F-B04b.1 baseline.
- span_control: normalize walls and planes into a single span relation and
  expand once, with NO occlusion checks. Measures the structural overhead
  or benefit independently.
- wall_whole: reject whole wall or plane spans covered by a strictly
  nearer wall span in the same column.
- all_whole: use either walls or planes as the occluder.
- wall_edges: use nearer wall spans to trim covered top/bottom edges.
  Interior holes and chains of adjacent occluders may be left unpruned.
- all_edges: permit nearer planes as occluders too.
- wall_mask: union closer wall overlap intervals into three 56-bit masks
  per target span; reject interior holes as well as edges. It filters
  generated row candidates before producing depth/color fragments; it is
  not a claim that the range join does no work.
- all_mask: same masks, allowing planes as occluders.

For an overlap [lo,hi], compare the maximum occluder depth at the
endpoints with the minimum target depth at the endpoints. Strict inequality
proves every covered row is nearer, since wall depth is constant and plane
depth is monotone on either side of the excluded horizon. This is deliberately
conservative: overlapping depth ranges and exact ties are NOT removed, even
if a more elaborate test could prove visibility. Whole rejection checks full
coverage; edge and mask candidates subtract only proven overlap intervals.
No assumptions about BSP order, opaque masked textures or sector continuity.
These are static-world experiments only. Sprite integration must be evaluated
separately. Equal depth ties, colors and the final resolver are untouched.

## Default matrix

8 variants x 2 threads (1,2) x 2 modes (direct,prepared) x 3 version/layout
blocks (2.0.1 native, 2.0.1 rebuilt, 1.5.0 rebuilt) = 96 configs.
Threshold 12 fixed for all; optional --thresholds 12 18 --variant-thresholds 12 18
to examine interaction with perfect hashing, ideally after screening winners.
73 frozen E1M1 poses and three interleaved timing rounds = 21,024 timed frames,
7,008 validation frames and up to 288 detailed profiles/EXPLAINs. Reference
frames add 73. Both threads and all candidates within a layout are interleaved
using fixed seeded randomized order. Version/layout blocks are sequential.
Native/rebuilt comparison is a practical comparison, not a pure version test.
Compare versions on rebuilt layout.

Exact bytes are verified; ten adversarial tests per variant/threshold/layout
also compare against an independent Python pixel oracle with gaps, overlaps,
ties, black, duplicates, boundary rows, and interior holes. Untimed cardinality
queries also compare resolved coverage+color digest against the unpruned
baseline on every pose, including uncovered vs opaque black pixels.
A failed/incomplete coverage diagnostic invalidates the variant in that layout.
--no-cardinalities skips this extra check. Diagnostics are executed after
timing to avoid affecting measured times, and may have different plans.

## Outputs

- summary.csv: mean/median/P95/P99, 35 FPS budget misses, execute/fetch,
  throughput equivalent, grouped by pose category.
- paired_speedups.csv: paired deltas overall and by position; comparison
  against same-layout original, same threshold, versions and thread modes.
  For comparison to the normalized control, compare matching pose/round
  samples or summary means (identical pose mix).
- occlusion_summary.csv: weighted totals per variant/layout/pose category:
  input fragments, emitted fragments, original overdraw removed, remaining
  discarded fragments, coverage match. Pruned means excluded from the
  combined_fragments output, not necessarily never examined.
- versions/<version>/<layout>/occlusion_cardinalities.csv: per-pose counts
  and digest, plus exact diagnostic queries.
- by_pose.csv, profile_summary.csv, candidate_operator_rows.csv, raw samples,
  detailed profiles, EXPLAINs, correctness, errors, exact SQL, source hashes.

Use the actual query end-to-end time to decide whether pruning pays for itself.
The diagnostic counts and operator timings explain results but do not
substitute for the complete frame timings. Reported per-operator metrics
need not equal wall-clock phase duration. Static renderer query throughput
does not equal in-game FPS. This pose set is the same as F-B04a/b.1; the
complex category contains only one pose, so avoid generalizing its tails.
