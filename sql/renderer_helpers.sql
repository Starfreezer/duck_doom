-- Renderer lighting helpers.

CREATE OR REPLACE TEMP MACRO doom_light_index(
    p_sector_light,
    p_extra,
    p_attenuation
) AS (
    GREATEST(
        0,
        LEAST(
            31,
            (
                15 - LEAST(
                    15,
                    GREATEST(
                        0,
                        FLOOR(p_sector_light / 16.0)::int
                        + p_extra
                    )
                )
            ) * 4 - p_attenuation
        )
    )
);

CREATE OR REPLACE TEMP MACRO doom_light_scale(
    p_depth
) AS (
    FLOOR(
        LEAST(
            47,
            GREATEST(
                0,
                2560.0 / NULLIF(p_depth, 0.0)
            )
        ) / 2.0
    )::int
);
