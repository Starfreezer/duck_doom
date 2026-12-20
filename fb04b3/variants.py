"""Branch-preserving conservative occlusion variants for F-B04b.3."""
from pathlib import Path
import unified_reference
HERE=Path(__file__).resolve().parent
SQL=(HERE/'renderer_flat_late.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
# Each variant is (method, wall target sources, plane target sources, unified occluders).
# w=wall, p=plane, s=solid wall only. No target is ever unified with another.
VARIANTS={
 'struct_argmin':('control','','',False),
 'split_control':('control','','',False),
 'wall_local_whole':('whole','w','',False),
 'plane_local_whole':('whole','','p',False),
 'local_whole':('whole','w','p',False),
 'walls_cover_planes':('whole','','w',False),
 'planes_cover_walls':('whole','p','',False),
 'cross_whole':('whole','p','w',False),
 'solid_whole':('whole','s','s',False),
 'all_whole':('whole','wp','wp',False),
 'all_whole_unified_occluder':('whole','u','u',True),
 'local_edges':('edges','w','p',False),
 'all_edges':('edges','wp','wp',False),
 'all_edges_unified_occluder':('edges','u','u',True),
 'all_mask':('mask','wp','wp',False),
 'unified_control':('reference','','',False),
 'unified_edges':('reference','','',False),
}
PLANE_START='-- @test-cut: plane_spans'
PLANE_END='-- @test-cut: plane_fragments'
WALL_START='-- @test-cut: clamped_spans'
WALL_END='-- @test-cut: wall_fragments'
END='-- @test-cut: resolved_pixels'
RESOLVE='-- @test-cut: combined_fragments'
REL={'w':'clamped_spans','s':'clamped_spans','p':'plane_spans','u':'occluders'}
NAMES={'w':'walls','p':'planes'}
def depth(kind,a,y):
    if kind in ('w','s'):return f'{a}.depth_x'
    if kind=='p':return f'({a}.depth_numerator / (({y}) - rs.cy))'
    return f'(CASE WHEN {a}.kind=0 THEN {a}.depth_value ELSE {a}.depth_value / (({y}) - rs.cy) END)'
def bound(kind,a,lo,hi,func):
    if kind in ('s','w'):return depth(kind,a,lo)
    return f'{func}({depth(kind,a,lo)}, {depth(kind,a,hi)})'
def dominance(t,o,lo,hi):
    return f"{bound(o,'o',lo,hi,'GREATEST')} < {bound(t,'t',lo,hi,'LEAST')}"
def source_filter(o):return 'AND o.part=0' if o=='s' else ''
def whole(t,sources):
    if not sources:return '',REL[t]
    name='retained_'+NAMES[t]
    predicates=[]
    for o in sources:
        conditions=f"""o.col_x=t.col_x AND o.y_start<=t.y_start AND o.y_end>=t.y_end
           {source_filter(o)} AND {dominance(t,o,'t.y_start','t.y_end')}"""
        predicates.append(f'NOT EXISTS (SELECT 1 FROM {REL[o]} o WHERE {conditions})')
    settings='' if t=='w' and set(sources)<=set('ws') else ' CROSS JOIN render_settings rs'
    return f"""
, {name} AS (
    SELECT t.* FROM {REL[t]} t{settings}
    WHERE """+'\n      AND '.join(predicates)+'\n)\n',name
def partial(t,sources,method):
    if not sources:return '',REL[t]
    label=NAMES[t]; numbered='numbered_'+label;covered='covered_'+label
    cut='cuts_'+label;name='retained_'+label
    lo='GREATEST(t.y_start,o.y_start)::INTEGER';hi='LEAST(t.y_end,o.y_end)::INTEGER'
    queries=[]
    for o in sources:
        queries.append(f"""SELECT t.span_id,t.y_start::INTEGER AS target_start,t.y_end::INTEGER AS target_end,
              {lo} AS lo, {hi} AS hi
    FROM {numbered} t JOIN {REL[o]} o
      ON t.col_x=o.col_x AND t.y_start<=o.y_end AND o.y_start<=t.y_end
    CROSS JOIN render_settings rs
    WHERE {dominance(t,o,lo,hi)} {source_filter(o)}""")
    common=f"""
, {numbered} AS MATERIALIZED (
    SELECT ROW_NUMBER() OVER () AS span_id,* FROM {REL[t]}
)
, {covered} AS (
    """+'\n    UNION ALL\n    '.join(queries)+'\n)\n'
    if method=='edges':
        return common+f"""
, {cut} AS (
    SELECT span_id,MAX(hi+1) FILTER(WHERE lo=target_start) AS new_start,
                   MIN(lo-1) FILTER(WHERE hi=target_end) AS new_end
    FROM {covered} GROUP BY span_id
)
, {name} AS (
    SELECT t.* EXCLUDE (y_start,y_end),
           COALESCE(c.new_start,t.y_start::INTEGER)::UTINYINT AS y_start,
           COALESCE(c.new_end,t.y_end::INTEGER)::UTINYINT AS y_end
    FROM {numbered} t LEFT JOIN {cut} c USING(span_id)
    WHERE COALESCE(c.new_start,t.y_start::INTEGER)<=COALESCE(c.new_end,t.y_end::INTEGER)
)
""",name
    # 168 rows = 3 x 56-bit masks. No shifts >=64.
    return common+f"""
, {cut}_parts AS (
    SELECT span_id,chunk,
      ((1::UBIGINT << (LEAST(hi,chunk*56+55)-GREATEST(lo,chunk*56)+1))-1)
      << (GREATEST(lo,chunk*56)-chunk*56) AS covered_mask
    FROM {covered} JOIN range(0,3) chunks(chunk)
      ON chunk*56<=hi AND chunk*56+55>=lo
)
, {cut} AS (
    SELECT span_id,chunk,BIT_OR(covered_mask) AS covered_mask
    FROM {cut}_parts GROUP BY span_id,chunk
)
, {name} AS (
    SELECT t.*,chunk,COALESCE(c.covered_mask,0::UBIGINT) AS covered_mask
    FROM {numbered} t JOIN range(0,3) chunks(chunk)
      ON chunk*56<=t.y_end AND chunk*56+55>=t.y_start
    LEFT JOIN {cut} c USING(span_id,chunk)
)
""",name
OCCLUDERS="""
, occluders AS (
    SELECT col_x::USMALLINT AS col_x,y_start,y_end,0::UTINYINT AS kind,depth_x AS depth_value
    FROM clamped_spans
    UNION ALL
    SELECT col_x,y_start,y_end,1::UTINYINT,depth_numerator
    FROM plane_spans
)
"""
def parts():
    # Keep original rasterizers verbatim except input relation, and optional mask predicates.
    before,rest=SQL.split(PLANE_START)
    plane,rest=rest.split(PLANE_END)
    middle,rest=rest.split(WALL_START)
    wall,rest=rest.split(WALL_END)
    return before+PLANE_START,plane, middle+WALL_START,wall,rest
def branch(name,t):
    method,ws,ps,_=VARIANTS[name]
    sources=ws if t=='w' else ps
    if method=='control':cte,rel='',REL[t]
    elif method=='whole':cte,rel=whole(t,sources)
    else:cte,rel=partial(t,sources,method)
    _,plane,_,wall,_=parts()
    fragment=plane if t=='p' else wall
    if t=='p':fragment=fragment.replace('FROM plane_spans s','FROM '+rel+' s')
    else:fragment=fragment.replace('FROM clamped_spans','FROM '+rel)
    if method=='mask':
        if t=='w':fragment=fragment.replace('AS color\n','AS color, chunk, covered_mask\n')
        condition='\n        AND ys.y // 56 = s.chunk AND (s.covered_mask & (1::UBIGINT << (ys.y % 56))) = 0'
        fragment=fragment.replace('ON ys.y BETWEEN s.y_start AND s.y_end','ON ys.y BETWEEN s.y_start AND s.y_end'+condition)
    marker=PLANE_END if t=='p' else WALL_END
    return cte,fragment+marker
def processing(name):
    _,_,_,unified=VARIANTS[name]
    pc,pf=branch(name,'p');wc,wf=branch(name,'w')
    return (OCCLUDERS if unified else '')+pc+wc+pf+wf
def build(name):
    if name.startswith('unified_'):return unified_reference.build({'unified_control':'span_control','unified_edges':'all_edges'}[name])
    if name=='struct_argmin':return SQL
    before,_,middle,_,rest=parts()
    _,_,ps,unified=VARIANTS[name]
    if name!='split_control' and not unified and set(ps)<=set('p'):
        # No wall dependency for the plane branch: preserve even the original CTE order.
        pc,pf=branch(name,'p');wc,wf=branch(name,'w')
        return before+pc+pf+middle+wc+wf+rest
    # Plane expansion is delayed only when its proof depends on wall spans, or for the control.
    return before+middle+processing(name)+rest
def resolver_only(name):
    if name.startswith('unified_'):return unified_reference.resolver_only({'unified_control':'span_control','unified_edges':'all_edges'}[name])
    pre="""WITH render_settings AS (SELECT 84.0::DOUBLE AS cy),
    clamped_spans AS (SELECT * FROM test_walls),
    plane_spans AS (SELECT * FROM test_planes)
"""
    _,_,_,_,rest=parts()
    return pre+processing(name)+rest.split(END)[0]+"SELECT * FROM resolved_pixels ORDER BY pixel_id"
