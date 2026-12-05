import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_wall_parts import renderer_wall_textures_con
from test_renderer_colunms import load_stage_section

def run_wall_pixel_stage(
    con,
    stage,
    projection,
    tex="TEX_A",
    u_col=1.5,
    v0=0.0,
    v_step=0.5,
):
    setup = """
    WITH clamped_spans_lit AS (
        SELECT
            100 AS seg_id,
            'solid' AS part,

            ?::VARCHAR AS tex,
            3 AS tex_w,
            2 AS tex_h,

            ?::DOUBLE AS u_col,
            ?::DOUBLE AS v0,
            ?::DOUBLE AS v_step,

            4 AS screen_x_clamped,
            2 AS y_start,
            5 AS y_end,

            80.0::DOUBLE AS depth_x,
            12 AS light_index,
            800::BIGINT AS stable_id,

            160 AS f_light,
            10 AS fsec
    )
    """

    sql = load_stage_section(
        "clamped_spans_lit",
        stage,
        setup,
        projection,
    )

    return con.execute(
        sql, (tex, u_col, v0, v_step)
    ).fetchall()



@pytest.mark.parametrize(
    "u_col, expected",
    [
        (0.0, (0, [10, 20])),
        (1.9, (1, [11, 21])),
        (3.2, (0, [10, 20])),

        # Negative coordinates.
        (-0.2, (2, [12, 22])),
        (-3.0, (0, [10, 20])),
    ],
)
def test_wall_columns_tex(
    renderer_wall_textures_con,
    u_col,
    expected,
):
    actual = run_wall_pixel_stage(
        renderer_wall_textures_con,
        "wall_columns_tex",
        """
        SELECT u_i, tex_column
        FROM wall_columns_tex
        """,
        u_col=u_col,
    )

    assert actual == [expected]



@pytest.mark.parametrize(
    "v0, v_step, expected_v",
    [
        (0.0, 0.5, [0, 0, 1, 1]),
        (1.0, 1.0, [1, 0, 1, 0]),
        (-0.5, 0.5, [1, 0, 0, 1]),
        (0.0, 2.0, [0, 0, 0, 0]),
    ],
)
def test_fragments(
    renderer_wall_textures_con,
    v0,
    v_step,
    expected_v,
):
    actual = run_wall_pixel_stage(
        renderer_wall_textures_con,
        "fragments",
        """
        SELECT x, y, u_i, v_i
        FROM fragments
        ORDER BY y
        """,
        v0=v0,
        v_step=v_step,
    )

    assert actual == [
        (4, y, 1, v)
        for y, v in zip(
            range(2, 6), expected_v
        )
    ]
def test_wall_tex(renderer_wall_textures_con):
    actual = run_wall_pixel_stage(
        renderer_wall_textures_con,
        "wall_tex",
        """
        SELECT
            x, y, depth,
            light_index, stable_id,
            palette_index
        FROM wall_tex
        ORDER BY y
        """,
    )

    assert actual == [
        (4, 2, 80.0, 12, 800, 11),
        (4, 3, 80.0, 12, 800, 11),
        (4, 4, 80.0, 12, 800, 21),
        (4, 5, 80.0, 12, 800, 21),
    ] 



@pytest.mark.parametrize(
    "tex, expected",
    [
        ("MISSING", [(2, 0), (3, 0), (4, 0), (5, 0)]),
        ("-", []),
        (None, []),
    ],
)
def test_wall_tex_missing(
    renderer_wall_textures_con,
    tex,
    expected,
):
    actual = run_wall_pixel_stage(
        renderer_wall_textures_con,
        "wall_tex",
        """
        SELECT y, palette_index
        FROM wall_tex
        ORDER BY y
        """,
        tex=tex,
    )

    assert actual == expected


def test_wall_tex_palette_boundaries(
    renderer_wall_textures_con,
):
    con = renderer_wall_textures_con

    con.execute("""
        UPDATE wall_texture_columns
        SET palette_indices = [0, 255]::UTINYINT[]
        WHERE name = 'TEX_A'
          AND col = 1
    """)

    actual = run_wall_pixel_stage(
        con,
        "wall_tex",
        """
        SELECT y, palette_index
        FROM wall_tex
        ORDER BY y
        """,
    )

    assert actual == [
        (2, 0),
        (3, 0),
        (4, 255),
        (5, 255),
    ]
