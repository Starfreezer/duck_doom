import math
import pytest

from test_renderer_inputs import (
    renderer_con,
    renderer_state_con,
    load_renderer_stage,
)

def reference_box_visible(bbox, pose):
    """Check all four corners against the three view boundaries."""

    left, right, bottom, top = bbox
    px, py, pz, angle = pose

    if left <= px <= right and bottom <= py <= top:
        return True

    rad = math.radians(angle)
    tan_half_fov = math.tan(math.pi / 4)

    corners = [
        (left, bottom),
        (left, top),
        (right, bottom),
        (right, top),
    ]

    left_values = []
    right_values = []
    near_values = []

    for x, y in corners:
        dx = x - px
        dy = y - py

        # Rotate the point into camera-relative coordinates.
        vx = dx * math.cos(rad) + dy * math.sin(rad)
        vy = -dx * math.sin(rad) + dy * math.cos(rad)

        left_values.append(vy - vx * tan_half_fov)
        right_values.append(-vy - vx * tan_half_fov)
        near_values.append(0.001 - vx)

    return (
        min(left_values) <= 0.5
        and min(right_values) <= 0.5
        and min(near_values) <= 0.5
    )


# Use boxes ahead, behind, outside the FOV, intersecting its
# boundaries and containing the camera. Compare the optimized
# SQL calculation against a simpler four-corner reference.

TEST_BOXES = [
    # node_id, side, (left, right, bottom, top)

    (0, "R", (10, 20, -3, 3)),       # Ahead
    (0, "L", (-20, -10, -3, 3)),     # Behind

    (1, "R", (10, 20, 30, 40)),      # Outside left
    (1, "L", (10, 20, -40, -30)),    # Outside right

    (2, "R", (10, 20, 15, 25)),      # Intersects FOV
    (2, "L", (10, 20, -30, 30)),     # Spans the entire FOV

    (3, "R", (-5, 5, -5, 5)),        # Contains camera
    (3, "L", (10, 20, 20, 30)),      # Touches FOV boundary

    (4, "R", (0, 0, 0, 0)),          # Near-plane edge case
]

@pytest.fixture
def renderer_bsp_con(renderer_state_con):
    con = renderer_state_con

    rows = []

    for node_id, side, bbox in TEST_BOXES:
        left, right, bottom, top = bbox

        rows.append(
            (1, node_id, side, "SSECTOR", node_id,
             left, right, bottom, top)
        )

    # Add a child belonging to another map.
    rows.append(
        (2, 0, "R", "SSECTOR", 0, 10, 20, -3, 3)
    )

    con.executemany(
        """
        INSERT INTO node_children (
            map_id, node_id, side,
            child_kind, child_ssector_id,
            bbox_left, bbox_right,
            bbox_bottom, bbox_top
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )

    return con 


def test_visible_children_known_boxes(renderer_bsp_con):
    con = renderer_bsp_con

    sql = load_renderer_stage(
        "visible_children",
        """
        SELECT map_id, node_id, side, keep
        FROM visible_children
        ORDER BY node_id, side;
        """
    )

    params = (1, 42, 2, 0.0, 0.0, 41.0, 0.0)

    rows = con.execute(sql, params).fetchall()

    assert rows == [
        (1, 0, "L", False),
        (1, 0, "R", True),
        (1, 1, "L", False),
        (1, 1, "R", False),
        (1, 2, "L", True),
        (1, 2, "R", True),
        (1, 3, "L", True),
        (1, 3, "R", True),
        (1, 4, "R", True),
    ]


@pytest.mark.parametrize(
    "pose",
    [
        (0.0, 0.0, 41.0, 0.0),
        (0.0, 0.0, 41.0, 90.0),
        (0.0, 0.0, 41.0, 180.0),
        (0.0, 0.0, 41.0, 270.0),

        # Non-cardinal camera angle.
        (0.0, 0.0, 41.0, 33.0),

        # Translated and rotated camera.
        (12.5, -7.25, 65.0, 135.0),

        # Check the conservative clipping margin.
        (0.25, 0.0, 41.0, 0.0),
        (0.75, 0.0, 41.0, 0.0),
    ],
)
def test_visible_children_reference(
    renderer_bsp_con,
    pose,
):
    con = renderer_bsp_con

    sql = load_renderer_stage(
        "visible_children",
        """
        SELECT map_id, node_id, side, keep
        FROM visible_children
        ORDER BY node_id, side;
        """
    )

    params = (1, 42, 2, *pose)

    actual = con.execute(sql, params).fetchall()

    expected = sorted(
        [
            (
                1,
                node_id,
                side,
                reference_box_visible(bbox, pose),
            )
            for node_id, side, bbox in TEST_BOXES
        ],
        key=lambda row: (row[1], row[2]),
    )

    assert actual == expected
