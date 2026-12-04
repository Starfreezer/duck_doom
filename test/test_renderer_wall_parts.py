import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con
from test_renderer_heights import renderer_heights_con

def run_wall_parts(
    con,
    front=(0, 128),
    back=(20, 32, 96),
    flags=0,
    mid_tex="-",
    ceilings=("CEIL1_1", "CEIL1_1"),
):
    prefix = load_renderer_stage("min_occlusion", "")
    full = load_renderer_stage("wall_parts", "")

    assert full.startswith(prefix)

    setup = """
    WITH heights AS (
        SELECT
            100 AS seg_id,
            10 AS fsec,

            ?::INTEGER AS f_floor,
            ?::INTEGER AS f_ceil,

            ?::INTEGER AS bsec,
            ?::INTEGER AS b_floor,
            ?::INTEGER AS b_ceil,

            ?::INTEGER AS flags,
            ?::VARCHAR AS mid_tex,
            ?::VARCHAR AS f_ceil_tex,
            ?::VARCHAR AS b_ceil_tex,

            'UPPER' AS upper_tex,
            'LOWER' AS lower_tex,

            8 AS x_offset,
            -3 AS y_offset,
            160 AS f_light,

            0.125::DOUBLE AS invx1,
            0.125::DOUBLE AS invx2,

            100.0::DOUBLE AS screen_x1,
            240.0::DOUBLE AS screen_x2,

            8.0::DOUBLE AS cx1,
            8.0::DOUBLE AS cx2,
            -3.0::DOUBLE AS cy1,
            4.0::DOUBLE AS cy2,

            0.0::DOUBLE AS seg_u1,
            7.0::DOUBLE AS seg_u2
    )
    """

    sql = setup + full[len(prefix):] + """
    SELECT
        part, tex,
        z_bot, z_top,
        v_anchor_base,
        v_anchor_add_tex_h
    FROM wall_parts
    ORDER BY part
    """

    params = (
        *front,
        *back,
        flags,
        mid_tex,
        *ceilings,
    )

    return con.execute(sql, params).fetchall()



@pytest.mark.parametrize(
    "flags, expected",
    [
        (
            0,
            [
                ("lower", "LOWER", 0, 32, 32, False),
                ("upper", "UPPER", 96, 128, 96, True),
            ],
        ),
        (
            8,
            [
                ("lower", "LOWER", 0, 32, 32, False),
                ("upper", "UPPER", 96, 128, 128, False),
            ],
        ),
        (
            16,
            [
                ("lower", "LOWER", 0, 32, 128, False),
                ("upper", "UPPER", 96, 128, 96, True),
            ],
        ),
        (
            24,
            [
                ("lower", "LOWER", 0, 32, 128, False),
                ("upper", "UPPER", 96, 128, 128, False),
            ],
        ),
    ],
)
def test_wall_parts_upper_lower(
    renderer_con, flags, expected
):
    actual = run_wall_parts(
        renderer_con,
        flags=flags,
    )

    assert actual == expected



@pytest.mark.parametrize(
    "back, expected",
    [
        # Back sector is taller in both directions.
        (
            (20, -32, 160),
            [
                ("lower_down", None, -32, 0, 0, False),
                ("upper_open", None, 128, 160, 160, False),
            ],
        ),

        # Both sectors have equal heights.
        (
            (20, 0, 128),
            [
                ("lower_down", None, 0, 0, 0, False),
                ("upper_flush", None, 128, 128, 128, False),
            ],
        ),
    ],
)
def test_wall_parts_clip_boundaries(
    renderer_con, back, expected
):
    actual = run_wall_parts(
        renderer_con,
        back=back,
    )

    assert actual == expected


@pytest.mark.parametrize(
    "ceilings, keep_upper",
    [
        (("F_SKY1", "F_SKY1"), False),
        (("F_SKY1", "CEIL1_1"), True),
        (("CEIL1_1", "F_SKY1"), True),
        (("F_SKY1", None), True),
    ],
)
def test_wall_parts_sky(
    renderer_con, ceilings, keep_upper
):
    actual = run_wall_parts(
        renderer_con,
        ceilings=ceilings,
    )

    expected = [
        ("lower", "LOWER", 0, 32, 32, False)
    ]

    if keep_upper:
        expected.append(
            ("upper", "UPPER", 96, 128, 96, True)
        )

    assert actual == expected


@pytest.mark.parametrize(
    "flags, mid_tex, expected",
    [
        (
            0, "GRATE",
            [("midmask", "GRATE", 0, 128, 96, False)],
        ),
        (
            16, "GRATE",
            [("midmask", "GRATE", 0, 128, 32, True)],
        ),

        # Missing middle texture.
        (0, "-", []),
        (0, None, []),
    ],
)
def test_wall_parts_midmask(
    renderer_con, flags, mid_tex, expected
):
    actual = run_wall_parts(
        renderer_con,
        flags=flags,
        mid_tex=mid_tex,
    )

    masked = [
        row for row in actual
        if row[0] == "midmask"
    ]

    assert masked == expected


def test_wall_parts_closed_door(renderer_con):
    actual = run_wall_parts(
        renderer_con,
        back=(20, 32, 32),
    )

    assert actual == [
        ("lower", "LOWER", 0, 32, 32, False),
        ("upper", "UPPER", 32, 128, 32, True),
    ] 



def test_wall_parts_renderer_pipeline(
    renderer_heights_con,
):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "wall_parts",
        """
        SELECT
            seg_id, part, tex,
            z_bot, z_top,
            v_anchor_base,
            v_anchor_add_tex_h
        FROM wall_parts
        WHERE seg_id = 100
        ORDER BY part
        """
    )

    params = (
        1, 42, 2,
        4.0, -4.0, 41.0, 0.0,
    )

    assert con.execute(sql, params).fetchall() == [
        (
            100, "lower", "STEP1",
            0, 32, 32, False,
        ),
        (
            100, "upper", "STARTAN3",
            96, 128, 96, True,
        ),
    ]
