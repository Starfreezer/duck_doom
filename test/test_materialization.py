import math
import pytest 



@pytest.fixture
def expected_render_things(con, expected_render_segs):
    roots = dict(con.execute(
        """
        SELECT map_id, MAX(id)
        FROM nodes
        GROUP BY map_id
        """
    ).fetchall())

    nodes = {
        (map_id, idx): (x, y, dx, dy)
        for map_id, idx, x, y, dx, dy in con.execute(
            "SELECT map_id, id, x, y, dx, dy FROM nodes"
        ).fetchall()
    }

    node_children = {
        (map_id, node_id, side): (
            child_kind, child_node_id, child_ssector_id
        )
        for map_id, node_id, side,
            child_kind, child_node_id, child_ssector_id
        in con.execute(
            """
            SELECT map_id, node_id, side,
                   child_kind, child_node_id, child_ssector_id
            FROM node_children
            """
        ).fetchall()
    }

    thing_sprite_defs = {
        thing_type: tuple(values)
        for thing_type, *values in con.execute(
            """
            SELECT thing_type, sprite, frame,
                   fullbright, spawn_ceiling, thing_height
            FROM thing_sprite_defs
            """
        ).fetchall()
    }

    # Determine the sector of each subsector.
    ssector_sectors = {}

    for row in expected_render_segs:
        map_id = row[0]
        ssector_id = row[2]
        fsec = row[11]

        ssector_sectors.setdefault(
            (map_id, ssector_id), fsec
        )

    things = con.execute(
        """
        SELECT map_id, id, x, y, type
        FROM things
        ORDER BY map_id, id
        """
    ).fetchall()

    expected = []

    for map_id, thing_id, tx, ty, typ in things:

        if typ not in thing_sprite_defs:
            continue

        ssector_id = locate_ssector(
            map_id, tx, ty,
            roots, nodes, node_children
        )

        sector_id = ssector_sectors[(map_id, ssector_id)]

        sprite, frame, fullbright, spawn_ceiling, thing_height = (
            thing_sprite_defs[typ]
        )

        expected.append((
            map_id,
            thing_id,
            sector_id,
            sector_id,
            sprite,
            frame,
            fullbright,
            spawn_ceiling,
            thing_height,
        ))

    return expected 

@pytest.fixture
def expected_render_segs(con):
    vertexes = {
        (map_id, idx): (x, y)
        for map_id, idx, x, y in con.execute(
            "SELECT map_id, id, x, y FROM vertexes"
        ).fetchall()
    }

    linedefs = {
        (map_id, idx): (right_sd, left_sd, flags)
        for map_id, idx, right_sd, left_sd, flags
        in con.execute(
            """
            SELECT map_id, id, right_sd_id, left_sd_id, flags
            FROM linedefs
            """
        ).fetchall()
    }

    sidedefs = {
        (map_id, idx): tuple(values)
        for map_id, idx, *values in con.execute(
            """
            SELECT map_id, id, sector_id,
                   x_offset, y_offset,
                   upper_tex, mid_tex, lower_tex
            FROM sidedefs
            """
        ).fetchall()
    }

    sectors = {
        (map_id, idx): tuple(values)
        for map_id, idx, *values in con.execute(
            """
            SELECT map_id, id, floor_height,
                   ceil_height, ceil_tex, light_level
            FROM sectors
            """
        ).fetchall()
    }

    ssectors = {}

    for map_id, idx, first, cnt in con.execute(
        """
        SELECT map_id, id, first_seg_id, seg_count
        FROM ssectors
        """
    ).fetchall():

        for seg_id in range(first, first + cnt):
            key = (map_id, seg_id)

            assert key not in ssectors

            ssectors[key] = idx

    segs = con.execute(
        """
        SELECT map_id, id, v1_id, v2_id,
               direction, linedef_id, offs
        FROM segs
        ORDER BY map_id, id
        """
    ).fetchall()

    expected = []

    for map_id, seg_id, v1, v2, direction, ld, offs in segs:

        x1, y1 = vertexes[(map_id, v1)]
        x2, y2 = vertexes[(map_id, v2)]

        ssector_id = ssectors[(map_id, seg_id)]

        right_sd, left_sd, flags = linedefs[(map_id, ld)]

        # Determine front and back sidedefs
        if direction == 0:
            front_sd = right_sd
            back_sd = left_sd
        else:
            front_sd = left_sd
            back_sd = right_sd

        # Calculate texture coordinates
        length = math.hypot(x2 - x1, y2 - y1)

        if direction == 0:
            seg_u1 = offs
            seg_u2 = offs + length
        else:
            seg_u1 = offs + length
            seg_u2 = offs

        # Front sidedef and sector
        fsec, x_offset, y_offset, upper_tex, mid_tex, lower_tex = (
            sidedefs[(map_id, front_sd)]
        )

        f_floor, f_ceil, f_ceil_tex, f_light = (
            sectors[(map_id, fsec)]
        )

        # Back sector, if present
        if back_sd == -1:
            bsec = None
            b_floor = None
            b_ceil = None
            b_ceil_tex = None
            b_light = None
        else:
            bsec = sidedefs[(map_id, back_sd)][0]

            b_floor, b_ceil, b_ceil_tex, b_light = (
                sectors[(map_id, bsec)]
            )

        # Directional lighting bias
        if y1 == y2:
            light_bias = -1
        elif x1 == x2:
            light_bias = 1
        else:
            light_bias = 0

        expected.append((
            map_id,
            seg_id,
            ssector_id,
            direction,
            ld,
            x1,
            y1,
            x2,
            y2,
            seg_u1,
            seg_u2,
            fsec,
            bsec,
            x_offset,
            y_offset,
            upper_tex,
            mid_tex,
            lower_tex,
            flags,
            f_floor,
            f_ceil,
            f_ceil_tex,
            f_light,
            b_floor,
            b_ceil,
            b_ceil_tex,
            b_light,
            light_bias,
        ))

    return expected

