import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con
from test_renderer_heights import renderer_heights_con
from test_renderer_colunms import load_stage_section


@pytest.mark.parametrize(
    "x1, x2, u1, u2, expected",
    [
        # Clip the first endpoint.
        (-1.0, 3.0, 10.0, 30.0,
         (15.005, 30.0)),

        # Clip the second endpoint.
        (3.0, -1.0, 30.0, 10.0,
         (30.0, 15.005)),

        # No clipping required.
        (1.0, 3.0, 10.0, 30.0,
         (10.0, 30.0)),

        # Endpoint exactly on the near plane.
        (0.001, 3.0, 10.0, 30.0,
         (10.0, 30.0)),

        # Both endpoints before the near plane.
        (0.0001, 0.0005, 10.0, 30.0,
         None),
    ],
)
def test_clipped_texture_coordinates(
    renderer_con, x1, x2, u1, u2, expected
):
    setup = """
    WITH render_settings AS (
        SELECT 0.001::DOUBLE AS near
    ),
    visible AS (
        SELECT
            100 AS seg_id,
            0 AS direction,
            10 AS linedef_id,
            1 AS map_id,

            ?::DOUBLE AS x1,
            ?::DOUBLE AS x2,
            -2.0::DOUBLE AS y1,
            2.0::DOUBLE AS y2,

            ?::DOUBLE AS seg_u1,
            ?::DOUBLE AS seg_u2
    )
    """

    sql = load_stage_section(
        "visible",
        "clipped",
        setup,
        """
        SELECT seg_u1, seg_u2
        FROM clipped
        """
    )

    actual = renderer_con.execute(
        sql, (x1, x2, u1, u2)
    ).fetchone()

    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected)



@pytest.mark.parametrize(
    "scale, add_tex_h, expected",
    [
        (2.0, False, (36.0, 100.0, 64)),
        (2.0, True,  (36.0, 100.0, 96)),
        (0.5, False, (72.0, 88.0, 64)),
    ],
)
def test_vertical(
    renderer_con, scale, add_tex_h, expected
):
    setup = """
    WITH render_settings AS (
        SELECT 84.0::DOUBLE AS cy
    ),
    cam AS (
        SELECT 40.0::DOUBLE AS pz
    ),
    per_column AS (
        SELECT
            ?::DOUBLE AS scale,
            64 AS z_top,
            32 AS z_bot,

            64 AS v_anchor_base,
            ?::BOOLEAN AS v_anchor_add_tex_h,
            32 AS tex_h
    )
    """

    sql = load_stage_section(
        "per_column",
        "vertical",
        setup,
        """
        SELECT
            y_top_f, y_bot_f, v_anchor_z
        FROM vertical
        """
    )

    actual = renderer_con.execute(
        sql, (scale, add_tex_h)
    ).fetchone()

    assert actual == pytest.approx(expected)



@pytest.mark.parametrize(
    "y_top, y_bot, expected",
    [
        # Ordinary fractional span.
        (2.2, 6.8, (3, 6, 6.0, 0.5)),

        # Clipped at the top.
        (-2.0, 3.8, (0, 3, 4.5, 0.5)),

        # Clipped at the bottom.
        (7.2, 12.0, (8, 9, 8.5, 0.5)),

        # No integer row at the bottom edge.
        (9.2, 9.8, None),

        # Subpixel span with no integer row.
        (1.2, 1.8, None),

        # Single integer row.
        (4.0, 4.0, (4, 4, 6.5, 0.5)),

        # Entirely above the screen.
        (-4.0, -0.2, None),

        # Entirely below the screen.
        (10.0, 12.0, None),

        # Covers the entire screen.
        (-3.0, 12.0, (0, 9, 4.5, 0.5)),

        # Reversed endpoints.
        (6.8, 2.2, (3, 6, 6.0, 0.5)),
    ],
)
def test_clamped_spans(
    renderer_con, y_top, y_bot, expected
):
    setup = """
    WITH render_settings AS (
        SELECT 10 AS screen_h
    ),
    vertical AS (
        SELECT
            ?::DOUBLE AS y_top_f,
            ?::DOUBLE AS y_bot_f,

            10.0::DOUBLE AS view_z,
            5.0::DOUBLE AS screen_cy,
            2.0::DOUBLE AS scale,

            14 AS v_anchor_z,
            3 AS y_offset
    )
    """

    sql = load_stage_section(
        "vertical",
        "clamped_spans",
        setup,
        """
        SELECT y_start, y_end, v0, v_step
        FROM clamped_spans
        """
    )

    actual = renderer_con.execute(
        sql, (y_top, y_bot)
    ).fetchone()

    if expected is None:
        assert actual is None
    else:
        assert actual[:2] == expected[:2]
        assert actual[2:] == pytest.approx(expected[2:]) 




def test_clamped_spans_renderer_pipeline(
    renderer_heights_con,
):
    con = renderer_heights_con

    con.executemany("""
        INSERT INTO wall_texture_columns (
            name, width, height, col, palette_indices
        )
        VALUES (?, ?, ?, ?, ?)
    """, [
        ("STARTAN3", 2, 4, 0, [10, 20, 30, 40]),
        ("STARTAN3", 2, 4, 1, [11, 21, 31, 41]),
    ])

    sql = load_renderer_stage(
        "clamped_spans",
        """
        SELECT
            seg_id, part, col_x,
            y_start, y_end,
            v_anchor_z, v0, v_step
        FROM clamped_spans
        WHERE seg_id = 100
          AND col_x = 160
        ORDER BY part
        """
    )

    params = (
        1, 42, 2,
        4.0, -4.0, 96.0, 0.0,
    )

    actual = con.execute(sql, params).fetchall()

    assert len(actual) == 1

    row = actual[0]

    assert row[:6] == (
        100, "upper", 160,
        0, 84, 100,
    )

    assert row[6:] == pytest.approx(
        (-2.15, 6/160)
    )
