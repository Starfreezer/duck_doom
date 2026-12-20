WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
, packed_rows AS (
 SELECT f.y, LIST_REDUCE(LIST(l.byte_color ORDER BY f.x), lambda a,b: a || b) AS row_value
 FROM framebuffer f JOIN fb02b1_colors l ON f.color = l.color GROUP BY f.y
)
SELECT LIST_REDUCE(LIST(row_value ORDER BY y), lambda a,b: a || b) AS frame_gray FROM packed_rows;
