WITH a AS (SELECT * FROM b05_a WHERE k < $1::INTEGER),
        j AS (SELECT a.k, a.v*b.w AS v FROM a JOIN b05_b b USING(k)),
        g AS (SELECT k, SUM(v)::BIGINT v FROM j GROUP BY k)
        SELECT SUM(g.v)::BIGINT FROM g JOIN b05_b b USING(k) WHERE b.w >= 0