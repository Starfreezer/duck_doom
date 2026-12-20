"""Exact depth-resolution candidates. Change only the resolver section."""
from pathlib import Path
HERE=Path(__file__).resolve().parent
SQL=(HERE/'renderer_flat_late.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
START='-- @test-cut: combined_fragments'
END='-- @test-cut: resolved_pixels'
BASE='struct_pack(depth := depth, stable_id := stable_id, color := color)'
TAIL='(stable_id * 256 + color::BIGINT)'
# All candidates retain exact finite positive DOUBLE depth, deterministic
# stable ID order, and color tie-break. Renderer IDs are nonnegative and
# < 2^55, so stable_id*256+color is a signed BIGINT without overflow.
VARIANTS={
 'struct_argmin':None,
 'packed_tail_argmin':f'SELECT pixel_id, ARG_MIN(color, struct_pack(depth := depth, tail := {TAIL})) AS color FROM combined_fragments GROUP BY pixel_id',
 'struct_min':'SELECT pixel_id, (MIN('+BASE+')).color AS color FROM combined_fragments GROUP BY pixel_id',
 'packed_tail_min':f'SELECT pixel_id, ((MIN(struct_pack(depth := depth, tail := {TAIL}))).tail & 255)::UTINYINT AS color FROM combined_fragments GROUP BY pixel_id',
 'sortkey_argmin':"SELECT pixel_id, ARG_MIN(color, create_sort_key(depth, 'ASC NULLS LAST', stable_id, 'ASC NULLS LAST', color, 'ASC NULLS LAST')) AS color FROM combined_fragments GROUP BY pixel_id",
 'ordered_argmin':'SELECT pixel_id, ARG_MIN(color, depth ORDER BY stable_id, color) AS color FROM combined_fragments GROUP BY pixel_id',
 'distinct_on':'SELECT DISTINCT ON (pixel_id) pixel_id, color FROM combined_fragments ORDER BY pixel_id, depth, stable_id, color',
 'window_rank':'SELECT pixel_id, color FROM combined_fragments QUALIFY ROW_NUMBER() OVER (PARTITION BY pixel_id ORDER BY depth, stable_id, color)=1',
 'min_depth_join':f'''SELECT f.pixel_id, (MIN(f.stable_id * 256 + f.color::BIGINT) & 255)::UTINYINT AS color
 FROM combined_fragments f JOIN (SELECT pixel_id, MIN(depth) AS depth FROM combined_fragments GROUP BY pixel_id) d
 ON f.pixel_id=d.pixel_id AND f.depth=d.depth GROUP BY f.pixel_id''',
 'two_stage':f'''SELECT pixel_id, ARG_MIN(color, winner) AS color
 FROM (
     SELECT pixel_id, (MIN({BASE})).color AS color, MIN({BASE}) AS winner
     FROM wall_fragments GROUP BY pixel_id
     UNION ALL
     SELECT pixel_id, (MIN({BASE})).color AS color, MIN({BASE}) AS winner
     FROM plane_fragments GROUP BY pixel_id
 ) winners GROUP BY pixel_id'''
}
def build(name):
    if name=='struct_argmin':return SQL
    assert SQL.count(START)==SQL.count(END)==1
    pre,rest=SQL.split(START)
    _,post=rest.split(END)
    return pre+START+'\n\n, resolved_pixels AS (\n'+VARIANTS[name]+'\n)\n'+END+post

def resolver_only(name):
    # Both direct sources and concatenation are present for a two-stage variant.
    q=build(name);return '''WITH wall_fragments AS (SELECT * FROM test_walls),
 plane_fragments AS (SELECT * FROM test_planes),
 combined_fragments AS (
 SELECT * FROM wall_fragments UNION ALL SELECT * FROM plane_fragments)
 '''+q.split(START)[1].split(END)[0]+'SELECT * FROM resolved_pixels ORDER BY pixel_id'
