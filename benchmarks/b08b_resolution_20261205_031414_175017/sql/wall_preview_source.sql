-- For Testing early color output not relevant to final renderer
-- used in test_renderer_framebuffer
, preview_resolved AS (
    SELECT
        x,
        y,
        light_index,
        palette_index

    FROM colored

    -- Keep the nearest fragment for each screen pixel.
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY x, y
        ORDER BY depth, stable_id,
                 light_index, palette_index
    ) = 1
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
