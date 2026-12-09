"""F02.3: wall span classification and front-sector clipping."""
import math

import pytest

from test_renderer_flat_columns import (
    BOUNDARY_FIELDS,
    fetch_rows,
    flat_con,
    load_flat_section,
    load_flat_stage,
)


SPAN_FIELDS = (
    "seg_id", "bsp_seq", "col_x", "depth_x",
    "part", "y_top_f", "y_bot_f", "f_light",
)


def fetch_spans(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == SPAN_FIELDS
    assert str(result.description[4][1]) == "UTINYINT"
    return result.fetchall()


def compare_spans(expected, actual):
    assert len(actual) == len(expected)
    keys = [(r[0], r[2], r[4]) for r in actual]
    assert len(keys) == len(set(keys))
    for e, a in zip(expected, actual):
        assert a[:3] == e[:3]
        assert a[4] == e[4]
        assert a[7] == e[7]
        assert math.isfinite(a[3]) and a[3] > 0
        assert a[3] == pytest.approx(e[3], rel=1e-12, abs=1e-12)
        assert all(math.isfinite(v) for v in a[5:7])
        assert a[5] <= a[6]
        assert a[5:7] == pytest.approx(e[5:7], rel=1e-12, abs=1e-10)
        assert a[4] in (0, 1, 2)


# Expected spans are specified in world coordinates: (part, top_z, bottom_z).
# The synthetic relation uses the same schema as column_boundaries.
@pytest.mark.parametrize(
    "ff,fc,bf,bc,front_sky,back_sky,midmask,expected",
    [
        (0, 128, None, None, False, False, False, [(0, 128, 0)]),
        (0, 128, 0, 96, False, False, False, [(1, 128, 96)]),
        (0, 128, 32, 128, False, False, False, [(2, 32, 0)]),
        (0, 128, 32, 96, False, False, False, [(1, 128, 96), (2, 32, 0)]),
        (0, 128, 0, 128, False, False, False, []),
        (0, 128, -32, 160, False, False, False, []),
        (0, 128, 0, 96, True, True, False, []),
        (0, 128, 32, 96, True, True, False, [(2, 32, 0)]),
        (0, 128, 0, 96, True, False, False, [(1, 128, 96)]),
        (0, 128, 0, 96, False, True, False, [(1, 128, 96)]),
        (0, 128, 0, 0, False, False, False, [(1, 128, 0)]),
        (0, 128, 128, 128, False, False, False, [(2, 128, 0)]),
        (0, 128, -64, -32, False, False, False, [(1, 128, 0)]),
        (0, 128, 160, 192, False, False, False, [(2, 128, 0)]),
        (0, 128, 96, 32, False, False, False, [(1, 128, 32), (2, 96, 0)]),
        (64, 64, None, None, False, False, False, []),
        (64, 32, 96, 0, False, False, False, []),
        (0, 128, 0, 128, False, False, True, []),
        (0, 128, 32, 96, False, False, True, [(1, 128, 96), (2, 32, 0)]),
        (256, 384, None, None, False, False, False, [(0, 384, 256)]),
        (-384, -256, None, None, False, False, False, [(0, -256, -384)]),
    ],
    ids=["solid", "upper", "lower", "upper-and-lower", "equal", "wider-back",
         "both-sky", "both-sky-lower", "front-sky", "back-sky", "closed-door",
         "raised-floor", "back-below-front", "back-above-front", "inverted-back",
         "zero-front", "inverted-front", "masked-only", "masked-with-walls",
         "above-screen", "below-screen"],
)
def test_flat_wall_spans(flat_con, ff, fc, bf, bc, front_sky, back_sky,
                         midmask, expected):
    # Fractional screen coordinates: no rounding or screen clipping yet.
    eye, scale = 41.0, 1.25

    def project(z):
        return None if z is None else 84.0 + scale * (eye - z)

    setup = """
    WITH column_boundaries AS (
        SELECT
            100::INTEGER AS seg_id,
            1::INTEGER AS map_id,
            2::BIGINT AS bsp_seq,
            160::INTEGER AS col_x,
            128.0::DOUBLE AS depth_x,
            10::INTEGER AS fsec,
            ?::INTEGER AS bsec,
            ?::SMALLINT AS f_floor,
            ?::SMALLINT AS f_ceil,
            160::SMALLINT AS f_light,
            ?::BOOLEAN AS f_is_sky,
            ?::SMALLINT AS b_floor,
            ?::SMALLINT AS b_ceil,
            ?::SMALLINT AS b_light,
            ?::BOOLEAN AS b_is_sky,
            ?::BOOLEAN AS has_midmask,
            ?::DOUBLE AS f_ceil_y,
            ?::DOUBLE AS f_floor_y,
            ?::DOUBLE AS b_ceil_y,
            ?::DOUBLE AS b_floor_y
    )
    """
    params = (None if bf is None else 20, ff, fc, front_sky, bf, bc,
              None if bf is None else 128, back_sky, midmask,
              project(fc), project(ff), project(bc), project(bf))
    sql = load_flat_section("column_boundaries", "wall_spans", setup,
                            "SELECT * FROM wall_spans ORDER BY seg_id, col_x, part")
    actual = fetch_spans(flat_con, sql, params)
    wanted = [(100, 2, 160, 128.0, part, project(top), project(bottom), 160)
              for part, top, bottom in expected]
    compare_spans(wanted, actual)


def reference_spans(boundaries, eye):
    """Classify in world space, intersect with the front sector, then project."""
    rows = []
    for row in boundaries:
        c = dict(zip(BOUNDARY_FIELDS, row))
        ff, fc = c["f_floor"], c["f_ceil"]
        if fc <= ff:
            continue
        if c["bsec"] is None:
            intervals = [(0, ff, fc)]
        else:
            intervals = []
            if not (c["f_is_sky"] and c["b_is_sky"]):
                intervals.append((1, c["b_ceil"], fc))
            intervals.append((2, ff, c["b_floor"]))
        for part, bottom, top in intervals:
            if bottom is None or top is None:
                continue
            bottom, top = max(ff, bottom), min(fc, top)
            if top <= bottom:
                continue
            # Derive projection from depth, not the SQL projected boundaries.
            scale = (160 / math.tan(math.radians(90) / 2)) / c["depth_x"]
            rows.append((c["seg_id"], c["bsp_seq"], c["col_x"], c["depth_x"],
                         part, 84.0 + (eye - top) * scale,
                         84.0 + (eye - bottom) * scale, c["f_light"]))
    return sorted(rows, key=lambda r: (r[0], r[2], r[4]))


@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_wall_spans_real_map(con, position):
    map_id, = con.execute("SELECT map_id FROM maps WHERE name = 'E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id = ? AND type = 1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    world = (map_id, player_id, 2)
    x, y, angle = map(float, (x, y, angle))
    floor, = con.execute(load_flat_stage("player_sector", "SELECT floor_height FROM player_sector"),
                         (*world, x, y, 0.0, angle)).fetchone()
    eye = float(floor) + 41.0
    if position == "busy":
        x, y, eye, angle = (1104.4, -3323.2, 41.0, 84.0)
    b_sql = load_flat_stage("column_boundaries", "SELECT * FROM column_boundaries")
    w_sql = load_flat_stage("wall_spans", "SELECT * FROM wall_spans ORDER BY seg_id, col_x, part")
    total = 0
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        boundaries = fetch_rows(con, b_sql, BOUNDARY_FIELDS, params)
        actual = fetch_spans(con, w_sql, params)
        try:
            compare_spans(reference_spans(boundaries, eye), actual)
        except AssertionError as exc:
            raise AssertionError(f"{position}, angle {params[-1]}: {exc}") from exc
        total += len(actual)
    assert total > 0


# F02.4: inclusive integer pixel intervals at Doom's fixed world resolution.
CLAMPED_FIELDS = (*SPAN_FIELDS[:5], "y_start", "y_end", "f_light")
SCREEN_H = 168


def fetch_clamped(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == CLAMPED_FIELDS
    for i in (4, 5, 6):
        assert str(result.description[i][1]) == "UTINYINT"
    return result.fetchall()


def reference_clamped(spans):
    # Enumerate screen rows independently of the SQL clipping formulas.
    rows = []
    for span in spans:
        pixels = [y for y in range(SCREEN_H) if span[5] <= y <= span[6]]
        if pixels:
            rows.append((*span[:5], pixels[0], pixels[-1], span[7]))
    return sorted(rows, key=lambda r: (r[0], r[2], r[4]))


@pytest.mark.parametrize(
    "top,bottom,expected",
    [
        (20.2, 80.7, (21, 80)),
        (-20.4, 80.7, (0, 80)),
        (100.2, 200.7, (101, 167)),
        (-100.0, 300.0, (0, 167)),
        (-50.0, -10.0, None),
        (180.2, 200.7, None),
        (50.2, 50.8, None),
        (50.0, 50.0, (50, 50)),
        (-10.0, 0.0, (0, 0)),
        (167.0, 200.0, (167, 167)),
        (167.2, 167.8, None),
        (-0.8, -0.2, None),
        (0.0, 167.0, (0, 167)),
        (-1e12, 1e12, (0, 167)),
        (1e12, 2e12, None),
        (-2e12, -1e12, None),
    ],
    ids=["fractional", "clip-top", "clip-bottom", "clip-both", "off-top",
         "off-bottom", "subpixel-empty", "single-pixel", "first-row",
         "last-row", "below-last-row", "above-first-row", "exact-screen",
         "huge-crossing", "huge-below", "huge-above"],
)
def test_flat_clamped_spans(flat_con, top, bottom, expected):
    setup = """
    WITH render_settings AS (SELECT 168::INTEGER AS screen_h),
    wall_spans AS (
        SELECT 100::INTEGER AS seg_id, 2::BIGINT AS bsp_seq,
               319::INTEGER AS col_x, 128.0::DOUBLE AS depth_x,
               2::UTINYINT AS part, ?::DOUBLE AS y_top_f,
               ?::DOUBLE AS y_bot_f, 160::SMALLINT AS f_light
    )
    """
    sql = load_flat_section("wall_spans", "clamped_spans", setup,
                            "SELECT * FROM clamped_spans")
    actual = fetch_clamped(flat_con, sql, (top, bottom))
    wanted = [] if expected is None else [(100, 2, 319, 128.0, 2, *expected, 160)]
    assert actual == wanted


@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_clamped_spans_real_map(con, position):
    map_id, = con.execute("SELECT map_id FROM maps WHERE name = 'E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id = ? AND type = 1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    world = (map_id, player_id, 2)
    x, y, angle = map(float, (x, y, angle))
    floor, = con.execute(load_flat_stage("player_sector", "SELECT floor_height FROM player_sector"),
                         (*world, x, y, 0.0, angle)).fetchone()
    eye = float(floor) + 41.0
    if position == "busy":
        x, y, eye, angle = (1104.4, -3323.2, 41.0, 84.0)
    w_sql = load_flat_stage("wall_spans", "SELECT * FROM wall_spans ORDER BY seg_id, col_x, part")
    c_sql = load_flat_stage("clamped_spans", "SELECT * FROM clamped_spans ORDER BY seg_id, col_x, part")
    total = 0
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        spans = fetch_spans(con, w_sql, params)
        actual = fetch_clamped(con, c_sql, params)
        expected = reference_clamped(spans)
        assert len(actual) == len(expected), (position, params[-1])
        for a, e in zip(actual, expected):
            assert a[:3] == e[:3] and a[4:] == e[4:], (position, params[-1], a, e)
            assert a[3] == pytest.approx(e[3], rel=1e-12, abs=1e-12)
            assert 0 <= a[5] <= a[6] < SCREEN_H
        total += len(actual)
    assert total > 0

