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
    SELECT
        sec.map_id,
        sec.id,
        sec.floor_height,
        sec.ceil_height,
        sec.spawn_floor_height,
        sec.spawn_ceil_height,
        sec.spawn_floor_tex,
        sec.spawn_light_level,
        sec.floor_tex,
        sec.ceil_tex,
        sec.light_level,
        sec.special,
        sec.tag
    FROM bsp_order bo

    JOIN render_context rc ON TRUE

    JOIN render_segs sg
      ON sg.map_id = rc.map_id
     AND sg.ssector_id = bo.ssector_id

    JOIN sectors sec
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
        s.map_id,
        bo.bsp_seq,
        s.x1, s.y1,
        s.x2, s.y2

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
        s.map_id,
        s.bsp_seq,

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
        map_id,
        bsp_seq,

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
        map_id,
        bsp_seq,

        -- Project endpoints onto the screen.
        cx + focal * (cy1 / cx1) AS screen_x1,
        cx + focal * (cy2 / cx2) AS screen_x2,

        -- Inverse depth for later interpolation.
        1.0 / cx1 AS invx1,
        1.0 / cx2 AS invx2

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

        -- Sector identities
        s.fsec,
        s.bsec,

        -- Front sector properties
        s.f_floor,
        s.f_ceil,
        s.f_light,
        COALESCE(s.f_ceil_tex = 'F_SKY1', FALSE) AS f_is_sky,

        -- Back sector properties
        s.b_floor,
        s.b_ceil,
        s.b_light,
        COALESCE(s.b_ceil_tex = 'F_SKY1', FALSE) AS b_is_sky,

        -- Two-sided walls with a middle texture
        (
            s.bsec IS NOT NULL
            AND s.mid_tex IS NOT NULL
            AND s.mid_tex <> '-'
        ) AS has_midmask

    FROM on_screen p

    JOIN render_segs s
      ON s.map_id = p.map_id
     AND s.seg_id = p.seg_id
)
-- @test-cut: heights

, segment_columns AS (
    SELECT
        c.seg_id,
        c.map_id,
        c.bsp_seq,
        c.col_x,

        -- Depth and vertical projection scale.
        1.0 / NULLIF(c.invx, 0.0) AS depth_x,
        c.focal * c.invx AS scale,

        -- Carry the sector properties.
        c.fsec,
        c.bsec,

        c.f_floor,
        c.f_ceil,
        c.f_light,
        c.f_is_sky,

        c.b_floor,
        c.b_ceil,
        c.b_light,
        c.b_is_sky,

        c.has_midmask,

        -- Wall rasterization covers rounded endpoint columns too.
        -- A sector crossing requires the actual projected ray to hit.
        (
            c.col_x >= LEAST(c.screen_x1, c.screen_x2)
            AND c.col_x <= GREATEST(c.screen_x1, c.screen_x2)
        ) AS is_crossing

    FROM (
        SELECT
            e.*,

            -- Interpolate reciprocal depth.
            e.invx1
                + e.t * (e.invx2 - e.invx1)
                AS invx

        FROM (
            SELECT
                h.*,
                gs.x::INTEGER AS col_x,
                rs.focal,

                -- Keep interpolation within the endpoints.
                LEAST(
                    1.0,
                    GREATEST(
                        0.0,
                        (gs.x - h.screen_x1)
                        / NULLIF(
                            h.screen_x2 - h.screen_x1,
                            0.0
                        )
                    )
                ) AS t

            FROM heights h
            CROSS JOIN render_settings rs

            -- Expand each segment into screen columns.
            JOIN range(0, 320) AS gs(x)
              ON gs.x BETWEEN
                 GREATEST(
                     0,
                     FLOOR(LEAST(
                         h.screen_x1, h.screen_x2
                     ))
                 )
                 AND LEAST(
                     rs.screen_w - 1,
                     CEIL(GREATEST(
                         h.screen_x1, h.screen_x2
                     ))
                 )

            WHERE h.screen_x1 <> h.screen_x2
        ) e
    ) c
)
-- @test-cut: segment_columns


