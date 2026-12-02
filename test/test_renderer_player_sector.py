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
