WITH wall_fragments AS (SELECT x, y, depth, stable_id, color FROM fb02b2_spawn_00)
, resolved_pixels AS (
    SELECT (y::INTEGER * 320 + x::INTEGER)::USMALLINT AS pixel_id, ARG_MIN(color, STRUCT_PACK(depth := depth, stable_id := stable_id, color := color)) AS color
    FROM wall_fragments GROUP BY pixel_id
)
, framebuffer AS (
    SELECT g.pixel_id, COALESCE(p.color, 0::UTINYINT) AS color
    FROM flat_pixel_grid g LEFT JOIN resolved_pixels p ON p.pixel_id = g.pixel_id
)
SELECT UNHEX(STRING_AGG(LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1), '' ORDER BY f.pixel_id)) AS frame_gray
FROM framebuffer f CROSS JOIN fb02b1_lut l;
