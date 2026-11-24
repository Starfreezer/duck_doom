-- Build renderer-facing thing data for one map.
-- $MAP_ID is replaced by Python before execution.

DELETE FROM render_things
WHERE map_id = $MAP_ID;

WITH RECURSIVE
roots AS (
    SELECT
        map_id,
        MAX(id) AS node_id
    FROM nodes
    WHERE map_id = $MAP_ID
    GROUP BY map_id
),

thing_bsp AS (
    SELECT
        t.map_id,
        t.id AS thing_id,
        t.x AS tx,
        t.y AS ty,
        r.node_id,
        CAST(NULL AS INTEGER) AS ssector_id
    FROM things t
    JOIN thing_sprite_defs d
      ON d.thing_type = t.type
    JOIN roots r
      ON r.map_id = t.map_id
    WHERE t.map_id = $MAP_ID

    UNION ALL

    SELECT
        b.map_id,
        b.thing_id,
        b.tx,
        b.ty,
        CASE
            WHEN nc.child_kind = 'NODE' THEN nc.child_node_id
            ELSE NULL
        END AS node_id,
        CASE
            WHEN nc.child_kind = 'SSECTOR' THEN nc.child_ssector_id
            ELSE NULL
        END AS ssector_id
    FROM thing_bsp b
    JOIN nodes n
      ON n.map_id = b.map_id
     AND n.id = b.node_id
    JOIN node_children nc
      ON nc.map_id = b.map_id
     AND nc.node_id = n.id
     AND nc.side = CASE
         WHEN (CAST(b.tx - n.x AS DOUBLE) * CAST(n.dy AS DOUBLE))
            - (CAST(b.ty - n.y AS DOUBLE) * CAST(n.dx AS DOUBLE)) > 0
         THEN 'R'
         ELSE 'L'
     END
    WHERE b.node_id IS NOT NULL
),

located AS (
    SELECT
        b.map_id,
        b.thing_id,
        rs.fsec AS sector_id,
        ROW_NUMBER() OVER (
            PARTITION BY b.map_id, b.thing_id
            ORDER BY rs.seg_id
        ) AS rn
    FROM thing_bsp b
    JOIN render_segs rs
      ON rs.map_id = b.map_id
     AND rs.ssector_id = b.ssector_id
    WHERE b.ssector_id IS NOT NULL
)

INSERT INTO render_things (
    map_id,
    thing_id,
    sector_id,
    spawn_sector_id,
    sprite,
    frame,
    fullbright,
    spawn_ceiling,
    thing_height
)
SELECT
    l.map_id,
    l.thing_id,
    l.sector_id,
    l.sector_id,
    d.sprite,
    d.frame,
    d.fullbright,
    d.spawn_ceiling,
    d.thing_height
FROM located l
JOIN things t
  ON t.map_id = l.map_id
 AND t.id = l.thing_id
JOIN thing_sprite_defs d
  ON d.thing_type = t.type
WHERE l.rn = 1;
