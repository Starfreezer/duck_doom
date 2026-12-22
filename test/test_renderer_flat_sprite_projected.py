"""F-S03b: sprite projection and exact unrounded rectangle rejection."""
from pathlib import Path
import math

import duckdb
import pytest


SQL = Path(__file__).resolve().parents[1] / "sql" / "renderer_flat_late.sql"
SPRITE_SETUP = SQL.parent / "renderer_flat_sprite_setup.sql"
FIELDS = (
    "thing_id", "depth", "scale", "lump_name", "flipped", "width", "height",
    "sector_light", "fullbright", "x_left", "x_right", "y_top", "y_bottom",
)


def cut(stage):
    source = SQL.read_text(encoding="utf-8-sig")
    marker = "-- @test-cut: " + stage
    assert source.count(marker) == 1
    return source.split(marker)[0]


def fetch(con, query, params):
    cur = con.execute(query, params)
    assert tuple(c[0] for c in cur.description) == FIELDS
    assert tuple(str(c[1]) for c in cur.description[-4:]) == ("DOUBLE",)*4
    rows = cur.fetchall()
    assert len(rows) == len({row[0] for row in rows})
    assert all(math.isfinite(r[2]) and r[2] > 0 for r in rows)
    return {r[0]:r for r in rows}


def settings(con, params):
    return con.execute(
        cut("render_settings") + "\nSELECT focal,cx,cy,screen_w,screen_h FROM render_settings",
        params,
    ).fetchone()


@pytest.fixture
def projected_con():
    db = duckdb.connect()
    try:
        db.execute("""
            CREATE TABLE test_variants (
                thing_id INTEGER PRIMARY KEY,
                depth DOUBLE, side DOUBLE, base_z FLOAT,
                sector_light SMALLINT, fullbright BOOLEAN,
                lump_name VARCHAR, flipped BOOLEAN, width SMALLINT,
                height SMALLINT, left_offset SMALLINT, top_offset SMALLINT
            )
        """)
        yield db
    finally:
        db.close()


def entity(i, depth=160., side=0., z=8., width=32, height=56,
           left=16, top=56, bright=False, flipped=False, light=144):
    return (i,depth,side,z,light,bright,f"TEST{i}",flipped,width,height,left,top)


def reference(row, focal, cx, cy, screen_w, screen_h, pz):
    i, depth, side, base_z, light, bright, lump, flipped, w,h,left,top = row
    scale = focal/depth
    # Compute each corner from its world-space offset around the anchor.
    x0 = cx + scale*side - scale*left
    x1 = cx + scale*side + scale*(w-left)
    y0 = cy - scale*(base_z+top-pz)
    y1 = cy - scale*(base_z+top-h-pz)
    if x1 <= 0 or x0 >= screen_w or y1 <= 0 or y0 >= screen_h:
        return None
    return (i,depth,scale,lump,flipped,w,h,light,bright,x0,x1,y0,y1)


def compare(actual, expected):
    assert set(actual) == set(expected)
    for i, row in actual.items():
        ref = expected[i]
        assert row[:2] == ref[:2]
        assert row[2] == pytest.approx(ref[2], abs=1e-10)
        assert row[3:9] == ref[3:9]
        assert row[9:] == pytest.approx(ref[9:], abs=1e-7)
        assert row[10] > row[9] and row[12] > row[11]
        assert row[10]-row[9] == pytest.approx(row[5]*row[2], abs=1e-7)
        assert row[12]-row[11] == pytest.approx(row[6]*row[2], abs=1e-7)


def evaluate(con, entities, pz=41.):
    params = (1,0,2,0.,0.,pz,0.)
    con.execute("DELETE FROM test_variants")
    if entities:
        con.executemany("INSERT INTO test_variants VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", entities)
    start, prev, end = cut("cam"),cut("sprite_variants"),cut("sprite_projected")
    assert prev.startswith(start) and end.startswith(prev)
    sql = (start + "\n, sprite_variants AS (SELECT * FROM test_variants)\n"
           + end[len(prev):] + "\nSELECT * FROM sprite_projected")
    actual = fetch(con,sql,params)
    cfg = settings(con,params)
    expected = {}
    for row in con.execute("SELECT * FROM test_variants").fetchall():
        value = reference(row,*cfg,pz)
        if value is not None:
            expected[row[0]] = value
    compare(actual,expected)
    return actual


