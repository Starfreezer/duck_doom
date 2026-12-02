import pytest
import math

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)
from test_renderer_bsp import renderer_bsp_tree_con


@pytest.fixture
def renderer_geometry_con(renderer_bsp_tree_con):
    con = renderer_bsp_tree_con

    con.executemany(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            direction, linedef_id,
            x1, y1, x2, y2,
            seg_u1, seg_u2
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            # Two opposite directions of the same line.
            (1, 100, 5, 0, 10,
             10, -1, 10, -8, 0.0, 7.0),

            (1, 101, 5, 1, 10,
             10, -8, 10, -1, 0.0, 7.0),

            # Segment in the northern subsector.
            (1, 200, 2, 0, 20,
             12, 8, 12, 0, 0.0, 8.0),

            # Segment in the western subsector.
            (1, 300, 8, 0, 30,
             -5, -8, -5, -1, 0.0, 7.0),

            # Camera lies on the supporting line.
            (1, 400, 5, 0, 40,
             5, -4, 8, -4, 0.0, 3.0),

            # Segment belonging to another map.
            (2, 500, 5, 0, 50,
             10, -1, 10, -8, 0.0, 7.0),
        ],
    )
    return con



@pytest.mark.parametrize(
    "pose, expected_ids",
    [
        # Facing east: western subsector is culled.
        (
            (4.0, -4.0, 41.0, 0.0),
            [100, 200],
        ),

        # Facing west: western subsector is retained.
        (
            (4.0, -4.0, 41.0, 180.0),
            [100, 200, 300],
        ),

        # Move across the directed segment.
        (
            (12.0, -4.0, 41.0, 0.0),
            [101],
        ),
    ],
)
def test_segs_with_verts(
    renderer_geometry_con, pose, expected_ids
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "segs_with_verts",
        """
        SELECT seg_id
        FROM segs_with_verts
        ORDER BY seg_id
        """
    )

    actual = con.execute(
        sql, (1, 42, 2, *pose)
    ).fetchall()

    expected = [
        (seg_id,)
        for seg_id in expected_ids
    ]

    assert actual == expected




def test_segs_with_verts_wide_coordinates(
    renderer_geometry_con
):
    con = renderer_geometry_con

    con.execute(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            direction, linedef_id,
            x1, y1, x2, y2,
            seg_u1, seg_u2
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            1, 600, 5, 0, 60,
            -32768, 10, 32767, 10,
            0.0, 65535.0,
        ),
    )

    sql = load_renderer_stage(
        "segs_with_verts",
        """
        SELECT seg_id, x1, y1, x2, y2,
               seg_u1, seg_u2
        FROM segs_with_verts
        WHERE seg_id = 600
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (600, -32768, 10, 32767, 10, 0.0, 65535.0)
    ]


@pytest.mark.parametrize(
    "pose, expected",
    [
        # Facing east.
        (
            (4.0, -4.0, 41.0, 0.0),
            (6.0, -3.0, 6.0, 4.0),
        ),

        # Facing north.
        (
            (4.0, -4.0, 41.0, 90.0),
            (3.0, 6.0, -4.0, 6.0),
        ),

        # Facing west.
        (
            (4.0, -4.0, 41.0, 180.0),
            (-6.0, 3.0, -6.0, -4.0),
        ),

        # Facing south.
        (
            (4.0, -4.0, 41.0, 270.0),
            (-3.0, -6.0, 4.0, -6.0),
        ),

        # Facing northeast.
        (
            (4.0, -4.0, 41.0, 45.0),
            (
                9 / math.sqrt(2),
                3 / math.sqrt(2),
                2 / math.sqrt(2),
                10 / math.sqrt(2),
            ),
        ),

        # Move the camera instead of rotating it.
        (
            (2.0, -6.0, 41.0, 0.0),
            (8.0, -5.0, 8.0, 2.0),
        ),
    ],
)
def test_viewspace(
    renderer_geometry_con, pose, expected
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "viewspace",
        """
        SELECT x1, y1, x2, y2
        FROM viewspace
        WHERE seg_id = 100
        """
    )

    actual = con.execute(
        sql, (1, 42, 2, *pose)
    ).fetchall()

    assert len(actual) == 1

    assert actual[0] == pytest.approx(
        expected, abs=1e-9
    )


def test_viewspace_preserves_length(
    renderer_geometry_con
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "viewspace",
        """
        SELECT x1, y1, x2, y2
        FROM viewspace
        WHERE seg_id = 100
        """
    )

    # Use a non-cardinal angle and fractional position.
    params = (1, 42, 2, 3.25, -5.75, 41.0, 33.0)

    rows = con.execute(sql, params).fetchall()

    assert len(rows) == 1

    x1, y1, x2, y2 = rows[0]

    length = math.hypot(x2 - x1, y2 - y1)

    assert length == pytest.approx(7.0, abs=1e-9)


def test_viewspace_preserves_metadata(
    renderer_geometry_con
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "viewspace",
        """
        SELECT seg_id, direction, linedef_id,
               map_id, seg_u1, seg_u2
        FROM viewspace
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 90.0)

    assert con.execute(sql, params).fetchall() == [
        (100, 0, 10, 1, 0.0, 7.0)
    ]

