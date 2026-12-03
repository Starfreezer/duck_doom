from pathlib import Path

import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con
from test_renderer_geometry import renderer_geometry_con
from test_renderer_heights import renderer_heights_con


ROOT = Path(__file__).resolve().parent

WIREFRAME_EX = (
    ROOT / "sql" / "debug" / "wireframe_ex.sql"
).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "eye_z, expected",
    [
        (
            40.0,
            (
                4.0, 164.0,
                44.0, 124.0,
                44.0, 124.0,
                64.0, 104.0,
            ),
        ),
        (
            50.0,
            (
                24.0, 184.0,
                54.0, 134.0,
                64.0, 144.0,
                74.0, 114.0,
            ),
        ),
    ],
)
def test_wireframe_projection(
    renderer_con, eye_z, expected
):
    sql = """
    WITH render_settings AS (
        SELECT
            84.0::DOUBLE AS cy,
            160.0::DOUBLE AS focal
    ),
    cam AS (
        SELECT ?::DOUBLE AS pz
    ),
    heights AS (
        SELECT
            1 AS seg_id,
            100.0::DOUBLE AS screen_x1,
            240.0::DOUBLE AS screen_x2,
            1.0 / 80.0 AS invx1,
            1.0 / 160.0 AS invx2,
            0 AS f_floor,
            80 AS f_ceil,
            20 AS b_floor,
            60 AS b_ceil
    )
    """ + WIREFRAME_EX

    rows = renderer_con.execute(
        sql, (eye_z,)
    ).fetchall()

    assert len(rows) == 1

    assert rows[0][:3] == (1, 100.0, 240.0)

    assert rows[0][3:] == pytest.approx(
        expected, abs=1e-9
    )



def test_wireframe_renderer_pipeline(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        WIREFRAME_EX,
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    rows = con.execute(sql, params).fetchall()

    matching = [
        row for row in rows
        if row[0] == 100
    ]

    assert len(matching) == 1

    row = matching[0]

    assert row[0] == 100

    assert row[1:] == pytest.approx(
        (
            80.0, 800 / 3,

            -2236.0, 3532 / 3,
            -2236.0, 3532 / 3,

            -4148 / 3, 324.0,
            -4148 / 3, 324.0,
        ),
        abs=1e-8,
    )



def test_wireframe_one_sided_wall(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        WIREFRAME_EX,
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    rows = con.execute(sql, params).fetchall()

    matching = [
        row for row in rows
        if row[0] == 200
    ]

    assert len(matching) == 1

    row = matching[0]

    # Front-sector coordinates exist.
    assert all(
        value is not None
        for value in row[3:7]
    )

    # No back sector exists.
    assert row[7:] == (
        None, None, None, None
    )



def test_wireframe_one_sided_wall(renderer_heights_con):
    con = renderer_heights_con

    sql = load_renderer_stage(
        "heights",
        WIREFRAME_EX,
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    rows = con.execute(sql, params).fetchall()

    matching = [
        row for row in rows
        if row[0] == 200
    ]

    assert len(matching) == 1

    row = matching[0]

    # Front-sector coordinates exist.
    assert all(
        value is not None
        for value in row[3:7]
    )

    # No back sector exists.
    assert row[7:] == (
        None, None, None, None
    )
