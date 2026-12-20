# DoomDB F-B03 — sector intervals and plane spans

**Preliminary benchmark.** The renderer is still wall-only; we force
the plane-spans branch to execute and measure its incremental cost.
These numbers are not full game FPS.

## Run

Extract the entire ZIP into a separate directory. Do not copy its SQL
over your working renderer. From the project root (with your normal
DuckDB Python environment active, and no game process writing the DB):

    python /path/to/benchmark_flat_plane_spans.py duck_doom_test.db

Windows example (adjust the extraction directory):

    python .\benchmarks\F_B03\benchmark_flat_plane_spans.py duck_doom_test.db

The database is opened read-only; setup creates only temporary tables.
Uses stock installed DuckDB, one thread, enabled optimizer passes and
perfect_ht_threshold=12 (consistent with our earlier flat benchmark).
No package installation or database import. Default is 73 existing
E1M1 poses, three timing rounds, direct and SQL PREPARE/EXECUTE, combined
and spans-only workloads. Includes preparation costs and separate
detailed profiles. With all 14 variants there are up to 54 complete
configurations and 11,826 timed samples, plus validation and profiling.
Expect several minutes (potentially considerably longer on slower
machines). The self-join may be slow; default per-query timeout is 30 s.

Quick smoke on your real DB (not sufficient for final conclusions):

    python /path/to/benchmark_flat_plane_spans.py duck_doom_test.db --quick

Optional controls:

    --rounds 5
    --threads 4
    --modes direct
    --workloads combined,spans,intervals
    --variants def_window_union,def_single_group,simple_raw_lateral
    --no-profiles
    --no-visual-diff
    --timeout 20

The wall control and defensive baseline are always added, even if a
subset is selected. The interval-only workload is optional for more
detailed isolation (5,694 additional timed samples at full settings).
Use the same thread count/engine/database for comparisons. For a different
map, supply an appropriate custom pose JSON with --map and --poses.
The engine is not permanently modified; no version sweep in this stage.

## Variants

| Variant | Interval method | Plane candidate generation |
|---|---|---|
| wall_control | Wall branch only (no intervals/spans) | None |
| def_window_lateral | Current defensive DISTINCT + GROUP BY + LAG + prefix BOOL_AND | Lateral VALUES |
| def_window_union | Same defensive baseline | UNION ALL over common inputs |
| def_window_case | Same defensive baseline | Uncorrelated two-row VALUES and CASE |
| def_single_group | One grouped COUNT(DISTINCT struct), no separate DISTINCT | Lateral VALUES |
| def_min_block | Equivalent minimum blocking depth window instead of prefix BOOL_AND | Lateral VALUES |
| def_ordered_list | Replace the LAG adjacency window with ordered lists | Lateral VALUES |
| def_self_join | Replace LAG with inequality self-join and previous-depth ARG_MAX | Lateral VALUES |
| simple_group_lateral | Deterministic one event per depth, LAG + first-solid, no sector continuity | Lateral VALUES |
| simple_raw_lateral | Raw crossings, same-sector filter, deterministic LAG + first-solid, no dedup or continuity | Lateral VALUES |
| simple_raw_union | Same minimal raw interval method | UNION ALL |
| simple_raw_case | Same minimal raw interval method | Noncorrelated VALUES + CASE |
| simple_raw_list | Raw ordered list and aggregate first-solid, no interval windows | Lateral VALUES |
| simple_raw_group_stop | Raw crossings, group/join first solid depth early, then LAG | Lateral VALUES |

The defensive alternatives are intended to be **exactly equivalent**.
A mismatch in either interval rows or span rows disqualifies them.
The simplified alternatives deliberately change how ambiguities and
disconnected crossings are handled; they are exploratory even if they
match the reference at every tested pose. At a tied depth, a solid
transition is prioritized and segment ID is used for deterministic ties.