@pytest.mark.parametrize(
    "angle, expected",
    [
        (0.0, [(100,)]),
        (90.0, [(100,)]),
        (180.0, []),
        (270.0, [(100,)]),
    ],
)
def test_visible(
    renderer_geometry_con, angle, expected
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "visible",
        """
        SELECT seg_id
        FROM visible
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, angle)

    actual = con.execute(sql, params).fetchall()

    assert actual == expected



def test_visible_zero_depth(renderer_geometry_con):
    con = renderer_geometry_con

    con.executemany(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            direction, linedef_id,
            x1, y1, x2, y2,
            seg_u1, seg_u2
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 600, 5, 0, 60,
             4, 0, 10, 0, 0.0, 6.0),

            (1, 601, 5, 0, 61,
             0, -1, 4, -1, 0.0, 4.0),
        ],
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    # Confirm that both segments reached viewspace.
    view_sql = load_renderer_stage(
        "viewspace",
        """
        SELECT seg_id, x1, x2
        FROM viewspace
        WHERE seg_id IN (600, 601)
        ORDER BY seg_id
        """
    )

    assert con.execute(view_sql, params).fetchall() == [
        (600, 0.0, 6.0),
        (601, -4.0, 0.0),
    ]

    # Verify that only the correct segment survives.
    visible_sql = load_renderer_stage(
        "visible",
        """
        SELECT seg_id
        FROM visible
        WHERE seg_id IN (600, 601)
        ORDER BY seg_id
        """
    )

    assert con.execute(
        visible_sql, params
    ).fetchall() == [(600,)]



def test_visible_zero_depth(renderer_geometry_con):
    con = renderer_geometry_con

    con.executemany(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            direction, linedef_id,
            x1, y1, x2, y2,
            seg_u1, seg_u2
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (1, 600, 5, 0, 60,
             4, 0, 10, 0, 0.0, 6.0),

            (1, 601, 5, 0, 61,
             0, -1, 4, -1, 0.0, 4.0),
        ],
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    # Confirm that both segments reached viewspace.
    view_sql = load_renderer_stage(
        "viewspace",
        """
        SELECT seg_id, x1, x2
        FROM viewspace
        WHERE seg_id IN (600, 601)
        ORDER BY seg_id
        """
    )

    assert con.execute(view_sql, params).fetchall() == [
        (600, 0.0, 6.0),
        (601, -4.0, 0.0),
    ]

    # Verify that only the correct segment survives.
    visible_sql = load_renderer_stage(
        "visible",
        """
        SELECT seg_id
        FROM visible
        WHERE seg_id IN (600, 601)
        ORDER BY seg_id
        """
    )

    assert con.execute(
        visible_sql, params
    ).fetchall() == [(600,)]





def test_visible_preserves_segment(
    renderer_geometry_con
):
    con = renderer_geometry_con

    params = (1, 42, 2, 4.0, -4.0, 41.0, 90.0)

    view_sql = load_renderer_stage(
        "viewspace",
        "SELECT * FROM viewspace WHERE seg_id = 100"
    )

    visible_sql = load_renderer_stage(
        "visible",
        "SELECT * FROM visible WHERE seg_id = 100"
    )

    before = con.execute(
        view_sql, params
    ).fetchall()

    after = con.execute(
        visible_sql, params
    ).fetchall()

    assert len(before) == 1

    assert after == before


@pytest.mark.parametrize(
    "angle, expected",
    [
        (
            0.0,
            (6.0, -3.0, 6.0, 4.0, 0.0, 7.0),
        ),
        (
            90.0,
            (3.0, 6.0, 0.001, 6.0, 0.0, 7.0),
        ),
        (
            270.0,
            (0.001, -6.0, 4.0, -6.0, 0.0, 7.0),
        ),
    ],
)
def test_clipped(renderer_geometry_con, angle, expected):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "clipped",
        """
        SELECT cx1, cy1, cx2, cy2,
               seg_u1, seg_u2
        FROM clipped
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, angle)

    actual = con.execute(sql, params).fetchall()

    assert len(actual) == 1
    assert actual[0] == pytest.approx(
        expected, abs=1e-9
    )

