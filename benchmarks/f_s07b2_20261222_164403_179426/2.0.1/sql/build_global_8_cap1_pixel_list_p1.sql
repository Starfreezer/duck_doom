WITH k AS (WITH q AS (
       SELECT a.*, t.q4::INTEGER AS q4, t.q4::DOUBLE / 4 / (SELECT MAX(extent) FROM sprite_scale_assets) AS scale_step
       FROM sprite_scale_assets a CROSS JOIN (VALUES (32)) t(q4)
    ), k AS (
       SELECT q.*, b.bin::INTEGER AS bin, b.bin * scale_step AS scale, x.px::INTEGER AS px,y.py::INTEGER AS py,
              x.px::DOUBLE/1 AS ax,y.py::DOUBLE/1 AS ay
       FROM q CROSS JOIN LATERAL range(1, floor(1/scale_step+0.5)::BIGINT+1) b(bin)
       CROSS JOIN range(1) x(px) CROSS JOIN range(1) y(py)
    ) SELECT k.*, (((k.asset_id::BIGINT * 64 + k.q4) * 65536 + k.bin) * 16 + k.px * 4 + k.py) AS lookup_key FROM k), cols AS (
       SELECT k.*, x.dx::INTEGER AS dx,
       least(k.width-1,greatest(0,floor((x.dx-(k.ax-k.scale*k.left_offset))/k.scale)::INTEGER)) AS u
       FROM k CROSS JOIN LATERAL range(floor(k.ax-k.scale*k.left_offset)::BIGINT,
                ceil(k.ax+k.scale*(k.width-k.left_offset))::BIGINT) x(dx)
    ), spans AS (
       SELECT k.asset_id,k.q4,k.bin,k.px,k.py,k.lookup_key,k.dx,(CASE WHEN r.y_start=0 THEN FLOOR(k.ay-k.scale*k.top_offset)
      WHEN r.y_start=k.height THEN CEIL(k.ay+k.scale*(k.height-k.top_offset))
      WHEN (CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_start))-1-(k.ay-k.scale*k.top_offset))/(k.scale) >= r.y_start THEN CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_start))-1
      WHEN (CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_start))-(k.ay-k.scale*k.top_offset))/(k.scale) < r.y_start THEN CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_start))+1
      ELSE CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_start)) END)::INTEGER AS lo,(CASE WHEN r.y_end=0 THEN FLOOR(k.ay-k.scale*k.top_offset)
      WHEN r.y_end=k.height THEN CEIL(k.ay+k.scale*(k.height-k.top_offset))
      WHEN (CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_end))-1-(k.ay-k.scale*k.top_offset))/(k.scale) >= r.y_end THEN CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_end))-1
      WHEN (CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_end))-(k.ay-k.scale*k.top_offset))/(k.scale) < r.y_end THEN CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_end))+1
      ELSE CEIL((k.ay-k.scale*k.top_offset)+(k.scale)*(r.y_end)) END)::INTEGER AS hi
       FROM cols k JOIN sprite_opaque_runs r ON k.lump_name=r.lump_name
        AND r.x=CASE WHEN k.flipped THEN k.width-1-k.u ELSE k.u END
    ) SELECT asset_id,q4,bin,px,py,lookup_key,dx,y.dy::INTEGER AS dy FROM spans CROSS JOIN LATERAL range(lo,hi) y(dy) WHERE lo<hi