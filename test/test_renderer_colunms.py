import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con
from test_renderer_heights import renderer_heights_con


def load_stage_section(after, stage, setup, projection):
    prefix = load_renderer_stage(after, "")
    full = load_renderer_stage(stage, "")

    assert full.startswith(prefix)

    return setup + full[len(prefix):] + projection 




@pytest.mark.parametrize(
    "x1, x2, expected_cols, expected_t",
    [
        # Integer endpoints.
        (2.0, 6.0,
         [2, 3, 4, 5, 6],
         [0.0, 0.25, 0.5, 0.75, 1.0]),

        # Reversed endpoints.
        (6.0, 2.0,
         [2, 3, 4, 5, 6],
         [1.0, 0.75, 0.5, 0.25, 0.0]),

        # Fractional endpoints: clamp t.
        (2.5, 5.5,
         [2, 3, 4, 5, 6],
         [0.0, 1/6, 0.5, 5/6, 1.0]),

        # Left screen boundary.
        (-2.0, 2.0,
         [0, 1, 2],
         [0.5, 0.75, 1.0]),

        # Right screen boundary.
        (8.0, 12.0,
         [8, 9],
         [0.0, 0.25]),

        # Zero width.
        (4.0, 4.0, [], []),

        # Completely off-screen.
        (-5.0, -2.0, [], []),
        (10.0, 15.0, [], []),

        # Small but nonzero projected width.
        (0.0, 1e-6,
         [0, 1],
         [0.0, 1.0]),
    ],
)
def test_columns(
    renderer_con,
    x1,
    x2,
    expected_cols,
    expected_t,
):
    setup = """
    WITH render_settings AS (
        SELECT 10 AS screen_w
    ),
    wall_parts_tex AS (
        SELECT
            100 AS seg_id,
            'solid' AS part,
            8 AS x_offset,
            0.0::DOUBLE AS seg_u1,
            12.0::DOUBLE AS seg_u2,
            ?::DOUBLE AS screen_x1,
            ?::DOUBLE AS screen_x2
    ),
    seg_bsp AS (
        SELECT 100 AS seg_id, 3 AS bsp_seq
    ),
    min_occlusion AS (
        SELECT
            0::BIGINT AS col_x,
            0::BIGINT AS min_bsp_seq
        WHERE FALSE
    )
    """

    sql = load_stage_section(
        "wall_parts_tex",
        "columns",
        setup,
        """
        SELECT
            col_x, screen_x_clamped,
            u1, u2, bsp_seq, t
        FROM columns
        ORDER BY col_x
        """
    )

    actual = renderer_con.execute(
        sql, (x1, x2)
    ).fetchall()

    assert len(actual) == len(expected_cols)

    for row, x, t in zip(
        actual, expected_cols, expected_t
    ):
        assert row[:5] == (x, x, 8.0, 20.0, 3)
        assert row[5] == pytest.approx(t)



def test_columns_occlusion(renderer_con):
    setup = """
    WITH render_settings AS (
        SELECT 10 AS screen_w
    ),
    wall_parts_tex (
        seg_id, part, x_offset,
        seg_u1, seg_u2,
        screen_x1, screen_x2
    ) AS (
        VALUES
            (
                100, 'upper', 0,
                0.0::DOUBLE, 12.0::DOUBLE,
                2.0::DOUBLE, 6.0::DOUBLE
            ),
            (
                100, 'lower_down', 0,
                0.0::DOUBLE, 12.0::DOUBLE,
                2.0::DOUBLE, 6.0::DOUBLE
            )
    ),
    seg_bsp AS (
        SELECT 100 AS seg_id, 3 AS bsp_seq
    ),
    min_occlusion (col_x, min_bsp_seq) AS (
        VALUES
            (2, 1),
            (3, 2),
            (4, 3),
            (5, 4)
    )
    """

    sql = load_stage_section(
        "wall_parts_tex",
        "columns",
        setup,
        """
        SELECT part, col_x
        FROM columns
        ORDER BY part, col_x
        """
    )

    assert renderer_con.execute(sql).fetchall() == [
        ("lower_down", 4),
        ("lower_down", 5),
        ("lower_down", 6),

        ("upper", 4),
        ("upper", 5),
        ("upper", 6),
    ]



def test_per_column_perspective(renderer_con):
    setup = """
    WITH render_settings AS (
        SELECT 160.0::DOUBLE AS focal
    ),
    columns AS (
        SELECT
            gs.i AS col_x,
            gs.i / 4.0 AS t,

            0.25::DOUBLE AS invx1,
            0.125::DOUBLE AS invx2,

            0.0::DOUBLE AS u1,
            12.0::DOUBLE AS u2

        FROM generate_series(0, 4) AS gs(i)
    )
    """

    sql = load_stage_section(
        "columns",
        "per_column",
        setup,
        """
        SELECT
            invx, u_over_x,
            depth_x, u_col, scale
        FROM per_column
        ORDER BY col_x
        """
    )

    actual = renderer_con.execute(sql).fetchall()

    expected = [
        (0.25,    0.0,   4.0,   0.0,   40.0),
        (0.21875, 0.375, 32/7,  12/7,  35.0),
        (0.1875,  0.75,  16/3,  4.0,   30.0),
        (0.15625, 1.125, 32/5,  36/5,  25.0),
        (0.125,   1.5,   8.0,   12.0,  20.0),
    ]

    assert len(actual) == len(expected)

    for row, expected_row in zip(actual, expected):
        assert row == pytest.approx(expected_row)



@pytest.mark.parametrize(
    "invx, expected_depth, expected_scale",
    [
        (0.125, 8.0, 20.0),
        (1e-6, 1e6, 0.00016),
    ],
)
def test_per_column_constant_depth(
    renderer_con,
    invx,
    expected_depth,
    expected_scale,
):
    setup = """
    WITH render_settings AS (
        SELECT 160.0::DOUBLE AS focal
    ),
    columns AS (
        SELECT
            ?::DOUBLE AS invx1,
            ?::DOUBLE AS invx2,
            8.0::DOUBLE AS u1,
            20.0::DOUBLE AS u2,
            0.5::DOUBLE AS t
    )
    """

    sql = load_stage_section(
        "columns",
        "per_column",
        setup,
        """
        SELECT depth_x, u_col, scale
        FROM per_column
        """
    )

    actual = renderer_con.execute(
        sql, (invx, invx)
    ).fetchone()

    assert actual == pytest.approx(
        (expected_depth, 14.0, expected_scale)
    )


def test_per_column_renderer_pipeline(
    renderer_heights_con,
):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "per_column",
        """
        SELECT
            seg_id, part, col_x,
            bsp_seq, t,
            depth_x, u_col, scale
        FROM per_column
        WHERE seg_id = 100
          AND col_x = 160
        ORDER BY part
        """
    )

    params = (
        1, 42, 2,
        4.0, -4.0, 41.0, 0.0,
    )

    actual = con.execute(sql, params).fetchall()

    assert len(actual) == 2

    for row, part in zip(actual, ("lower", "upper")):
        assert row[:4] == (100, part, 160, 1)

        assert row[4:] == pytest.approx(
            (3/7, 6.0, 11.0, 160/6)
        )
