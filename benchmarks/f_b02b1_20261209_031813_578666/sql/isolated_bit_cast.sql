WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT CAST(CAST(STRING_AGG(l.bits,'' ORDER BY f.y,f.x) AS BIT) AS BLOB) AS frame_gray FROM framebuffer f JOIN fb02b1_colors l ON f.color = l.color;
