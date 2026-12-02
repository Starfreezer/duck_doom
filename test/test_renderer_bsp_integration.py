# Test BSP functionality with actual data.

import pytest

from test_renderer_inputs import load_renderer_stage
from test_renderer_bsp import reference_box_visible


@pytest.fixture
def e1m1_bsp(con):
    map_id, = con.execute(
        """
        SELECT map_id
        FROM maps
        WHERE name = 'E1M1'
        """
    ).fetchone()

    player = con.execute(
        """
        SELECT id, spawn_x, spawn_y, spawn_angle
        FROM things
        WHERE map_id = ? AND type = 1
        ORDER BY id
        LIMIT 1
        """,
        (map_id,),
    ).fetchone()

    assert player is not None

    node_rows = con.execute(
        """
        SELECT id, x, y, dx, dy
        FROM nodes
        WHERE map_id = ?
        """,
        (map_id,),
    ).fetchall()

    child_rows = con.execute(
        """
        SELECT node_id, side, child_kind,
               child_node_id, child_ssector_id,
               bbox_left, bbox_right,
               bbox_bottom, bbox_top
        FROM node_children
        WHERE map_id = ?
        """,
        (map_id,),
    ).fetchall()

    nodes = {
        node_id: (x, y, dx, dy)
        for node_id, x, y, dx, dy in node_rows
    }

    children = {
        (node_id, side): (
            kind,
            child_node,
            child_ssector,
            (left, right, bottom, top),
        )
        for (
            node_id, side, kind,
            child_node, child_ssector,
            left, right, bottom, top
        ) in child_rows
    }

    assert nodes
    assert children
    return map_id, player, nodes, children



def reference_bsp_order(
    nodes, children, pose, prune=True
):
    """Walk the BSP tree recursively, front child first."""

    px, py, pz, angel  = pose

    root_id = max(nodes)
    result = []

    def visit(node_id):
        x, y, dx, dy = nodes[node_id]

        # Determine which side contains the camera.
        cross = (px - x) * dy - (py - y) * dx

        if cross > 0:
            front, back = "R", "L"
        else:
            front, back = "L", "R"

        for side in (front, back):
            kind, child_node, child_ssector, bbox = (
                children[(node_id, side)]
            )

            # Skip the entire branch if its box is culled.
            if prune and not reference_box_visible(bbox, pose):
                continue

            if kind == "NODE":
                visit(child_node)

            elif kind == "SSECTOR":
                result.append(child_ssector)

            else:
                raise ValueError(f"Unknown child kind: {kind}")

    visit(root_id)

    return result


def test_e1m1_bsp_reference_complete(con, e1m1_bsp):
    map_id, player, nodes, children = e1m1_bsp

    player_id, x, y, angle = player

    pose = (x, y, 41.0, angle)

    actual = reference_bsp_order(
        nodes, children, pose, prune=False
    )

    expected = {
        ssector_id
        for (ssector_id,) in con.execute(
            """
            SELECT id
            FROM ssectors
            WHERE map_id = ?
            """,
            (map_id,),
        ).fetchall()
    }

    assert len(actual) == len(expected)
    assert set(actual) == expected



@pytest.mark.parametrize(
    "angle_offset",
    [0, 45, 90, 135, 180, 225, 270, 315],
)

# Change players spawn angle and check if the traversal order is correct
def test_e1m1_bsp_renderer(
    con, e1m1_bsp, angle_offset
):
    map_id, player, nodes, children = e1m1_bsp

    player_id, x, y, spawn_angle = player

    angle = (spawn_angle + angle_offset) % 360

    pose = (x, y, 41.0, angle)

    params = (map_id, player_id, 2, *pose)

    # First compare the individual bounding box decisions.
    visibility_sql = load_renderer_stage(
        "visible_children",
        """
        SELECT node_id, side, keep
        FROM visible_children
        """
    )

    actual_visibility = {
        (node_id, side): keep
        for node_id, side, keep in con.execute(
            visibility_sql, params
        ).fetchall()
    }

    expected_visibility = {
        key: reference_box_visible(child[3], pose)
        for key, child in children.items()
    }

    assert actual_visibility == expected_visibility

    # Then compare the complete pruned BSP traversal.
    order_sql = load_renderer_stage(
        "bsp_order",
        """
        SELECT ssector_id, bsp_seq
        FROM bsp_order
        ORDER BY bsp_seq
        """
    )

    actual_order = con.execute(
        order_sql, params
    ).fetchall()

    reference_order = reference_bsp_order(
        nodes, children, pose
    )

    assert reference_order

    expected_order = [
        (ssector_id, seq)
        for seq, ssector_id in enumerate(
            reference_order, start=1
        )
    ]

    assert actual_order == expected_order


def reference_containing_subsector(
    nodes, children, x, y
):
    node_id = max(nodes)

    while True:
        nx, ny, dx, dy = nodes[node_id]

        cross = (x - nx) * dy - (y - ny) * dx

        side = "R" if cross > 0 else "L"

        kind, child_node, child_ssector, _ = (
            children[(node_id, side)]
        )

        if kind == "SSECTOR":
            return child_ssector

        assert kind == "NODE"

        node_id = child_node



@pytest.mark.parametrize(
    "angle_offset",
    [0, 45, 90, 135, 180, 225, 270, 315],
)
def test_e1m1_player_sector(
    con, e1m1_bsp, angle_offset
):
    map_id, player, nodes, children = e1m1_bsp

    player_id, x, y, spawn_angle = player

    # Find the containing subsector independently.
    ssector_id = reference_containing_subsector(
        nodes, children, x, y
    )

    # Resolve its sector using the raw map tables.
    expected = con.execute(
        """
        SELECT sd.sector_id
        FROM ssectors ss

        JOIN segs sg
          ON sg.map_id = ss.map_id
         AND sg.id = ss.first_seg_id

        JOIN linedefs ld
          ON ld.map_id = sg.map_id
         AND ld.id = sg.linedef_id

        JOIN sidedefs sd
          ON sd.map_id = ld.map_id
         AND sd.id = CASE
             WHEN sg.direction = 0
             THEN ld.right_sd_id
             ELSE ld.left_sd_id
         END

        WHERE ss.map_id = ?
          AND ss.id = ?
        """,
        (map_id, ssector_id),
    ).fetchall()

    assert len(expected) == 1

    sql = load_renderer_stage(
        "player_sector",
        "SELECT id FROM player_sector"
    )

    angle = (spawn_angle + angle_offset) % 360

    params = (
        map_id, player_id, 2,
        x, y, 41.0, angle,
    )

    actual = con.execute(sql, params).fetchall()

    assert actual == expected
