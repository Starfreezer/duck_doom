"""Correctness tests for F02.1 and F02.2, using production SQL markers."""
import math
from pathlib import Path

import duckdb
import pytest


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "sql" / "renderer_flat_late.sql"
WIDTH = 320


def load_flat_stage(stage, projection=""):
    lines = PATH.read_text(encoding="utf-8-sig").splitlines()
    marker = f"-- @test-cut: {stage}"
    matches = [i for i, line in enumerate(lines) if line.strip() == marker]
    assert len(matches) == 1, f"Expected one marker for {stage}"
    return "\n".join(lines[:matches[0]]) + "\n" + projection


def load_flat_section(after, stage, setup, projection):
    prefix = load_flat_stage(after)
    full = load_flat_stage(stage)
    assert full.startswith(prefix)
    return setup.rstrip() + "\n" + full[len(prefix):] + projection


HEIGHT_FIELDS = (
    "seg_id", "map_id", "bsp_seq", "screen_x1", "screen_x2",
    "invx1", "invx2", "fsec", "bsec", "f_floor", "f_ceil",
    "f_light", "f_is_sky", "b_floor", "b_ceil", "b_light",
    "b_is_sky", "has_midmask",
)
COLUMN_FIELDS = (
    "seg_id", "map_id", "bsp_seq", "col_x", "depth_x", "scale",
    *HEIGHT_FIELDS[7:], "is_crossing",
)
BOUNDARY_FIELDS = (
    *COLUMN_FIELDS[:5], *COLUMN_FIELDS[6:-1],
    "f_ceil_y", "f_floor_y", "b_ceil_y", "b_floor_y",
)


