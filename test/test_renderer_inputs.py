from pathlib import Path

import duckdb
import pytest


ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = ROOT / "sql" / "renderer.sql"


@pytest.fixture
def renderer_state_con(renderer_con):
    schema_path = ROOT / "sql" / "schema.sql"

    renderer_con.execute(
        schema_path.read_text(encoding="utf-8")
    )

    return renderer_con 


def load_renderer_stage(stage, projection):
    """Extract a renderer CTE prefix and append a test projection."""
    body = RENDERER_PATH.read_text(encoding="utf-8")
    marker = f"-- @test-cut: {stage}"

    assert body.count(marker) == 1, (
        f"Expected exactly one renderer marker: {marker}"
    )

    cut = body.index(marker)

    return body[:cut] + "\n" + projection


@pytest.fixture
def renderer_con():
    connection = duckdb.connect(":memory:")

    try:
        yield connection
    finally:
        connection.close()



@pytest.mark.parametrize(
    "skill, expected_bit",
    [
        (0, 1),
        (1, 1),
        (2, 2),
        (3, 4),
        (4, 4),
    ],
)
def test_render_context(renderer_con, skill, expected_bit):
    sql = load_renderer_stage(
        "inputs",
        "SELECT * FROM render_context;"
    )

    params = (
        1, 42, skill,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_con.execute(sql, params).fetchall()

    assert rows == [(1, 42, skill, expected_bit)]






def test_renderer_parameter_changes(renderer_con):
    sql = load_renderer_stage(
        "inputs",
        """
        SELECT *
        FROM render_context
        CROSS JOIN pos;
        """
    )

    first = renderer_con.execute(
        sql,
        (1, 42, 2, 100.5, -200.25, 41.0, 90.0)
    ).fetchall()

    second = renderer_con.execute(
        sql,
        (2, 73, 4, -50.25, 300.5, 65.0, 270.0)
    ).fetchall()

    assert first == [
        (1, 42, 2, 2, 100.5, -200.25, 41.0, 90.0)
    ]

    assert second == [
        (2, 73, 4, 4, -50.25, 300.5, 65.0, 270.0)
    ]





# Player clock tests 
@pytest.mark.parametrize(
    "player_rows, expected_t",
    [
        pytest.param(
            [],
            0,
            id="empty-player-state",
        ),
        pytest.param(
            [(1, 42, 350)],
            350,
            id="matching-player",
        ),
        pytest.param(
            [(1, 73, 700), (2, 42, 1050)],
            0,
            id="no-matching-player",
        ),
        pytest.param(
            [(1, 42, 350), (1, 73, 700), (2, 42, 1050)],
            350,
            id="ignore-other-players-and-maps",
        ),
    ],
)
def test_frame_clock(renderer_state_con, player_rows, expected_t):
    if player_rows:
        renderer_state_con.executemany(
            """
            INSERT INTO player_state
                (map_id, player_thing_id, level_tics)
            VALUES (?, ?, ?)
            """,
            player_rows,
        )

    sql = load_renderer_stage(
        "frame_clock",
        "SELECT t FROM frame_clock;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == [(expected_t,)]



def test_frame_clock_updates(renderer_state_con):
    renderer_state_con.execute(
        """
        INSERT INTO player_state
            (map_id, player_thing_id, level_tics)
        VALUES (?, ?, ?)
        """,
        (1, 42, 350),
    )

    sql = load_renderer_stage(
        "frame_clock",
        "SELECT t FROM frame_clock;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    first = renderer_state_con.execute(
        sql, params
    ).fetchall()

    renderer_state_con.execute(
        """
        UPDATE player_state
        SET level_tics = level_tics + 1
        WHERE map_id = ?
          AND player_thing_id = ?
        """,
        (1, 42),
    )

    second = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert first == [(350,)]
    assert second == [(351,)]



# Lighting 



# Test the different lighting effects at carefully chosen gameplay tics,
# especially at points where the brightness or animation direction changes.
# We deliberately use 160 and 93 as light levels because their difference
# (67) is not divisible by 4 or 8. This helps us catch incorrect integer
# division when porting from CedarDB to DuckDB.
# The expected values are calculated independently, while the test executes
# our actual renderer SQL rather than a separate copy of the lighting logic.

@pytest.mark.parametrize(
    "special, sector_id, tic, expected_light",
    [
        # Fast strobe: bright for 5 tics.
        (2, 0, 4, 160),
        (2, 0, 5, 93),

        # Fast strobe with sector-specific phase.
        (2, 1, 12, 93),
        (2, 1, 13, 160),

        # Synchronized fast strobe ignores phase.
        (13, 1, 0, 160),

        # Slow strobe with phase.
        (3, 1, 32, 93),
        (3, 1, 33, 160),

        # Synchronized slow strobe.
        (12, 1, 5, 93),
        (12, 1, 40, 160),

        # Irregular flicker.
        (1, 0, 7, 93),
        (1, 0, 8, 160),

        # Fire flicker: same result within a 3-tic group.
        (17, 0, 3, 144),
        (17, 0, 5, 144),
        (17, 0, 6, 160),

        # Glow: ascending, peak, descending, repeat.
        (8, 0, 0, 93),
        (8, 0, 8, 157),
        (8, 0, 9, 149),
        (8, 0, 16, 93),

        # Default branch.
        (0, 0, 10, 160),
    ],
)
def test_animated_light(
    renderer_state_con,
    special,
    sector_id,
    tic,
    expected_light,
):
    renderer_state_con.execute(
        """
        INSERT INTO player_state
            (map_id, player_thing_id, level_tics)
        VALUES (?, ?, ?)
        """,
        (1, 42, tic),
    )

    renderer_state_con.execute(
        """
        INSERT INTO sector_light_fx
            (map_id, sector_id, special,
             base_light, dark_light)
        VALUES (?, ?, ?, ?, ?)
        """,
        (1, sector_id, special, 160, 93),
    )

    sql = load_renderer_stage(
        "animated_light",
        """
        SELECT sector_id, light_level
        FROM animated_light;
        """
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == [(sector_id, expected_light)]


def test_animated_light_empty(renderer_state_con):
    sql = load_renderer_stage(
        "animated_light",
        "SELECT * FROM animated_light;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == []




# Verify that animated lighting overrides the current sector light,
# while normal sectors and all other sector attributes stay unchanged.
# Also check that sectors and lighting effects from other maps
# dont leak into the current map.

@pytest.mark.parametrize(
    "tic, enable_animation, expected_light",
    [
        (0, False, 112),
        (0, True, 160),
        (5, True, 0),
    ],
)
def test_sectors_lit(
    renderer_state_con,
    tic,
    enable_animation,
    expected_light,
):
    renderer_state_con.executemany(
        """
        INSERT INTO sectors (
            map_id, id,
            floor_height, ceil_height,
            spawn_floor_height, spawn_ceil_height,
            spawn_floor_tex, spawn_light_level,
            floor_tex, ceil_tex,
            light_level, special, tag
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 0, 8, 120, 0, 128, "FLOOR0_1", 160,
             "FLOOR0_2", "CEIL1_1", 112, 13, 7),

            (1, 1, 0, 128, 0, 128, "FLOOR0_1", 224,
             "FLOOR0_1", "CEIL1_1", 192, 0, 0),

            (2, 1, 0, 128, 0, 128, "FLOOR0_1", 64,
             "FLOOR0_1", "CEIL1_1", 64, 13, 0),
        ],
    )

    renderer_state_con.execute(
        """
        INSERT INTO player_state
            (map_id, player_thing_id, level_tics)
        VALUES (?, ?, ?)
        """,
        (1, 42, tic),
    )

    light_rows = [(2, 1, 13, 240, 32)]

    if enable_animation:
        light_rows.append((1, 0, 13, 160, 0))

    renderer_state_con.executemany(
        """
        INSERT INTO sector_light_fx
            (map_id, sector_id, special,
             base_light, dark_light)
        VALUES (?, ?, ?, ?, ?)
        """,
        light_rows,
    )

    sql = load_renderer_stage(
        "sectors_lit",
        "SELECT * FROM sectors_lit ORDER BY id;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == [
        (1, 0, 8, 120, 0, 128, "FLOOR0_1", 160,
         "FLOOR0_2", "CEIL1_1", expected_light, 13, 7),

        (1, 1, 0, 128, 0, 128, "FLOOR0_1", 224,
         "FLOOR0_1", "CEIL1_1", 192, 0, 0),
    ]


# verifies that we do not generate any artificial sector rows when no sectors exist.
def test_sectors_lit_empty(renderer_state_con):
    sql = load_renderer_stage(
        "sectors_lit",
        "SELECT * FROM sectors_lit;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()


    assert rows == []









# Check that only scrolling linedefs from the selected map
# are returned. We reuse linedef IDs across different maps
# to make sure that scrolling flags cannot leak between maps.

@pytest.mark.parametrize(
    "map_id, expected_rows",
    [
        (1, [(3,), (7,)]),
        (2, [(2,), (9,)]),
        (3, []),
        (4, []),
    ],
)
def test_scrolling_segs(
    renderer_state_con,
    map_id,
    expected_rows,
):
    renderer_state_con.executemany(
        """
        INSERT INTO linedefs (
            map_id, id,
            v1_id, v2_id,
            flags, special, tag,
            right_sd_id, left_sd_id,
            scrolls
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 7, 0, 1, 0, 48, 0, 0, -1, True),
            (1, 2, 0, 1, 0,  0, 0, 0, -1, False),
            (1, 3, 0, 1, 0, 48, 0, 0, -1, True),

            (2, 7, 0, 1, 0,  0, 0, 0, -1, False),
            (2, 2, 0, 1, 0, 48, 0, 0, -1, True),
            (2, 9, 0, 1, 0, 48, 0, 0, -1, True),

            (3, 0, 0, 1, 0,  0, 0, 0, -1, False),
        ],
    )

    sql = load_renderer_stage(
        "scrolling_segs",
        """
        SELECT linedef_id
        FROM scrolling_segs
        ORDER BY linedef_id;
        """
    )

    params = (
        map_id, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == expected_rows
