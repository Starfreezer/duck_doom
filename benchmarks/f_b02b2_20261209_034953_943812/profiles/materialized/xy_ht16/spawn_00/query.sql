WITH wall_fragments AS (SELECT x, y, depth, stable_id, color FROM fb02b2_spawn_00)
, resolved_pixels AS (
    SELECT x, y, ARG_MIN(color, STRUCT_PACK(depth := depth, stable_id := stable_id, color := color)) AS color
    FROM wall_fragments GROUP BY x, y
)
, framebuffer AS (
    SELECT g.x, g.y, COALESCE(p.color, 0::UTINYINT) AS color
    FROM flat_pixel_grid g LEFT JOIN resolved_pixels p ON p.x = g.x AND p.y = g.y
)
SELECT UNHEX(STRING_AGG(LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1), '' ORDER BY f.y, f.x)) AS frame_gray
FROM framebuffer f CROSS JOIN fb02b1_lut l;
