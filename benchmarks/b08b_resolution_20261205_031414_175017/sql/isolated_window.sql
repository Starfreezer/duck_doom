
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

SELECT COUNT(*), BIT_XOR(HASH(x::BIGINT, y::BIGINT,
                            light_index::BIGINT, palette_index::BIGINT))
FROM preview_resolved
