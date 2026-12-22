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

        sf.lump_name,
        sf.flipped,
        sf.width,
        sf.height,
        sf.left_offset,
        sf.top_offset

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

    JOIN sprite_rotation_lookup sf
      ON sf.sprite = s.sprite
     AND sf.frame = s.frame
     AND sf.wanted_rotation = s.wanted_rotation
)
-- @test-cut: sprite_variants


, sprite_projected AS (
    SELECT
        p.thing_id,
        p.depth,
        p.scale,
        p.lump_name,
        p.flipped,
        p.width,
        p.height,
        p.sector_light,
        p.fullbright,

        p.x_left,
        p.x_right,
        p.y_top,
        p.y_bottom

    FROM (
        SELECT
            v.*,

            rs.focal / v.depth AS scale,

            rs.cx + scale * v.side AS origin_x,

            origin_x - scale * v.left_offset
                AS x_left,

            origin_x + scale * (
                v.width::INTEGER - v.left_offset
            ) AS x_right,

            rs.cy - scale * (
                v.base_z + v.top_offset - c.pz
            ) AS y_top,

            rs.cy - scale * (
                v.base_z + v.top_offset
                - v.height - c.pz
            ) AS y_bottom,

            rs.screen_w,
            rs.screen_h

        FROM sprite_variants v
        CROSS JOIN cam c
        CROSS JOIN render_settings rs
    ) p

    -- Exact rectangle rejection; preserve fractional, unclipped bounds
    -- for subsequent source-coordinate sampling and span clipping.
    WHERE p.x_right > 0
      AND p.x_left < p.screen_w
      AND p.y_bottom > 0
      AND p.y_top < p.screen_h
)
-- @test-cut: sprite_projected


, sprite_screen_columns AS (
    SELECT
        s.thing_id,
        s.col_x,
        s.depth,
        s.scale,
        s.lump_name,

        CASE WHEN s.flipped
            THEN s.width - 1 - s.raw_u
            ELSE s.raw_u
        END::SMALLINT AS source_x,

        s.y_top,
        s.y_bottom,
        s.height,
        s.sector_light,
        s.fullbright

    FROM (
        SELECT
            p.*,
            xs.x::INTEGER AS col_x,

            LEAST(
                p.width - 1,
                GREATEST(
                    0,
                    FLOOR(
                        (xs.x - p.x_left) / p.scale
                    )::INTEGER
                )
            ) AS raw_u

        FROM sprite_projected p

        JOIN range(0, 320) AS xs(x)
          ON xs.x >= FLOOR(p.x_left)
         AND xs.x < CEIL(p.x_right)
    ) s
)
-- @test-cut: sprite_screen_columns


, sprite_spans AS (
    SELECT
        s.thing_id,
        s.col_x,
        s.depth,
        s.sector_light,
        s.fullbright,
        s.y_start,
        s.y_end

    FROM (
        SELECT
            p.thing_id,
            p.col_x,
            p.depth,
            p.sector_light,
            p.fullbright,

            -- Correct an interior boundary if forward projection
            -- rounds differently from inverse nearest-neighbor sampling.
            GREATEST(
                0,
                FLOOR(p.y_top),
                CASE
                    WHEN p.source_start = 0 THEN FLOOR(p.y_top)
                    WHEN (p.lo - 1 - p.y_top) / p.scale >= p.source_start
                        THEN p.lo - 1
                    WHEN (p.lo - p.y_top) / p.scale < p.source_start
                        THEN p.lo + 1
                    ELSE p.lo
                END
            )::INTEGER AS y_start,

            LEAST(
                167,
                CEIL(p.y_bottom) - 1,
                CASE
                    WHEN p.source_end = p.height THEN CEIL(p.y_bottom)
                    WHEN (p.hi - 1 - p.y_top) / p.scale >= p.source_end
                        THEN p.hi - 1
                    WHEN (p.hi - p.y_top) / p.scale < p.source_end
                        THEN p.hi + 1
                    ELSE p.hi
                END - 1
            )::INTEGER AS y_end

        FROM (
            SELECT
                c.thing_id,
                c.col_x,
                c.depth,
                c.sector_light,
                c.fullbright,
                c.y_top,
                c.y_bottom,
                c.scale,
                c.height,
                r.y_start AS source_start,
                r.y_end AS source_end,
                CEIL(c.y_top + c.scale * r.y_start) AS lo,
                CEIL(c.y_top + c.scale * r.y_end) AS hi

            FROM sprite_screen_columns c
            JOIN sprite_opaque_runs r
              ON r.lump_name = c.lump_name
             AND r.x = c.source_x
        ) p
    ) s

    WHERE s.y_start <= s.y_end
)
-- @test-cut: sprite_spans


, sprite_fragments AS (
    SELECT
        (ys.y * 320 + s.col_x)::USMALLINT AS pixel_id,

        s.depth,

        -- Disjoint from the wall and plane stable-ID ranges.
        -- Walls and planes win exact depth ties.
        (1::BIGINT << 41) + s.thing_id::BIGINT AS stable_id,

        s.color

    FROM (
        SELECT
            thing_id,
            col_x,
            depth,
            y_start,
            y_end,

            CASE
                WHEN fullbright THEN 255
                ELSE LEAST(255, GREATEST(0, sector_light))
            END::UTINYINT AS color

        FROM sprite_spans
    ) s

    JOIN range(0, 168) AS ys(y)
      ON ys.y BETWEEN s.y_start AND s.y_end
)
SELECT pixel_id,depth,stable_id,color FROM sprite_fragments