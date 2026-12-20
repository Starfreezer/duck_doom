WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
, packed_rows AS (
 SELECT f.y, UNHEX(STRING_AGG(l.hex_color, '' ORDER BY f.x)) AS row_value
 FROM framebuffer f JOIN fb02b1_colors l ON f.color = l.color GROUP BY f.y
)
SELECT LIST_REDUCE(LIST(row_value ORDER BY y), lambda a,b: a || b) AS frame_gray FROM packed_rows;
