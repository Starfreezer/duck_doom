import pytest 


@pytest.mark.parametrize("column", [
    "right_sd_id",
    "left_sd_id",
])
def test_linedef_sidedef_references(con, column):
    invalid = con.execute(
        f"""
        SELECT ld.map_id, ld.id, ld.{column}
        FROM linedefs ld
        LEFT JOIN sidedefs sd
            ON sd.map_id = ld.map_id
           AND sd.id = ld.{column}
        WHERE ld.{column} != -1
          AND sd.id IS NULL
        """
    ).fetchall()

    assert invalid == []


def test_node_child_count(con):
    invalid = con.execute(
        """
        SELECT n.map_id, n.id
        FROM nodes n
        LEFT JOIN node_children nc
            ON nc.map_id = n.map_id
           AND nc.node_id = n.id
        GROUP BY n.map_id, n.id
        HAVING COUNT(nc.side) != 2
            OR COUNT(*) FILTER (WHERE nc.side = 'R') != 1
            OR COUNT(*) FILTER (WHERE nc.side = 'L') != 1
        """
    ).fetchall()

    assert invalid == []


def test_node_child_parent_reference(con):
    invalid = con.execute(
        """
        SELECT nc.map_id, nc.node_id, nc.side
        FROM node_children nc
        LEFT JOIN nodes n
            ON n.map_id = nc.map_id
           AND n.id = nc.node_id
        WHERE n.id IS NULL
        """
    ).fetchall()

    assert invalid == []

def test_node_child_references(con):
    invalid = con.execute(
        """
        SELECT nc.*
        FROM node_children nc

        LEFT JOIN nodes n
            ON n.map_id = nc.map_id
           AND n.id = nc.child_node_id

        LEFT JOIN ssectors ss
            ON ss.map_id = nc.map_id
           AND ss.id = nc.child_ssector_id

        WHERE
            (
                nc.child_kind = 'NODE'
                AND (
                    n.id IS NULL
                    OR nc.child_ssector_id IS NOT NULL
                )
            )
            OR
            (
                nc.child_kind = 'SSECTOR'
                AND (
                    ss.id IS NULL
                    OR nc.child_node_id IS NOT NULL
                )
            )
        """
    ).fetchall()

    assert invalid == [] 


def test_seg_subsector_membership(con):
    invalid = con.execute(
        """
        SELECT s.map_id, s.id, COUNT(ss.id)
        FROM segs s
        LEFT JOIN ssectors ss
            ON ss.map_id = s.map_id
           AND s.id >= ss.first_seg_id
           AND s.id < ss.first_seg_id + ss.seg_count
        GROUP BY s.map_id, s.id
        HAVING COUNT(ss.id) != 1
        """
    ).fetchall()

    assert invalid == []

def test_subsector_seg_count(con):
    invalid = con.execute(
        """
        SELECT ss.map_id, ss.id,
               ss.seg_count, COUNT(s.id)
        FROM ssectors ss
        LEFT JOIN segs s
            ON s.map_id = ss.map_id
           AND s.id >= ss.first_seg_id
           AND s.id < ss.first_seg_id + ss.seg_count
        GROUP BY ss.map_id, ss.id, ss.seg_count
        HAVING COUNT(s.id) != ss.seg_count
            OR ss.seg_count <= 0
        """
    ).fetchall()

    assert invalid == []

@pytest.mark.parametrize("column", [
    "upper_tex",
    "mid_tex",
    "lower_tex",
])
def test_wall_texture_references(con, column):
    invalid = con.execute(
        f"""
        SELECT sd.map_id, sd.id, sd.{column}
        FROM sidedefs sd
        WHERE sd.{column} != '-'
          AND NOT EXISTS (
              SELECT 1
              FROM wall_texture_columns wt
              WHERE wt.name = sd.{column}
          )
        """
    ).fetchall()

    assert invalid == []

@pytest.mark.parametrize("column", [
    "floor_tex",
    "ceil_tex",
    "spawn_floor_tex",
])
def test_flat_texture_references(con, column):
    invalid = con.execute(
        f"""
        SELECT s.map_id, s.id, s.{column}
        FROM sectors s
        WHERE NOT EXISTS (
            SELECT 1
            FROM flat_texture_rows ft
            WHERE ft.name = s.{column}
        )
        """
    ).fetchall()

    assert invalid == []














@pytest.mark.parametrize("child,column,parent", [
    ("sidedefs", "sector_id", "sectors"),
    ("linedefs", "v1_id", "vertexes"),
    ("linedefs", "v2_id", "vertexes"),
    ("segs", "v1_id", "vertexes"),
    ("segs", "v2_id", "vertexes"),
    ("segs", "linedef_id", "linedefs"),
    ("ssectors", "first_seg_id", "segs"),
])
def test_geometry_references(con, child, column, parent):
    invalid = con.execute(
        f"""
        SELECT c.map_id, c.id, c.{column}
        FROM {child} c
        LEFT JOIN {parent} p
            ON p.map_id = c.map_id
           AND p.id = c.{column}
        WHERE p.id IS NULL
        """
    ).fetchall()

    assert invalid == []


@pytest.mark.parametrize("table", [
    "vertexes",
    "sectors",
    "sidedefs",
    "linedefs",
    "things",
    "segs",
    "ssectors",
    "nodes",
    "node_children",
    "reject_lumps",
    "blockmaps",
    "map_music",
    "render_segs",
    "render_things",
    "sector_sound_origins",
    "sector_adjacency",
    "linedef_geom",
    "node_path_steps",
])
def test_map_ownership(con, table):
    invalid = con.execute(
        f"""
        SELECT DISTINCT t.map_id
        FROM {table} t
        LEFT JOIN maps m
            ON m.map_id = t.map_id
        WHERE m.map_id IS NULL
        """
    ).fetchall()

    assert invalid == []
