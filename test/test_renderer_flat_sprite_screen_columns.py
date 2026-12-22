"""F-S05a: screen-to-source column mapping; no opacity or depth resolution."""
from pathlib import Path
import math
import random

import duckdb
import pytest


SQL=Path(__file__).resolve().parents[1]/"sql"/"renderer_flat_late.sql"
SPRITE_SETUP=SQL.parent/"renderer_flat_sprite_setup.sql"
FIELDS=("thing_id","col_x","depth","scale","lump_name","source_x",
        "y_top","y_bottom","height","sector_light","fullbright")
TYPES=("INTEGER","INTEGER","DOUBLE","DOUBLE","VARCHAR","SMALLINT",
       "DOUBLE","DOUBLE","SMALLINT","SMALLINT","BOOLEAN")


def cut(stage):
    source=SQL.read_text(encoding="utf-8-sig")
    marker="-- @test-cut: "+stage
    assert source.count(marker)==1
    return source.split(marker)[0]


def fetch(con, query, params):
    cur=con.execute(query,params)
    assert tuple(c[0] for c in cur.description)==FIELDS
    assert tuple(str(c[1]) for c in cur.description)==TYPES
    rows=sorted(cur.fetchall())
    assert len(rows)==len({r[:2] for r in rows})
    assert all(0<=r[1]<320 and r[5]>=0 for r in rows)
    return rows


def reference(projected):
    """Expand only the visible horizontal interval using Python sampling."""
    output=[]
    for i,depth,scale,lump,flip,w,h,light,bright,left,right,top,bottom in projected:
        start=max(0,math.floor(left))
        end=min(320,math.ceil(right))
        for x in range(start,end):
            u=max(0,min(w-1,math.floor((x-left)/scale)))
            if flip:
                u=w-1-u
            output.append((i,x,depth,scale,lump,u,top,bottom,h,light,bright))
    return sorted(output)


@pytest.fixture
def cols_con():
    db=duckdb.connect()
    try:
        db.execute("""
            CREATE TABLE test_projected (
                thing_id INTEGER PRIMARY KEY,
                depth DOUBLE, scale DOUBLE, lump_name VARCHAR,
                flipped BOOLEAN,width SMALLINT,height SMALLINT,
                sector_light SMALLINT,fullbright BOOLEAN,
                x_left DOUBLE,x_right DOUBLE,y_top DOUBLE,y_bottom DOUBLE
            )
        """)
        yield db
    finally:
        db.close()


def sprite(i, left=100., scale=1., width=8, flip=False,
           top=30.25,height=56,light=160,bright=False,lump="TEST"):
    return (i,160./scale,scale,lump,flip,width,height,light,bright,
            left,left+scale*width,top,top+scale*height)


def evaluate(con, projected):
    con.execute("DELETE FROM test_projected")
    if projected:
        con.executemany("INSERT INTO test_projected VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",projected)
    prev,end=cut("sprite_projected"),cut("sprite_screen_columns")
    assert end.startswith(prev)
    sql=("WITH sprite_projected AS (SELECT * FROM test_projected)\n"
         +end[len(prev):]+"\nSELECT * FROM sprite_screen_columns")
    rows=fetch(con,sql,())
    assert rows==reference(projected)
    widths={r[0]:r[5] for r in projected}
    assert all(r[5]<widths[r[0]] for r in rows)
    return rows


def pairs(rows):
    return [(r[1],r[5]) for r in rows]


@pytest.mark.parametrize("scale,expected",[
    (.25,[0,4]),(.5,[0,2,4,6]),(1.,list(range(8))),
    (2.,[i for i in range(8) for _ in range(2)]),
    (3.,[i for i in range(8) for _ in range(3)]),
])
def test_flat_sprite_screen_columns_scaling(cols_con,scale,expected):
    rows=evaluate(cols_con,[sprite(1,scale=scale)])
    assert pairs(rows)==list(zip(range(100,100+len(expected)),expected))


def test_flat_sprite_screen_columns_flipped(cols_con):
    rows=evaluate(cols_con,[sprite(1,scale=2.,flip=True),sprite(2,scale=.5,flip=True)])
    assert [r[5] for r in rows if r[0]==1]==[i for i in reversed(range(8)) for _ in range(2)]
    assert [r[5] for r in rows if r[0]==2]==[7,5,3,1]


def test_flat_sprite_screen_columns_fractional_bounds(cols_con):
    rows=evaluate(cols_con,[sprite(1,left=100.25,scale=1.5,width=3)])
    # Floor left and ceil right - 1. The first source coordinate is clamped.
    assert pairs(rows)==[(100,0),(101,0),(102,1),(103,1),(104,2)]


def test_flat_sprite_screen_columns_clipping_preserves_sampling(cols_con):
    rows=evaluate(cols_con,[sprite(1,left=-3.25,scale=2.,width=4),
                            sprite(2,left=317.5,scale=2.,width=4,flip=True)])
    assert pairs([r for r in rows if r[0]==1])==[(0,1),(1,2),(2,2),(3,3),(4,3)]
    assert pairs([r for r in rows if r[0]==2])==[(317,3),(318,3),(319,3)]


def test_flat_sprite_screen_columns_full_width_near_sprite(cols_con):
    rows=evaluate(cols_con,[sprite(1,left=-500.,scale=40.,width=40)])
    assert len(rows)==320
    assert rows[0][1:6]==(0,4.,40.,"TEST",12)
    assert rows[-1][1]==319 and rows[-1][5]==20


def test_flat_sprite_screen_columns_one_pixel_and_empty(cols_con):
    assert evaluate(cols_con,[])==[]
    rows=evaluate(cols_con,[sprite(1,left=319.75,scale=.01,width=1)])
    assert pairs(rows)==[(319,0)]


def test_flat_sprite_screen_columns_multiple_entities_and_metadata(cols_con):
    rows=evaluate(cols_con,[sprite(1,width=2,lump="SHARED",light=96,bright=True),
                            sprite(2,width=2,lump="SHARED",light=200,flip=True)])
    assert len(rows)==4
    first=rows[0]
    assert first==(1,100,160.,1.,"SHARED",0,30.25,86.25,56,96,True)
    assert [r[5] for r in rows if r[0]==2]==[1,0]


def test_flat_sprite_screen_columns_random(cols_con):
    rng=random.Random(20261220)
    projected=[]
    for i in range(1,251):
        width=rng.randrange(1,90)
        scale=rng.choice([.125,.25,.5,.75,1.,1.25,1.5,2.,4.,10.,40.])
        left=rng.randrange(-200,321)/4.
        projected.append(sprite(i,left,scale,width,flip=bool(i%2)))
    assert evaluate(cols_con,projected)==evaluate(cols_con,projected[::-1])


def test_flat_sprite_screen_columns_real_map(con):
    con.execute(SPRITE_SETUP.read_text(encoding="utf-8-sig"))
    map_id,=con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player,x,y,angle=con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """,[map_id]).fetchone()
    total=0
    for heading in (float(angle),float(angle)+90.,float(angle)+180.,float(angle)+270.):
        params=(map_id,player,2,float(x),float(y),41.,heading)
        projected=con.execute(
            cut("sprite_projected")+"\nSELECT * FROM sprite_projected",params
        ).fetchall()
        actual=fetch(con,cut("sprite_screen_columns")+"\nSELECT * FROM sprite_screen_columns",params)
        assert actual==reference(projected)
        total+=len(actual)
        print(f"heading {heading}: {len(projected)} sprites, {len(actual)} screen columns",flush=True)
    assert total>0