def test_flat_sprite_projected_scaling(projected_con):
    rows = evaluate(projected_con,[entity(i,depth=d) for i,d in enumerate(
        (40.,80.,160.,320.,640.),1)])
    assert len(rows) == 5
    for i, (scale,width,height) in enumerate(
        [(4,128,224),(2,64,112),(1,32,56),(.5,16,28),(.25,8,14)],1):
        row=rows[i]
        assert row[2] == pytest.approx(scale)
        assert row[10]-row[9] == pytest.approx(width)
        assert row[12]-row[11] == pytest.approx(height)


def test_flat_sprite_projected_offsets_and_metadata(projected_con):
    cfg = settings(projected_con,(1,0,2,0.,0.,41.,0.))
    focal = cfg[0]   # scale exactly 1, independent of tan() rounding
    rows=evaluate(projected_con,[
        entity(1,depth=focal,side=25.5,z=8.25,width=30,height=50,
               left=7,top=43,bright=True,flipped=True,light=200),
        entity(2,depth=focal,side=-10.,z=8.,width=30,height=50,left=-3,top=-5),
    ])
    assert rows[1][3:9] == ("TEST1",True,30,50,200,True)
    assert rows[1][9:] == pytest.approx((178.5,208.5,73.75,123.75))
    assert rows[2][9:] == pytest.approx((153.,183.,122.,172.))


def test_flat_sprite_projected_camera_height(projected_con):
    e=[entity(1)]
    a=evaluate(projected_con,e,pz=41.)[1]
    b=evaluate(projected_con,e,pz=51.)[1]
    assert b[9:11] == pytest.approx(a[9:11])
    assert b[11]-a[11] == pytest.approx(10*a[2])
    assert b[12]-a[12] == pytest.approx(10*a[2])


def test_flat_sprite_projected_exact_boundaries(projected_con):
    f = settings(projected_con,(1,0,2,0.,0.,41.,0.))[0]
    # At exact scale=1, use width/height=20 and offsets=0.
    # x_left=160+side; y_top=125-z; y_bottom=145-z.
    def e(i,side,z):
        return entity(i,depth=f,side=side,z=z,width=20,height=20,left=0,top=0)
    rows=evaluate(projected_con,[
        e(1,-180.,100.),     # right=0: touches left boundary only
        e(2,-179.75,100.),   # right=.25: visible fraction
        e(3,160.,100.),      # left=320: touches right boundary only
        e(4,159.75,100.),    # left=319.75: visible fraction
        e(5,0.,145.),        # bottom=0: touches top only
        e(6,0.,144.75),      # bottom=.25: visible fraction
        e(7,0.,-43.),        # top=168: touches bottom only
        e(8,0.,-42.75),      # top=167.75: visible fraction
        e(9,161.,100.),      # entirely to the right
        e(10,0.,146.),       # entirely above
    ])
    assert set(rows)=={2,4,6,8}
    assert rows[2][10]==pytest.approx(.25)
    assert rows[4][9]==pytest.approx(319.75)
    assert rows[6][12]==pytest.approx(.25)
    assert rows[8][11]==pytest.approx(167.75)


def test_flat_sprite_projected_preserves_unclipped_bounds(projected_con):
    # Origin is far off-screen, but a wide sprite extends onto the viewport.
    f = settings(projected_con,(1,0,2,0.,0.,41.,0.))[0]
    rows = evaluate(projected_con,[
        entity(1,depth=f,side=200.,width=200,height=220,left=100,top=180,z=8.),
        entity(2,depth=f,side=-200.,width=200,height=220,left=100,top=180,z=8.),
    ])
    assert set(rows)=={1,2}
    assert rows[1][9:] == pytest.approx((260.,460.,-63.,157.))
    assert rows[2][9:] == pytest.approx((-140.,60.,-63.,157.))


def test_flat_sprite_projected_empty(projected_con):
    assert evaluate(projected_con,[]) == {}


def test_flat_sprite_projected_real_map(con):
    """Use production retrieval and initialize only this test's asset lookup."""
    con.execute(SPRITE_SETUP.read_text(encoding="utf-8-sig"))
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player,x,y,angle = con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """,[map_id]).fetchone()
    total=0
    for heading in (float(angle),float(angle)+90.,float(angle)+180.,float(angle)+270.):
        params=(map_id,player,2,float(x),float(y),41.,heading)
        cfg=settings(con,params)
        variants=con.execute(cut("sprite_variants")+"\nSELECT * FROM sprite_variants",params).fetchall()
        expected={}
        for row in variants:
            value=reference(row,*cfg,params[5])
            if value is not None:
                expected[row[0]]=value
        actual=fetch(con,cut("sprite_projected")+"\nSELECT * FROM sprite_projected",params)
        compare(actual,expected)
        total+=len(actual)
        print(f"heading {heading}: {len(actual)}/{len(variants)} projected sprites",flush=True)
    assert total>0