def test_clipped_diagonal_segment(
    renderer_geometry_con
):
    con = renderer_geometry_con

    con.execute(
        """
        INSERT INTO render_segs (
            map_id, seg_id, ssector_id,
            direction, linedef_id,
            x1, y1, x2, y2,
            seg_u1, seg_u2
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            1, 600, 5, 0, 60,
            2, 0, 6, -3,
            0.0, 5.0,
        ),
    )

    sql = load_renderer_stage(
        "clipped",
        """
        SELECT cx1, cy1, cx2, cy2,
               seg_u1, seg_u2
        FROM clipped
        WHERE seg_id = 600
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    actual = con.execute(sql, params).fetchall()

    assert len(actual) == 1
    assert actual[0] == pytest.approx(
        (
            0.001, -2.49925,
            2.0, -1.0,
            0.0, 5.0,
        ),
        abs=1e-9,
    )


def test_clipped_near_plane_boundary(renderer_con):
    # Extract the production clipping CTE.
    prefix = load_renderer_stage("visible", "")
    full = load_renderer_stage("clipped", "")

    assert full.startswith(prefix)
    clipped_cte = full[len(prefix):]

    sql = """
    WITH render_settings AS (
        SELECT 0.001::DOUBLE AS near
    ),
    visible AS (
        SELECT
            seg_id,
            direction,
            linedef_id,
            map_id,
            seg_u1::DOUBLE AS seg_u1,
            seg_u2::DOUBLE AS seg_u2,
            x1::DOUBLE AS x1,
            y1::DOUBLE AS y1,
            x2::DOUBLE AS x2,
            y2::DOUBLE AS y2
        FROM (
            VALUES
                -- Parallel and entirely before the near plane.
                (1, 0, 10, 1, 0.0, 1.0,
                 0.0002, 2.0, 0.0002, 3.0),

                -- Both endpoints before the near plane.
                (2, 0, 20, 1, 0.0, 1.0,
                 0.0002, 2.0, 0.0006, 3.0),

                -- Exactly on the near plane.
                (3, 0, 30, 1, 0.0, 1.0,
                 0.001, 2.0, 0.001, 3.0),

                -- One endpoint has zero depth.
                (4, 0, 40, 1, 0.0, 1.0,
                 0.0, 2.0, 1.0, 3.0)
        ) AS v (
            seg_id, direction, linedef_id, map_id,
            seg_u1, seg_u2, x1, y1, x2, y2
        )
    )
    """ + clipped_cte + """
    SELECT
        seg_id, cx1, cy1, cx2, cy2,
        seg_u1, seg_u2
    FROM clipped
    ORDER BY seg_id
    """

    rows = renderer_con.execute(sql).fetchall()

    assert len(rows) == 2

    assert rows[0][0] == 3
    assert rows[0][1:] == pytest.approx(
        (0.001, 2.0, 0.001, 3.0, 0.0, 1.0),
        abs=1e-9,
    )

    assert rows[1][0] == 4
    assert rows[1][1:] == pytest.approx(
        (0.001, 2.001, 1.0, 3.0, 0.0, 1.0),
        abs=1e-9,
    )


@pytest.mark.parametrize(
    "pose, expected",
    [
        # Facing east.
        (
            (4.0, -4.0, 41.0, 0.0),
            (80.0, 800 / 3, 1 / 6, 1 / 6),
        ),

        # Facing north, second endpoint clipped.
        (
            (4.0, -4.0, 41.0, 90.0),
            (480.0, 960160.0, 1 / 3, 1000.0),
        ),

        # Facing south, first endpoint clipped.
        (
            (4.0, -4.0, 41.0, 270.0),
            (-959840.0, -80.0, 1000.0, 1 / 4),
        ),

        # Move further away from the wall.
        (
            (2.0, -4.0, 41.0, 0.0),
            (100.0, 240.0, 1 / 8, 1 / 8),
        ),
    ],
)
def test_projected(
    renderer_geometry_con, pose, expected
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "projected",
        """
        SELECT screen_x1, screen_x2,
               invx1, invx2
        FROM projected
        WHERE seg_id = 100
        """
    )

    actual = con.execute(
        sql, (1, 42, 2, *pose)
    ).fetchall()

    assert len(actual) == 1

    assert actual[0] == pytest.approx(
        expected, abs=1e-8, rel=1e-12
    )




@pytest.mark.parametrize(
    "pose, expected",
    [
        # Vertex 1 centered, vertex 2 at right edge.
        (
            (3.0, -1.0, 41.0, 0.0),
            (160.0, 320.0),
        ),

        # Vertex 1 at left edge, vertex 2 centered.
        (
            (3.0, -8.0, 41.0, 0.0),
            (0.0, 160.0),
        ),
    ],
)
def test_projected_fov_boundaries(
    renderer_geometry_con, pose, expected
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "projected",
        """
        SELECT screen_x1, screen_x2
        FROM projected
        WHERE seg_id = 100
        """
    )

    actual = con.execute(
        sql, (1, 42, 2, *pose)
    ).fetchall()

    assert len(actual) == 1
    assert actual[0] == pytest.approx(
        expected, abs=1e-9
    ) 




def test_projected_preserves_metadata(
    renderer_geometry_con
):
    con = renderer_geometry_con

    sql = load_renderer_stage(
        "projected",
        """
        SELECT
            seg_id, direction, linedef_id, map_id,
            cx1, cy1, cx2, cy2,
            seg_u1, seg_u2
        FROM projected
        WHERE seg_id = 100
        """
    )

    params = (1, 42, 2, 4.0, -4.0, 41.0, 0.0)

    assert con.execute(sql, params).fetchall() == [
        (
            100, 0, 10, 1,
            6.0, -3.0, 6.0, 4.0,
            0.0, 7.0,
        )
    ]


@pytest.mark.parametrize(
    "pose, keep",
    [
        # Entirely inside the screen.
        ((4.0, -4.0, 41.0, 0.0), True),

        # Entirely outside the right edge.
        ((4.0, -4.0, 41.0, 90.0), False),

        # Entirely outside the left edge.
        ((4.0, -4.0, 41.0, 270.0), False),

        # Spanning the entire screen.
        ((8.0, -4.0, 41.0, 0.0), True),

        # Crossing the left screen edge.
        ((6.0, -6.0, 41.0, 0.0), True),

        # Crossing the right screen edge.
        ((6.0, -2.0, 41.0, 0.0), True),
    ],
)
def test_on_screen(renderer_geometry_con, pose, keep):
    con = renderer_geometry_con

    params = (1, 42, 2, *pose)

    projected_sql = load_renderer_stage(
        "projected",
        """
        SELECT *
        FROM projected
        WHERE seg_id = 100
        """
    )

    on_screen_sql = load_renderer_stage(
        "on_screen",
        """
        SELECT *
        FROM on_screen
        WHERE seg_id = 100
        """
    )

    before = con.execute(
        projected_sql, params
    ).fetchall()

    after = con.execute(
        on_screen_sql, params
    ).fetchall()

    # Make sure the segment reached our filter.
    assert len(before) == 1

    assert after == (before if keep else [])


def test_on_screen_boundaries(renderer_con):
    # Extract the production on_screen CTE.
    prefix = load_renderer_stage("projected", "")
    full = load_renderer_stage("on_screen", "")

    assert full.startswith(prefix)
    on_screen_cte = full[len(prefix):]

    sql = """
    WITH render_settings AS (
        SELECT 320::INTEGER AS screen_w
    ),
    projected (
        seg_id, screen_x1, screen_x2
    ) AS (
        VALUES
            -- Touches the left edge.
            (1, -100.0, 0.0),

            -- Entirely outside the left edge.
            (2, -100.0, -0.001),

            -- Touches the right boundary from outside.
            (3, 320.0, 400.0),

            -- Partially inside the right edge.
            (4, 319.999, 400.0),

            -- Spans the entire screen.
            (5, -100.0, 400.0),

            -- Same span with reversed endpoints.
            (6, 400.0, -100.0),

            -- Both endpoints at the left boundary.
            (7, 0.0, 0.0),

            -- Both endpoints at the right boundary.
            (8, 320.0, 320.0)
    )
    """ + on_screen_cte + """
    SELECT seg_id
    FROM on_screen
    ORDER BY seg_id
    """

    rows = renderer_con.execute(sql).fetchall()

    assert rows == [
        (1,),
        (4,),
        (5,),
        (6,),
        (7,),
    ]
