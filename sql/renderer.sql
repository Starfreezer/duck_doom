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

, frame_clock AS (
    -- The gameplay clock, for the effects below that
    -- are pure functions of it.
    SELECT COALESCE(MAX(ps.level_tics), 0)::bigint AS t
    FROM player_state ps
    CROSS JOIN render_context rc
    WHERE ps.map_id = rc.map_id
      AND ps.player_thing_id = rc.player_thing_id
)
-- @test-cut: frame_clock

, animated_light AS (
    -- Doom hangs a light thinker off every animated sector.
    -- The effect is a pure function of the gameplay clock
    -- and the two lighting endpoints.

    SELECT k.sector_id,
        LEAST(255::smallint, GREATEST(0::smallint,
            CASE k.special

                -- Fast strobes
                WHEN 2 THEN
                    CASE WHEN ((k.t + k.phase) % 20) < 5
                         THEN k.base_light
                         ELSE k.dark_light END

                WHEN 13 THEN
                    CASE WHEN (k.t % 20) < 5
                         THEN k.base_light
                         ELSE k.dark_light END

                -- Slow strobes
                WHEN 3 THEN
                    CASE WHEN ((k.t + k.phase) % 40) < 5
                         THEN k.base_light
                         ELSE k.dark_light END

                WHEN 12 THEN
                    CASE WHEN (k.t % 40) < 5
                         THEN k.base_light
                         ELSE k.dark_light END

                -- Irregular flicker
                WHEN 1 THEN
                    CASE WHEN (
                        (k.sector_id * 2654435761 + (k.t // 4)) % 8
                    ) < 2
                    THEN k.dark_light
                    ELSE k.base_light END

                -- Fire flicker
                WHEN 17 THEN
                    GREATEST(
                        k.dark_light,
                        k.base_light - (
                            (
                                (
                                    ((k.t // 3) % 1000)
                                    * ((k.t // 3) % 1000)
                                    * 1103515245
                                    + k.sector_id * 40503
                                ) % 1009
                            ) % 4
                            * GREATEST(
                                1,
                                (k.base_light - k.dark_light) // 4
                            )
                        )::int
                    )

                -- Glow
                WHEN 8 THEN
                    k.dark_light + 8 * (
                        CASE
                            WHEN ((k.t + k.phase) % (2 * k.glow_steps))
                                 < k.glow_steps
                            THEN ((k.t + k.phase) % (2 * k.glow_steps))
                            ELSE 2 * k.glow_steps
                                 - ((k.t + k.phase) % (2 * k.glow_steps))
                        END
                    )

                ELSE k.base_light
            END
        ))::smallint AS light_level

    FROM (
        SELECT
            f.sector_id,
            f.base_light,
            f.dark_light,
            f.special,
            (f.sector_id * 7919) % 64 AS phase,
            GREATEST(
                1,
                (f.base_light - f.dark_light) // 8
            ) AS glow_steps,
            fc.t
        FROM sector_light_fx f
        CROSS JOIN render_context rc
        CROSS JOIN frame_clock fc
        WHERE f.map_id = rc.map_id
    ) k
)
-- @test-cut: animated_light

, sectors_lit AS (
    -- sectors with the animated light applied
    SELECT s.map_id, s.id, s.floor_height, s.ceil_height,
           s.spawn_floor_height, s.spawn_ceil_height, s.spawn_floor_tex,
           s.spawn_light_level, s.floor_tex, s.ceil_tex,
           COALESCE(a.light_level, s.light_level) AS light_level,
           s.special, s.tag
    FROM sectors s
    CROSS JOIN render_context rc
    LEFT JOIN animated_light a ON a.sector_id = s.id
    WHERE s.map_id = rc.map_id
)
-- @test-cut: sectors_lit

, scrolling_segs AS (
    -- Special 48 scrolls its wall one unit a tic
    SELECT ld.id AS linedef_id
    FROM linedefs ld CROSS JOIN render_context rc
    WHERE ld.map_id = rc.map_id AND ld.scrolls
)
-- @test-cut: scrolling_segs

, render_settings AS (
    SELECT
      320::int  AS screen_w,
      168::int  AS screen_h,  -- 200 minus the real 32px status bar
      radians(90.0)::float8 AS fov_rad,
      (screen_w/2.0) AS cx,
      (screen_h/2.0) AS cy,
      (screen_w/2.0)/tan(fov_rad/2.0) AS focal,
      tan(fov_rad/2.0)::float8 AS tan_half_fov,
      1e-3 AS near,
      -- A flat is 64 world units across, so once one screen pixel steps more
      -- than a quarter of that the surface stops resembling its texture and
      -- turns to noise. The horizontal step of a plane is depth/focal, so this
      -- caps a plane's drawable depth.
      16.0 * ((screen_w/2.0)/tan(fov_rad/2.0)) AS max_plane_depth,
      202.5::float8 AS rotation_offset,
      45.0::float8  AS rotation_span,
      32::int AS light_index_invuln,
      23::int AS light_psprite_bias,
      256.0 AS sky_columns,
      90.0  AS sky_degrees,
      128::int AS sky_rows,
      100::int AS sky_horizon_y,
      64::int AS flat_size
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


, weapon_runtime AS (
    -- 'up'/'down' show the ready sprite while sx/sy slide.
    SELECT rc.map_id, rc.player_thing_id,
           COALESCE(w.sx, 1) AS sx,
           COALESCE(w.sy, 32) AS sy,

           -- The light amplification visor forces maximum brightness
           CASE WHEN COALESCE(ps2.light_amp_tics, 0) > 0 THEN 16
                ELSE COALESCE(w.flash_seq_index, -1) + 1
           END AS extra_light,

           -- Invulnerability uses the inverted COLORMAP
           COALESCE(ps2.invuln_tics, 0) > 0 AS invuln,

           wd.sprite, wd.flash_sprite,

           CASE WHEN COALESCE(w.state, 'ready') IN ('up', 'down')
                THEN rf.frame ELSE mf.frame
           END AS frame,

           CASE WHEN COALESCE(w.state, 'ready') IN ('up', 'down')
                THEN rf.fullbright ELSE mf.fullbright
           END AS fullbright,

           ff.frame AS flash_frame,
           ff.fullbright AS flash_fullbright

    FROM render_context rc

    LEFT JOIN player_weapons w ON w.map_id = rc.map_id
      AND w.player_thing_id = rc.player_thing_id

    LEFT JOIN player_state ps2 ON ps2.map_id = rc.map_id
      AND ps2.player_thing_id = rc.player_thing_id

    JOIN weapon_defs wd ON wd.weapon_id = COALESCE(w.current_weapon, 2)

    LEFT JOIN weapon_frames rf ON rf.weapon_id = wd.weapon_id
      AND rf.state = 'ready' AND rf.seq_index = 0

    LEFT JOIN weapon_frames mf ON mf.weapon_id = wd.weapon_id
      AND mf.state = COALESCE(w.state, 'ready')
      AND mf.seq_index = COALESCE(w.seq_index, 0)

    LEFT JOIN weapon_frames ff ON ff.weapon_id = wd.weapon_id
      AND ff.state = 'flash'
      AND ff.seq_index = w.flash_seq_index
)
-- @test-cut: weapon_runtime
, visible_children AS (
    SELECT
        nc.map_id, nc.node_id, nc.side,

        -- Always keep a bounding box containing the camera.
        (c.px BETWEEN nc.bbox_left AND nc.bbox_right
         AND c.py BETWEEN nc.bbox_bottom AND nc.bbox_top)

        OR (
            -- Minimum over the left FOV boundary.
            ((SIN(-c.view_rad)
                - rs.tan_half_fov * COS(-c.view_rad))
             * (CASE WHEN (SIN(-c.view_rad)
                    - rs.tan_half_fov * COS(-c.view_rad)) >= 0
                     THEN nc.bbox_left
                     ELSE nc.bbox_right END)

             + (COS(-c.view_rad)
                + rs.tan_half_fov * SIN(-c.view_rad))
             * (CASE WHEN (COS(-c.view_rad)
                    + rs.tan_half_fov * SIN(-c.view_rad)) >= 0
                     THEN nc.bbox_bottom
                     ELSE nc.bbox_top END)

             + (-c.px * SIN(-c.view_rad)
                - c.py * COS(-c.view_rad)
                + rs.tan_half_fov *
                  (c.px * COS(-c.view_rad)
                   - c.py * SIN(-c.view_rad)))
            ) <= 0.5

            AND

            -- Minimum over the right FOV boundary.
            ((-SIN(-c.view_rad)
                - rs.tan_half_fov * COS(-c.view_rad))
             * (CASE WHEN (-SIN(-c.view_rad)
                    - rs.tan_half_fov * COS(-c.view_rad)) >= 0
                     THEN nc.bbox_left
                     ELSE nc.bbox_right END)

             + (-COS(-c.view_rad)
                + rs.tan_half_fov * SIN(-c.view_rad))
             * (CASE WHEN (-COS(-c.view_rad)
                    + rs.tan_half_fov * SIN(-c.view_rad)) >= 0
                     THEN nc.bbox_bottom
                     ELSE nc.bbox_top END)

             + (c.px * SIN(-c.view_rad)
                + c.py * COS(-c.view_rad)
                + rs.tan_half_fov *
                  (c.px * COS(-c.view_rad)
                   - c.py * SIN(-c.view_rad)))
            ) <= 0.5

            AND

            -- Minimum over the near clipping plane.
            ((-COS(-c.view_rad))
             * (CASE WHEN (-COS(-c.view_rad)) >= 0
                     THEN nc.bbox_left
                     ELSE nc.bbox_right END)

             + SIN(-c.view_rad)
             * (CASE WHEN SIN(-c.view_rad) >= 0
                     THEN nc.bbox_bottom
                     ELSE nc.bbox_top END)

             + (rs.near
                + c.px * COS(-c.view_rad)
                - c.py * SIN(-c.view_rad))
            ) <= 0.5

        ) AS keep

    FROM node_children nc
    CROSS JOIN cam c
    CROSS JOIN render_settings rs
    CROSS JOIN render_context rctx
    WHERE nc.map_id = rctx.map_id
)
-- @test-cut: visible_children


, bsp_order AS (
    SELECT s.ssector_id,
           ROW_NUMBER() OVER (ORDER BY s.sort_key) AS bsp_seq
    FROM (
        SELECT st.ssector_id,

               -- Pack front/back choices into a sorting key.
               SUM(
                   CASE WHEN st.side = fs.front_side
                        THEN 0::bigint
                        ELSE (1::bigint << (40 - st.depth))
                   END
               ) AS sort_key,

               -- Every child along the path must be kept.
               BOOL_AND(vc.keep) AS visible

        FROM node_path_steps st

        CROSS JOIN render_context rc

        JOIN nodes n
          ON n.map_id = st.map_id
         AND n.id = st.node_id

        CROSS JOIN pos p

        CROSS JOIN LATERAL (
            SELECT CASE
                WHEN (p.x - n.x)::bigint * n.dy::bigint
                   - (p.y - n.y)::bigint * n.dx::bigint > 0
                THEN 'R'
                ELSE 'L'
            END AS front_side
        ) fs

        JOIN visible_children vc
          ON vc.map_id = st.map_id
         AND vc.node_id = st.node_id
         AND vc.side = st.side

        WHERE st.map_id = rc.map_id
        GROUP BY st.ssector_id
    ) s

    WHERE s.visible
)
-- @test-cut: bsp_order


, player_sector AS (
    SELECT sec.*
    FROM bsp_order bo

    JOIN render_context rc ON TRUE

    JOIN render_segs sg
      ON sg.map_id = rc.map_id
     AND sg.ssector_id = bo.ssector_id

    JOIN sectors_lit sec
      ON sec.map_id = rc.map_id
     AND sec.id = sg.fsec

    WHERE bo.bsp_seq = 1
    ORDER BY sg.seg_id
    LIMIT 1
)
-- @test-cut: player_sector

, segs_with_verts AS (
    SELECT
        s.seg_id,
        s.direction,
        s.linedef_id,
        s.map_id,
        s.x1, s.y1,
        s.x2, s.y2,
        s.seg_u1, s.seg_u2

    FROM render_segs s

    -- Only process subsectors retained by the BSP walk.
    JOIN bsp_order bo
      ON bo.ssector_id = s.ssector_id

    CROSS JOIN pos
    CROSS JOIN render_context rc

    WHERE s.map_id = rc.map_id

      -- Keep only segments facing the camera.
      AND (s.x2::bigint - s.x1::bigint)
          * (pos.y - s.y1)::bigint
        - (s.y2::bigint - s.y1::bigint)
          * (pos.x - s.x1)::bigint < 0
)
-- @test-cut: segs_with_verts


, viewspace AS (
    SELECT
        s.seg_id,
        s.direction,
        s.linedef_id,
        s.map_id,
        s.seg_u1, s.seg_u2,

        -- Translate and rotate the first vertex.
        (s.x1 - c.px) * COS(-c.view_rad)
        - (s.y1 - c.py) * SIN(-c.view_rad) AS x1,

        -(
            (s.x1 - c.px) * SIN(-c.view_rad)
            + (s.y1 - c.py) * COS(-c.view_rad)
        ) AS y1,

        -- Same transformation for the second vertex.
        (s.x2 - c.px) * COS(-c.view_rad)
        - (s.y2 - c.py) * SIN(-c.view_rad) AS x2,

        -(
            (s.x2 - c.px) * SIN(-c.view_rad)
            + (s.y2 - c.py) * COS(-c.view_rad)
        ) AS y2

    FROM segs_with_verts s
    CROSS JOIN cam c
)
-- @test-cut: viewspace

, visible AS (
    -- Keep segments with at least one endpoint in front.
    SELECT *
    FROM viewspace
    WHERE x1 > 0 OR x2 > 0
)
-- @test-cut: visible
, clipped AS (
    SELECT
        seg_id,
        direction,
        linedef_id,
        map_id,
        seg_u1,
        seg_u2,

        CASE WHEN x1 < near
             THEN near ELSE x1
        END AS cx1,

        CASE WHEN x1 < near
             THEN y1 + (near - x1)
                  * (y2 - y1) / (x2 - x1)
             ELSE y1
        END AS cy1,

        CASE WHEN x2 < near
             THEN near ELSE x2
        END AS cx2,

        CASE WHEN x2 < near
             THEN y2 + (near - x2)
                  * (y1 - y2) / (x1 - x2)
             ELSE y2
        END AS cy2

    FROM visible
    CROSS JOIN render_settings

    -- Discard segments entirely before the near plane.
    -- Slight adjustment to original render we use near instead of > 0 
    -- Check out later if this causes problems
    WHERE x1 >= near OR x2 >= near
)
-- @test-cut: clipped

, projected AS (
    SELECT
        seg_id,
        direction,
        linedef_id,
        map_id,

        cx1, cy1,
        cx2, cy2,

        -- Project endpoints onto the screen.
        cx + focal * (cy1 / cx1) AS screen_x1,
        cx + focal * (cy2 / cx2) AS screen_x2,

        -- Inverse depth for later interpolation.
        1.0 / cx1 AS invx1,
        1.0 / cx2 AS invx2,

        seg_u1,
        seg_u2

    FROM clipped
    CROSS JOIN render_settings
)
-- @test-cut: projected
, on_screen AS (
    -- Keep segments overlapping the horizontal screen bounds.
    SELECT p.*
    FROM projected p
    CROSS JOIN render_settings rs

    WHERE GREATEST(p.screen_x1, p.screen_x2) >= 0
      AND LEAST(p.screen_x1, p.screen_x2) < rs.screen_w
)
-- @test-cut: on_screen

, heights AS (
    SELECT
        p.*,
        s.fsec,
        s.bsec,

        -- Apply scrolling texture offset.
        (s.x_offset + CASE
            WHEN sc.linedef_id IS NULL THEN 0
            ELSE fc.t
        END) AS x_offset,

        s.y_offset,
        s.upper_tex,
        s.mid_tex,
        s.lower_tex,
        s.flags,

        -- Front sector properties.
        s.f_floor,
        s.f_ceil,
        s.f_ceil_tex,
        COALESCE(alf.light_level, s.f_light) AS f_light,

        -- Back sector properties.
        s.b_floor,
        s.b_ceil,
        s.b_ceil_tex,
        COALESCE(alb.light_level, s.b_light) AS b_light

    FROM on_screen p

    JOIN render_segs s
      ON s.map_id = p.map_id
     AND s.seg_id = p.seg_id

    CROSS JOIN frame_clock fc

    LEFT JOIN animated_light alf
      ON alf.sector_id = s.fsec

    LEFT JOIN animated_light alb
      ON alb.sector_id = s.bsec

    LEFT JOIN scrolling_segs sc
      ON sc.linedef_id = s.linedef_id
)
-- @test-cut: heights



, seg_light_bias AS (
    -- Orientation-dependent wall lighting.
    SELECT
        s.seg_id,
        s.light_bias
    FROM render_segs s
    CROSS JOIN render_context rc
    WHERE s.map_id = rc.map_id
)
-- @test-cut: seg_light_bias



, seg_bsp AS (
    -- Associate segments with their BSP traversal order.
    SELECT
        s.seg_id,
        bo.bsp_seq
    FROM render_segs s
    JOIN bsp_order bo
      ON bo.ssector_id = s.ssector_id
    CROSS JOIN render_context rc
    WHERE s.map_id = rc.map_id
)
-- @test-cut: seg_bsp


, occluders AS (
    -- Walls that fully block geometry behind them.
    SELECT
        h.seg_id,
        h.screen_x1,
        h.screen_x2,
        sb.bsp_seq
    FROM heights h
    JOIN seg_bsp sb
      ON sb.seg_id = h.seg_id
    WHERE h.bsec IS NULL
       OR h.b_ceil <= h.b_floor
)
-- @test-cut: occluders

, occlusion_cols AS (
    -- Expand blocking segments into screen columns.
    SELECT
        gs.x AS col_x,
        o.bsp_seq
    FROM occluders o
    CROSS JOIN render_settings rs

    CROSS JOIN LATERAL generate_series(
        GREATEST(
            0,
            FLOOR(LEAST(o.screen_x1, o.screen_x2))::int
        ),
        LEAST(
            rs.screen_w - 1,
            CEIL(GREATEST(o.screen_x1, o.screen_x2))::int
        )
    ) AS gs(x)

    WHERE o.screen_x1 <> o.screen_x2
)
-- @test-cut: occlusion_cols



, min_occlusion AS (
    -- Earliest fully blocking segment per column.
    SELECT
        col_x,
        MIN(bsp_seq) AS min_bsp_seq
    FROM occlusion_cols
    GROUP BY col_x
)
-- @test-cut: min_occlusion


, wall_parts AS (
    -- SOLID: one-sided wall.
    SELECT
        seg_id, 'solid' AS part, mid_tex AS tex,
        x_offset, y_offset, flags,

        f_floor AS z_bot,
        f_ceil AS z_top,

        CASE WHEN (flags & 16) <> 0
             THEN f_floor ELSE f_ceil
        END AS v_anchor_base,

        (flags & 16) <> 0 AS v_anchor_add_tex_h,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NULL
      AND f_ceil > f_floor

    UNION ALL

    -- UPPER: back ceiling is lower.
    SELECT
        seg_id, 'upper', upper_tex,
        x_offset, y_offset, flags,

        b_ceil, f_ceil,

        CASE WHEN (flags & 8) <> 0
             THEN f_ceil ELSE b_ceil
        END,

        (flags & 8) = 0,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND b_ceil < f_ceil
      AND (
          f_ceil_tex IS DISTINCT FROM 'F_SKY1'
          OR b_ceil_tex IS DISTINCT FROM 'F_SKY1'
      )

    UNION ALL

    -- UPPER OPEN: higher back ceiling, clip-only.
    SELECT
        seg_id, 'upper_open', NULL::VARCHAR,
        x_offset, y_offset, flags,

        f_ceil, b_ceil,
        b_ceil, FALSE,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND b_ceil > f_ceil
      AND (
          f_ceil_tex IS DISTINCT FROM 'F_SKY1'
          OR b_ceil_tex IS DISTINCT FROM 'F_SKY1'
      )

    UNION ALL

    -- UPPER FLUSH: equal ceiling heights, clip-only.
    SELECT
        seg_id, 'upper_flush', NULL::VARCHAR,
        x_offset, y_offset, flags,

        f_ceil, b_ceil,
        b_ceil, FALSE,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND b_ceil = f_ceil
      AND (
          f_ceil_tex IS DISTINCT FROM 'F_SKY1'
          OR b_ceil_tex IS DISTINCT FROM 'F_SKY1'
      )

    UNION ALL

    -- LOWER: back floor is higher.
    SELECT
        seg_id, 'lower', lower_tex,
        x_offset, y_offset, flags,

        f_floor, b_floor,

        CASE WHEN (flags & 16) <> 0
             THEN f_ceil ELSE b_floor
        END,

        FALSE,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND b_floor > f_floor

    UNION ALL

    -- LOWER DOWN: lower or equal back floor, clip-only.
    SELECT
        seg_id, 'lower_down', NULL::VARCHAR,
        x_offset, y_offset, flags,

        b_floor, f_floor,
        f_floor, FALSE,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND b_floor <= f_floor

    UNION ALL

    -- MID MASKED: decorative two-sided middle texture.
    SELECT
        seg_id, 'midmask', mid_tex,
        x_offset, y_offset, flags,

        f_floor, f_ceil,

        CASE WHEN (flags & 16) <> 0
             THEN GREATEST(f_floor, b_floor)
             ELSE LEAST(f_ceil, b_ceil)
        END,

        (flags & 16) <> 0,

        f_light, fsec,
        invx1, invx2,
        screen_x1, screen_x2,
        cx1, cx2, cy1, cy2,
        seg_u1, seg_u2

    FROM heights
    WHERE bsec IS NOT NULL
      AND mid_tex IS NOT NULL
      AND mid_tex <> '-'
      AND f_ceil > f_floor
)
-- @test-cut: wall_parts

SELECT *
FROM wall_parts
ORDER BY seg_id, part;
