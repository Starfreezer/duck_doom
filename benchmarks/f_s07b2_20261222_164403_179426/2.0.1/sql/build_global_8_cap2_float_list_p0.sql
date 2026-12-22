WITH k AS (WITH q AS (
       SELECT a.*, t.q4::INTEGER AS q4, t.q4::DOUBLE / 4 / (SELECT MAX(extent) FROM sprite_scale_assets) AS scale_step
       FROM sprite_scale_assets a CROSS JOIN (VALUES (32)) t(q4)
    ), k AS (
       SELECT q.*, b.bin::INTEGER AS bin, b.bin * scale_step AS scale, x.px::INTEGER AS px,y.py::INTEGER AS py,
              x.px::DOUBLE/1 AS ax,y.py::DOUBLE/1 AS ay
       FROM q CROSS JOIN LATERAL range(1, floor(2/scale_step+0.5)::BIGINT+1) b(bin)
       CROSS JOIN range(1) x(px) CROSS JOIN range(1) y(py)
    ) SELECT k.*, (((k.asset_id::BIGINT * 64 + k.q4) * 65536 + k.bin) * 16 + k.px * 4 + k.py) AS lookup_key FROM k), r AS (
          SELECT k.asset_id,k.q4,k.bin,k.px,k.py,k.lookup_key, CASE WHEN k.flipped THEN k.width-1-r.x ELSE r.x END::INTEGER AS u,
              r.y_start::INTEGER AS v0,r.y_end::INTEGER AS v1,
              k.scale,k.left_offset,k.top_offset
          FROM k JOIN sprite_opaque_runs r USING(lump_name)
        ) SELECT asset_id,q4,bin,px,py,lookup_key,u,v0,v1,
             (u-left_offset)*scale AS x0,(u+1-left_offset)*scale AS x1,
             (v0-top_offset)*scale AS y0,(v1-top_offset)*scale AS y1 FROM r