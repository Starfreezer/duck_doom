"""F03.3: dense grayscale framebuffer and exact row-major BLOB packing."""
import random

import pytest

from test_renderer_flat_columns import ROOT, PATH, flat_con, load_flat_section, load_flat_stage
from test_renderer_flat_resolution import fetch_resolved, ORDER as RESOLVED_ORDER


WIDTH = 320
HEIGHT = 168
FRAME_SIZE = WIDTH * HEIGHT
SETUP_PATH = ROOT / "sql" / "renderer_flat_setup.sql"
FRAME_FIELDS = ("pixel_id", "color")
FRAME_TYPES = ("USMALLINT", "UTINYINT")


def init_grid(con):
    con.execute(SETUP_PATH.read_text(encoding="utf-8-sig"))


@pytest.fixture
def frame_con(flat_con):
    init_grid(flat_con)
    return flat_con


def serialization_sql():
    # Use the actual final SELECT, not a second copy of the packing formula.
    lines = PATH.read_text(encoding="utf-8-sig").splitlines()
    marker = "-- @test-cut: framebuffer"
    matches = [i for i, line in enumerate(lines) if line.strip() == marker]
    assert len(matches) == 1, "Expected one framebuffer marker"
    return "\n".join(lines[matches[0] + 1:])


def fetch_frame(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == ("frame_gray",)
    assert tuple(str(d[1]) for d in result.description) == ("BLOB",)
    rows = result.fetchall()
    assert len(rows) == 1
    frame, = rows[0]
    assert isinstance(frame, bytes)
    assert len(frame) == FRAME_SIZE
    return frame


def reference_frame(pixels):
    # Independent byte placement; no SQL join, sorting, or hex conversion.
    frame = bytearray(FRAME_SIZE)
    seen = set()
    for x, y, color in pixels:
        assert 0 <= x < WIDTH and 0 <= y < HEIGHT
        assert (x, y) not in seen, "Resolved pixels must be unique"
        seen.add((x, y))
        frame[y * WIDTH + x] = 0 if color is None else color
    return bytes(frame)


def assert_frame_equal(actual, expected):
    assert len(actual) == len(expected) == FRAME_SIZE
    if actual != expected:
        i = next(i for i, (a, e) in enumerate(zip(actual, expected)) if a != e)
        pytest.fail(f"Pixel ({i % WIDTH}, {i // WIDTH}): "
                    f"expected {expected[i]}, got {actual[i]}")


def synthetic_sql(setup, projection):
    return load_flat_section("resolved_pixels", "framebuffer", setup, projection)


def test_flat_pixel_grid(frame_con):
    # Running the actual setup twice must not duplicate the grid.
    init_grid(frame_con)
    result = frame_con.execute("SELECT * FROM flat_pixel_grid ORDER BY pixel_id")
    assert tuple(d[0] for d in result.description) == ("pixel_id", "x", "y")
    assert tuple(str(d[1]) for d in result.description) == ("USMALLINT", "USMALLINT", "UTINYINT")
    assert result.fetchall() == [(y * WIDTH + x, x, y)
                                 for y in range(HEIGHT) for x in range(WIDTH)]


@pytest.mark.parametrize("pixels", [
    [],
    [(0, 0, 255)],
    [(0, 0, 11), (319, 0, 22), (0, 167, 33), (319, 167, 44)],
    [(319, 0, 19), (0, 1, 23), (319, 166, 29), (0, 167, 31)],
    [(i, 80, i) for i in range(256)],
    [(319, 167, 255), (0, 0, 0), (160, 84, 128), (2, 1, 64), (1, 2, 192)],
], ids=["empty", "single", "corners", "row-boundaries", "all-byte-values", "sparse-black"])
def test_flat_framebuffer_sparse(frame_con, pixels):
    frame_con.execute("""
        CREATE TEMP TABLE test_resolved (pixel_id USMALLINT, color UTINYINT)
    """)
    setup = "WITH resolved_pixels AS (SELECT * FROM test_resolved)"
    # Do not let insertion order accidentally make unordered packing pass.
    shuffled = list(pixels)
    random.Random(303).shuffle(shuffled)
    if shuffled:
        frame_con.executemany("INSERT INTO test_resolved VALUES (?, ?)",
                              [(y * WIDTH + x, color) for x, y, color in shuffled])
    expected = reference_frame(pixels)
    sql = synthetic_sql(setup, "SELECT * FROM framebuffer ORDER BY pixel_id")
    result = frame_con.execute(sql)
    assert tuple(d[0] for d in result.description) == FRAME_FIELDS
    assert tuple(str(d[1]) for d in result.description) == FRAME_TYPES
    rows = result.fetchall()
    assert len(rows) == FRAME_SIZE
    for i, (pixel_id, color) in enumerate(rows):
        assert pixel_id == i
        assert color == expected[i]
    actual = fetch_frame(frame_con, synthetic_sql(setup, serialization_sql()))
    assert_frame_equal(actual, expected)


def test_flat_framebuffer_full(frame_con):
    # Generate a dense nonuniform pattern in reverse pixel order, independent
    # of flat_pixel_grid. Vary both within and between rows.
    setup = """
        WITH resolved_pixels AS (
            SELECT i::USMALLINT AS pixel_id,
                   ((i * 37 + (i // 320) * 11) % 256)::UTINYINT AS color
            FROM range(53759, -1, -1) AS r(i)
        )
    """
    expected = bytes((i * 37 + (i // WIDTH) * 11) % 256 for i in range(FRAME_SIZE))
    assert len(set(expected)) == 256
    actual = fetch_frame(frame_con, synthetic_sql(setup, serialization_sql()))
    assert_frame_equal(actual, expected)


@pytest.mark.parametrize("position", ["spawn", "busy"])
def test_flat_framebuffer_real_map(con, position):
    init_grid(con)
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
    r_sql = load_flat_stage("resolved_pixels", RESOLVED_ORDER)
    frame_sql = PATH.read_text(encoding="utf-8-sig")
    total = 0
    for offset in range(0, 360, 10):
        params = (*world, x, y, eye, (angle + offset) % 360)
        try:
            pixels = fetch_resolved(con, r_sql, params)
            actual = fetch_frame(con, frame_sql, params)
            assert_frame_equal(actual, reference_frame(pixels))
        except (AssertionError, pytest.fail.Exception) as exc:
            raise AssertionError(f"{position}, angle {params[-1]}: {exc}") from exc
        total += len(pixels)
    assert total > 0
