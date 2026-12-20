"""F-S01: entity retrieval only; no sprite projection or rasterization."""
from pathlib import Path

import duckdb
import pytest


SQL = Path(__file__).resolve().parents[1] / "sql" / "renderer_flat_late.sql"
FIELDS = (
    "thing_id", "x", "y", "angle", "sprite", "frame",
    "fullbright", "base_z", "sector_light",
)


def fetch_entities(con, map_id=1, player_id=1, skill=2, pose=(0., 0., 41., 0.)):
    source = SQL.read_text(encoding="utf-8-sig")
    marker = "-- @test-cut: sprite_entities"
    assert source.count(marker) == 1
    query = source.split(marker)[0] + "\nSELECT * FROM sprite_entities"
    result = con.execute(query, (map_id, player_id, skill, *pose))
    assert tuple(col[0] for col in result.description) == FIELDS
    rows = result.fetchall()
    assert len(rows) == len({row[0] for row in rows})
    return {row[0]: row[1:] for row in rows}


@pytest.fixture
def sprite_con():
    """Small isolated tables with production types; no asset import."""
    db = duckdb.connect()
    try:
        db.execute("SET threads=1")
        db.execute("""
            CREATE TABLE render_things (
                map_id INTEGER, thing_id INTEGER, sector_id INTEGER,
                sprite VARCHAR, frame VARCHAR, fullbright BOOLEAN,
                spawn_ceiling BOOLEAN, thing_height SMALLINT,
                PRIMARY KEY (map_id, thing_id)
            );
            CREATE TABLE things (
                map_id INTEGER, id INTEGER, x FLOAT, y FLOAT, z FLOAT,
                angle FLOAT, type INTEGER, flags INTEGER,
                PRIMARY KEY (map_id, id)
            );
            CREATE TABLE monster_ai (
                map_id INTEGER, thing_id INTEGER, sector_id INTEGER,
                PRIMARY KEY (map_id, thing_id)
            );
            CREATE TABLE thing_combat_defs (
                thing_type INTEGER PRIMARY KEY, floats BOOLEAN
            );
            CREATE TABLE thing_health (
                map_id INTEGER, thing_id INTEGER, alive BOOLEAN,
                PRIMARY KEY (map_id, thing_id)
            );
            CREATE TABLE sectors (
                map_id INTEGER, id INTEGER, floor_height SMALLINT,
                ceil_height SMALLINT, light_level SMALLINT,
                PRIMARY KEY (map_id, id)
            );
            CREATE TABLE picked_up_items (
                map_id INTEGER, thing_id INTEGER,
                PRIMARY KEY (map_id, thing_id)
            );
        """)
        db.execute("""
            INSERT INTO sectors VALUES
                (1, 10, 8, 128, 160),
                (1, 20, 32, 192, 96),
                (2, 10, 64, 256, 200);
            INSERT INTO thing_combat_defs VALUES (100, FALSE), (101, TRUE);
        """)

        # (id, flags, type, spawn_ceiling, fullbright)
        definitions = [
            (1, 7, 100, False, False),   # own player
            (2, 1, 100, False, False),   # easy
            (3, 2, 100, False, False),   # medium
            (4, 4, 100, False, False),   # hard
            (5, 7, 100, False, False),   # all difficulties
            (6, 23, 100, False, False),  # multiplayer only
            (7, 7, 100, False, False),   # picked up
            (8, 0, 100, False, False),   # no difficulty flag
            (9, 15, 100, False, False),  # ambush bit does not hide it
            (10, 7, 100, True, True),    # ceiling
            (11, 7, 101, False, False), # live floater
            (12, 7, 101, False, False), # dead floater
            (13, 7, 100, False, False), # moved into another sector
            (14, 7, 100, False, False), # AI sector still NULL
            (15, 7, 999, False, False), # no combat or health row
            (16, 7, 101, False, True),  # floater without health row
            (17, 7, 101, True, False),  # ceiling takes precedence
        ]
        for i, flags, kind, ceiling, bright in definitions:
            db.execute(
                "INSERT INTO things VALUES (1, ?, ?, ?, 73, 90, ?, ?)",
                [i, i * 10, -i, kind, flags],
            )
            db.execute(
                "INSERT INTO render_things VALUES (1, ?, 10, 'TEST', 'A', ?, ?, 24)",
                [i, bright, ceiling],
            )

        db.execute("""
            INSERT INTO thing_health VALUES (1,11,TRUE), (1,12,FALSE);
            INSERT INTO monster_ai VALUES (1,12,20), (1,13,20), (1,14,NULL);
            INSERT INTO picked_up_items VALUES (1,7), (2,5);

            -- The same IDs exist on another map.
            INSERT INTO things VALUES
                (2,5,999,999,99,180,100,7),
                (2,11,888,888,80,180,101,7),
                (1,18,0,0,0,0,100,7);
            INSERT INTO render_things VALUES
                (2,5,10,'OTHER','B',TRUE,FALSE,24),
                (2,11,10,'OTHER','B',TRUE,FALSE,24),
                (1,19,10,'TEST','A',FALSE,FALSE,24);
            INSERT INTO thing_health VALUES (2,11,FALSE);
            INSERT INTO monster_ai VALUES (2,5,10);
        """)
        # Thing 18 has no render cache row; cache row 19 has no Thing.
        yield db
    finally:
        db.close()


