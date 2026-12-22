"""SQL generation; no project SQL files are changed."""
from pathlib import Path
from dataclasses import dataclass
HERE=Path(__file__).resolve().parent
FULL=(HERE/'renderer_full.sql').read_text().strip().rstrip(';')
MARK=lambda s:'-- @test-cut: '+s+'\n'
def cut(s):return FULL.split(MARK(s))[0]
PREFIX=cut('sprite_variants')+MARK('sprite_variants')
OLD_PROJECTION=FULL.split(MARK('sprite_projected'))[1].split(MARK('sprite_spans'))[0]
TAIL=FULL.split(MARK('sprite_spans'))[1]
ASSET_COLS=('lump_name','flipped','width','height','left_offset','top_offset')
KEY=lambda a: f'((({a}.asset_id::BIGINT * 64 + {a}.q4) * 65536 + {a}.bin) * 16 + {a}.px * 4 + {a}.py)'
@dataclass(frozen=True)
class Spec:
    policy:str
    step:int
    cap:int
    rep:str
    phase:int # subdivisions per axis; 0 means exact
    @property
    def name(self):return f'{self.policy}_{self.step}_cap{self.cap}_{self.rep}_p{self.phase}'
    @property
    def floating(self):return self.rep in ('float','float_list')
    @property
    def pixels(self):return self.rep in ('pixel','pixel_list')
    @property
    def grouped(self):return self.rep.endswith('_list')
    @property
    def fields(self):return ('u','v0','v1','x0','x1','y0','y1') if self.floating else ('dx','dy') if self.pixels else ('dx','lo','hi')

def asset_setup(con):
    con.execute('''CREATE OR REPLACE TEMP TABLE sprite_scale_assets AS
    SELECT ROW_NUMBER() OVER (ORDER BY lump_name,flipped,width,height,left_offset,top_offset)::INTEGER AS asset_id, *,
        greatest(1,width,height,abs(left_offset),abs(width::INTEGER-left_offset),
            abs(top_offset),abs(height::INTEGER-top_offset))::INTEGER AS extent
    FROM (SELECT DISTINCT lump_name,flipped,width,height,left_offset,top_offset FROM sprite_rotation_lookup)''')

def denom(policy,a='a'):
    return {'height':f'{a}.height','extent':f'{a}.extent','adaptive':f'{a}.height',
            'global':f'(SELECT MAX(extent) FROM sprite_scale_assets)'}[policy]
def quantum(spec,a='v'):
    return f'CASE WHEN {a}.height * {a}.exact_scale < 8 THEN 2 WHEN {a}.height * {a}.exact_scale < 16 OR {a}.height * {a}.exact_scale > 168 THEN {min(4,spec.step*4)} ELSE {spec.step*4} END' if spec.policy=='adaptive' else str(spec.step*4)
def bins_sql(s):
    tiers=sorted(set([s.step*4,2,min(4,s.step*4)])) if s.policy=='adaptive' else [s.step*4]
    n=max(1,s.phase)
    return f'''WITH q AS (
       SELECT a.*, t.q4::INTEGER AS q4, t.q4::DOUBLE / 4 / {denom(s.policy)} AS scale_step
       FROM sprite_scale_assets a CROSS JOIN (VALUES {','.join(f'({x})' for x in tiers)}) t(q4)
    ), k AS (
       SELECT q.*, b.bin::INTEGER AS bin, b.bin * scale_step AS scale, x.px::INTEGER AS px,y.py::INTEGER AS py,
              x.px::DOUBLE/{n} AS ax,y.py::DOUBLE/{n} AS ay
       FROM q CROSS JOIN LATERAL range(1, floor({s.cap}/scale_step+0.5)::BIGINT+1) b(bin)
       CROSS JOIN range({n}) x(px) CROSS JOIN range({n}) y(py)
    ) SELECT k.*, {KEY('k')} AS lookup_key FROM k'''
def boundary(origin,scale,source,lim,outer0,outer1):
    """Correct ceil projection to match floor inverse sample with edge clamp."""
    raw=f'CEIL(({origin})+({scale})*({source}))'
    return f'''CASE WHEN {source}=0 THEN FLOOR({outer0})
      WHEN {source}={lim} THEN CEIL({outer1})
      WHEN ({raw}-1-({origin}))/({scale}) >= {source} THEN {raw}-1
      WHEN ({raw}-({origin}))/({scale}) < {source} THEN {raw}+1
      ELSE {raw} END'''