def_ordered_list and def_self_join replace only the adjacency
window; the original defensive reachability window remains. This
isolates the effect of replacing LAG. simple_raw_list removes both
interval windows. The grouped-stop variant tests performing first-solid
occlusion before sorting. The UNION variant materializes or inlines a
common sector-input CTE at the optimizer's discretion. All variants
retain the same geometric prefix and plane projection arithmetic.

## Workloads

- combined: one query returns the **actual wall BLOB and a plane
  span digest**. This deliberately consumes both branches. The digest
  includes span count, candidate pixel count, unsigned hash sum and XOR.
  It avoids fetching all span tuples during timing but has some aggregate
  cost. No plane fragment expansion or final plane resolve.
- spans: same plane digest, no wall branch. Useful to see how plan
  sharing and branch materialization change costs.
- intervals (optional): consumed interval digest, no plane projection.
- Wall control returns the actual wall BLOB without the plane branch.
  Its delta from combined includes the extra output digest.

Every query's output is checked against its own direct validation result.
A configuration is excluded from summaries if any warmup, timed or
profiled output changes. Missing/failed profile data is reported
separately; raw timings are preserved. PREPARE is performed once per
configuration, with direct and prepared timings recorded separately;
this does not assume physical plan reuse.

## Correctness and approximate visual diagnostic

For every pose, the baseline and candidate interval/spans are fetched
outside the timed region. We compare exact tuple multisets, with SHA-256
fingerprints and added/removed counts. The combined wall BLOB must match
the wall-only control byte-for-byte; the SQL digest must match the raw
span validation. Interval-only timing likewise compares the digest
returned with raw interval validation. The benchmark does not establish
absolute geometric correctness of the current defensive baseline.

If spans differ, we optionally reconstruct an **unmeasured approximate
grayscale composite** in Python using actual wall winner depth keys
and the inverse projection of each plane span, with existing stable-ID
tie breaking. This estimates how many pixels would differ from the
defensive baseline, rather than treating every candidate-span difference
as visible. No sky implementation, final plane clipping, sprites, or
real integrated plane_fragments are included. A zero diff here is
useful evidence, not proof of final correctness. The reference itself
may also be imperfect in ambiguous geometry. If --no-visual-diff is
specified, inspect visual_diff_evaluated_poses to distinguish missing
diagnostics from zero differences.

Exact sampling uses the bundled, previously-tested renderer snapshot,
not a mutable working-tree file. The source and generated SQL are
archived. --renderer may override it, but replacements require the
same marker/expression structure.

## Output

A result folder and matching ZIP are automatically created under
benchmarks/f_b03_plane_spans_<timestamp> (including partial results on
errors/interruption). Return the ZIP.

- metadata.json: environment, settings, source hashes and parameters.
- poses.json, source/, queries/: exact reproducible inputs and variants.
- validation.csv: exact row checks, span/interval count/differences,
  approximate changed-pixel counts; no performance measurement.
- variant_status.csv, config_status.csv: validity and completeness.
- samples.csv: raw execute/fetch/total timings, result fingerprints.
- summary.csv, by_position.csv, by_pose.csv: median, mean, P95/P99,
  min/max, standard deviation, 35 FPS budget exceedances.
- paired_speedups.csv: paired by variant/mode/workload/pose/round,
  vs defensive baseline. A speedup above 1 is faster. Wall-control
  comparisons are cost references, not equal functionality.
- profile_metrics.csv, profile_summary.csv, profiles/: separate detailed
  JSON, normalized phase metrics in microseconds (missing = blank),
  physical operator counts and plan fingerprints. Phase totals can
  overlap; do not sum them, and plan shape does not prove reuse.
- errors.json, run_status.json: all failures/partial completion.

Hashing, exact validation, approximate composite, warmup, preparation
and profiling are excluded from normal timings. The watchdog starts and
stops outside the measured execute/fetch interval. Config/pose order
is randomized within rounds with a reproducible seed. No performance
conclusions should be drawn from the smoke test or incomplete configs.
