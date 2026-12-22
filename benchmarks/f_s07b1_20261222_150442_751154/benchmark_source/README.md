# DoomDB — F-S07b.1 sprite quantization experiment

Purpose: decide which scale and position quantization policies should enter
our subsequent comprehensive end-to-end performance matrix. This first
stage is an accuracy and capacity study, NOT a DuckDB runtime speed benchmark.
No actual scaled asset table is built, and the renderer is not modified.

## Run

Extract the ZIP into the project directory. Close preview/game/database
writers; use the existing populated test database and current installed
DuckDB/Python. No DB rebuild, no dependencies apart from DuckDB.

    python fs07b1/benchmark_sprite_quantization.py --db duck_doom_test.db

Quick check (five real poses, smaller policy sweep and shorter sequences):

    python fs07b1/benchmark_sprite_quantization.py --db duck_doom_test.db --quick

Use --threads 1/2/4 to select connection thread count (not a speed
comparison), --out-dir to choose result directory, --poses to supply
a compatible custom JSON pose set. Default E1M1 skill 2, reference camera
poses from F-S07a. This is a Python diagnostic simulation; a full run may
take several minutes, especially near sprites and synthetic sequences.
Progress is printed every five real poses and each synthetic sequence.
It creates benchmarks/f_s07b1_<timestamp>.zip automatically, including
partial output/error log if interrupted or something fails. Send that ZIP.

The exact SQL snapshots are F-S06 full and original static controls.
A checksummed, private read-only snapshot of your database is used.
The original file is checked again after the run. No asset data or DB
is distributed in this runner; opacity is sampled from your own local DB.

## Policies (100 configurations, 73 real poses = 7,300 observations)

- Exact scale reference, with exact / whole / half / quarter-pixel
  anchor position precision (four control configs).
- 4 scale policies x 6 height/extent interval steps x 4 anchor precisions
  = 96 approximate configs. Steps 0.25, 0.5, 1, 2, 4, 8 pixels
  (these are **intervals**, not maximum errors).

Scale = focal / actual forward depth, focal ~160. Quantized scale is
round_half_up(scale / interval) * interval. Interval = step / denominator.
Actual depth is never quantized; the projected world anchor is calculated
at exact scale before optional rounding of its screen coordinates.

Denominators:
- height: sprite source height; 2 px step means its projected height
  changes in increments of two pixels, max 1 px geometric height error.
- extent: per-variant maximum of width, height, and absolute extents
  from its anchor in either axis; bounds continuous geometry error
  around exact anchor, prior to anchor quantization.
- global: maximum extent of all variants; shared foreground scale grid.
- adaptive: height denominator; reduce step to at most 0.5 for projected
  height <8, at most 1 for <16 or >168 pixels, otherwise use requested
  interval. Not an established winner; tests tiny/large sprite accuracy.

A zero nearest scale bin falls back to exact scaling (anchor rounding
still applies), so no arbitrary zero-sized disappearance is forced.
This requires a fallback path if eventually materialized. Other opacity
loss due to silhouette sampling can still happen and is measured.
Both axes use either exact fractional anchor, integer, half, or
quarter-pixel rounding. Exact fractional phase is a diagnostic control,
not a finite lookup scheme, even with discrete scales. Finite position
phase variants per scale: 1, 4, or 16. Rounding the projected anchor
rather than the top-left preserves the location of the world reference
point. Mirroring and transparent holes preserved.

## Reference, metrics and scope

For each pose, use the actual unfiltered-by-screen sprite variants
(depth >=4 already enforced), exact SQL sprite_projected rectangle
bounds where available, and opaque source pixel rows; no approximation
is applied before evaluating the reference.
An independent integer-coordinate inverse nearest-neighbour sampler
matches the current F-S05b clipping and edge clamping semantics.
The exact masks must match actual SQL sprite_fragments for each entity.
Depth/color are checked. Separately resolve static world candidates and
exact sprites with the same lexicographic priority (depth, stable ID,
color), and require byte equality with actual full SQL framebuffer.
This validates the exact baseline, not an independent implementation
of the upstream world geometry. A mismatch fails that pose with diagnostics.

For approximate policies, use the same source sampling rule, keeping
precise actual depth/color, but alter sprite geometric scale and/or
screen anchor. Screen rejection is applied AFTER approximation, so
gained/lost edge sprites are measured as well. Translation phase,
geometric bound error, opacity, clipping, mirroring and world occlusion
are thus considered. The simulation does not approximate the geometry
of world surfaces or depth ordering; exact per-entity depth/tie semantics
remain. Different rasterized coverage can naturally change the winner.

Metrics:
- Full-frame changed grayscale pixel counts, abs error, owner changes
  and lost/gained visible sprite pixels (even where colors coincide).
- Per-entity clipped silhouette intersection/union and symmetric diff.
  Aggregate IoU is pixel-weighted across sprites/poses; mean_entity_iou
  includes appearing/disappearing entities (IoU zero).
- Missing/gained silhouettes before world occlusion; bounding rectangle
  edge displacement only for entities present in both. This is not
  Hausdorff distance; max_unclipped_bound_delta is continuous geometry,
  not measured perceptual error.
- Synthetic isolated sequences: 3 deterministic asset metadata choices
  (10th/50th/90th percentile of bounding area), 4 paths each, 48 frames
  (quick 20). Approach, close clipping, panning and distant shrinkage.
  Measure IoU, disappearance, change-mask disagreement between successive
  frames, excess changed pixels relative to exact temporal motion.
  These are controlled screen-space trajectories, not real gameplay
  or a subjective flicker test.
- Lookup estimates: count possible finite keys and upper-bound
  precomputed bounding-rectangle pixel rows (not the exact opaque row
  count, disk bytes or actual scan work). Include scale and subpixel
  phase variants, mirroring/offset metadata; conservative sum for
  adaptive ranges, zero-bin exact fallback excluded. Observed key counts
  consider only nonempty clipped masks. Exact scale or exact fractional
  phase are not finite precomputed strategies. Do not treat capacity
  estimates as latency or actual storage; later build representative
  tables and measure their physical layout and scans.

## Results

- summary.csv: main accuracy comparison.
- real_metrics.csv: per-config/per-pose measurements.
- reference_validation.csv: exact SQL vs Python validated per pose.
- synthetic_metrics.csv and synthetic_manifest.json: temporal stress tests.
- lookup_estimates.csv: scale/phase key estimates and pixel upper bounds.
- visual_comparisons.html: selected exact frames, height quantization
  1/2/4/8 with exact/whole anchors and brightened difference images;
  self-contained local HTML, no network dependencies.
- metadata.json, configs.json, poses.json, run_status.json, errors.json.
- benchmark_source/: exact runner and SQL snapshots.

Do not choose a speed winner from this experiment. Differences along
silhouettes may be acceptable, but no visual cutoff is imposed
automatically. Inspect worst cases and moving-sequence metrics; the
user decides tolerable approximations. Carry multiple candidate intervals
(especially 1/2/4 and optionally 8) into the large final factorial benchmark
of actual representation, key ordering, scan/pruning, clipping and layout.
Python diagnostic computation time is deliberately not reported as
renderer timing. The later full-frame benchmark will measure performance
with actual materialized scaled runs, pixels, offsets and grouped lists.

Development verification: Python syntax and frozen SQL/hash/cut-marker
structure checked only. No local SQL tests or benchmark run, per request.
