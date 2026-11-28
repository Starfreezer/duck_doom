from pathlib import Path

import duckdb
import pytest


ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = ROOT / "sql" / "renderer.sql"


def load_renderer_stage(stage, projection):
    """Extract a renderer CTE prefix and append a test projection."""
    body = RENDERER_PATH.read_text(encoding="utf-8")
    marker = f"-- @test-cut: {stage}"

    assert body.count(marker) == 1, (
        f"Expected exactly one renderer marker: {marker}"
    )

    cut = body.index(marker)

    return body[:cut] + "\n" + projection


@pytest.fixture
def renderer_con():
    connection = duckdb.connect(":memory:")

    try:
        yield connection
    finally:
        connection.close()



@pytest.mark.parametrize(
    "skill, expected_bit",
    [
        (0, 1),
        (1, 1),
        (2, 2),
        (3, 4),
        (4, 4),
    ],
)
def test_render_context(renderer_con, skill, expected_bit):
    sql = load_renderer_stage(
        "inputs",
        "SELECT * FROM render_context;"
    )

    params = (
        1, 42, skill,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_con.execute(sql, params).fetchall()

    assert rows == [(1, 42, skill, expected_bit)]






def test_renderer_parameter_changes(renderer_con):
    sql = load_renderer_stage(
        "inputs",
        """
        SELECT *
        FROM render_context
        CROSS JOIN pos;
        """
    )

    first = renderer_con.execute(
        sql,
        (1, 42, 2, 100.5, -200.25, 41.0, 90.0)
    ).fetchall()

    second = renderer_con.execute(
        sql,
        (2, 73, 4, -50.25, 300.5, 65.0, 270.0)
    ).fetchall()

    assert first == [
        (1, 42, 2, 2, 100.5, -200.25, 41.0, 90.0)
    ]

    assert second == [
        (2, 73, 4, 4, -50.25, 300.5, 65.0, 270.0)
    ]
