from pathlib import Path

import duckdb
import pytest
import math


ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = ROOT / "sql" / "renderer.sql"


@pytest.fixture
def renderer_state_con(renderer_con):
    schema_path = ROOT / "sql" / "schema.sql"

    renderer_con.execute(
        schema_path.read_text(encoding="utf-8")
    )


    renderer_con.execute(
        Path("../sql/renderer_helpers.sql").read_text(
            encoding="utf-8"
        )
    )

    return renderer_con 


def load_renderer_stage(stage, projection):
    body = RENDERER_PATH.read_text(encoding="utf-8")
    marker = f"-- @test-cut: {stage}"

    lines = body.splitlines()

    matches = [
        i for i, line in enumerate(lines)
        if line.strip() == marker
    ]

    assert len(matches) == 1, (
        f"Expected exactly one renderer marker: {marker}, "
        f"found {len(matches)}"
    )

    return "\n".join(lines[:matches[0]]) + "\n" + projection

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



# Verify the renderer's projection constants and fixed settings.
# These values should not depend on the selected map, player or
# camera pose. Use approximate comparisons for floating-point
# calculations to account for small numerical rounding differences.

@pytest.mark.parametrize(
    "params",
    [
        (1, 42, 2, 100.5, -200.25, 41.0, 90.0),
        (2, 73, 4, -50.25, 300.5, 65.0, 270.0),
    ],
)
def test_render_settings(renderer_state_con, params):
    sql = load_renderer_stage(
        "render_settings",
        "SELECT * FROM render_settings;"
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert len(rows) == 1

    row = rows[0]

    assert len(row) == 18

    # Screen dimensions
    assert row[:2] == (320, 168)

    # Floating-point projection calculations
    assert row[2:11] == pytest.approx(
        (
            1.5707963267948966,  # fov_rad
            160.0,              # cx
            84.0,               # cy
            160.0,              # focal
            1.0,                # tan_half_fov
            0.001,              # near
            2560.0,             # max_plane_depth
            202.5,              # rotation_offset
            45.0,               # rotation_span
        ),
        rel=1e-9,
        abs=1e-12,
    )

    # Remaining fixed settings
    assert row[11:] == (
        32,     # light_index_invuln
        23,     # light_psprite_bias
        256.0,  # sky_columns
        90.0,   # sky_degrees
        128,    # sky_rows
        100,    # sky_horizon_y
        64,     # flat_size
    )



# Verify the renderer's projection constants and fixed settings.
# These values should not depend on the selected map, player or
# camera pose. Use approximate comparisons for floating-point
# calculations to account for small numerical rounding differences.

@pytest.mark.parametrize(
    "params",
    [
        (1, 42, 2, 100.5, -200.25, 41.0, 90.0),
        (2, 73, 4, -50.25, 300.5, 65.0, 270.0),
    ],
)
def test_render_settings(renderer_state_con, params):
    sql = load_renderer_stage(
        "render_settings",
        "SELECT * FROM render_settings;"
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert len(rows) == 1

    row = rows[0]

    assert len(row) == 18

    # Screen dimensions
    assert row[:2] == (320, 168)

    # Floating-point projection calculations
    assert row[2:11] == pytest.approx(
        (
            1.5707963267948966,  # fov_rad
            160.0,              # cx
            84.0,               # cy
            160.0,              # focal
            1.0,                # tan_half_fov
            0.001,              # near
            2560.0,             # max_plane_depth
            202.5,              # rotation_offset
            45.0,               # rotation_span
        ),
        rel=1e-9,
        abs=1e-12,
    )

    # Remaining fixed settings
    assert row[11:] == (
        32,     # light_index_invuln
        23,     # light_psprite_bias
        256.0,  # sky_columns
        90.0,   # sky_degrees
        128,    # sky_rows
        100,    # sky_horizon_y
        64,     # flat_size
    )

# Check that camera coordinates are preserved and that viewing angles
# are correctly converted from degrees to radians. Include negative
# and fractional angles to make sure we don't truncate or normalize them.

@pytest.mark.parametrize(
    "pose, expected_rad",
    [
        ((100.5, -200.25, 41.0, 0.0), 0.0),
        ((100.5, -200.25, 41.0, 90.0), math.pi / 2),
        ((100.5, -200.25, 41.0, 180.0), math.pi),
        ((100.5, -200.25, 41.0, 270.0), 3 * math.pi / 2),
        ((100.5, -200.25, 41.0, 360.0), 2 * math.pi),

        # Negative angle
        ((-50.25, 300.5, 65.0, -90.0), -math.pi / 2),

        # Fractional angle and coordinates
        ((-12.75, 43.125, -23.5, 22.5), math.pi / 8),
    ],
)
def test_cam(renderer_state_con, pose, expected_rad):
    sql = load_renderer_stage(
        "cam",
        "SELECT px, py, pz, view_rad FROM cam;"
    )

    params = (1, 42, 2, *pose)

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert len(rows) == 1
    assert len(rows[0]) == 4

    # Position should be preserved exactly.
    assert rows[0][:3] == pose[:3]

    # Allow for floating-point rounding in the conversion.
    assert rows[0][3] == pytest.approx(
        expected_rad,
        rel=1e-9,
        abs=1e-12,
    )


@pytest.fixture
def renderer_weapon_con(renderer_state_con):
    con = renderer_state_con

    con.executemany(
        """
        INSERT INTO weapon_defs (
            weapon_id, name, slot, sprite, flash_sprite,
            pellet_count, max_range,
            dmg_dice_count, dmg_dice_mult
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (2, "Pistol", 2, "PISG", "PISF",
             1, 2048, 1, 5),

            (3, "Shotgun", 3, "SHTG", "SHTF",
             7, 2048, 1, 5),
        ],
    )

    con.executemany(
        """
        INSERT INTO weapon_frames (
            weapon_id, state, seq_index,
            frame, tics, fullbright
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (2, "ready", 0, "A", 1, False),
            (2, "ready", 1, "B", 1, True),
            (2, "fire",  1, "C", 1, False),
            (2, "up",    0, "D", 1, True),
            (2, "down",  0, "E", 1, True),
            (2, "flash", 0, "A", 1, True),
            (2, "flash", 1, "B", 1, False),

            (3, "ready", 0, "F", 1, False),
        ],
    )

    return con



# Verify weapon frame selection, muzzle flashes and power-up lighting.
# Use distinct synthetic frames so we can detect incorrect joins or
# selection of the wrong animation state. Raising and lowering should
# use the ready frame regardless of their own animation definitions.

@pytest.mark.parametrize(
    "state, seq, flash, amp, invuln, expected",
    [
        # Normal ready frame
        ("ready", 0, None, 0, 0,
         ("A", False, None, None, 0, False)),

        # Different sequence within the same state
        ("ready", 1, None, 0, 0,
         ("B", True, None, None, 0, False)),

        # Raising and lowering use the ready frame
        ("up", 0, None, 0, 0,
         ("A", False, None, None, 0, False)),

        ("down", 0, None, 0, 0,
         ("A", False, None, None, 0, False)),

        # Firing with no muzzle flash
        ("fire", 1, None, 0, 0,
         ("C", False, None, None, 0, False)),

        # First muzzle flash frame
        ("fire", 1, 0, 0, 0,
         ("C", False, "A", True, 1, False)),

        # Second muzzle flash frame
        ("fire", 1, 1, 0, 0,
         ("C", False, "B", False, 2, False)),

        # Light amplification overrides flash lighting
        ("fire", 1, 1, 100, 0,
         ("C", False, "B", False, 16, False)),

        # Invulnerability
        ("ready", 0, None, 0, 100,
         ("A", False, None, None, 0, True)),
    ],
)
def test_weapon_runtime(
    renderer_weapon_con,
    state,
    seq,
    flash,
    amp,
    invuln,
    expected,
):
    con = renderer_weapon_con

    con.execute(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id, current_weapon,
            state, seq_index, flash_seq_index, sx, sy
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (1, 42, 2, state, seq, flash, 3.5, 64.0),
    )

    con.execute(
        """
        INSERT INTO player_state (
            map_id, player_thing_id,
            light_amp_tics, invuln_tics
        )
        VALUES (?, ?, ?, ?)
        """,
        (1, 42, amp, invuln),
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        """
        SELECT frame, fullbright,
               flash_frame, flash_fullbright,
               extra_light, invuln
        FROM weapon_runtime;
        """
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = con.execute(sql, params).fetchall()

    assert rows == [expected]



# Other players must not affect our weapon or lighting state.
# Without a matching player weapon row, use the pistol fallback.

def test_weapon_runtime_defaults(renderer_weapon_con):
    con = renderer_weapon_con

    con.executemany(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id, current_weapon
        )
        VALUES (?, ?, ?)
        """,
        [
            (1, 73, 3),
            (2, 42, 3),
        ],
    )

    con.executemany(
        """
        INSERT INTO player_state (
            map_id, player_thing_id,
            light_amp_tics, invuln_tics
        )
        VALUES (?, ?, ?, ?)
        """,
        [
            (1, 73, 100, 100),
            (2, 42, 100, 100),
        ],
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        "SELECT * FROM weapon_runtime;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = con.execute(sql, params).fetchall()

    assert rows == [
        (
            1, 42,
            1.0, 32.0,
            0, False,
            "PISG", "PISF",
            "A", False,
            None, None,
        )
    ] 



def test_weapon_runtime_initialized(renderer_weapon_con):
    con = renderer_weapon_con

    con.execute(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id
        )
        VALUES (?, ?)
        """,
        (1, 42),
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        "SELECT * FROM weapon_runtime;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = con.execute(sql, params).fetchall()

    assert rows == [
        (
            1, 42,
            1.0, 128.0,
            0, False,
            "PISG", "PISF",
            "A", False,
            None, None,
        )
    ]



def test_weapon_runtime_switch_weapon(renderer_weapon_con):
    con = renderer_weapon_con

    con.execute(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id, current_weapon,
            state, sx, sy
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (1, 42, 2, "ready", 3.5, 64.0),
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        """
        SELECT sprite, flash_sprite, frame, sx, sy
        FROM weapon_runtime;
        """
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    first = con.execute(sql, params).fetchall()

    con.execute(
        """
        UPDATE player_weapons
        SET current_weapon = 3
        WHERE map_id = 1 AND player_thing_id = 42
        """
    )

    second = con.execute(sql, params).fetchall()

    assert first == [("PISG", "PISF", "A", 3.5, 64.0)]
    assert second == [("SHTG", "SHTF", "F", 3.5, 64.0)]



# Repeated rendering must not advance the gameplay clock,
# animation sequence or animation timers. Rendering should
# only read the current gameplay state.

def test_weapon_runtime_read_only(renderer_weapon_con):
    con = renderer_weapon_con

    con.execute(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id, current_weapon,
            state, seq_index, tics,
            flash_seq_index, flash_tics
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (1, 42, 2, "fire", 1, 3, 0, 2),
    )

    con.execute(
        """
        INSERT INTO player_state (
            map_id, player_thing_id, level_tics,
            light_amp_tics, invuln_tics
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (1, 42, 350, 100, 50),
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        "SELECT * FROM weapon_runtime;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    # Capture the complete stored gameplay state.
    weapons_before = con.execute(
        "SELECT * FROM player_weapons"
    ).fetchall()

    player_before = con.execute(
        "SELECT * FROM player_state"
    ).fetchall()

    first = con.execute(sql, params).fetchall()

    assert len(first) == 1

    # Render another 10 times without advancing gameplay.
    for _ in range(10):
        current = con.execute(sql, params).fetchall()

        assert current == first

        assert con.execute(
            "SELECT * FROM player_weapons"
        ).fetchall() == weapons_before

        assert con.execute(
            "SELECT * FROM player_state"
        ).fetchall() == player_before





# Manually advance the weapon animation and verify that
# the renderer immediately selects the new animation frame.
# Repeated rendering alone must not advance the animation.

def test_weapon_runtime_animation_progression(
    renderer_weapon_con,
):
    con = renderer_weapon_con

    con.execute(
        """
        INSERT INTO player_weapons (
            map_id, player_thing_id, current_weapon,
            state, seq_index
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (1, 42, 2, "ready", 0),
    )

    sql = load_renderer_stage(
        "weapon_runtime",
        """
        SELECT frame, fullbright
        FROM weapon_runtime;
        """
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    # Initial animation frame.
    first = con.execute(sql, params).fetchall()

    assert first == [("A", False)]

    # Rendering again should not advance the animation.
    second = con.execute(sql, params).fetchall()

    assert second == [("A", False)]

    # Simulate the gameplay system advancing the animation.
    con.execute(
        """
        UPDATE player_weapons
        SET seq_index = 1
        WHERE map_id = 1 AND player_thing_id = 42
        """
    )

    third = con.execute(sql, params).fetchall()

    assert third == [("B", True)]

    # The new animation frame should remain stable.
    fourth = con.execute(sql, params).fetchall()

    assert fourth == [("B", True)]
