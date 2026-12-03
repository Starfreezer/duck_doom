-- Vertical Projection for wireframe example to debug
SELECT
    h.seg_id,
    h.screen_x1,
    h.screen_x2,

    -- Front sector ceiling and floor at endpoint 1.
    rs.cy - rs.focal * (h.f_ceil - c.pz) * h.invx1 AS f_top1,
    rs.cy - rs.focal * (h.f_floor - c.pz) * h.invx1 AS f_bottom1,

    -- front sector ceiling and floor at endpoint 2.
    rs.cy - rs.focal * (h.f_ceil - c.pz) * h.invx2 AS f_top2,
    rs.cy - rs.focal * (h.f_floor - c.pz) * h.invx2 AS f_bottom2,

    -- Back sector ceiling and floor at endpoint 1.
    rs.cy - rs.focal * (h.b_ceil - c.pz) * h.invx1 AS b_top1,
    rs.cy - rs.focal * (h.b_floor - c.pz) * h.invx1 AS b_bottom1,

    -- Back sector ceiling and floor at endpoint 2.
    rs.cy - rs.focal * (h.b_ceil - c.pz) * h.invx2 AS b_top2,
    rs.cy - rs.focal * (h.b_floor - c.pz) * h.invx2 AS b_bottom2

FROM heights h
CROSS JOIN cam c
CROSS JOIN render_settings rs

WHERE h.f_ceil > h.f_floor

ORDER BY h.seg_id;
