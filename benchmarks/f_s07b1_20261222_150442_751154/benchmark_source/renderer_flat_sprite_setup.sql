-- Run once per renderer connection, after sprite_frames has been populated.
-- Re-run if sprite metadata changes. Do not execute once per frame.
-- Resolve every possible wanted rotation, favoring a directional frame
-- over a rotation-zero fallback. Missing variants are intentionally absent.
CREATE OR REPLACE TEMP TABLE sprite_rotation_lookup AS
WITH rotation_keys AS (
    SELECT
        p.sprite,
        p.frame,
        r.wanted_rotation::SMALLINT AS wanted_rotation,
        COALESCE(d.rotation, f.rotation)::SMALLINT AS resolved_rotation
    FROM (
        SELECT DISTINCT sprite, frame
        FROM sprite_frames
    ) p
    CROSS JOIN range(1, 9) r(wanted_rotation)
    LEFT JOIN sprite_frames d
      ON d.sprite = p.sprite
     AND d.frame = p.frame
     AND d.rotation = r.wanted_rotation
    LEFT JOIN sprite_frames f
      ON f.sprite = p.sprite
     AND f.frame = p.frame
     AND f.rotation = 0
     AND d.rotation IS NULL
    WHERE COALESCE(d.rotation, f.rotation) IS NOT NULL
)
SELECT
    k.sprite,
    k.frame,
    k.wanted_rotation,
    f.lump_name,
    f.flipped,
    f.width,
    f.height,
    f.left_offset,
    f.top_offset
FROM rotation_keys k
JOIN sprite_frames f
  ON f.sprite = k.sprite
 AND f.frame = k.frame
 AND f.rotation = k.resolved_rotation;
