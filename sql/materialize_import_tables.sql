-- Refresh the DuckDB tables that replace CedarDB/PostgreSQL materialized views.
-- All MATERIALIZE VIEW of the CedarDB implementation was moved here 

BEGIN TRANSACTION;

-- sector_adjacency
-- Which sectors touch which, represented as a directed edge list both ways.
DELETE FROM sector_adjacency;

INSERT INTO sector_adjacency (
    map_id,
    linedef_id,
    sector_id,
    other_id
)
SELECT
    ld.map_id,
    ld.id AS linedef_id,
    r.sector_id,
    l.sector_id AS other_id
FROM linedefs ld
JOIN sidedefs r
  ON r.map_id = ld.map_id
 AND r.id = ld.right_sd_id
JOIN sidedefs l
  ON l.map_id = ld.map_id
 AND l.id = ld.left_sd_id

UNION ALL

SELECT
    ld.map_id,
    ld.id AS linedef_id,
    l.sector_id,
    r.sector_id AS other_id
FROM linedefs ld
JOIN sidedefs r
  ON r.map_id = ld.map_id
 AND r.id = ld.right_sd_id
JOIN sidedefs l
  ON l.map_id = ld.map_id
 AND l.id = ld.left_sd_id;

-- linedef_geom
-- Flatten linedef -> vertexes -> sidedefs -> sector ids once at import time.
DELETE FROM linedef_geom;

INSERT INTO linedef_geom (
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
)
SELECT
    ld.map_id,
    ld.id AS linedef_id,
    v1.x AS x1,
    v1.y AS y1,
    v2.x AS x2,
    v2.y AS y2,
    ld.flags,
    ld.special,
    ld.right_sd_id,
    ld.left_sd_id,
    rs.sector_id AS fsec,
    ls.sector_id AS bsec
FROM linedefs ld
JOIN vertexes v1
  ON v1.map_id = ld.map_id
 AND v1.id = ld.v1_id
JOIN vertexes v2
  ON v2.map_id = ld.map_id
 AND v2.id = ld.v2_id
LEFT JOIN sidedefs rs
  ON rs.map_id = ld.map_id
 AND rs.id = ld.right_sd_id
LEFT JOIN sidedefs ls
  ON ls.map_id = ld.map_id
 AND ls.id = ld.left_sd_id;

-- node_path_steps
-- One row per ancestor node on each subsector's path from the BSP root.
-- DuckDB LIST functions replace the PostgreSQL-style ARRAY concatenation.
DELETE FROM node_path_steps;

INSERT INTO node_path_steps (
    map_id,
    ssector_id,
    depth,
    node_id,
    side
)
WITH RECURSIVE walk AS (
    SELECT
        nc.map_id,
        nc.child_kind,
        nc.child_node_id,
        nc.child_ssector_id,
        1 AS depth,
        list_value(nc.node_id) AS nodes,
        list_value(CAST(nc.side AS VARCHAR)) AS sides
    FROM node_children nc
    JOIN (
        SELECT map_id, MAX(id) AS root
        FROM nodes
        GROUP BY map_id
    ) r
      ON r.map_id = nc.map_id
     AND r.root = nc.node_id

    UNION ALL

    SELECT
        nc.map_id,
        nc.child_kind,
        nc.child_node_id,
        nc.child_ssector_id,
        w.depth + 1,
        list_append(w.nodes, nc.node_id),
        list_append(w.sides, CAST(nc.side AS VARCHAR))
    FROM walk w
    JOIN node_children nc
      ON nc.map_id = w.map_id
     AND nc.node_id = w.child_node_id
    WHERE w.child_kind = 'NODE'
)
SELECT
    w.map_id,
    w.child_ssector_id AS ssector_id,
    g.d AS depth,
    list_extract(w.nodes, g.d) AS node_id,
    CAST(list_extract(w.sides, g.d) AS CHAR(1)) AS side
FROM walk w
CROSS JOIN LATERAL generate_series(1, w.depth) AS g(d)
WHERE w.child_kind = 'SSECTOR';

-- ui_hud_pixels
-- Status-bar/HUD patches only, so render-time UI work does not scan menu art.
DELETE FROM ui_hud_pixels;

INSERT INTO ui_hud_pixels (
    name,
    dx,
    dy,
    palette_index
)
SELECT
    name,
    dx,
    dy,
    palette_index
FROM ui_patch_pixels
WHERE name LIKE 'ST%';

-- ui_static_pixels
-- Pre-compose the static status-bar layers and cache normal-palette RGB.
DELETE FROM ui_static_pixels;

INSERT INTO ui_static_pixels (
    x,
    y,
    rgb,
    palette_index
)
WITH static_layers(name, layer, x, y) AS (
    VALUES
        (CAST('STBAR' AS VARCHAR),    0,   0, 168),
        (CAST('STTPRCNT' AS VARCHAR), 1,  90, 172),
        (CAST('STTPRCNT' AS VARCHAR), 1, 221, 172),
        (CAST('STARMS' AS VARCHAR),   1, 104, 168)
),
candidates AS (
    SELECT
        l.layer,
        l.x - p.left_offset + px.dx AS x,
        l.y - p.top_offset + px.dy AS y,
        px.palette_index,
        ROW_NUMBER() OVER (
            PARTITION BY
                l.x - p.left_offset + px.dx,
                l.y - p.top_offset + px.dy
            ORDER BY l.layer DESC, l.name
        ) AS rn
    FROM static_layers l
    JOIN ui_patches p
      ON p.name = l.name
    JOIN ui_patch_pixels px
      ON px.name = l.name
)
SELECT
    c.x,
    c.y,
    cm.rgb,
    c.palette_index
FROM candidates c
JOIN colormap_rgb cm
  ON cm.pal = 0
 AND cm.level = 0
 AND cm.palette_index = c.palette_index
WHERE c.rn = 1;

COMMIT;

