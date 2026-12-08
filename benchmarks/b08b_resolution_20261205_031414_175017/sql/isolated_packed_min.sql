
WITH colored AS (SELECT * FROM b08_fragments),
render_settings AS (SELECT 320 AS screen_w, 168 AS screen_h)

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

SELECT COUNT(*), BIT_XOR(HASH(x::BIGINT, y::BIGINT,
                            light_index::BIGINT, palette_index::BIGINT))
FROM preview_resolved