COMMON = {5, 9, 10, 11, 12, 13, 14, 15, 16, 17}


@pytest.mark.parametrize("skill, extra", [(0, 2), (1, 2), (2, 3), (3, 4), (4, 4)])
def test_flat_sprite_entities_filters(sprite_con, skill, extra):
    rows = fetch_entities(sprite_con, skill=skill)
    assert set(rows) == COMMON | {extra}


def test_flat_sprite_entities_current_position_and_metadata(sprite_con):
    sprite_con.execute("""
        UPDATE things SET x=123.5, y=-45.25, angle=270
        WHERE map_id=1 AND id=5
    """)
    sprite_con.execute("""
        UPDATE render_things SET sprite='NEW', frame='C', fullbright=TRUE
        WHERE map_id=1 AND thing_id=5
    """)
    rows = fetch_entities(sprite_con)
    assert rows[5] == (123.5, -45.25, 270., "NEW", "C", True, 8., 160)
    assert rows == fetch_entities(sprite_con, pose=(900., 800., 99., 180.))


def test_flat_sprite_entities_vertical_placement(sprite_con):
    rows = fetch_entities(sprite_con)
    assert rows[5][-2:] == (8., 160)       # floor
    assert rows[10][-2:] == (104., 160)    # ceiling minus height
    assert rows[11][-2:] == (73., 160)     # live floating z
    assert rows[12][-2:] == (32., 96)      # dead floater on new floor
    assert rows[13][-2:] == (32., 96)      # current AI sector
    assert rows[14][-2:] == (8., 160)      # cached sector fallback
    assert rows[15][-2:] == (8., 160)      # missing combat definition
    assert rows[16][-2:] == (73., 160)     # absent health defaults alive
    assert rows[17][-2:] == (104., 160)    # ceiling wins over floating
    assert rows[10][5] is True

    sprite_con.execute("""
        UPDATE sectors SET floor_height=48, ceil_height=200, light_level=77
        WHERE map_id=1 AND id=10
    """)
    rows = fetch_entities(sprite_con)
    assert rows[5][-2:] == (48., 77)
    assert rows[10][-2:] == (176., 77)
    assert rows[11][-2:] == (73., 77)


def test_flat_sprite_entities_map_isolation(sprite_con):
    rows = fetch_entities(sprite_con, map_id=2)
    assert set(rows) == {11}  # map 2's Thing 5 is picked up
    assert rows[11] == (888., 888., 180., "OTHER", "B", True, 64., 200)
    assert fetch_entities(sprite_con, map_id=99) == {}
    assert 5 in fetch_entities(sprite_con, map_id=1)


def test_flat_sprite_entities_player_and_pickup_changes(sprite_con):
    assert 1 not in fetch_entities(sprite_con)
    assert 1 in fetch_entities(sprite_con, player_id=5)
    assert 5 not in fetch_entities(sprite_con, player_id=5)
    sprite_con.execute("INSERT INTO picked_up_items VALUES (1,5)")
    assert 5 not in fetch_entities(sprite_con)
    sprite_con.execute("DELETE FROM picked_up_items WHERE map_id=1 AND thing_id=5")
    assert 5 in fetch_entities(sprite_con)


def test_flat_sprite_entities_real_map(con):
    """Read-only integration check using the project's existing con fixture."""
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, x, y, angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    pose = (float(x), float(y), 41., float(angle))

    def by_id(query):
        return {r[0]: r[1:] for r in con.execute(query, [map_id]).fetchall()}

    things = by_id("SELECT id,x,y,z,angle,type,flags FROM things WHERE map_id=?")
    cache = by_id("""
        SELECT thing_id,sector_id,sprite,frame,fullbright,spawn_ceiling,thing_height
        FROM render_things WHERE map_id=?
    """)
    ai = by_id("SELECT thing_id,sector_id FROM monster_ai WHERE map_id=?")
    health = by_id("SELECT thing_id,alive FROM thing_health WHERE map_id=?")
    sectors = by_id("""
        SELECT id,floor_height,ceil_height,light_level FROM sectors WHERE map_id=?
    """)
    picked = by_id("SELECT thing_id FROM picked_up_items WHERE map_id=?")
    floats = dict(con.execute("SELECT thing_type,floats FROM thing_combat_defs").fetchall())

    for skill, bit in [(0,1), (2,2), (4,4)]:
        expected = {}
        for i, (sec, sprite, frame, bright, ceiling, height) in cache.items():
            if i not in things or i == player_id or i in picked:
                continue
            tx, ty, tz, a, kind, flags = things[i]
            if not (flags & bit) or flags & 16:
                continue
            ai_sec, = ai.get(i, (None,))
            sec = sec if ai_sec is None else ai_sec
            if sec not in sectors:
                continue
            floor, ceil, light = sectors[sec]
            alive, = health.get(i, (True,))
            z = ceil - height if ceiling else (
                tz if floats.get(kind, False) and alive else floor
            )
            expected[i] = (tx, ty, a, sprite, frame, bright, z, light)

        actual = fetch_entities(con, map_id, player_id, skill, pose)
        assert actual == expected
        assert actual, f"No renderable entities for skill {skill}"
        print(f"skill {skill}: {len(actual)} sprite entities", flush=True)