, column_crossings AS (
    SELECT
        col_x,
        depth_x,
        seg_id,
        fsec,
        bsec

    FROM segment_columns
    WHERE is_crossing
)
-- @test-cut: column_crossings


, crossing_events AS (
    -- Same-sector lines do not change the occupied sector.
    -- Identical transitions at exactly the same depth are one event.
    SELECT
        col_x,
        depth_x,
        MIN(fsec) AS fsec,
        MIN(bsec) AS bsec,
        COUNT(*) AS transition_count,
        (
            COUNT(fsec) = COUNT(*)
            AND MIN(fsec) = MAX(fsec)
        ) AS front_unambiguous
    FROM (
        SELECT DISTINCT
            col_x, depth_x, fsec, bsec
        FROM column_crossings
        WHERE fsec IS DISTINCT FROM bsec
    ) transitions
    GROUP BY col_x, depth_x
)
-- @test-cut: crossing_events

, ordered_crossings AS (
    SELECT col_x,
           cur.depth_x AS depth_x, cur.fsec AS fsec, cur.bsec AS bsec,
           cur.transition_count AS transition_count,
           cur.front_unambiguous AS front_unambiguous,
           prev.depth_x AS previous_depth, prev.bsec AS previous_sector
    FROM (
        SELECT col_x,
               LIST(STRUCT_PACK(depth_x := depth_x, fsec := fsec, bsec := bsec,
                                transition_count := transition_count,
                                front_unambiguous := front_unambiguous)
                    ORDER BY depth_x) AS events
        FROM crossing_events
        GROUP BY col_x
    ) l
    CROSS JOIN LATERAL (
        SELECT LIST_EXTRACT(l.events, n) AS cur,
               CASE WHEN n > 1 THEN LIST_EXTRACT(l.events, n-1) END AS prev
        FROM UNNEST(RANGE(1, LEN(l.events)+1)) AS idx(n)
    ) e
)
-- @test-cut: ordered_crossings


, crossing_continuity AS (
    SELECT
        c.col_x,
        c.depth_near,
        c.depth_x AS depth_far,
        c.fsec AS sector_id,

        CASE
            WHEN c.expected_sector IS NULL
                THEN 'missing_sector'
            WHEN NOT COALESCE(c.front_unambiguous, FALSE)
                THEN 'ambiguous_front'
            WHEN c.fsec <> c.expected_sector
                THEN 'disconnected'
            WHEN c.transition_count > 1
                THEN 'ambiguous_exit'
            WHEN c.bsec IS NULL
                THEN 'solid'
            ELSE 'portal'
        END AS event_kind

    FROM (
        SELECT
            o.*,
            GREATEST(rs.near, COALESCE(o.previous_depth, rs.near))
                AS depth_near,
            CASE
                WHEN o.previous_depth IS NULL THEN ps.id
                ELSE o.previous_sector
            END AS expected_sector

        FROM ordered_crossings o
        CROSS JOIN render_settings rs
        LEFT JOIN player_sector ps ON TRUE
    ) c
)
-- @test-cut: crossing_continuity


, sector_interval_checks AS (
    SELECT
        c.*,

        -- Only a validated portal can lead to another interval.
        -- The current event is excluded from this prefix check:
        -- the approach to a solid wall remains a valid interval.
        COALESCE(
            BOOL_AND(event_kind = 'portal') OVER (
                PARTITION BY col_x
                ORDER BY depth_far
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ),
            TRUE
        ) AS reachable

    FROM crossing_continuity c
)
-- @test-cut: sector_interval_checks


, sector_intervals AS (
    SELECT
        col_x,
        depth_near,
        depth_far,
        sector_id

    FROM sector_interval_checks
    WHERE reachable
      AND event_kind IN ('portal', 'solid', 'ambiguous_exit')
      AND depth_near < depth_far
)
-- @test-cut: sector_intervals


