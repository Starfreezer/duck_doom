WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT UNHEX(STRING_AGG(SUBSTR(HEX(256 + f.color::INTEGER), 2, 2), '' ORDER BY f.y, f.x)) AS frame_gray
FROM framebuffer f;
