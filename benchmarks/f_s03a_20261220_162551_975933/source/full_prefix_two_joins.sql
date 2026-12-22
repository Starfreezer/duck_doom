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
-- @test-cut: cam


, sprite_entities AS (
    SELECT
        rt.thing_id,
        t.x,
        t.y,
        t.angle,

        rt.sprite,
        rt.frame,
        rt.fullbright,

        CASE
            WHEN rt.spawn_ceiling
                THEN s.ceil_height::INTEGER - rt.thing_height
            WHEN d.floats AND COALESCE(h.alive, TRUE)
                THEN t.z
            ELSE s.floor_height
        END AS base_z,

        s.light_level AS sector_light

    FROM render_things rt

    CROSS JOIN render_context rc

    JOIN things t
      ON t.map_id = rt.map_id
     AND t.id = rt.thing_id

    LEFT JOIN monster_ai ai
      ON ai.map_id = rt.map_id
     AND ai.thing_id = rt.thing_id

    LEFT JOIN thing_combat_defs d
      ON d.thing_type = t.type

    LEFT JOIN thing_health h
      ON h.map_id = rt.map_id
     AND h.thing_id = rt.thing_id

    JOIN sectors s
      ON s.map_id = rt.map_id
     AND s.id = COALESCE(ai.sector_id, rt.sector_id)

    WHERE rt.map_id = rc.map_id
      AND rt.thing_id <> rc.player_thing_id
      -- Difficulty flags: 1 = easy, 2 = medium, 4 = hard.
      AND (t.flags & rc.skill_bit) <> 0
      -- Bit 4 (value 16) marks multiplayer-only Things.
      AND (t.flags & 16) = 0

      AND NOT EXISTS (
          SELECT 1
          FROM picked_up_items pu
          WHERE pu.map_id = rt.map_id
            AND pu.thing_id = rt.thing_id
      )
)
-- @test-cut: sprite_entities


, sprite_viewspace AS (
    SELECT
        s.thing_id,
        s.x,
        s.y,
        s.angle,
        s.sprite,
        s.frame,
        s.fullbright,
        s.base_z,
        s.sector_light,

        (s.x - c.px) * COS(c.view_rad)
          + (s.y - c.py) * SIN(c.view_rad)
            AS depth,

        (s.x - c.px) * SIN(c.view_rad)
          - (s.y - c.py) * COS(c.view_rad)
            AS side

    FROM sprite_entities s
    CROSS JOIN cam c
)
-- @test-cut: sprite_viewspace


, sprite_variants AS (
    SELECT
        s.thing_id,
        s.depth,
        s.side,
        s.base_z,
        s.sector_light,
        s.fullbright,

        COALESCE(d.lump_name, f.lump_name) AS lump_name,
        COALESCE(d.flipped, f.flipped) AS flipped,
        COALESCE(d.width, f.width) AS width,
        COALESCE(d.height, f.height) AS height,
        COALESCE(d.left_offset, f.left_offset) AS left_offset,
        COALESCE(d.top_offset, f.top_offset) AS top_offset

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

    LEFT JOIN sprite_frames d
      ON d.sprite = s.sprite
     AND d.frame = s.frame
     AND d.rotation = s.wanted_rotation

    LEFT JOIN sprite_frames f
      ON f.sprite = s.sprite
     AND f.frame = s.frame
     AND f.rotation = 0
     AND d.lump_name IS NULL

    WHERE COALESCE(d.lump_name, f.lump_name) IS NOT NULL
)

SELECT * FROM sprite_variants