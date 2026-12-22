"""F-S05c: expand sprite spans to the existing compact fragment schema."""
from pathlib import Path
import math
import random
from collections import Counter

import duckdb
import pytest


ROOT=Path(__file__).resolve().parents[1]
SQL=ROOT/"sql"/"renderer_flat_late.sql"
SPRITE_SETUP=ROOT/"sql"/"renderer_flat_sprite_setup.sql"
RUN_SETUP=ROOT/"sql"/"renderer_flat_sprite_runs_setup.sql"
FIELDS=("pixel_id","depth","stable_id","color")
TYPES=("USMALLINT","DOUBLE","BIGINT","UTINYINT")
BASE=1<<41
SIZE=320*168


def cut(stage):
    source=SQL.read_text(encoding="utf-8-sig")
    marker="-- @test-cut: "+stage
    assert source.count(marker)==1
    return source.split(marker)[0]


def fetch(con, query, params=()):
    cur=con.execute(query,params)
    assert tuple(c[0] for c in cur.description)==FIELDS
    assert tuple(str(c[1]) for c in cur.description)==TYPES
    rows=cur.fetchall()
    assert all(0<=p<SIZE and math.isfinite(d) and d>0
               and BASE<=sid<BASE+(1<<31) and 0<=c<=255
               for p,d,sid,c in rows)
    return rows


def reference(spans):
    rows=[]
    for i,x,depth,light,bright,start,end in spans:
        color=255 if bright else max(0,min(255,light))
        for y in range(start,end+1):
            rows.append((y*320+x,depth,BASE+i,color))
    return rows


@pytest.fixture
def fragment_con():
    db=duckdb.connect()
    try:
        db.execute("""
            CREATE TABLE test_spans (
                thing_id INTEGER,col_x INTEGER,depth DOUBLE,
                sector_light SMALLINT,fullbright BOOLEAN,
                y_start INTEGER,y_end INTEGER
            )
        """)
        yield db
    finally:
        db.close()


def evaluate(con,spans):
    con.execute("DELETE FROM test_spans")
    if spans:
        con.executemany("INSERT INTO test_spans VALUES (?,?,?,?,?,?,?)",spans)
    prev,end=cut("sprite_spans"),cut("sprite_fragments")
    assert end.startswith(prev)
    sql=("WITH sprite_spans AS (SELECT * FROM test_spans)\n"
         +end[len(prev):]+"\nSELECT * FROM sprite_fragments")
    rows=fetch(con,sql)
    assert Counter(rows)==Counter(reference(spans))
    assert len(rows)==sum(s[-1]-s[-2]+1 for s in spans)
    return sorted(rows)


def test_flat_sprite_fragments_empty(fragment_con):
    assert evaluate(fragment_con,[])==[]


def test_flat_sprite_fragments_screen_corners(fragment_con):
    rows=evaluate(fragment_con,[
        (0,0,4.,100,False,0,0),
        (1,319,10.,150,False,0,0),
        (2,0,20.,200,False,167,167),
        (3,319,30.,255,False,167,167),
    ])
    assert [r[0] for r in rows]==[0,319,53440,53759]


def test_flat_sprite_fragments_inclusive_runs_and_transparency(fragment_con):
    rows=evaluate(fragment_con,[
        (42,100,80.,120,False,20,24),
        (42,100,80.,120,False,28,30),
    ])
    assert len(rows)==8
    assert [r[0] for r in rows]==[y*320+100 for y in (20,21,22,23,24,28,29,30)]
    assert {r[1:] for r in rows}=={(80.,BASE+42,120)}


@pytest.mark.parametrize("light,bright,color",[
    (-32768,False,0),(-1,False,0),(0,False,0),(1,False,1),
    (128,False,128),(254,False,254),(255,False,255),
    (256,False,255),(32767,False,255),(0,True,255),(-1,True,255),
])
def test_flat_sprite_fragments_color(fragment_con,light,bright,color):
    assert evaluate(fragment_con,[(5,0,100.,light,bright,0,0)])==[
        (0,100.,BASE+5,color)
    ]


def test_flat_sprite_fragments_overlaps_and_stable_ids(fragment_con):
    rows=evaluate(fragment_con,[
        (1,90,10.,0,False,4,4),
        (2,90,10.,200,False,4,4),
        (2147483647,90,math.nextafter(10.,math.inf),100,True,4,4),
    ])
    assert len(rows)==3
    assert [r[2] for r in rows]==[BASE+1,BASE+2,BASE+2147483647]
    assert rows[0][3]==0  # opaque black is still a valid fragment
    assert rows[2][1]>rows[1][1]


def test_flat_sprite_fragments_full_height(fragment_con):
    rows=evaluate(fragment_con,[(7,319,4.,255,True,0,167)])
    assert len(rows)==168
    assert rows[0][0]==319 and rows[-1][0]==53759


def test_flat_sprite_fragments_random_order(fragment_con):
    rng=random.Random(20261221)
    spans=[]
    for i in range(500):
        start=rng.randrange(168)
        end=rng.randrange(start,168)
        spans.append((i,rng.randrange(320),rng.choice([4.,10.,50.5,160.,1e6]),
                      rng.randrange(-10,300),bool(i%3==0),start,end))
    assert evaluate(fragment_con,spans)==evaluate(fragment_con,spans[::-1])


def test_flat_sprite_fragments_real_map(con):
    con.execute(SPRITE_SETUP.read_text(encoding="utf-8-sig"))
    con.execute(RUN_SETUP.read_text(encoding="utf-8-sig"))
    map_id,=con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player,x,y,angle=con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """,[map_id]).fetchone()
    poses=[(float(x),float(y),float(angle)+i*45.) for i in range(8)]
    poses.append((1104.4,-3323.2,84.))
    total=0
    for px,py,heading in poses:
        params=(map_id,player,2,px,py,41.,heading)
        spans=con.execute(cut("sprite_spans")+"\nSELECT * FROM sprite_spans",params).fetchall()
        got=fetch(con,cut("sprite_fragments")+"\nSELECT * FROM sprite_fragments",params)
        assert Counter(got)==Counter(reference(spans))
        assert len(got)==sum(s[-1]-s[-2]+1 for s in spans)
        assert len(got)==len({(r[0],r[2]) for r in got})
        total+=len(got)
        print(f"pose {(px,py,heading)}: {len(spans)} spans, {len(got)} fragments",flush=True)
    assert total>0