, plane_spans AS (
    SELECT
        col_x::USMALLINT AS col_x,
        y_start::UTINYINT AS y_start,
        y_end::UTINYINT AS y_end,
        depth_numerator,
        stable_id,
        color

    FROM (
        SELECT
            p.col_x,
            p.depth_numerator,
            p.stable_id,
            p.color,

            -- Inclusive integer coverage, clipped to the viewport.
            -- Explicit horizon exclusion protects later depth division.
            GREATEST(
                0,
                CEIL(LEAST(p.y_near, p.y_far)),
                CASE WHEN p.depth_numerator > 0
                     THEN FLOOR(p.cy) + 1 ELSE 0 END
            ) AS y_start,
            LEAST(
                p.screen_h - 1,
                FLOOR(GREATEST(p.y_near, p.y_far)),
                CASE WHEN p.depth_numerator < 0
                     THEN CEIL(p.cy) - 1 ELSE p.screen_h - 1 END
            ) AS y_end

        FROM (
            SELECT
                s.*,
                s.cy + s.depth_numerator / s.depth_near AS y_near,
                s.cy + s.depth_numerator / s.depth_far AS y_far

            FROM (
                SELECT
                    i.col_x,
                    i.depth_near,
                    i.depth_far,
                    rs.cy,
                    rs.screen_h,
                    rs.focal * (c.pz - p.plane_z) AS depth_numerator,

                    -- Disjoint from the wall IDs (seg_id * 4 + part).
                    -- Walls win exact depth ties.
                    (1::BIGINT << 40)
                        + i.sector_id::BIGINT * 2 + p.plane_kind
                        AS stable_id,

                    -- Floor = 60%, ceiling = 80% of clamped sector light.
                    (
                        LEAST(255, GREATEST(0, sec.light_level::INTEGER))
                        * (3 + p.plane_kind) // 5
                    )::UTINYINT AS color

                FROM sector_intervals i
                CROSS JOIN render_context rc
                JOIN sectors sec
                  ON sec.map_id = rc.map_id
                 AND sec.id = i.sector_id
                CROSS JOIN render_settings rs
                CROSS JOIN cam c
                CROSS JOIN LATERAL (
                    VALUES
                        (sec.floor_height, 0),
                        (sec.ceil_height, 1)
                ) AS p(plane_z, plane_kind)

                -- Only the interior-facing surface is considered.
                -- Sky is an ordinary flat ceiling in this baseline.
                WHERE (p.plane_kind = 0 AND p.plane_z < c.pz)
                   OR (p.plane_kind = 1 AND p.plane_z > c.pz)
            ) s
        ) p
    ) bounds

    -- Discard empty/off-screen spans before narrowing the row indices.
    WHERE y_start <= y_end
)
-- @test-cut: plane_spans


, column_boundaries AS (
    SELECT
        c.* EXCLUDE (scale, is_crossing),

        -- Project front sector boundaries.
        rs.cy - c.scale * (c.f_ceil - cam.pz)
            AS f_ceil_y,

        rs.cy - c.scale * (c.f_floor - cam.pz)
            AS f_floor_y,

        -- Project back sector boundaries.
        rs.cy - c.scale * (c.b_ceil - cam.pz)
            AS b_ceil_y,

        rs.cy - c.scale * (c.b_floor - cam.pz)
            AS b_floor_y

    FROM segment_columns c
    CROSS JOIN render_settings rs
    CROSS JOIN cam
)
-- @test-cut: column_boundaries

