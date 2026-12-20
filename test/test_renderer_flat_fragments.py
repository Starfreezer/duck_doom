"""F03.1: expand clamped wall spans into grayscale pixel fragments."""
import math

import pytest

from test_renderer_flat_columns import flat_con, load_flat_section, load_flat_stage
from test_renderer_flat_spans import SCREEN_H, fetch_clamped


FRAGMENT_FIELDS = ("pixel_id", "depth", "stable_id", "color")
FRAGMENT_TYPES = ("USMALLINT", "DOUBLE", "BIGINT", "UTINYINT")
ORDER = "SELECT * FROM wall_fragments ORDER BY pixel_id % 320, pixel_id // 320, stable_id, depth, color"


def fetch_fragments(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == FRAGMENT_FIELDS
    assert tuple(str(d[1]) for d in result.description) == FRAGMENT_TYPES
    return [(i % 320, i // 320, depth, stable_id, color)
            for i, depth, stable_id, color in result.fetchall()]


def reference_fragments(spans):
    rows = []
    for seg_id, _, x, depth, part, start, end, light in spans:
        color = 0 if light is None else max(0, min(255, light))
        # Enumerate screen rows independently of the SQL range join.
        for y in range(SCREEN_H):
            if start <= y <= end:
                rows.append((x, y, depth, seg_id * 4 + part, color))
    return sorted(rows, key=lambda r: (r[0], r[1], r[3], r[2], r[4]))


def compare_fragments(expected, actual):
    assert len(actual) == len(expected)
    for e, a in zip(expected, actual):
        assert a[:2] == e[:2] and a[3:] == e[3:]
        assert math.isfinite(a[2]) and a[2] > 0
        assert a[2] == pytest.approx(e[2], rel=1e-12, abs=1e-12)
        assert 0 <= a[0] < 320 and 0 <= a[1] < SCREEN_H
        assert 0 <= a[4] <= 255


def synthetic_fragments(con, spans):
    # Use the same input schema for single, multiple and empty span sets.
    con.execute("""
        CREATE TEMP TABLE test_spans (
            seg_id INTEGER, bsp_seq BIGINT, col_x INTEGER,
            depth_x DOUBLE, part UTINYINT, y_start UTINYINT,
            y_end UTINYINT, f_light SMALLINT
        )
    """)
    if spans:
        con.executemany("INSERT INTO test_spans VALUES (?, ?, ?, ?, ?, ?, ?, ?)", spans)
    setup = "WITH clamped_spans AS (SELECT * FROM test_spans)"
    sql = load_flat_section("clamped_spans", "wall_fragments", setup, ORDER)
    return fetch_fragments(con, sql)


@pytest.mark.parametrize(
    "seg_id,x,part,start,end,light,color",
    [
        (100, 0, 0, 0, 0, 160, 160),
        (100, 319, 1, 167, 167, 128, 128),
        (100, 160, 2, 0, 167, 192, 192),
        (100, 160, 0, 20, 80, 96, 96),
        (100, 160, 1, 20, 21, -32, 0),
        (100, 160, 2, 20, 21, 300, 255),
        (100, 160, 0, 20, 21, 0, 0),
        (100, 160, 1, 20, 21, 255, 255),
        (2**31 - 1, 160, 2, 20, 21, 160, 160),
        (100, 160, 0, 20, 21, None, 0),
    ],
    ids=["first-pixel", "last-pixel", "full-height", "partial-span",
         "negative-light", "high-light", "black", "white", "large-id", "null-light"],
)
def test_flat_wall_fragments(flat_con, seg_id, x, part, start, end, light, color):
    spans = [(seg_id, 2, x, 128.5, part, start, end, light)]
    actual = synthetic_fragments(flat_con, spans)
    expected = [(x, y, 128.5, seg_id * 4 + part, color)
                for y in range(start, end + 1)]
    assert actual == expected


def test_flat_wall_fragments_empty(flat_con):
    assert synthetic_fragments(flat_con, []) == []


def test_flat_wall_fragments_overlap(flat_con):
    spans = [
        (100, 1, 160, 80.0, 0, 20, 80, 192),
        (101, 2, 160, 160.0, 0, 40, 130, 96),
        # Upper and lower parts of the same segment may overlap.
        (102, 3, 160, 120.0, 1, 60, 65, 128),
        (102, 3, 160, 120.0, 2, 65, 70, 128),
        # The adjacent column is independent.
        (100, 1, 161, 81.0, 0, 60, 70, 192),
    ]
    actual = synthetic_fragments(flat_con, spans)
    compare_fragments(reference_fragments(spans), actual)
    assert len(actual) == 175
    assert len({(r[0], r[1]) for r in actual}) == 122
    assert [r[3] for r in actual if r[:2] == (160, 65)] == [400, 404, 409, 410]


@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_wall_fragments_real_map(con, position):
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
    s_sql = load_flat_stage("clamped_spans", "SELECT * FROM clamped_spans")
    f_sql = load_flat_stage("wall_fragments", ORDER)
    total = 0
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        spans = fetch_clamped(con, s_sql, params)
        actual = fetch_fragments(con, f_sql, params)
        try:
            assert len(actual) == sum(s[6] - s[5] + 1 for s in spans)
            compare_fragments(reference_fragments(spans), actual)
            keys = [(r[0], r[1], r[3]) for r in actual]
            assert len(keys) == len(set(keys))
        except AssertionError as exc:
            raise AssertionError(f"{position}, angle {params[-1]}: {exc}") from exc
        total += len(actual)
    assert total > 0
