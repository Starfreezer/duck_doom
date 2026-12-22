-- Run once per renderer connection after sprite_pixels has been populated.
-- Re-run if source sprite assets change; never execute per frame.
-- Every row in sprite_pixels is opaque, including palette index zero.
-- Run endpoints are half-open: [y_start, y_end).
CREATE OR REPLACE TEMP TABLE sprite_opaque_runs AS
WITH numbered_pixels AS (
    SELECT
        lump_name,
        x,
        y,

        y::BIGINT - ROW_NUMBER() OVER (
            PARTITION BY lump_name, x
            ORDER BY y
        ) AS run_group

    FROM sprite_pixels
)

SELECT
    lump_name,
    x,
    MIN(y)::SMALLINT AS y_start,
    (MAX(y)::INTEGER + 1)::SMALLINT AS y_end

FROM numbered_pixels
GROUP BY lump_name, x, run_group;
