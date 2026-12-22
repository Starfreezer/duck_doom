"""F-S05b: compare run projection against independent per-pixel sampling."""
from collections import defaultdict
from pathlib import Path
import math
import random

import duckdb
import pytest


ROOT=Path(__file__).resolve().parents[1]
SQL=ROOT/"sql"/"renderer_flat_late.sql"
SPRITE_SETUP=ROOT/"sql"/"renderer_flat_sprite_setup.sql"
RUN_SETUP=ROOT/"sql"/"renderer_flat_sprite_runs_setup.sql"
FIELDS=("thing_id","col_x","depth","sector_light","fullbright","y_start","y_end")
TYPES=("INTEGER","INTEGER","DOUBLE","SMALLINT","BOOLEAN","INTEGER","INTEGER")


def cut(stage):
    source=SQL.read_text(encoding="utf-8-sig")
    marker="-- @test-cut: "+stage
    assert source.count(marker)==1
    return source.split(marker)[0]


def fetch(con, query, params=()):
    cur=con.execute(query,params)
    assert tuple(c[0] for c in cur.description)==FIELDS
    assert tuple(str(c[1]) for c in cur.description)==TYPES
    rows=sorted(cur.fetchall())
    assert all(0<=r[1]<320 and 0<=r[-2]<=r[-1]<168 for r in rows)
    return rows


def opacity(pixels):
    result=defaultdict(set)
    for lump,x,y,*_ in pixels:
        result[lump,x].add(y)
    return result


def reference(columns, masks):
    """Independent reference: sample every screen pixel, never project runs."""
    result=set()
    for i,x,depth,scale,lump,u,top,bottom,h,light,bright in columns:
        mask=masks.get((lump,u),set())
        for y in range(max(0,math.floor(top)),min(168,math.ceil(bottom))):
            v=max(0,min(h-1,math.floor((y-top)/scale)))
            if v in mask:
                result.add((i,x,depth,light,bright,y))
    return result


def compare(spans,columns,masks):
    expanded=[(*r[:5],y) for r in spans for y in range(r[-2],r[-1]+1)]
    assert len(expanded)==len(set(expanded)), "Overlapping runs for one entity/column"
    actual=set(expanded)
    expected=reference(columns,masks)
    assert actual==expected, (
        f"Missing: {sorted(expected-actual)[:10]}, extra: {sorted(actual-expected)[:10]}"
    )


@pytest.fixture
def span_con():
    db=duckdb.connect()
    try:
        db.execute("""
            CREATE TABLE test_columns (
                thing_id INTEGER,col_x INTEGER,depth DOUBLE,scale DOUBLE,
                lump_name VARCHAR,source_x SMALLINT,y_top DOUBLE,y_bottom DOUBLE,
                height SMALLINT,sector_light SMALLINT,fullbright BOOLEAN,
                PRIMARY KEY(thing_id,col_x)
            );
            CREATE TABLE sprite_pixels (
                lump_name VARCHAR,x SMALLINT,y SMALLINT,palette_index UTINYINT,
                PRIMARY KEY(lump_name,x,y)
            );
        """)
        yield db
    finally:
        db.close()


def column(i=1,x=100,top=20.,scale=1.,height=10,lump="A",u=0,
           light=144,bright=False,bottom=None):
    if bottom is None:
        bottom=top+scale*height
    return (i,x,160./scale,scale,lump,u,top,bottom,height,light,bright)


def px(ys,lump="A",x=0):
    return [(lump,x,y,0) for y in ys]


def evaluate(con, columns, pixels):
    con.execute("DELETE FROM test_columns")
    con.execute("DELETE FROM sprite_pixels")
    if columns:
        con.executemany("INSERT INTO test_columns VALUES (?,?,?,?,?,?,?,?,?,?,?)",columns)
    if pixels:
        con.executemany("INSERT INTO sprite_pixels VALUES (?,?,?,?)",pixels)
    con.execute(RUN_SETUP.read_text(encoding="utf-8-sig"))
    prev,end=cut("sprite_screen_columns"),cut("sprite_spans")
    assert end.startswith(prev)
    sql=("WITH sprite_screen_columns AS (SELECT * FROM test_columns)\n"
         +end[len(prev):]+"\nSELECT * FROM sprite_spans")
    spans=fetch(con,sql)
    compare(spans,columns,opacity(pixels))
    return spans


def intervals(spans):
    return [(r[-2],r[-1]) for r in spans]


def test_flat_sprite_spans_enlargement_and_gaps(span_con):
    spans=evaluate(span_con,[column(scale=2.)],px([1,2,3,6,7,8,9]))
    assert intervals(spans)==[(22,27),(32,39)]


