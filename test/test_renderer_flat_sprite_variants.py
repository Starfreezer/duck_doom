"""F-S03a: rotation and variant selection using synthetic sprite metadata."""
from pathlib import Path
import math
import duckdb
import pytest

SQL = Path(__file__).resolve().parents[1] / "sql" / "renderer_flat_late.sql"
SETUP = SQL.parent / "renderer_flat_sprite_setup.sql"
META = ("lump_name", "flipped", "width", "height", "left_offset", "top_offset")
FIELDS = ("thing_id", "depth", "side", "base_z", "sector_light", "fullbright",
          "lump_name", "flipped", "width", "height", "left_offset", "top_offset")


def init_lookup(con):
    con.execute(SETUP.read_text(encoding="utf-8-sig"))


def assert_lookup(con):
    """Independent Python oracle over every source sprite/frame/rotation."""
    raw = con.execute(
        "SELECT sprite,frame,rotation," + ",".join(META) + " FROM sprite_frames"
    ).fetchall()
    frames = {r[:3]: r[3:] for r in raw}
    assert len(frames) == len(raw)
    expected = {}
    for sprite, frame in {k[:2] for k in frames}:
        for rot in range(1, 9):
            chosen = frames.get((sprite, frame, rot), frames.get((sprite, frame, 0)))
            if chosen is not None:
                expected[(sprite, frame, rot)] = chosen
    actual = con.execute("SELECT * FROM sprite_rotation_lookup").fetchall()
    assert len(actual) == len(expected)
    assert {r[:3]:r[3:] for r in actual} == expected
    return expected


def cut(stage):
    marker = "-- @test-cut: " + stage
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


@pytest.fixture
def variant_con():
    con = duckdb.connect()
    try:
        con.execute("""
            CREATE TABLE test_viewspace (
                thing_id INTEGER PRIMARY KEY, x FLOAT, y FLOAT, angle FLOAT,
                sprite VARCHAR, frame VARCHAR, fullbright BOOLEAN,
                base_z FLOAT, sector_light SMALLINT, depth DOUBLE, side DOUBLE
            );
            CREATE TABLE sprite_frames (
                sprite VARCHAR, frame VARCHAR, rotation SMALLINT,
                lump_name VARCHAR NOT NULL, flipped BOOLEAN NOT NULL,
                width SMALLINT NOT NULL, height SMALLINT NOT NULL,
                left_offset SMALLINT NOT NULL, top_offset SMALLINT NOT NULL,
                PRIMARY KEY(sprite,frame,rotation)
            );
        """)
        frames = [
            ("DIR", "A", i, f"DIR{i}", i % 2 == 0, 20+i, 40+i, 8+i, 30+i)
            for i in range(1,9)
        ] + [
            ("STATIC","A",0,"STATIC0",False,16,24,8,24),
            ("MIX","A",0,"MIX0",False,18,30,9,30),
            ("MIX","A",1,"MIX1",True,19,31,10,31),
            ("DIR","B",0,"DIRB0",False,12,16,6,16),
            ("PART","A",3,"PART3",False,8,16,4,16),
        ]
        con.executemany("INSERT INTO sprite_frames VALUES (?,?,?,?,?,?,?,?,?)", frames)
        init_lookup(con)
        yield con
    finally:
        con.close()


def evaluate(con, entities, pose=(0.,0.,41.,0.)):
    con.execute("DELETE FROM test_viewspace")
    if entities:
        con.executemany("INSERT INTO test_viewspace VALUES (?,?,?,?,?,?,?,?,?,?,?)", entities)
    start, prev, end = cut("cam"), cut("sprite_viewspace"), cut("sprite_variants")
    assert prev.startswith(start) and end.startswith(prev)
    query = (start + "\n, sprite_viewspace AS (SELECT * FROM test_viewspace)\n"
             + end[len(prev):] + "\nSELECT * FROM sprite_variants")
    cur = con.execute(query, (1,0,2,*pose))
    assert tuple(c[0] for c in cur.description) == FIELDS
    rows = cur.fetchall()
    assert len(rows) == len({r[0] for r in rows})
    return {r[0]:r[1:] for r in rows}


def entity(i, angle=180., sprite="DIR", frame="A", x=100., y=0.,
           depth=100., side=0., bright=False):
    return (i,x,y,angle,sprite,frame,bright,12.,144,depth,side)


def test_flat_sprite_variants_all_eight(variant_con):
    rows = evaluate(variant_con, [entity(i,180.-45.*(i-1)) for i in range(1,9)])
    assert set(rows) == set(range(1,9))
    for i, row in rows.items():
        assert row == (100.,0.,12.,144,False,f"DIR{i}",i%2==0,
                       20+i,40+i,8+i,30+i)


