import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con


@pytest.fixture
def renderer_player_sector_con(renderer_bsp_tree_con):
    con = renderer_bsp_tree_con

    con.executemany(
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
            (1, 10, 0, 128, 0, 128,
             "FLOOR0_1", 160, "FLOOR0_1", "CEIL1_1",
             160, 0, 0),

            (1, 20, 24, 152, 24, 152,
             "FLOOR0_1", 96, "FLOOR0_1", "CEIL1_1",
             96, 0, 0),

            (1, 30, -16, 96, -16, 96,
             "FLOOR0_1", 128, "FLOOR0_1", "CEIL1_1",
             128, 0, 0),

            # Another map with overlapping sector IDs.
            (2, 10, 64, 256, 64, 256,
             "FLOOR0_1", 32, "FLOOR0_1", "CEIL1_1",
             32, 0, 0),

            (2, 20, 32, 256, 32, 256,
             "FLOOR0_1", 48, "FLOOR0_1", "CEIL1_1",
             48, 0, 0),
        ],
    )

    con.executemany(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            fsec, f_floor, f_ceil, f_light
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 100, 5, 10, 0, 128, 160),
            (1, 101, 5, 10, 0, 128, 160),
            (1, 200, 2, 20, 24, 152, 96),
            (1, 300, 8, 30, -16, 96, 128),

            # Lower segment ID, but from another map.
            (2, 1, 5, 20, 32, 256, 48),
        ],
    )

    return con


def get_player_sector(con, pose, map_id=1):
    sql = load_renderer_stage(
        "player_sector",
        """
        SELECT map_id, id,
               floor_height, ceil_height, light_level
        FROM player_sector
        """
    )

    params = (map_id, 42, 2, *pose)

    return con.execute(sql, params).fetchall()




@pytest.mark.parametrize(
    "pose, expected",
    [
        # Southeast: sector 10
        (
            (4.0, -4.0, 41.0, 0.0),
            (1, 10, 0, 128, 160),
        ),
        (
            (4.0, -4.0, 41.0, 180.0),
            (1, 10, 0, 128, 160),
        ),

        # Northeast: sector 20
        (
            (4.0, 4.0, 65.0, 90.0),
            (1, 20, 24, 152, 96),
        ),
        (
            (4.0, 4.0, 65.0, 270.0),
            (1, 20, 24, 152, 96),
        ),

        # West: sector 30
        (
            (-4.0, -4.0, 25.0, 0.0),
            (1, 30, -16, 96, 128),
        ),
        (
            (-4.0, -4.0, 25.0, 180.0),
            (1, 30, -16, 96, 128),
        ),
    ],
)
def test_player_sector(
    renderer_player_sector_con, pose, expected
):
    actual = get_player_sector(
        renderer_player_sector_con, pose
    )

    assert actual == [expected]



def test_player_sector_dynamic_heights(
    renderer_player_sector_con
):
    con = renderer_player_sector_con

    pose = (4.0, -4.0, 41.0, 0.0)

    assert get_player_sector(con, pose) == [
        (1, 10, 0, 128, 160)
    ]

    # Simulate a change in the live sector state.
    con.execute(
        """
        UPDATE sectors
        SET floor_height = 16,
            ceil_height = 96
        WHERE map_id = 1 AND id = 10
        """
    )

    assert get_player_sector(con, pose) == [
        (1, 10, 16, 96, 160)
    ]

    # Cached spawn geometry remains unchanged.
    assert con.execute(
        """
        SELECT f_floor, f_ceil
        FROM render_segs
        WHERE map_id = 1 AND seg_id = 100
        """
    ).fetchone() == (0, 128)



def test_player_sector_animated_light(
    renderer_player_sector_con
):
    con = renderer_player_sector_con

    pose = (4.0, -4.0, 41.0, 0.0)

    con.execute(
        """
        UPDATE sectors
        SET special = 13
        WHERE map_id = 1 AND id = 10
        """
    )

    con.execute(
        """
        INSERT INTO sector_light_fx (
            map_id, sector_id, special,
            base_light, dark_light
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (1, 10, 13, 160, 64),
    )

    con.execute(
        """
        INSERT INTO player_state (
            map_id, player_thing_id, level_tics
        )
        VALUES (?, ?, ?)
        """,
        (1, 42, 0),
    )

    # Bright phase.
    assert get_player_sector(con, pose) == [
        (1, 10, 0, 128, 160)
    ]

    # Advance into the dark phase.
    con.execute(
        """
        UPDATE player_state
        SET level_tics = 5
        WHERE map_id = 1 AND player_thing_id = 42
        """
    )

    assert get_player_sector(con, pose) == [
        (1, 10, 0, 128, 64)
    ]

    # The next bright phase begins.
    con.execute(
        """
        UPDATE player_state
        SET level_tics = 20
        WHERE map_id = 1 AND player_thing_id = 42
        """
    )

    assert get_player_sector(con, pose) == [
        (1, 10, 0, 128, 160)
    ]

def test_player_sector_empty(
    renderer_player_sector_con
):
    actual = get_player_sector(
        renderer_player_sector_con,
        pose=(4.0, -4.0, 41.0, 0.0),
        map_id=99,
    )

    assert actual == []
