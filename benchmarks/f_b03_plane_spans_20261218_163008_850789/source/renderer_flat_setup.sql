-- Run once per renderer connection, not once per frame.
-- Includes x and y so the earlier flat renderer can still use the grid.
CREATE OR REPLACE TEMP TABLE flat_pixel_grid AS
SELECT
    i::USMALLINT AS pixel_id,
    (i % 320)::USMALLINT AS x,
    (i // 320)::UTINYINT AS y
FROM range(53760) AS r(i);

-- Single-row lookup table. Format the 256 possible colors only once.
CREATE OR REPLACE TEMP TABLE flat_color_lut AS
SELECT LIST(PRINTF('%02x', i) ORDER BY i) AS hex_colors
FROM range(256) AS r(i);
