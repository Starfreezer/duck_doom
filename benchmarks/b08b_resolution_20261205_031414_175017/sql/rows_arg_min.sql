
WITH colored AS (SELECT * FROM b08_fragments),
render_settings AS (SELECT 320 AS screen_w, 168 AS screen_h)

, preview_resolved AS (
    SELECT x, y, winner.light_index AS light_index,
           winner.palette_index AS palette_index
    FROM (
        SELECT x, y, ARG_MIN(
            struct_pack(light_index := light_index,
                        palette_index := palette_index),
            struct_pack(depth := depth, stable_id := stable_id,
                        light_index := light_index,
                        palette_index := palette_index)
        ) AS winner
        FROM colored GROUP BY x, y
    ) w
)

SELECT x, y, light_index, palette_index
FROM preview_resolved ORDER BY y, x
