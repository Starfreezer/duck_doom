WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT UNHEX(STRING_AGG(LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1), '' ORDER BY f.y, f.x)) AS frame_gray
FROM framebuffer f CROSS JOIN fb02b1_lut l;
