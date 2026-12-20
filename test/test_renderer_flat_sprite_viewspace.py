"""F-S02: camera-space transformation, without visibility filtering."""
import math
from pathlib import Path

import duckdb
import pytest


SQL = Path(__file__).resolve().parents[1] / "sql" / "renderer_flat_late.sql"
FIELDS = (
    "thing_id", "x", "y", "angle", "sprite", "frame",
    "fullbright", "base_z", "sector_light",
)


def cut(stage):
    source = SQL.read_text(encoding="utf-8-sig")
    marker = f"-- @test-cut: {stage}"
    assert source.count(marker) == 1
    return source.split(marker)[0]


def fetch_viewspace(con, query, params):
    result = con.execute(query, params)
    assert tuple(c[0] for c in result.description) == FIELDS + ("depth", "side")
    assert tuple(str(c[1]) for c in result.description[-2:]) == ("DOUBLE", "DOUBLE")
    rows = result.fetchall()
    assert len(rows) == len({row[0] for row in rows})
    assert all(math.isfinite(r[-2]) and math.isfinite(r[-1]) for r in rows)
    return {row[0]: row for row in rows}


@pytest.fixture
def view_con():
    """Only synthetic sprite tuples; no WAD loading or gameplay tables."""
    db = duckdb.connect()
    try:
        db.execute("SET threads=1")
        db.execute("""
            CREATE TABLE test_entities (
                thing_id INTEGER PRIMARY KEY,
                x FLOAT, y FLOAT, angle FLOAT,
                sprite VARCHAR, frame VARCHAR, fullbright BOOLEAN,
                base_z FLOAT, sector_light SMALLINT
            )
        """)
        yield db
    finally:
        db.close()


def evaluate(con, positions, pose=(0., 0., 41., 0.)):
    con.execute("DELETE FROM test_entities")
    rows = [
        (i, x, y, (i * 37) % 360, "TEST", "A", i % 2 == 0, 8. + i, 160)
        for i, (x, y) in enumerate(positions, 1)
    ]
    if rows:
        con.executemany("INSERT INTO test_entities VALUES (?,?,?,?,?,?,?,?,?)", rows)

    # Keep the actual input/camera CTEs; substitute only entity retrieval.
    # Execute the actual production sprite_viewspace CTE, not a copied query.
    before_cam = cut("cam")
    before_view = cut("sprite_entities")
    through_view = cut("sprite_viewspace")
    assert before_view.startswith(before_cam)
    assert through_view.startswith(before_view)
    query = (
        before_cam
        + "\n, sprite_entities AS (SELECT * FROM test_entities)\n"
        + through_view[len(before_view):]
        + "\nSELECT * FROM sprite_viewspace"
    )
    actual = fetch_viewspace(con, query, (1, 0, 2, *pose))
    # Verify that this CTE neither filters nor modifies incoming entity data.
    expected = {r[0]: r for r in con.execute("SELECT * FROM test_entities").fetchall()}
    assert {i: row[:-2] for i, row in actual.items()} == expected
    return actual


@pytest.mark.parametrize("heading, expected", [
    (0., [(100., 0.), (0., -100.), (-100., 0.), (0., 100.), (0., 0.)]),
    (90., [(0., 100.), (100., 0.), (0., -100.), (-100., 0.), (0., 0.)]),
    (180., [(-100., 0.), (0., 100.), (100., 0.), (0., -100.), (0., 0.)]),
    (270., [(0., -100.), (-100., 0.), (0., 100.), (100., 0.), (0., 0.)]),
])
def test_flat_sprite_viewspace_cardinal_headings(view_con, heading, expected):
    positions = [(100, 0), (0, 100), (-100, 0), (0, -100), (0, 0)]
    rows = evaluate(view_con, positions, (0., 0., 41., heading))
    for i, pair in enumerate(expected, 1):
        assert rows[i][-2:] == pytest.approx(pair, abs=1e-10)


def test_flat_sprite_viewspace_translation(view_con):
    positions = [(100, 50), (100, -50), (-100, 0), (0, 0)]
    offset = (1024., -2048.)
    shifted = [(x + offset[0], y + offset[1]) for x, y in positions]
    a = evaluate(view_con, positions, (0., 0., 41., 0.))
    b = evaluate(view_con, shifted, (*offset, 41., 0.))
    for i in a:
        assert b[i][-2:] == pytest.approx(a[i][-2:], abs=1e-10)
    assert a[1][-2:] == (100., -50.)
    assert a[2][-2:] == (100., 50.)


def polar_reference(x, y, px, py, heading):
    """Independent polar-coordinate formulation of the same rotation."""
    dx, dy = x - px, y - py
    r = math.hypot(dx, dy)
    bearing = math.atan2(dy, dx) - math.radians(heading)
    return r * math.cos(bearing), -r * math.sin(bearing)


@pytest.mark.parametrize("heading", [37., 84.5, -45., 405.])
def test_flat_sprite_viewspace_arbitrary_rotation(view_con, heading):
    pose = (10.25, -13.5, 41., heading)
    positions = [(120, 45), (-83, 9), (0, 0), (500, -120), (10.25, -13.5)]
    rows = evaluate(view_con, positions, pose)
    for row in rows.values():
        reference = polar_reference(row[1], row[2], *pose[:2], heading)
        assert row[-2:] == pytest.approx(reference, abs=1e-9)
        assert math.hypot(*row[-2:]) == pytest.approx(
            math.hypot(row[1] - pose[0], row[2] - pose[1]), abs=1e-9
        )


def test_flat_sprite_viewspace_keeps_all_candidates(view_con):
    rows = evaluate(view_con, [
        (-1, 0), (0, 0), (0.0005, 0), (100, 300), (100, -300)
    ])
    assert set(rows) == {1, 2, 3, 4, 5}
    assert rows[1][-2] < 0
    assert rows[2][-2] == 0
    assert 0 < rows[3][-2] < 0.001
    assert abs(rows[4][-1]) > rows[4][-2]
    assert abs(rows[5][-1]) > rows[5][-2]


def test_flat_sprite_viewspace_camera_height_and_entity_angle(view_con):
    baseline = evaluate(view_con, [(100, 37)])
    raised = evaluate(view_con, [(100, 37)], (0., 0., 96., 0.))
    assert baseline == raised
    # Entity angle is metadata, not the camera rotation.
    assert baseline[1][3] == 37.
    assert baseline[1][-2:] == (100., -37.)


def test_flat_sprite_viewspace_empty(view_con):
    assert evaluate(view_con, []) == {}


def test_flat_sprite_viewspace_real_map(con):
    """Read-only check through production F-S01 and F-S02 together."""
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id,x,y,angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    for px, py, heading in [
        (float(x), float(y), float(angle)),
        (float(x), float(y), float(angle) + 90.),
        (float(x) + 16., float(y) - 8., 37.),
    ]:
        params = (map_id, player_id, 2, px, py, 41., heading)
        entities = con.execute(
            cut("sprite_entities") + "\nSELECT * FROM sprite_entities", params
        ).fetchall()
        expected = {row[0]: row for row in entities}
        actual = fetch_viewspace(
            con, cut("sprite_viewspace") + "\nSELECT * FROM sprite_viewspace", params
        )
        assert expected
        assert {i: row[:-2] for i, row in actual.items()} == expected
        for row in actual.values():
            assert row[-2:] == pytest.approx(
                polar_reference(row[1], row[2], px, py, heading), abs=1e-8
            )
        print(f"pose {(px, py, heading)}: {len(actual)} sprite candidates", flush=True)
