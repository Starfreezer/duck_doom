import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con
from test_renderer_heights import renderer_heights_con



@pytest.mark.parametrize(
    "bsec, b_floor, b_ceil, blocks",
    [
        # Open portal.
        (20, 32, 96, False),

        # Fully closed door.
        (20, 32, 32, True),

        # Inverted back-sector heights.
        (20, 96, 32, True),

        # One world unit of opening remains.
        (20, 32, 33, False),

        # One-sided wall.
        (None, None, None, True),
    ],
)
def test_occluders(
    renderer_heights_con,
    bsec,
    b_floor,
    b_ceil,
    blocks,
):
    con = renderer_heights_con

    con.execute("""
        UPDATE render_segs
        SET bsec = ?, b_floor = ?, b_ceil = ?
        WHERE map_id = 1 AND seg_id = 100
    """, (bsec, b_floor, b_ceil))

    sql = load_renderer_stage(
        "occluders",
        """
        SELECT seg_id, bsp_seq
        FROM occluders
        ORDER BY seg_id
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    actual = con.execute(sql, params).fetchall()

    expected = [(100, 1)] if blocks else []

    # Segment 200 is always a solid wall.
    expected.append((200, 2))

    assert actual == expected



def load_occlusion_stage(stage, setup, projection):
    prefix = load_renderer_stage("occluders", "")
    full = load_renderer_stage(stage, "")

    assert full.startswith(prefix)

    return setup + full[len(prefix):] + projection


@pytest.mark.parametrize(
    "x1, x2, expected",
    [
        # Fractional endpoints.
        (2.3, 6.7, list(range(2, 8))),

        # Exact integer endpoints.
        (2.0, 6.0, list(range(2, 7))),

        # Reversed endpoints.
        (6.7, 2.3, list(range(2, 8))),

        # Crossing the left screen edge.
        (-5.0, 2.4, [0, 1, 2, 3]),

        # Crossing the right screen edge.
        (317.2, 400.0, [317, 318, 319]),

        # Spanning the entire screen.
        (-100.0, 400.0, list(range(320))),

        # Zero projected width.
        (100.0, 100.0, []),

        # Fractional zero projected width.
        (100.5, 100.5, []),
    ],
)
def test_occlusion_cols(
    renderer_con, x1, x2, expected
):
    setup = """
    WITH render_settings AS (
        SELECT 320::INTEGER AS screen_w
    ),
    occluders AS (
        SELECT
            100 AS seg_id,
            ?::DOUBLE AS screen_x1,
            ?::DOUBLE AS screen_x2,
            3 AS bsp_seq
    )
    """

    sql = load_occlusion_stage(
        "occlusion_cols",
        setup,
        """
        SELECT col_x, bsp_seq
        FROM occlusion_cols
        ORDER BY col_x
        """
    )

    actual = renderer_con.execute(
        sql, (x1, x2)
    ).fetchall()

    assert actual == [
        (x, 3) for x in expected
    ]


def test_min_occlusion(renderer_con):
    setup = """
    WITH render_settings AS (
        SELECT 10::INTEGER AS screen_w
    ),
    occluders (
        seg_id, screen_x1, screen_x2, bsp_seq
    ) AS (
        VALUES
            (100, 0.0, 4.0, 5),
            (200, 2.0, 5.0, 2),
            (300, 4.0, 6.0, 3),
            (400, 8.0, 9.0, 4)
    )
    """

    sql = load_occlusion_stage(
        "min_occlusion",
        setup,
        """
        SELECT col_x, min_bsp_seq
        FROM min_occlusion
        ORDER BY col_x
        """
    )

    actual = renderer_con.execute(sql).fetchall()

    assert actual == [
        (0, 5),
        (1, 5),
        (2, 2),
        (3, 2),
        (4, 2),
        (5, 2),
        (6, 3),
        (8, 4),
        (9, 4),
    ]
