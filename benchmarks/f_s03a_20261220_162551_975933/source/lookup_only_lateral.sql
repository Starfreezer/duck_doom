WITH RECURSIVE render_context AS (
    SELECT $1::int AS map_id,
           $2::int AS player_thing_id,
           -- Doom's 0..4 skill
           $3::int AS skill,
           CASE WHEN $3::int <= 1 THEN 1
                WHEN $3::int = 2 THEN 2
                ELSE 4 END AS skill_bit
), pos AS (
    -- The camera pose is passed in rather than read
    -- from the player Thing, allowing interpolation
    -- between the 35 Hz gameplay tics.
    SELECT $4::float8 AS x,
           $5::float8 AS y,
           $6::float8 AS z,
           $7::float8 AS angle
)
-- @test-cut: inputs


, render_settings AS (
    SELECT
        320::int AS screen_w,
        168::int AS screen_h,
        radians(90.0)::float8 AS fov_rad,
        (screen_w / 2.0) AS cx,
        (screen_h / 2.0) AS cy,
        (screen_w / 2.0) / tan(fov_rad / 2.0) AS focal,
        tan(fov_rad / 2.0)::float8 AS tan_half_fov,
        1e-3 AS near
)
-- @test-cut: render_settings


, cam AS (
    SELECT
        pos.x AS px,
        pos.y AS py,
        pos.z AS pz,  -- eye height above floor
        radians(pos.angle) AS view_rad
    FROM pos
)

        , sprite_viewspace AS (
            SELECT thing_id, x, y, angle, sprite, frame, fullbright, base_z, sector_light, depth, side
            FROM sprite_viewspace_snapshot
            WHERE pose_id = $8::INTEGER
        )
        
, sprite_variants AS (
    SELECT s.thing_id, s.depth, s.side, s.base_z, s.sector_light, s.fullbright, f.lump_name, f.flipped, f.width, f.height, f.left_offset, f.top_offset
    FROM (
        SELECT
            sv.*,

            -- Reverse the bearing (180 degrees), then center the
            -- 45-degree rotation intervals (22.5 degrees).
            (
                (
                    FLOOR(
                        (
                            DEGREES(
                                ATAN2(sv.y - c.py, sv.x - c.px)
                            )
                            - sv.angle + 202.5
                        ) / 45.0
                    )::INTEGER % 8 + 8
                ) % 8 + 1
            )::SMALLINT AS wanted_rotation

        FROM sprite_viewspace sv
        CROSS JOIN cam c

        -- Match the original sprite near-depth threshold.
        WHERE sv.depth >= 4.0
    ) s

            JOIN LATERAL (
                SELECT f.* FROM sprite_frames f
                WHERE f.sprite=s.sprite AND f.frame=s.frame
                  AND f.rotation IN (0,s.wanted_rotation)
                ORDER BY CASE WHEN f.rotation=s.wanted_rotation THEN 0 ELSE 1 END
                LIMIT 1
            ) f ON TRUE
        
)
SELECT * FROM sprite_variants