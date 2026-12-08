PREPARE bopt_stmt_6 AS WITH RECURSIVE render_settings AS  (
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
colored AS  (
SELECT * FROM bopt_cut_colored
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
