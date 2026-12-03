import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con




@pytest.fixture
def renderer_heights_con(renderer_geometry_con):
    con = renderer_geometry_con

    # Two-sided wall.
    con.execute("""
        UPDATE render_segs
        SET
            fsec = 10,
            bsec = 20,
            x_offset = 8,
            y_offset = -3,
            upper_tex = 'STARTAN3',
            mid_tex = '-',
            lower_tex = 'STEP1',
            flags = 4,
            f_floor = 0,
            f_ceil = 128,
            f_ceil_tex = 'CEIL1_1',
            f_light = 160,
            b_floor = 32,
            b_ceil = 96,
            b_ceil_tex = 'CEIL1_1',
            b_light = 96
        WHERE map_id = 1 AND seg_id = 100
    """)

    # One-sided wall.
    con.execute("""
        UPDATE render_segs
        SET
            fsec = 30,
            bsec = NULL,
            x_offset = 0,
            y_offset = 0,
            mid_tex = 'STARTAN3',
            f_floor = -16,
            f_ceil = 96,
            f_light = 128
        WHERE map_id = 1 AND seg_id = 200
    """)

    return con 




def test_heights_wall_properties(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        """
        SELECT
            seg_id, fsec, bsec,
            f_floor, f_ceil,
            b_floor, b_ceil,
            x_offset, y_offset,
            upper_tex, mid_tex, lower_tex,
            flags,
            f_ceil_tex, b_ceil_tex,
            f_light, b_light
        FROM heights
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (
            100, 10, 20,
            0, 128,
            32, 96,
            8, -3,
            "STARTAN3", "-", "STEP1",
            4,
            "CEIL1_1", "CEIL1_1",
            160, 96,
        )
    ] 






def test_heights_one_sided_wall(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        """
        SELECT
            seg_id,
            fsec, bsec,
            f_floor, f_ceil,
            b_floor, b_ceil,
            f_light, b_light
        FROM heights
        WHERE seg_id = 200
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (
            200,
            30, None,
            -16, 96,
            None, None,
            128, None,
        )
    ] 




@pytest.mark.parametrize(
    "tic, expected",
    [
        (0, (160, 96)),
        (5, (64, 32)),
        (20, (160, 96)),
    ],
)
def test_heights_animated_light(
    renderer_heights_con, tic, expected
):
    con = renderer_heights_con

    con.executemany(
        """
        INSERT INTO sector_light_fx (
            map_id, sector_id, special,
            base_light, dark_light
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (1, 10, 13, 160, 64),
            (1, 20, 13, 96, 32),
        ],
    )

    con.execute(
        """
        INSERT INTO player_state (
            map_id, player_thing_id, level_tics
        )
        VALUES (?, ?, ?)
        """,
        (1, 42, tic),
    )

    sql = load_renderer_stage(
        "heights",
        """
        SELECT f_light, b_light
        FROM heights
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        expected
    ] 


@pytest.mark.parametrize(
    "scrolls, tic, expected_offset",
    [
        (False, 25, 8),
        (True, 0, 8),
        (True, 25, 33),
    ],
)
def test_heights_scrolling_texture(
    renderer_heights_con,
    scrolls,
    tic,
    expected_offset,
):
    con = renderer_heights_con

    con.execute(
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
        (
            1, 10,
            0, 1,
            4, 48 if scrolls else 0, 0,
            0, 1,
            scrolls,
        ),
    )

    con.execute(
        """
        INSERT INTO player_state (
            map_id, player_thing_id, level_tics
        )
        VALUES (?, ?, ?)
        """,
        (1, 42, tic),
    )

    sql = load_renderer_stage(
        "heights",
        """
        SELECT x_offset, y_offset
        FROM heights
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (expected_offset, -3)
    ]

    # The original cached offset must remain unchanged.
    assert con.execute("""
        SELECT x_offset
        FROM render_segs
        WHERE map_id = 1 AND seg_id = 100
    """).fetchall() == [(8,)]

# Probably unecessary but might as well
def test_heights_map_isolation(renderer_heights_con):
    con = renderer_heights_con

    con.execute("""
        INSERT INTO render_segs (
            map_id, seg_id,
            fsec, f_floor, f_ceil, f_light
        )
        VALUES (2, 100, 99, 64, 256, 32)
    """)

    sql = load_renderer_stage(
        "heights",
        """
        SELECT map_id, seg_id, fsec,
               f_floor, f_ceil, f_light
        FROM heights
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (1, 100, 10, 0, 128, 160)
    ]


def test_heights_updated_geometry(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        """
        SELECT b_floor, b_ceil
        FROM heights
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (32, 96)
    ]

    # Simulate a change to the cached back-sector geometry.
    con.execute("""
        UPDATE render_segs
        SET b_floor = 48, b_ceil = 112
        WHERE map_id = 1 AND seg_id = 100
    """)

    assert con.execute(sql, params).fetchall() == [
        (48, 112)
    ]