def test_render_seg_count(con):
    expected = con.execute(
        "SELECT COUNT(*) FROM segs"
    ).fetchone()[0]

    actual = con.execute(
        "SELECT COUNT(*) FROM render_segs"
    ).fetchone()[0]

    assert actual == expected





def test_render_seg_data(con, expected_render_segs):
    actual = con.execute(
        """
        SELECT
            map_id,
            seg_id,
            ssector_id,
            direction,
            linedef_id,
            x1,
            y1,
            x2,
            y2,
            seg_u1,
            seg_u2,
            fsec,
            bsec,
            x_offset,
            y_offset,
            upper_tex,
            mid_tex,
            lower_tex,
            flags,
            f_floor,
            f_ceil,
            f_ceil_tex,
            f_light,
            b_floor,
            b_ceil,
            b_ceil_tex,
            b_light,
            light_bias
        FROM render_segs
        ORDER BY map_id, seg_id
        """
    ).fetchall()

    assert len(actual) == len(expected_render_segs)

    for a, e in zip(actual, expected_render_segs):
        assert a[:9] == e[:9]

        assert a[9:11] == pytest.approx(
            e[9:11], rel=1e-9, abs=1e-9
        )

        assert a[11:] == e[11:]






def test_sector_sound_origins(con, expected_render_segs):
    boundary = {}

    for row in expected_render_segs:
        map_id = row[0]

        x1 = row[5]
        y1 = row[6]

        fsec = row[11]
        bsec = row[12]

        boundary.setdefault(
            (map_id, fsec), []
        ).append((x1, y1))

        if bsec is not None:
            boundary.setdefault(
                (map_id, bsec), []
            ).append((x1, y1))

    expected = []

    for (map_id, sector_id), points in boundary.items():

        x = sum(p[0] for p in points) / len(points)
        y = sum(p[1] for p in points) / len(points)

        expected.append((
            map_id, sector_id, x, y
        ))

    expected.sort()

    actual = con.execute(
        """
        SELECT map_id, sector_id, x, y
        FROM sector_sound_origins
        ORDER BY map_id, sector_id
        """
    ).fetchall()

    assert len(actual) == len(expected)

    for a, e in zip(actual, expected):
        assert a[:2] == e[:2]

        assert a[2:] == pytest.approx(
            e[2:], rel=1e-6, abs=1e-5
        )

def locate_ssector(map_id, tx, ty, roots, nodes, node_children):
    node_id = roots[map_id]

    visited = set()

    while True:
        assert node_id not in visited, "Cycle in BSP tree"
        visited.add(node_id)

        x, y, dx, dy = nodes[(map_id, node_id)]

        side = (
            "R" if (tx - x) * dy - (ty - y) * dx > 0
            else "L"
        )

        child_kind, child_node_id, child_ssector_id = (
            node_children[(map_id, node_id, side)]
        )

        if child_kind == "SSECTOR":
            return child_ssector_id

        assert child_kind == "NODE"

        node_id = child_node_id



