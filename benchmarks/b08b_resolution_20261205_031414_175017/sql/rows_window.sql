
WITH colored AS (SELECT * FROM b08_fragments),
render_settings AS (SELECT 320 AS screen_w, 168 AS screen_h)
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

SELECT x, y, light_index, palette_index
FROM preview_resolved ORDER BY y, x
