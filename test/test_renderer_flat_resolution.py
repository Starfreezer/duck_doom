"""F03.2: exact, deterministic per-pixel depth resolution."""
import math
import random

import pytest

from test_renderer_flat_columns import ROOT, flat_con, load_flat_section, load_flat_stage
from test_renderer_flat_fragments import fetch_fragments


RESOLVED_FIELDS = ("pixel_id", "color")
RESOLVED_TYPES = ("USMALLINT", "UTINYINT")
ORDER = "SELECT * FROM resolved_pixels ORDER BY pixel_id % 320, pixel_id // 320"


def fetch_resolved(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == RESOLVED_FIELDS
    assert tuple(str(d[1]) for d in result.description) == RESOLVED_TYPES
    return [(i % 320, i // 320, color) for i, color in result.fetchall()]


def reference_resolved(fragments):
    # Keep the best candidate per pixel, without SQL aggregation or packing.
    winners = {}
    for x, y, depth, stable_id, color in fragments:
        pixel = (x, y)
        candidate = (depth, stable_id, color)
        if pixel not in winners or candidate < winners[pixel]:
            winners[pixel] = candidate
    return [(x, y, winners[x, y][2]) for x, y in sorted(winners)]


def compare_resolved(fragments, actual):
    assert actual == reference_resolved(fragments)
    assert len(actual) == len({(r[0], r[1]) for r in fragments})
    assert len(actual) <= 320 * 168
    assert all(0 <= x < 320 and 0 <= y < 168 and 0 <= color <= 255
               for x, y, color in actual)


def synthetic_resolved(con, fragments):
    con.execute("""
        CREATE OR REPLACE TEMP TABLE test_fragments (
            pixel_id USMALLINT, depth DOUBLE,
            stable_id BIGINT, color UTINYINT
        )
    """)
    if fragments:
        con.executemany("INSERT INTO test_fragments VALUES (?, ?, ?, ?)",
                        [(y * 320 + x, depth, sid, color)
                         for x, y, depth, sid, color in fragments])
    setup = "WITH combined_fragments AS (SELECT * FROM test_fragments)"
    sql = load_flat_section("combined_fragments", "resolved_pixels", setup, ORDER)
    return fetch_resolved(con, sql)


@pytest.mark.parametrize(
    "fragments,expected",
    [
        ([], []),
        ([(0, 0, 100.0, 4, 255)], [(0, 0, 255)]),
        # Depth must take precedence over ID and color.
        ([(100, 50, 320.0, 4, 32), (100, 50, 160.0, 8, 224)],
         [(100, 50, 224)]),
        # Equal depths: smaller ID wins, not smaller color.
        ([(100, 50, 160.0, 32, 32), (100, 50, 160.0, 24, 224)],
         [(100, 50, 224)]),
        # Defensive tie-breaker for otherwise identical ordering keys.
        ([(100, 50, 160.0, 24, 224), (100, 50, 160.0, 24, 32)],
         [(100, 50, 32)]),
        # Black is opaque, not a missing fragment.
        ([(100, 50, 160.0, 24, 0), (100, 50, 320.0, 12, 255)],
         [(100, 50, 0)]),
        ([(100, 50, 160.0, 24, 128)] * 3, [(100, 50, 128)]),
        # One ULP of depth difference must not become a tie.
        ([(100, 50, math.nextafter(160.0, math.inf), 1, 32),
          (100, 50, 160.0, 2, 224)], [(100, 50, 224)]),
        # Both coordinate dimensions matter; uncovered pixels stay absent.
        ([(319, 167, 160.0, 24, 255), (319, 166, 160.0, 24, 96),
          (318, 167, 160.0, 24, 128), (319, 167, 320.0, 12, 32),
          (0, 0, 10.0, 4, 0)],
         [(0, 0, 0), (318, 167, 128), (319, 166, 96), (319, 167, 255)]),
        # IDs larger than INTEGER remain valid and compare exactly.
        ([(100, 50, 160.0, 2**33 + 1, 32),
          (100, 50, 160.0, 2**33, 224)], [(100, 50, 224)]),
    ],
    ids=["empty", "single", "nearest", "id-tie", "color-tie", "opaque-black",
         "duplicates", "adjacent-double-depths", "independent-pixels", "large-ids"],
)
def test_flat_resolved_pixels(flat_con, fragments, expected):
    actual = synthetic_resolved(flat_con, fragments)
    assert actual == expected
    compare_resolved(fragments, actual)


def test_flat_resolved_pixels_input_order(flat_con):
    rng = random.Random(302)
    # Deliberately small coordinate/depth/ID domains produce many ties.
    fragments = [
        (rng.randrange(16), rng.randrange(12), rng.choice([80.0, 160.0, 320.0]),
         rng.randrange(8), rng.randrange(256))
        for _ in range(4096)
    ]
    expected = reference_resolved(fragments)
    for rows in (fragments, list(reversed(fragments)), rng.sample(fragments, len(fragments))):
        actual = synthetic_resolved(flat_con, rows)
        assert actual == expected
        compare_resolved(rows, actual)


@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_resolved_pixels_real_map(con, position):
    for name in ("renderer_flat_sprite_setup.sql", "renderer_flat_sprite_runs_setup.sql"):
        con.execute((ROOT / "sql" / name).read_text(encoding="utf-8-sig"))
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
    f_sql = load_flat_stage("combined_fragments",
                            "SELECT * FROM combined_fragments")
    r_sql = load_flat_stage("resolved_pixels", ORDER)
    total = 0
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        fragments = fetch_fragments(con, f_sql, params)
        actual = fetch_resolved(con, r_sql, params)
        try:
            compare_resolved(fragments, actual)
        except AssertionError as exc:
            raise AssertionError(f"{position}, angle {params[-1]}: {exc}") from exc
        total += len(actual)
    assert total > 0