def test_render_thing_count(con):
    expected = con.execute(
        """
        SELECT COUNT(*)
        FROM things t
        JOIN thing_sprite_defs d
            ON d.thing_type = t.type
        """
    ).fetchone()[0]

    actual = con.execute(
        "SELECT COUNT(*) FROM render_things"
    ).fetchone()[0]

    assert expected > 0
    assert actual == expected



def test_render_thing_data(con, expected_render_things):
    actual = con.execute(
        """
        SELECT
            map_id,
            thing_id,
            sector_id,
            spawn_sector_id,
            sprite,
            frame,
            fullbright,
            spawn_ceiling,
            thing_height
        FROM render_things
        ORDER BY map_id, thing_id
        """
    ).fetchall()

    assert actual == expected_render_things













def test_sector_adjacency_count(con):
    expected = con.execute(
        """
        SELECT COUNT(*) * 2
        FROM linedefs
        WHERE right_sd_id != -1
          AND left_sd_id != -1
        """
    ).fetchone()[0]

    actual = con.execute(
        "SELECT COUNT(*) FROM sector_adjacency"
    ).fetchone()[0]

    assert actual == expected


def test_sector_adjacency_data(con):
    sidedefs = {
        (map_id, idx): sector_id
        for map_id, idx, sector_id in con.execute(
            "SELECT map_id, id, sector_id FROM sidedefs"
        ).fetchall()
    }

    linedefs = con.execute(
        """
        SELECT map_id, id, right_sd_id, left_sd_id
        FROM linedefs
        """
    ).fetchall()

    expected = []

    for map_id, ld, right_sd, left_sd in linedefs:

        if right_sd == -1 or left_sd == -1:
            continue

        rsec = sidedefs[(map_id, right_sd)]
        lsec = sidedefs[(map_id, left_sd)]

        expected.append((map_id, ld, rsec, lsec))
        expected.append((map_id, ld, lsec, rsec))

    expected.sort()

    actual = con.execute(
        """
        SELECT map_id, linedef_id, sector_id, other_id
        FROM sector_adjacency
        ORDER BY map_id, linedef_id, sector_id, other_id
        """
    ).fetchall()

    assert actual == expected 



def test_linedef_geom_count(con):
    expected = con.execute(
        "SELECT COUNT(*) FROM linedefs"
    ).fetchone()[0]

    actual = con.execute(
        "SELECT COUNT(*) FROM linedef_geom"
    ).fetchone()[0]

    assert actual == expected



def test_linedef_geom_data(con):
    vertexes = {
        (map_id, idx): (x, y)
        for map_id, idx, x, y in con.execute(
            "SELECT map_id, id, x, y FROM vertexes"
        ).fetchall()
    }

    sidedefs = {
        (map_id, idx): sector_id
        for map_id, idx, sector_id in con.execute(
            "SELECT map_id, id, sector_id FROM sidedefs"
        ).fetchall()
    }

    linedefs = con.execute(
        """
        SELECT map_id, id, v1_id, v2_id,
               flags, special, right_sd_id, left_sd_id
        FROM linedefs
        ORDER BY map_id, id
        """
    ).fetchall()

    expected = []

    for (map_id, ld, v1, v2, flags, special,
         right_sd, left_sd) in linedefs:

        x1, y1 = vertexes[(map_id, v1)]
        x2, y2 = vertexes[(map_id, v2)]

        fsec = sidedefs.get((map_id, right_sd))
        bsec = sidedefs.get((map_id, left_sd))

        expected.append((
            map_id,
            ld,
            x1,
            y1,
            x2,
            y2,
            flags,
            special,
            right_sd,
            left_sd,
            fsec,
            bsec,
        ))

    actual = con.execute(
        """
        SELECT
            map_id,
            linedef_id,
            x1,
            y1,
            x2,
            y2,
            flags,
            special,
            right_sd_id,
            left_sd_id,
            fsec,
            bsec
        FROM linedef_geom
        ORDER BY map_id, linedef_id
        """
    ).fetchall()

    assert actual == expected
