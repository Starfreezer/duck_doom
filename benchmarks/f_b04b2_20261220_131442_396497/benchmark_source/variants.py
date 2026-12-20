"""Conservative span occlusion: do not discard a fragment unless another is strictly nearer."""
from pathlib import Path
HERE=Path(__file__).resolve().parent
SQL=(HERE/'renderer_flat_late.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
VARIANTS=dict.fromkeys(('struct_argmin','span_control','wall_whole','all_whole','wall_edges','all_edges','wall_mask','all_mask'))
PLANE_START='-- @test-cut: plane_spans'
PLANE_END='-- @test-cut: plane_fragments'
WALL_START='-- @test-cut: clamped_spans'
RESOLVE='-- @test-cut: combined_fragments'
END='-- @test-cut: resolved_pixels'
NORMALIZED="""
, occlusion_spans AS (
    SELECT col_x::USMALLINT AS col_x, y_start::INTEGER AS y_start,
           y_end::INTEGER AS y_end, 0::UTINYINT AS kind,
           depth_x::DOUBLE AS depth_value, seg_id::BIGINT * 4 + part AS stable_id,
           LEAST(255,GREATEST(0,f_light))::UTINYINT AS color
    FROM clamped_spans
    UNION ALL
    SELECT col_x, y_start::INTEGER, y_end::INTEGER, 1::UTINYINT,
           depth_numerator, stable_id, color
    FROM plane_spans
)
"""
def depth(alias,y):
    return f"(CASE WHEN {alias}.kind=0 THEN {alias}.depth_value ELSE {alias}.depth_value / (({y}) - rs.cy) END)"
def bound(alias,lo,hi,func):
    return f"{func}({depth(alias,lo)}, {depth(alias,hi)})"
def dominance(lo,hi):
    return f"{bound('o',lo,hi,'GREATEST')} < {bound('t',lo,hi,'LEAST')}"
def fragments(name):
    if name=='span_control':
        return NORMALIZED+""", retained_spans AS (SELECT * FROM occlusion_spans)
"""+expand()
    if name.endswith('_whole'):
        only='AND o.kind=0' if name.startswith('wall') else ''
        return NORMALIZED+f"""
, retained_spans AS (
    SELECT t.*
    FROM occlusion_spans t CROSS JOIN render_settings rs
    WHERE NOT EXISTS (
       SELECT 1 FROM occlusion_spans o
       WHERE o.col_x=t.col_x AND o.y_start<=t.y_start AND o.y_end>=t.y_end
       {only} AND {dominance('t.y_start','t.y_end')}
    )
)
"""+expand()
    # Row IDs are transient and never used to break depth ties.
    only='AND o.kind=0' if name.startswith('wall') else ''
    lo='GREATEST(t.y_start,o.y_start)';hi='LEAST(t.y_end,o.y_end)'
    common=NORMALIZED+f"""
, numbered_spans AS MATERIALIZED (
    SELECT ROW_NUMBER() OVER () AS span_id, * FROM occlusion_spans
)
, covered_intervals AS (
    SELECT t.span_id, t.y_start AS target_start, t.y_end AS target_end,
           {lo} AS lo, {hi} AS hi
    FROM numbered_spans t JOIN numbered_spans o
      ON t.col_x=o.col_x AND t.y_start<=o.y_end AND o.y_start<=t.y_end
    CROSS JOIN render_settings rs
    WHERE t.span_id<>o.span_id {only} AND {dominance(lo,hi)}
)
"""
    if name.endswith('_edges'):
        return common+"""
, edge_cuts AS (
    SELECT span_id,
       MAX(hi+1) FILTER (WHERE lo=target_start) AS new_start,
       MIN(lo-1) FILTER (WHERE hi=target_end) AS new_end
    FROM covered_intervals
    GROUP BY span_id
)
, retained_spans AS (
    SELECT t.* EXCLUDE (y_start,y_end),
           COALESCE(c.new_start,t.y_start) AS y_start,
           COALESCE(c.new_end,t.y_end) AS y_end
    FROM numbered_spans t LEFT JOIN edge_cuts c USING(span_id)
    WHERE COALESCE(c.new_start,t.y_start)<=COALESCE(c.new_end,t.y_end)
)
"""+expand()
    if name.endswith('_mask'):
        # Split 168 rows into 3x56 bits; shifts max 56, no overflowing 64-bit shift.
        return common+"""
, mask_parts AS (
    SELECT span_id, chunk,
       ((1::UBIGINT << (LEAST(hi,chunk*56+55)-GREATEST(lo,chunk*56)+1))-1)
           << (GREATEST(lo,chunk*56)-chunk*56) AS covered_mask
    FROM covered_intervals JOIN range(0,3) chunks(chunk)
      ON chunk*56<=hi AND chunk*56+55>=lo
)
, masks AS (
    SELECT span_id, chunk, BIT_OR(covered_mask) AS covered_mask
    FROM mask_parts GROUP BY span_id,chunk
)
, retained_spans AS (
    SELECT t.*, chunk,
           COALESCE(m.covered_mask,0::UBIGINT) AS covered_mask
    FROM numbered_spans t JOIN range(0,3) chunks(chunk)
      ON chunk*56<=t.y_end AND chunk*56+55>=t.y_start
    LEFT JOIN masks m USING(span_id,chunk)
)
"""+expand(mask=True)
    raise ValueError(name)
def expand(mask=False):
    extra="AND ys.y//56=s.chunk AND (s.covered_mask & (1::UBIGINT << (ys.y%56)))=0" if mask else ''
    return f"""
, combined_fragments AS (
    SELECT (ys.y::INTEGER * 320 + s.col_x::INTEGER)::USMALLINT AS pixel_id,
           {depth('s','ys.y')} AS depth, s.stable_id, s.color
    FROM retained_spans s JOIN range(0,168) ys(y)
      ON ys.y BETWEEN s.y_start AND s.y_end {extra}
    CROSS JOIN render_settings rs
)
"""
def build(name):
    if name=='struct_argmin':return SQL
    a,b=SQL.split(PLANE_START);_,c=b.split(PLANE_END)
    d,e=c.split(WALL_START);_,f=e.split(RESOLVE)
    return a+PLANE_START+d+WALL_START+fragments(name)+RESOLVE+f
def resolver_only(name):
    # Test the very same normalized/occlusion CTE and original resolver.
    pre="""WITH render_settings AS (SELECT 84.0::DOUBLE AS cy),
    clamped_spans AS (SELECT * FROM test_walls),
    plane_spans AS (SELECT * FROM test_planes)
    """
    if name=='struct_argmin':
        body=NORMALIZED+", retained_spans AS (SELECT * FROM occlusion_spans)"+expand()
    else:body=fragments(name)
    return pre+body+SQL.split(RESOLVE)[1].split(END)[0]+"SELECT * FROM resolved_pixels ORDER BY pixel_id"