def test_flat_sprite_variants_static_fallback_and_exact_priority(variant_con):
    rows = evaluate(variant_con, [
        entity(1,180.,"MIX"), entity(2,135.,"MIX"),
        entity(3,-900.,"STATIC",bright=True),
        entity(4,180.,"DIR","B"), entity(5,90.,"PART"),
        entity(6,180.,"PART"), entity(7,180.,"MISSING"),
        entity(8,180.,"DIR","Z"),
    ])
    assert {i:r[5] for i,r in rows.items()} == {
        1:"MIX1",2:"MIX0",3:"STATIC0",4:"DIRB0",5:"PART3"
    }
    assert rows[1][6] is True and rows[2][6] is False
    assert rows[3][4] is True


def test_flat_sprite_variants_rotation_boundaries_and_wrap(variant_con):
    rows = evaluate(variant_con, [
        entity(1,157.51),entity(2,157.5),entity(3,157.49),
        entity(4,180.+360.*5),entity(5,180.-360.*5),
        entity(6,202.51),entity(7,202.5),entity(8,202.49),
    ])
    assert [rows[i][5] for i in range(1,9)] == [
        "DIR1","DIR2","DIR2","DIR1","DIR1","DIR8","DIR1","DIR1"
    ]


def test_flat_sprite_variants_camera_position_not_heading(variant_con):
    e = [entity(1,0.,x=100.,y=0.)]
    a = evaluate(variant_con,e,(0.,0.,41.,0.))
    b = evaluate(variant_con,e,(0.,0.,41.,90.))
    c = evaluate(variant_con,e,(200.,0.,41.,180.))
    assert a[1][5] == b[1][5] == "DIR5"
    assert c[1][5] == "DIR1"


def test_flat_sprite_variants_near_boundary_no_coarse_fov(variant_con):
    rows = evaluate(variant_con,[
        entity(1,depth=-2.),entity(2,depth=0.),
        entity(3,depth=math.nextafter(4.,0.)),
        entity(4,depth=4.),entity(5,depth=math.nextafter(4.,math.inf)),
        entity(6,depth=5.,side=10000.,bright=True),
    ])
    assert set(rows) == {4,5,6}
    assert rows[6][:5] == (5.,10000.,12.,144,True)


def test_flat_sprite_variants_empty(variant_con):
    assert evaluate(variant_con,[]) == {}

    

def test_flat_sprite_rotation_lookup_all_mappings(variant_con):
    assert len(assert_lookup(variant_con)) == 33


def test_flat_sprite_rotation_lookup_rebuild(variant_con):
    before = assert_lookup(variant_con)
    init_lookup(variant_con)
    assert assert_lookup(variant_con) == before

    # Change a source row: lookup stays static until deliberately rebuilt.
    variant_con.execute("""
        INSERT INTO sprite_frames
        VALUES ('MIX','A',2,'MIX2',FALSE,42,50,21,50)
    """)
    assert evaluate(variant_con,[entity(1,135.,"MIX")])[1][5] == "MIX0"
    init_lookup(variant_con)
    assert evaluate(variant_con,[entity(1,135.,"MIX")])[1][5] == "MIX2"
    assert_lookup(variant_con)


def test_flat_sprite_rotation_lookup_empty_source(variant_con):
    variant_con.execute("DELETE FROM sprite_frames")
    init_lookup(variant_con)
    assert assert_lookup(variant_con) == {}
    assert evaluate(variant_con,[entity(1)]) == {}


def test_flat_sprite_rotation_lookup_real_map(con):
    """Read-only integration check against every loaded asset mapping."""
    init_lookup(con)
    mappings = assert_lookup(con)
    assert mappings
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player, x, y, angle = con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    for heading in (float(angle), float(angle)+90., float(angle)+180.):
        params = (map_id,player,2,float(x),float(y),41.,heading)
        view = con.execute(cut("sprite_viewspace")+"\nSELECT * FROM sprite_viewspace",params).fetchall()
        expected = {}
        for i,tx,ty,a,sprite,frame,bright,z,light,depth,side in view:
            if depth < 4.:
                continue
            bearing = math.degrees(math.atan2(ty-y,tx-x))
            rot = math.floor((bearing-a+202.5)/45.)%8+1
            metadata = mappings.get((sprite,frame,rot))
            if metadata is not None:
                expected[i] = (depth,side,z,light,bright,*metadata)
        cur = con.execute(cut("sprite_variants")+"\nSELECT * FROM sprite_variants",params)
        assert tuple(c[0] for c in cur.description) == FIELDS
        rows = cur.fetchall()
        assert len(rows) == len(expected)
        assert {r[0]:r[1:] for r in rows} == expected
        print(f"heading {heading}: {len(rows)} entities; {len(mappings)} lookup rows",flush=True)