def corrected(raw,origin,scale,source,lim,outer0,outer1):
    return f'''CASE WHEN {source}=0 THEN FLOOR({outer0})
      WHEN {source}={lim} THEN CEIL({outer1})
      WHEN ({raw}-1-({origin}))/({scale}) >= {source} THEN {raw}-1
      WHEN ({raw}-({origin}))/({scale}) < {source} THEN {raw}+1
      ELSE {raw} END'''
def build_sql(s):
    # Source column coordinates are reflected before projection.
    keys='k.asset_id,k.q4,k.bin,k.px,k.py,k.lookup_key'
    if s.floating:
        return f'''WITH k AS ({bins_sql(s)}), r AS (
          SELECT {keys}, CASE WHEN k.flipped THEN k.width-1-r.x ELSE r.x END::INTEGER AS u,
              r.y_start::INTEGER AS v0,r.y_end::INTEGER AS v1,
              k.scale,k.left_offset,k.top_offset
          FROM k JOIN sprite_opaque_runs r USING(lump_name)
        ) SELECT asset_id,q4,bin,px,py,lookup_key,u,v0,v1,
             (u-left_offset)*scale AS x0,(u+1-left_offset)*scale AS x1,
             (v0-top_offset)*scale AS y0,(v1-top_offset)*scale AS y1 FROM r'''
    lo=boundary('k.ay-k.scale*k.top_offset','k.scale','r.y_start','k.height','k.ay-k.scale*k.top_offset','k.ay+k.scale*(k.height-k.top_offset)')
    hi=boundary('k.ay-k.scale*k.top_offset','k.scale','r.y_end','k.height','k.ay-k.scale*k.top_offset','k.ay+k.scale*(k.height-k.top_offset)')
    base=f'''WITH k AS ({bins_sql(s)}), cols AS (
       SELECT k.*, x.dx::INTEGER AS dx,
       least(k.width-1,greatest(0,floor((x.dx-(k.ax-k.scale*k.left_offset))/k.scale)::INTEGER)) AS u
       FROM k CROSS JOIN LATERAL range(floor(k.ax-k.scale*k.left_offset)::BIGINT,
                ceil(k.ax+k.scale*(k.width-k.left_offset))::BIGINT) x(dx)
    ), spans AS (
       SELECT {keys},k.dx,({lo})::INTEGER AS lo,({hi})::INTEGER AS hi
       FROM cols k JOIN sprite_opaque_runs r ON k.lump_name=r.lump_name
        AND r.x=CASE WHEN k.flipped THEN k.width-1-k.u ELSE k.u END
    )'''
    return base+(' SELECT asset_id,q4,bin,px,py,lookup_key,dx,y.dy::INTEGER AS dy FROM spans CROSS JOIN LATERAL range(lo,hi) y(dy) WHERE lo<hi' if s.pixels else ' SELECT * FROM spans WHERE lo<hi')

def projection_ctes(s):
    n=max(1,s.phase)
    ax='origin_x' if not s.phase else f'floor(origin_x*{n}+0.5)/{n}'
    ay='origin_y' if not s.phase else f'floor(origin_y*{n}+0.5)/{n}'
    # The exact world anchor remains independent of quantized scale.
    return f'''
, sprite_lookup_input AS (
 SELECT v.*,a.asset_id,a.extent,rs.focal/v.depth AS exact_scale,
    rs.cx+exact_scale*v.side AS origin_x,rs.cy-exact_scale*(v.base_z-c.pz) AS origin_y
 FROM sprite_variants v JOIN sprite_scale_assets a ON {' AND '.join('v.'+k+'=a.'+k for k in ASSET_COLS)}
 CROSS JOIN cam c CROSS JOIN render_settings rs
)
, sprite_lookup_bins AS (
 SELECT v.*, ({quantum(s)})::INTEGER AS q4,
   q4::DOUBLE/4/{denom(s.policy,'v')} AS scale_step,
   floor(exact_scale/scale_step+0.5)::INTEGER AS bin,
   {ax} AS ax,{ay} AS ay,
   floor(ax)::INTEGER AS ix,floor(ay)::INTEGER AS iy,
   {('round((ax-ix)*'+str(n)+')::INTEGER') if s.phase else '0::INTEGER'} AS px,
   {('round((ay-iy)*'+str(n)+')::INTEGER') if s.phase else '0::INTEGER'} AS py,
   exact_scale <= {s.cap} AND bin>0 AS use_lookup,
   CASE WHEN use_lookup THEN bin*scale_step ELSE exact_scale END AS scale
 FROM sprite_lookup_input v
)
, sprite_lookup_projected AS (
 SELECT b.*, {KEY('b')} AS lookup_key,
   ax-scale*left_offset AS x_left, ax+scale*(width-left_offset) AS x_right,
   ay-scale*top_offset AS y_top, ay+scale*(height-top_offset) AS y_bottom
 FROM sprite_lookup_bins b
)
, sprite_lookup_visible AS (
 SELECT * FROM sprite_lookup_projected
 WHERE x_right>0 AND x_left<320 AND y_bottom>0 AND y_top<168
)
'''
def lookup_join(s,method):
    src='lut.sprite_lookup'
    if method=='filtered':
        src='(SELECT * FROM lut.sprite_lookup WHERE lookup_key IN (SELECT lookup_key FROM sprite_lookup_visible WHERE use_lookup))'
    equi='l.lookup_key=p.lookup_key' if method!='components' else ' AND '.join('l.'+x+'=p.'+x for x in ('asset_id','q4','bin','px','py'))
    fields=','.join(('u.r.' if s.grouped else 'l.')+x+' AS '+x for x in s.fields)
    return f'''SELECT p.*, {fields}
      FROM sprite_lookup_visible p JOIN {src} l ON {equi}
      {'CROSS JOIN UNNEST(l.runs) u(r)' if s.grouped else ''}
      WHERE p.use_lookup'''
