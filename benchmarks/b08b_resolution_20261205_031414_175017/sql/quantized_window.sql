
WITH colored AS (SELECT * FROM b08_fragments),
render_settings AS (SELECT 320 AS screen_w, 168 AS screen_h)

, preview_resolved AS (
    SELECT x, y, light_index, palette_index
    FROM colored
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY x, y
        ORDER BY (GREATEST(0.0::DOUBLE, LEAST(depth, 131071.0))*4096)::BIGINT, LEAST(65535::BIGINT, GREATEST(0::BIGINT, stable_id::BIGINT + 32768)), light_index, palette_index
    ) = 1
)

SELECT x, y, light_index, palette_index
FROM preview_resolved ORDER BY y, x
