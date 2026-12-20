WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT UNHEX(STRING_AGG(LPAD(HEX(f.color), 2, '0'), '' ORDER BY f.y, f.x)) AS frame_gray
FROM framebuffer f;
