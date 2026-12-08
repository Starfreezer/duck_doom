WITH RECURSIVE render_context AS  (
SELECT $1::int AS map_id,
           $2::int AS player_thing_id,
            
           $3::int AS skill,
           CASE WHEN $3::int <= 1 THEN 1
                WHEN $3::int = 2 THEN 2
                ELSE 4 END AS skill_bit
),
pos AS  (
SELECT $4::float8 AS x,
           $5::float8 AS y,
           $6::float8 AS z,
           $7::float8 AS angle
),
render_settings AS  (
SELECT
      320::int  AS screen_w,
      168::int  AS screen_h,   
      radians(90.0)::float8 AS fov_rad,
      (screen_w/2.0) AS cx,
      (screen_h/2.0) AS cy,
      (screen_w/2.0)/tan(fov_rad/2.0) AS focal,
      tan(fov_rad/2.0)::float8 AS tan_half_fov,
      1e-3 AS near,
       
       
       
       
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
),
cam AS  (
SELECT
        pos.x AS px,
        pos.y AS py,
        pos.z AS pz,   
        radians(pos.angle) AS view_rad
    FROM pos
),
weapon_runtime AS  (
SELECT rc.map_id, rc.player_thing_id,
           COALESCE(w.sx, 1) AS sx,
           COALESCE(w.sy, 32) AS sy,

            
           CASE WHEN COALESCE(ps2.light_amp_tics, 0) > 0 THEN 16
                ELSE COALESCE(w.flash_seq_index, -1) + 1
           END AS extra_light,

            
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
),
seg_light_bias AS  (
SELECT
        s.seg_id,
        s.light_bias
    FROM render_segs s
    CROSS JOIN render_context rc
    WHERE s.map_id = rc.map_id
),
columns AS  (
SELECT * FROM bopt_cut_columns
),
per_column AS  (
SELECT
        c.*,

        iv.invx,
        iv.u_over_x,

        1.0 / NULLIF(iv.invx, 0.0) AS depth_x,

        iv.u_over_x
            / NULLIF(iv.invx, 0.0) AS u_col,

         
        rs.focal * iv.invx AS scale

    FROM columns c

    CROSS JOIN render_settings rs

    CROSS JOIN LATERAL (
        SELECT
             
            c.invx1
                + c.t * (c.invx2 - c.invx1)
                AS invx,

             
            c.u1 * c.invx1
                + c.t * (
                    c.u2 * c.invx2 - c.u1 * c.invx1
                ) AS u_over_x
    ) iv
),
vertical AS  (
SELECT
        p.*,

        c.pz AS view_z,
        rs.cy AS screen_cy,

         
        rs.cy - p.scale * (p.z_top - c.pz)
            AS y_top_f,

        rs.cy - p.scale * (p.z_bot - c.pz)
            AS y_bot_f,

         
        p.v_anchor_base
            + CASE WHEN p.v_anchor_add_tex_h
                   THEN p.tex_h
                   ELSE 0
              END AS v_anchor_z

    FROM per_column p

    CROSS JOIN render_settings rs
    CROSS JOIN cam c
),
clamped_spans AS  (
SELECT
        t.*,

         
        t.v_anchor_z
            - (
                t.view_z
                + (t.screen_cy - t.y_start)
                  / NULLIF(t.scale, 0.0)
              )
            + t.y_offset::DOUBLE AS v0,

         
        1.0 / NULLIF(t.scale, 0.0) AS v_step

    FROM (
        SELECT
            v.*,

             
            CEIL(
                GREATEST(
                    0.0,
                    LEAST(v.y_top_f, v.y_bot_f)
                )
            )::int AS y_start,

             
            FLOOR(
                LEAST(
                    rs.screen_h - 1.0,
                    GREATEST(v.y_top_f, v.y_bot_f)
                )
            )::int AS y_end

        FROM vertical v

        CROSS JOIN render_settings rs

         
        WHERE LEAST(v.y_top_f, v.y_bot_f) < rs.screen_h
          AND GREATEST(v.y_top_f, v.y_bot_f) >= 0
    ) t

     
    WHERE t.y_end >= t.y_start
),
clamped_spans_lit AS  (
SELECT
        c.*,

         
        CASE WHEN wr.invuln
             THEN rs.light_index_invuln
             ELSE doom_light_index(
                 c.f_light,
                 b.light_bias + wr.extra_light,
                 doom_light_scale(c.depth_x)
             )
        END AS light_index,

         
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
),
wall_columns_tex AS  (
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

     
     
    LEFT JOIN wall_texture_columns m
      ON m.name = c.tex
     AND m.col = uv.u_i

    WHERE c.tex IS NOT NULL
      AND c.tex <> '-'
),
fragments AS  (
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
),
wall_tex AS  (
SELECT
        f.x,
        f.y,
        f.depth,
        f.light_index,
        f.stable_id,

         
         
        COALESCE(
            f.tex_column[f.v_i + 1],
            0
        )::UTINYINT AS palette_index

    FROM fragments f
),
colored AS  (
SELECT
        w.x,
        w.y,
        w.depth,
        w.light_index,
        w.palette_index,
        w.stable_id

    FROM wall_tex w
),
preview_resolved AS  (
SELECT x,y,winner.light_index AS light_index,winner.palette_index AS palette_index
        FROM (SELECT x,y,ARG_MIN(struct_pack(light_index := light_index,palette_index := palette_index),
        struct_pack(depth := depth,stable_id := stable_id,light_index := light_index,palette_index := palette_index)) AS winner
        FROM colored GROUP BY x,y) w
),
preview_colored AS  (
SELECT
        r.x,
        r.y,
        cm.rgb

    FROM preview_resolved r

    LEFT JOIN colormap_rgb cm
      ON cm.pal = 0
     AND cm.level = r.light_index
     AND cm.palette_index = r.palette_index
),
preview_framebuffer AS  (
SELECT
        sx.x,
        sy.y,

         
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
SELECT unhex(string_agg(hex(rgb), '' ORDER BY y,x)) AS frame_rgb FROM preview_framebuffer