, wall_spans AS (
    -- Solid walls.
    SELECT
        c.seg_id,
        c.bsp_seq,
        c.col_x,
        c.depth_x,
        0::UTINYINT AS part,
        c.f_ceil_y AS y_top_f,
        c.f_floor_y AS y_bot_f,
        c.f_light

    FROM column_boundaries c

    WHERE c.bsec IS NULL
      AND c.f_ceil > c.f_floor

    UNION ALL

    -- Upper walls.
    SELECT
        c.seg_id,
        c.bsp_seq,
        c.col_x,
        c.depth_x,
        1::UTINYINT AS part,
        c.f_ceil_y AS y_top_f,
        LEAST(c.b_ceil_y, c.f_floor_y) AS y_bot_f,
        c.f_light

    FROM column_boundaries c

    WHERE c.bsec IS NOT NULL
      AND c.f_ceil > c.f_floor
      AND c.b_ceil < c.f_ceil
      AND NOT (c.f_is_sky AND c.b_is_sky)

    UNION ALL

    -- Lower walls.
    SELECT
        c.seg_id,
        c.bsp_seq,
        c.col_x,
        c.depth_x,
        2::UTINYINT AS part,
        GREATEST(c.b_floor_y, c.f_ceil_y) AS y_top_f,
        c.f_floor_y AS y_bot_f,
        c.f_light

    FROM column_boundaries c

    WHERE c.bsec IS NOT NULL
      AND c.f_ceil > c.f_floor
      AND c.b_floor > c.f_floor
)
-- @test-cut: wall_spans

, clamped_spans AS (
    SELECT
        s.seg_id,
        s.bsp_seq,
        s.col_x,
        s.depth_x,
        s.part,
        s.y_start::UTINYINT AS y_start,
        s.y_end::UTINYINT AS y_end,
        s.f_light

    FROM (
        SELECT
            w.* EXCLUDE (y_top_f, y_bot_f),

            -- Clip and round the vertical boundaries.
            CEIL(GREATEST(0, w.y_top_f)) AS y_start,
            FLOOR(LEAST(rs.screen_h - 1, w.y_bot_f))
                AS y_end

        FROM wall_spans w
        CROSS JOIN render_settings rs
    ) s

    -- Discard empty spans before narrowing.
    WHERE s.y_start <= s.y_end
)
-- @test-cut: clamped_spans

, wall_fragments AS (
    SELECT
        (ys.y::INTEGER * 320 + s.col_x::INTEGER)::USMALLINT AS pixel_id,
        s.depth_x AS depth,
        s.stable_id,
        s.color

    FROM (
        SELECT
            col_x,
            y_start,
            y_end,
            depth_x,

            -- Deterministic ordering for equal depths.
            seg_id::BIGINT * 4 + part AS stable_id,

            -- Simple sector-light grayscale.
            LEAST(255, GREATEST(0, f_light))::UTINYINT
                AS color

        FROM clamped_spans
    ) s

    -- Expand each span into individual pixels.
    JOIN range(0, 168) AS ys(y)
        ON ys.y BETWEEN s.y_start AND s.y_end
)
-- @test-cut: wall_fragments

, resolved_pixels AS (
    SELECT
        pixel_id,
        ARG_MIN(
            color,
            STRUCT_PACK(
                depth := depth,
                stable_id := stable_id,
                color := color
            )
        ) AS color
    FROM wall_fragments
    GROUP BY pixel_id
)
-- @test-cut: resolved_pixels

, framebuffer AS (
    SELECT
        g.pixel_id,
        COALESCE(p.color, 0::UTINYINT) AS color
    FROM flat_pixel_grid g
    LEFT JOIN resolved_pixels p
      ON p.pixel_id = g.pixel_id
)

, wall_frame AS (SELECT
    UNHEX(
        STRING_AGG(
            LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1),
            '' ORDER BY f.pixel_id
        )
    ) AS frame_gray
FROM framebuffer f
CROSS JOIN flat_color_lut l)
, plane_summary AS (SELECT COUNT(*) AS span_count,
    COALESCE(SUM(y_end::INTEGER - y_start::INTEGER + 1),0) AS candidate_pixels,
    COALESCE(SUM(HASH(col_x,y_start,y_end,depth_numerator,stable_id,color)),0) AS span_hash_sum,
    COALESCE(BIT_XOR(HASH(col_x,y_start,y_end,depth_numerator,stable_id,color)),0) AS span_hash_xor FROM plane_spans)
SELECT w.frame_gray, p.* FROM wall_frame w CROSS JOIN plane_summary p;