def test_flat_sprite_spans_shrinking_and_disappearing_runs(span_con):
    spans=evaluate(span_con,[column(scale=.5)],px([1,3,4,5,8,9]))
    assert intervals(spans)==[(22,22),(24,24)]
    assert evaluate(span_con,[column(scale=.25)],px([1,2,3]))==[]


def test_flat_sprite_spans_fractional_outer_edges(span_con):
    spans=evaluate(span_con,[column(top=20.25,scale=1.5,height=4)],px([0,3]))
    assert intervals(spans)==[(20,21),(25,26)]
    # Independently calculated projected bottom may round slightly differently.
    spans=evaluate(span_con,[column(top=20.25,scale=1.5,height=4,
                                   bottom=math.nextafter(26.,math.inf))],px([3]))
    assert intervals(spans)==[(25,26)]


def test_flat_sprite_spans_upper_lower_clipping(span_con):
    spans=evaluate(span_con,[
        column(i=1,top=-5.5,scale=2.,height=10),
        column(i=2,top=163.25,scale=2.,height=10),
        column(i=3,top=-100.,scale=40.,height=10),
    ],px(range(10)))
    assert intervals(spans)==[(0,14),(163,167),(0,167)]


def test_flat_sprite_spans_rounding_at_integer_boundary(span_con):
    # For y=1, top=.4 and scale=.2, inverse sampling yields
    # floor(2.9999999999999996)=2 even though forward boundary is 1.
    # A run starting at source row 3 must not incorrectly include screen y=1.
    assert evaluate(span_con,[column(top=.4,scale=.2)],px([3]))==[]
    spans=evaluate(span_con,[column(top=.4,scale=.2)],px([2]))
    assert intervals(spans)==[(1,1)]
    # Corrected endpoint and start must partition the same screen rows.
    for top in (.4,math.nextafter(.4,0.),math.nextafter(.4,1.)):
        evaluate(span_con,[column(top=top,scale=.2)],px([0,2,3,5,8,9]))


def test_flat_sprite_spans_independent_columns_and_entities(span_con):
    columns=[column(i=1,x=100,u=0),column(i=1,x=101,u=1),
             column(i=2,x=100,u=0,light=255,bright=True,lump="B"),
             column(i=3,x=102,u=9)]
    pixels=px([1,2])+px([5,6],x=1)+px([0,9],lump="B")
    rows=evaluate(span_con,columns,pixels)
    assert intervals(rows)==[(21,22),(25,26),(20,20),(29,29)]
    assert rows[-1][:5]==(2,100,160.,255,True)


def test_flat_sprite_spans_empty(span_con):
    assert evaluate(span_con,[],[])==[]
    assert evaluate(span_con,[column()],[])==[]
    assert evaluate(span_con,[],px([0,1]))==[]


def test_flat_sprite_spans_random_differential(span_con):
    rng=random.Random(20261221)
    pixels=[]
    for u in range(8):
        pixels.extend(px([y for y in range(40) if rng.random()<.6],x=u))
    columns=[]
    for i in range(1,501):
        top=rng.uniform(-250,168) if i%2 else rng.randrange(-200,336)/10.
        scale=rng.choice([.01,.1,.2,.3,.5,.75,1.,1.3,1.5,2.,4.,10.,40.])
        columns.append(column(i=i,x=i%320,top=top,scale=scale,height=40,u=i%8))
    assert evaluate(span_con,columns,pixels)==evaluate(span_con,columns[::-1],pixels[::-1])


def test_flat_sprite_spans_real_map(con):
    con.execute(SPRITE_SETUP.read_text(encoding="utf-8-sig"))
    con.execute(RUN_SETUP.read_text(encoding="utf-8-sig"))
    masks=opacity(con.execute("SELECT lump_name,x,y FROM sprite_pixels").fetchall())
    map_id,=con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player,x,y,angle=con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """,[map_id]).fetchone()
    total=0
    poses=[(float(x),float(y),float(angle)+i*30.) for i in range(12)]
    poses.append((1104.4,-3323.2,84.))
    for px,py,heading in poses:
        params=(map_id,player,2,px,py,41.,heading)
        columns=con.execute(cut("sprite_screen_columns")+"\nSELECT * FROM sprite_screen_columns",params).fetchall()
        spans=fetch(con,cut("sprite_spans")+"\nSELECT * FROM sprite_spans",params)
        compare(spans,columns,masks)
        pixel_count=sum(r[-1]-r[-2]+1 for r in spans)
        total+=pixel_count
        print(f"pose {(px,py,heading)}: {len(columns)} columns, {len(spans)} spans, {pixel_count} candidates",flush=True)
    assert total>0
