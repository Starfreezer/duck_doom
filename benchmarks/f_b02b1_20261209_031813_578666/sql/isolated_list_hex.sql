WITH framebuffer AS (SELECT x,y,color FROM fb02b1_spawn_00)
SELECT UNHEX(ARRAY_TO_STRING(LIST(LPAD(HEX(color),2,'0') ORDER BY y,x),'')) AS frame_gray FROM framebuffer;
