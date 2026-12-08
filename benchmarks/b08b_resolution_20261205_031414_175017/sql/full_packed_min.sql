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
-- Unlike the origial renderer, we also clip the texture coordinates.
--
-- Example: a segment spans U = 0 to 100. If clipping removes
-- the first 40% of the segment, the new interval is U = 40 to 100,
-- not 0 to 100.
--
, clipped AS (
    SELECT
        seg_id,
        direction,
        linedef_id,
        map_id,

        -- Clip texture coordinates along with geometry.
        CASE WHEN x1 < near
             THEN seg_u1 + (near - x1)
                  * (seg_u2 - seg_u1) / (x2 - x1)
             ELSE seg_u1
        END AS seg_u1,

        CASE WHEN x2 < near
             THEN seg_u2 + (near - x2)
                  * (seg_u1 - seg_u2) / (x1 - x2)
             ELSE seg_u2
        END AS seg_u2,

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
, wall_parts_tex AS (
    -- Read texture dimensions from the first column.
    SELECT
        wp.*,
        COALESCE(m.width, 64) AS tex_w,
        COALESCE(m.height, 64) AS tex_h

    FROM wall_parts wp
    -- Not every wall part has a tetxture
    LEFT JOIN wall_texture_columns m
      ON m.name = wp.tex
     AND m.col = 0
)
-- @test-cut: wall_parts_tex

, columns AS (
    SELECT
        w.*,
        sb.bsp_seq,

        w.x_offset + w.seg_u1 AS u1,
        w.x_offset + w.seg_u2 AS u2,

        gs.x AS col_x,
        gs.x AS screen_x_clamped,

        -- Keep interpolation within the segment endpoints.
        LEAST(
            1.0,
            GREATEST(
                0.0,
                (gs.x - w.screen_x1)
                / NULLIF(w.screen_x2 - w.screen_x1, 0.0)
            )
        ) AS t

    FROM wall_parts_tex w

    CROSS JOIN render_settings rs

    JOIN seg_bsp sb
      ON sb.seg_id = w.seg_id

    CROSS JOIN LATERAL (
        SELECT
            NOT (
                GREATEST(w.screen_x1, w.screen_x2) < 0
                OR LEAST(w.screen_x1, w.screen_x2) >= rs.screen_w
            ) AS on_screen,

            GREATEST(
                0,
                FLOOR(LEAST(w.screen_x1, w.screen_x2))::int
            ) AS x_lo,

            LEAST(
                rs.screen_w - 1,
                CEIL(GREATEST(w.screen_x1, w.screen_x2))::int
            ) AS x_hi
    ) b

    CROSS JOIN LATERAL
        generate_series(b.x_lo, b.x_hi) AS gs(x)

    LEFT JOIN min_occlusion mo
      ON mo.col_x = gs.x

    WHERE b.on_screen
      AND w.screen_x1 <> w.screen_x2
      AND sb.bsp_seq <= COALESCE(
          mo.min_bsp_seq,
          sb.bsp_seq
      )
)
-- @test-cut: columns

, per_column AS (
    SELECT
        c.*,

        iv.invx,
        iv.u_over_x,

        1.0 / NULLIF(iv.invx, 0.0) AS depth_x,

        iv.u_over_x
            / NULLIF(iv.invx, 0.0) AS u_col,

        -- Vertical projection scale.
        rs.focal * iv.invx AS scale

    FROM columns c

    CROSS JOIN render_settings rs

    CROSS JOIN LATERAL (
        SELECT
            -- Interpolate reciprocal depth.
            c.invx1
                + c.t * (c.invx2 - c.invx1)
                AS invx,

            -- Interpolate U divided by depth.
            c.u1 * c.invx1
                + c.t * (
                    c.u2 * c.invx2 - c.u1 * c.invx1
                ) AS u_over_x
    ) iv
)
-- @test-cut: per_column


, vertical AS (
    SELECT
        p.*,

        c.pz AS view_z,
        rs.cy AS screen_cy,

        -- Project the vertical wall endpoints.
        rs.cy - p.scale * (p.z_top - c.pz)
            AS y_top_f,

        rs.cy - p.scale * (p.z_bot - c.pz)
            AS y_bot_f,

        -- Final texture anchor after pegging.
        p.v_anchor_base
            + CASE WHEN p.v_anchor_add_tex_h
                   THEN p.tex_h
                   ELSE 0
              END AS v_anchor_z

    FROM per_column p

    CROSS JOIN render_settings rs
    CROSS JOIN cam c
)
-- @test-cut: vertical



-- Unlike the original, we only clamp the lower bound of y_start
-- and the upper bound of y_end before rounding.
-- Clamping both endpoints into the screen could possibly create a pixel
-- where no discrete screen coordinate does actually exists.
--
-- Example: screen rows 0-167, projected span 167.2-167.8.
-- Original: y_start = 167, y_end = 167 -> one pixel.
-- We :  y_start = 168, y_end = 167 -> empty span.
--
-- The final y_end >= y_start check rejects such empty spans.
, clamped_spans AS (
    SELECT
        t.*,

        -- Texture V at the first visible pixel.
        t.v_anchor_z
            - (
                t.view_z
                + (t.screen_cy - t.y_start)
                  / NULLIF(t.scale, 0.0)
              )
            + t.y_offset::DOUBLE AS v0,

        -- World units per vertical screen pixel.
        1.0 / NULLIF(t.scale, 0.0) AS v_step

    FROM (
        SELECT
            v.*,

            -- First integer row inside the wall span.
            CEIL(
                GREATEST(
                    0.0,
                    LEAST(v.y_top_f, v.y_bot_f)
                )
            )::int AS y_start,

            -- Last integer row inside the wall span.
            FLOOR(
                LEAST(
                    rs.screen_h - 1.0,
                    GREATEST(v.y_top_f, v.y_bot_f)
                )
            )::int AS y_end

        FROM vertical v

        CROSS JOIN render_settings rs

        -- Reject vertically off-screen spans.
        WHERE LEAST(v.y_top_f, v.y_bot_f) < rs.screen_h
          AND GREATEST(v.y_top_f, v.y_bot_f) >= 0
    ) t

    -- Reject spans without any integer pixel rows.
    WHERE t.y_end >= t.y_start
)
-- @test-cut: clamped_spans

, clamped_spans_lit AS (
    SELECT
        c.*,

        -- Determine lighting once per wall-column span.
        CASE WHEN wr.invuln
             THEN rs.light_index_invuln
             ELSE doom_light_index(
                 c.f_light,
                 b.light_bias + wr.extra_light,
                 doom_light_scale(c.depth_x)
             )
        END AS light_index,

        -- Reserve eight IDs per segment for depth tie-breaking.
        (
            c.seg_id::bigint * 8
            + CASE c.part
                WHEN 'solid'      THEN 0
                WHEN 'upper'      THEN 1
                WHEN 'lower'      THEN 2
                WHEN 'lower_down' THEN 3
                ELSE 7
              END
        )::bigint AS stable_id

    FROM clamped_spans c

    JOIN seg_light_bias b
      ON b.seg_id = c.seg_id

    CROSS JOIN weapon_runtime wr
    CROSS JOIN render_settings rs
)
-- @test-cut: clamped_spans_lit


, wall_columns_tex AS (
    SELECT
        c.*,
        uv.u_i,
        m.palette_indices AS tex_column

    FROM clamped_spans_lit c

    CROSS JOIN LATERAL (
        SELECT
            FLOOR(
                c.u_col - c.tex_w
                * FLOOR(c.u_col / c.tex_w)
            )::int AS u_i
    ) uv

    -- Retrieve only the required texture column
    -- before expanding the span into individual pixels.
    LEFT JOIN wall_texture_columns m
      ON m.name = c.tex
     AND m.col = uv.u_i

    WHERE c.tex IS NOT NULL
      AND c.tex <> '-'
)
-- @test-cut: wall_columns_tex



, fragments AS (
    SELECT
        c.seg_id,
        c.part,
        c.tex,
        c.tex_column,

        c.light_index,
        c.stable_id,

        c.screen_x_clamped AS x,
        gs.y AS y,
        c.depth_x AS depth,

        c.u_i,

        -- Advance v coord for each pixel and wrap into texture dimensions.
        (
            (
                FLOOR(
                    c.v0 + (gs.y - c.y_start) * c.v_step
                )::int % c.tex_h
                + c.tex_h
            ) % c.tex_h
        ) AS v_i,

        c.f_light AS sector_light,
        c.fsec AS sector_id

    FROM wall_columns_tex c

    CROSS JOIN LATERAL
        generate_series(c.y_start, c.y_end) AS gs(y)
)
-- @test-cut: fragments

, wall_tex AS (
    SELECT
        f.x,
        f.y,
        f.depth,
        f.light_index,
        f.stable_id,

        -- WAD coordinates are zero-based, DuckDB lists are one-based.
        -- Example: V = 2 in [10, 20, 30, 40] requires index 3.
        COALESCE(
            f.tex_column[f.v_i + 1],
            0
        )::UTINYINT AS palette_index

    FROM fragments f
)
-- @test-cut: wall_tex

, colored AS (
    SELECT
        w.x,
        w.y,
        w.depth,
        w.light_index,
        w.palette_index,
        w.stable_id

    FROM wall_tex w
)

-- For Testing early color output not relevant to final renderer
-- used in test_renderer_framebuffer

, preview_ranked AS (
    SELECT y::BIGINT * rs.screen_w + x AS pix,
           (((GREATEST(0.0::DOUBLE, LEAST(depth, 131071.0))*4096)::BIGINT) << 34)
           | ((LEAST(65535::BIGINT, GREATEST(0::BIGINT, stable_id::BIGINT + 32768))) << 14)
           | (light_index::BIGINT << 8)
           | palette_index::BIGINT AS winner_key
    FROM colored
    CROSS JOIN render_settings rs
)
, preview_resolved AS (
    SELECT (w.pix % rs.screen_w)::INT AS x,
           (w.pix // rs.screen_w)::INT AS y,
           ((w.winner_key >> 8) & 63)::INT AS light_index,
           (w.winner_key & 255)::INT AS palette_index
    FROM (
        SELECT pix, MIN(winner_key) AS winner_key
        FROM preview_ranked GROUP BY pix
    ) w
    CROSS JOIN render_settings rs
)


, preview_colored AS (
    SELECT
        r.x,
        r.y,
        cm.rgb

    FROM preview_resolved r

    LEFT JOIN colormap_rgb cm
      ON cm.pal = 0
     AND cm.level = r.light_index
     AND cm.palette_index = r.palette_index
)

, preview_framebuffer AS (
    SELECT
        sx.x,
        sy.y,

        -- Uncovered pixels are black until we render visplanes.
        COALESCE(c.rgb, unhex('000000')) AS rgb

    FROM render_settings rs

    CROSS JOIN LATERAL
        generate_series(0, rs.screen_w - 1) AS sx(x)

    CROSS JOIN LATERAL
        generate_series(0, rs.screen_h - 1) AS sy(y)

    LEFT JOIN preview_colored c
      ON c.x = sx.x
     AND c.y = sy.y
)

SELECT
    unhex(
        string_agg(hex(rgb), '' ORDER BY y, x)
    ) AS frame_rgb

FROM preview_framebuffer;