def fetch_rows(con, sql, fields, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == fields
    return result.fetchall()


def reference_columns(heights, focal):
    rows = []
    for h in heights:
        x1, x2, invx1, invx2 = h[3:7]
        if x1 == x2:
            continue
        lo = max(0, math.floor(min(x1, x2)))
        hi = min(WIDTH - 1, math.ceil(max(x1, x2)))
        for x in range(lo, hi + 1):
            t = max(0.0, min(1.0, (x - x1) / (x2 - x1)))
            invx = invx1 + t * (invx2 - invx1)
            rows.append((*h[:3], x, 1.0 / invx, focal * invx, *h[7:], min(x1, x2) <= x <= max(x1, x2)))
    return sorted(rows, key=lambda r: (r[0], r[3]))


def compare_columns(expected, actual):
    assert len(actual) == len(expected)
    keys = [(r[0], r[3]) for r in actual]
    assert len(keys) == len(set(keys))
    for e, a in zip(expected, actual):
        assert len(a) == 18
        assert a[:4] == e[:4]
        assert 0 <= a[3] < WIDTH
        assert all(math.isfinite(v) and v > 0 for v in a[4:6])
        assert a[4:6] == pytest.approx(e[4:6], rel=1e-12, abs=1e-12)
        assert a[6:] == e[6:]


def compare_boundaries(columns, boundaries, eye, cy=84.0):
    assert len(boundaries) == len(columns)
    for c, b in zip(columns, boundaries):
        assert len(b) == 20
        # All existing attributes except scale must survive unchanged.
        assert b[:16] == c[:5] + c[6:-1]
        for i, z in enumerate((c[9], c[8], c[13], c[12])):
            actual = b[16 + i]
            if z is None:
                assert actual is None
            else:
                assert math.isfinite(actual)
                expected = cy + (eye - z) * c[5]
                assert actual == pytest.approx(expected, rel=1e-12, abs=1e-12)


@pytest.fixture
def flat_con():
    with duckdb.connect(":memory:") as con:
        yield con


# F02.1: same nine synthetic cases as check_segment_columns.py.
@pytest.mark.parametrize(
    "seg_id,x1,x2,invx1,invx2,count",
    [
        (1, 100.0, 200.0, .010, .005, 101),
        (2, 200.0, 100.0, .005, .010, 101),
        (3, -20.0, 20.0, .010, .010, 21),
        (4, 300.0, 340.0, .010, .010, 20),
        (5, 10.2, 12.8, .010, .005, 4),
        (6, 100.0, 100.0, .010, .005, 0),
        (7, -50.0, -20.0, .010, .005, 0),
        (8, 330.0, 350.0, .010, .005, 0),
        (9, -50.0, 400.0, .010, .005, 320),
    ],
    ids=["perspective", "reversed", "left-clip", "right-clip",
         "fractional", "degenerate", "off-left", "off-right", "full-width"],
)
def test_flat_segment_columns(flat_con, seg_id, x1, x2, invx1, invx2, count):
    setup = """
    WITH render_settings AS (
        SELECT 320::INTEGER AS screen_w, 160.0::DOUBLE AS focal
    ), heights AS (
        SELECT
            seg_id, 1::INTEGER AS map_id, seg_id::BIGINT AS bsp_seq,
            x1 AS screen_x1, x2 AS screen_x2, d1 AS invx1, d2 AS invx2,
            10::INTEGER AS fsec,
            CASE WHEN seg_id <> 1 THEN 20::INTEGER END AS bsec,
            0::SMALLINT AS f_floor, 128::SMALLINT AS f_ceil,
            160::SMALLINT AS f_light, FALSE AS f_is_sky,
            CASE WHEN seg_id <> 1 THEN 32::SMALLINT END AS b_floor,
            CASE WHEN seg_id <> 1 THEN 96::SMALLINT END AS b_ceil,
            CASE WHEN seg_id <> 1 THEN 128::SMALLINT END AS b_light,
            seg_id = 3 AS b_is_sky, seg_id = 4 AS has_midmask
        FROM (VALUES (?::INTEGER, ?::DOUBLE, ?::DOUBLE,
                      ?::DOUBLE, ?::DOUBLE)) AS t(seg_id, x1, x2, d1, d2)
    )
    """
    params = (seg_id, x1, x2, invx1, invx2)
    heights = fetch_rows(flat_con, setup + "\nSELECT * FROM heights", HEIGHT_FIELDS, params)
    sql = load_flat_section("heights", "segment_columns", setup,
                            "SELECT * FROM segment_columns ORDER BY seg_id, col_x")
    actual = fetch_rows(flat_con, sql, COLUMN_FIELDS, params)
    assert len(actual) == count
    compare_columns(reference_columns(heights, 160.0), actual)
    if seg_id == 1:
        midpoint = next(r for r in actual if r[3] == 150)
        assert midpoint[4] == pytest.approx(400 / 3)
        assert midpoint[5] == pytest.approx(1.2)


# F02.2: expected values are hand-calculated, not copied from SQL.
@pytest.mark.parametrize(
    "scale,eye,ff,fc,bf,bc,expected",
    [
        (1.0, 41, 0, 128, 32, 96, (-3, 125, 29, 93)),
        (.5, 41, 0, 128, 32, 96, (40.5, 104.5, 56.5, 88.5)),
        (2.0, 41, 0, 128, None, None, (-90, 166, None, None)),
        (1.25, 64, 0, 128, 0, 128, (4, 164, 4, 164)),
        (1.0, 160, 0, 128, 32, 96, (116, 244, 148, 212)),
        (2.0, -16, 0, 128, 32, 96, (-204, 52, -140, -12)),
        (1.0, 41, 0, 128, 64, 64, (-3, 125, 61, 61)),
    ],
    ids=["normal", "fractional", "one-sided", "equal-heights",
         "above", "below", "closed-back"],
)
def test_flat_column_boundaries(flat_con, scale, eye, ff, fc, bf, bc, expected):
    setup = """
    WITH render_settings AS (
        SELECT 84.0::DOUBLE AS cy, 0.001::DOUBLE AS near,
               160.0::DOUBLE AS focal, 168::INTEGER AS screen_h
    ),
    render_context AS (SELECT 1::INTEGER AS map_id),
    sectors AS (
        SELECT 1::INTEGER AS map_id, 10::INTEGER AS id,
               0::SMALLINT AS floor_height, 128::SMALLINT AS ceil_height,
               160::SMALLINT AS light_level
    ),
    player_sector AS (SELECT 10::INTEGER AS id),
    cam AS (SELECT ?::DOUBLE AS pz),
    segment_columns AS (
        SELECT
            100::INTEGER AS seg_id, 1::INTEGER AS map_id, 2::BIGINT AS bsp_seq,
            160::INTEGER AS col_x, 160.0 / scale AS depth_x, scale,
            10::INTEGER AS fsec,
            CASE WHEN b_floor IS NOT NULL THEN 20::INTEGER END AS bsec,
            f_floor, f_ceil, 160::SMALLINT AS f_light, TRUE AS f_is_sky,
            b_floor, b_ceil,
            CASE WHEN b_floor IS NOT NULL THEN 128::SMALLINT END AS b_light,
            FALSE AS b_is_sky, FALSE AS has_midmask, TRUE AS is_crossing
        FROM (VALUES (?::DOUBLE, ?::SMALLINT, ?::SMALLINT,
                      ?::SMALLINT, ?::SMALLINT))
             AS t(scale, f_floor, f_ceil, b_floor, b_ceil)
    )
    """
    params = (eye, scale, ff, fc, bf, bc)
    columns = fetch_rows(flat_con, setup + "\nSELECT * FROM segment_columns", COLUMN_FIELDS, params)
    sql = load_flat_section("segment_columns", "column_boundaries", setup,
                            "SELECT * FROM column_boundaries")
    actual = fetch_rows(flat_con, sql, BOUNDARY_FIELDS, params)
    compare_boundaries(columns, actual, eye)
    for a, e in zip(actual[0][16:], expected):
        if e is None:
            assert a is None
        else:
            assert a == pytest.approx(e)


# Reuse the project's imported E1M1 database through its existing con fixture.
@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_columns_real_map(con, position):
    map_id, = con.execute("SELECT map_id FROM maps WHERE name = 'E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id = ? AND type = 1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    world = (map_id, player_id, 2)
    x, y, angle = map(float, (x, y, angle))
    floor, = con.execute(load_flat_stage("player_sector", "SELECT floor_height FROM player_sector"),
                         (*world, x, y, 0.0, angle)).fetchone()
    pose = (x, y, float(floor) + 41.0, angle)
    if position == "busy":
        pose = (1104.4, -3323.2, 41.0, 84.0)
    x, y, eye, angle = pose
    h_sql = load_flat_stage("heights", "SELECT * FROM heights")
    c_sql = load_flat_stage("segment_columns", "SELECT * FROM segment_columns ORDER BY seg_id, col_x")
    b_sql = load_flat_stage("column_boundaries", "SELECT * FROM column_boundaries ORDER BY seg_id, col_x")
    focal = 160 / math.tan(math.radians(90) / 2)
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        heights = fetch_rows(con, h_sql, HEIGHT_FIELDS, params)
        columns = fetch_rows(con, c_sql, COLUMN_FIELDS, params)
        boundaries = fetch_rows(con, b_sql, BOUNDARY_FIELDS, params)
        if offset == 0:
            assert columns
        try:
            compare_columns(reference_columns(heights, focal), columns)
            compare_boundaries(columns, boundaries, eye)
        except AssertionError as exc:
            raise AssertionError(f"{position}, angle {params[-1]}: {exc}") from exc
