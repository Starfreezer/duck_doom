-- For Testing early color output not relevant to final renderer
-- used in test_renderer_framebuffer
, preview_resolved AS (
    SELECT
        x,
        y,
        winner.light_index AS light_index,
        winner.palette_index AS palette_index

    FROM (
        SELECT
            x,
            y,

            -- Retrieve the color information belonging
            -- to the smallest fragment ordering key.
            ARG_MIN(
                struct_pack(
                    light_index := light_index,
                    palette_index := palette_index
                ),
                struct_pack(
                    depth := depth,
                    stable_id := stable_id,
                    light_index := light_index,
                    palette_index := palette_index
                )
            ) AS winner

        FROM colored
        GROUP BY x, y
    ) w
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
