WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT UNHEX(STRING_AGG(l.hex_color, '' ORDER BY f.y, f.x)) AS frame_gray
FROM framebuffer f JOIN fb02b1_colors l ON f.color = l.color;