def renderer(s,method='key',reference=False):
    c=projection_ctes(s)
    # Reuse original column expansion and exact inverse boundary correction for fallback.
    proj=', sprite_projected AS (SELECT * FROM sprite_lookup_visible'+('' if reference else ' WHERE NOT use_lookup')+')\n'+MARK('sprite_projected')
    old=OLD_PROJECTION.replace(', sprite_spans AS (',', sprite_fallback_spans AS (')
    if reference:return PREFIX+c+proj+OLD_PROJECTION+MARK('sprite_spans')+TAIL
    common='thing_id,depth,sector_light,fullbright'
    if s.floating:
        # Continuous offsets, corrected using inverse rule at rasterization time.
        bx=lambda x,src:corrected(f'CEIL(ax+{x})','x_left','scale',src,'width','x_left','x_right')
        by=lambda y,src:corrected(f'CEIL(ay+{y})','y_top','scale',src,'height','y_top','y_bottom')
        lookup=f'''
, sprite_lookup_rects AS (
 SELECT {common},greatest(0,({bx('x0','u')}))::INTEGER AS xl,
 least(320,({bx('x1','u+1')}))::INTEGER AS xr,
 greatest(0,({by('y0','v0')}))::INTEGER AS lo,
 least(168,({by('y1','v1')}))::INTEGER AS hi
 FROM sprite_lookup_rows
)
, sprite_lookup_spans AS (
 SELECT {common},xs.x::INTEGER AS col_x,lo AS y_start,hi-1 AS y_end
 FROM sprite_lookup_rects JOIN range(320) xs(x) ON xs.x>=xl AND xs.x<xr WHERE lo<hi
)
'''
    elif s.pixels:
        lookup=f'''
, sprite_lookup_spans AS (
 SELECT {common},ix+dx AS col_x,iy+dy AS y_start,iy+dy AS y_end
 FROM sprite_lookup_rows WHERE ix+dx BETWEEN 0 AND 319 AND iy+dy BETWEEN 0 AND 167
)
'''
    else:
        lookup=f'''
, sprite_lookup_spans AS (
 SELECT {common},ix+dx AS col_x,greatest(0,iy+lo) AS y_start,least(167,iy+hi-1) AS y_end
 FROM sprite_lookup_rows WHERE ix+dx BETWEEN 0 AND 319 AND iy+hi>0 AND iy+lo<168
)
'''
    cols=common+',col_x,y_start,y_end'
    return PREFIX+c+proj+old+', sprite_lookup_rows AS ('+lookup_join(s,method)+')\n'+lookup+f', sprite_spans AS (SELECT {cols} FROM sprite_fallback_spans UNION ALL SELECT {cols} FROM sprite_lookup_spans)\n'+MARK('sprite_spans')+TAIL

def layout_sql(s,order):
    select='*'
    if s.grouped:
        select='asset_id,q4,bin,px,py,lookup_key,list(struct_pack('+','.join(f'{x}:={x}' for x in s.fields)+')) AS runs'
    sort={'sprite':'asset_id,q4,bin,px,py','scale':'bin,q4,asset_id,px,py','key':'lookup_key','shuffled':'hash(lookup_key)'}[order]
    return f'CREATE TABLE lut.sprite_lookup AS SELECT {select} FROM lookup_raw '+(' GROUP BY asset_id,q4,bin,px,py,lookup_key' if s.grouped else '')+' ORDER BY '+sort
