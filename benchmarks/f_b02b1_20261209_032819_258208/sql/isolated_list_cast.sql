WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT CAST(LIST(color ORDER BY y,x) AS BLOB) AS frame_gray FROM framebuffer;
