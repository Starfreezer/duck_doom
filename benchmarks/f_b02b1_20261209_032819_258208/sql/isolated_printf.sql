WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)


SELECT
    UNHEX(
        STRING_AGG(
            PRINTF('%02x', color),
            '' ORDER BY y, x
        )
    ) AS frame_gray

FROM framebuffer;

