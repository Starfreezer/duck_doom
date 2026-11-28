from pathlib import Path

import duckdb
import pytest


ROOT = Path(__file__).resolve().parent.parent
RENDERER_PATH = ROOT / "sql" / "renderer.sql"


@pytest.fixture
def renderer_state_con(renderer_con):
    schema_path = ROOT / "sql" / "schema.sql"

    renderer_con.execute(
        schema_path.read_text(encoding="utf-8")
    )

    return renderer_con 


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





# Player clock tests 
@pytest.mark.parametrize(
    "player_rows, expected_t",
    [
        pytest.param(
            [],
            0,
            id="empty-player-state",
        ),
        pytest.param(
            [(1, 42, 350)],
            350,
            id="matching-player",
        ),
        pytest.param(
            [(1, 73, 700), (2, 42, 1050)],
            0,
            id="no-matching-player",
        ),
        pytest.param(
            [(1, 42, 350), (1, 73, 700), (2, 42, 1050)],
            350,
            id="ignore-other-players-and-maps",
        ),
    ],
)
def test_frame_clock(renderer_state_con, player_rows, expected_t):
    if player_rows:
        renderer_state_con.executemany(
            """
            INSERT INTO player_state
                (map_id, player_thing_id, level_tics)
            VALUES (?, ?, ?)
            """,
            player_rows,
        )

    sql = load_renderer_stage(
        "frame_clock",
        "SELECT t FROM frame_clock;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    rows = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert rows == [(expected_t,)]



def test_frame_clock_updates(renderer_state_con):
    renderer_state_con.execute(
        """
        INSERT INTO player_state
            (map_id, player_thing_id, level_tics)
        VALUES (?, ?, ?)
        """,
        (1, 42, 350),
    )

    sql = load_renderer_stage(
        "frame_clock",
        "SELECT t FROM frame_clock;"
    )

    params = (
        1, 42, 2,
        100.5, -200.25, 41.0, 90.0
    )

    first = renderer_state_con.execute(
        sql, params
    ).fetchall()

    renderer_state_con.execute(
        """
        UPDATE player_state
        SET level_tics = level_tics + 1
        WHERE map_id = ?
          AND player_thing_id = ?
        """,
        (1, 42),
    )

    second = renderer_state_con.execute(
        sql, params
    ).fetchall()

    assert first == [(350,)]
    assert second == [(351,)]
