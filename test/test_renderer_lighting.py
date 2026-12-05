import pytest

from pathlib import Path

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
    "sector_light, bias, extra, depth, invuln, expected",
    [
        # Ordinary lighting.
        (160,  0,  0, 160.0, False, 12),

        # Horizontal wall: darker.
        (160, -1,  0, 160.0, False, 16),

        # Vertical wall: brighter.
        (160,  1,  0, 160.0, False, 8),

        # Weapon flash.
        (160,  0,  2, 160.0, False, 4),

        # Nearer wall.
        (160,  0,  0,  40.0, False, 0),

        # More distant wall.
        (160,  0,  0, 320.0, False, 16),

        # Light amplification.
        (160,  0, 16, 160.0, False, 0),

        # Clamp to darkest normal colormap.
        (0,    0,  0, 160.0, False, 31),

        # Invulnerability overrides everything.
        (0,   -1,  0, 320.0, True, 32),
    ],
)
def test_clamped_spans_lighting(
    renderer_con,
    sector_light,
    bias,
    extra,
    depth,
    invuln,
    expected,
):

    renderer_con.execute(
    Path("../sql/renderer_helpers.sql").read_text(
        encoding="utf-8"
    )
)
    setup = """
    WITH clamped_spans AS (
        SELECT
            100 AS seg_id,
            'upper' AS part,
            ?::INTEGER AS f_light,
            ?::DOUBLE AS depth_x
    ),
    seg_light_bias AS (
        SELECT
            100 AS seg_id,
            ?::INTEGER AS light_bias
    ),
    weapon_runtime AS (
        SELECT
            ?::INTEGER AS extra_light,
            ?::BOOLEAN AS invuln
    ),
    render_settings AS (
        SELECT 32 AS light_index_invuln
    )
    """

    sql = load_stage_section(
        "clamped_spans",
        "clamped_spans_lit",
        setup,
        """
        SELECT light_index, stable_id
        FROM clamped_spans_lit
        """
    )

    actual = renderer_con.execute(
        sql,
        (sector_light, depth, bias, extra, invuln),
    ).fetchall()

    assert actual == [(expected, 801)]



def test_clamped_spans_stable_ids(renderer_con):
    renderer_con.execute(
    Path("../sql/renderer_helpers.sql").read_text(
        encoding="utf-8"
    )
)
    setup = """
    WITH clamped_spans (
        seg_id, part, f_light, depth_x
    ) AS (
        VALUES
            (100, 'solid',       160, 160.0::DOUBLE),
            (100, 'upper',       160, 160.0::DOUBLE),
            (100, 'lower',       160, 160.0::DOUBLE),
            (100, 'lower_down',  160, 160.0::DOUBLE),
            (100, 'midmask',     160, 160.0::DOUBLE),
            (101, 'solid',       160, 160.0::DOUBLE)
    ),
    seg_light_bias (seg_id, light_bias) AS (
        VALUES (100, 0), (101, 0)
    ),
    weapon_runtime AS (
        SELECT
            0 AS extra_light,
            FALSE AS invuln
    ),
    render_settings AS (
        SELECT 32 AS light_index_invuln
    )
    """

    sql = load_stage_section(
        "clamped_spans",
        "clamped_spans_lit",
        setup,
        """
        SELECT seg_id, part, stable_id
        FROM clamped_spans_lit
        ORDER BY stable_id
        """
    )

    assert renderer_con.execute(sql).fetchall() == [
        (100, "solid", 800),
        (100, "upper", 801),
        (100, "lower", 802),
        (100, "lower_down", 803),
        (100, "midmask", 807),
        (101, "solid", 808),
    ]
