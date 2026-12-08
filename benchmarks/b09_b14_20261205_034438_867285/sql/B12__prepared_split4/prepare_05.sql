PREPARE bopt_stmt_5 AS INSERT INTO bopt_cut_colored
WITH RECURSIVE clamped_spans_lit AS  (
SELECT * FROM bopt_cut_clamped_spans_lit
),
wall_columns_tex AS  (
SELECT
        c.*,
        uv.u_i,
        m.palette_indices AS tex_column

    FROM clamped_spans_lit c

    CROSS JOIN LATERAL (
        SELECT
            FLOOR(
                c.u_col - c.tex_w
                * FLOOR(c.u_col / c.tex_w)
            )::int AS u_i
    ) uv

     
     
    LEFT JOIN wall_texture_columns m
      ON m.name = c.tex
     AND m.col = uv.u_i

    WHERE c.tex IS NOT NULL
      AND c.tex <> '-'
),
fragments AS  (
SELECT
        c.seg_id,
        c.part,
        c.tex,
        c.tex_column,

        c.light_index,
        c.stable_id,

        c.screen_x_clamped AS x,
        gs.y AS y,
        c.depth_x AS depth,

        c.u_i,

         
        (
            (
                FLOOR(
                    c.v0 + (gs.y - c.y_start) * c.v_step
                )::int % c.tex_h
                + c.tex_h
            ) % c.tex_h
        ) AS v_i,

        c.f_light AS sector_light,
        c.fsec AS sector_id

    FROM wall_columns_tex c

    CROSS JOIN LATERAL
        generate_series(c.y_start, c.y_end) AS gs(y)
),
wall_tex AS  (
SELECT
        f.x,
        f.y,
        f.depth,
        f.light_index,
        f.stable_id,

         
         
        COALESCE(
            f.tex_column[f.v_i + 1],
            0
        )::UTINYINT AS palette_index

    FROM fragments f
),
colored AS  (
SELECT
        w.x,
        w.y,
        w.depth,
        w.light_index,
        w.palette_index,
        w.stable_id

    FROM wall_tex w
)
SELECT * FROM colored
