-- Static grid for Doom's 320x168 world viewport.
CREATE TEMP TABLE IF NOT EXISTS flat_pixel_grid AS
SELECT
    i::USMALLINT AS pixel_id,
    (i % 320)::USMALLINT AS x,
    (i // 320)::UTINYINT AS y
FROM range(53760) AS r(i);

