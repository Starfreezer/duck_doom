"""Crossing candidates, not yet resolved sector transitions.

Run standalone with unittest or together with the existing pytest suite.
"""
import math
from pathlib import Path
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_late.sql"
FIELDS = ("col_x", "depth_x", "seg_id", "fsec", "bsec")
WIDTH = 320
FOCAL = 160.0
NEAR = 1e-3


def cut(stage):
    marker = f"-- @test-cut: {stage}"
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def section(after, stage, setup, projection):
    start = cut(after)
    end = cut(stage)
    assert end.startswith(start)
    return setup + end[len(start):] + "\n" + projection


def ray_reference(segments):
    """Solve lateral = q * forward directly in view space.

    No endpoint projection, interpolation or raster bounds.
    Inputs are (seg_id, x1, y1, x2, y2, fsec, bsec).
    """
    out = []
    for sid, x1, y1, x2, y2, fsec, bsec in segments:
        dx, dy = x2 - x1, y2 - y1
        for col in range(WIDTH):
            q = (col - 160) / FOCAL
            denom = dy - q * dx
            if denom == 0:
                # Parallel/collinear rays have no unique intersection.
                continue
            t = (q * x1 - y1) / denom
            # A mathematically exact endpoint can round one ULP outside
            # [0, 1] in this independent solution. Snap only roundoff.
            if t < -1e-12 or t > 1 + 1e-12:
                continue
            t = min(1.0, max(0.0, t))
            depth = x1 + t * dx
            if depth >= NEAR:
                out.append((col, depth, sid, fsec, bsec))
    return sorted(out, key=lambda row: (row[0], row[2]))


class TestColumnCrossings(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TEMP TABLE render_segs (
                seg_id INTEGER, map_id INTEGER, fsec INTEGER, bsec INTEGER,
                f_floor SMALLINT, f_ceil SMALLINT, f_light SMALLINT,
                f_ceil_tex VARCHAR, b_floor SMALLINT, b_ceil SMALLINT,
                b_light SMALLINT, b_ceil_tex VARCHAR, mid_tex VARCHAR
            );
            CREATE TEMP TABLE test_viewspace (
                seg_id INTEGER, map_id INTEGER, bsp_seq BIGINT,
                x1 DOUBLE, y1 DOUBLE, x2 DOUBLE, y2 DOUBLE
            )
        """)

    def geometry(self, segments):
        setup = """
            WITH render_settings AS (
                SELECT 320::INTEGER screen_w, 168::INTEGER screen_h,
                       160.0::DOUBLE cx, 84.0::DOUBLE cy,
                       160.0::DOUBLE focal, 0.001::DOUBLE near
            ), cam AS (SELECT 41.0::DOUBLE pz),
            player_sector AS (SELECT 1::INTEGER AS id),
            render_context AS (SELECT 1::INTEGER AS map_id),
            sectors AS (
                SELECT 1::INTEGER AS map_id, 1::INTEGER AS id,
                       0::SMALLINT AS floor_height, 128::SMALLINT AS ceil_height,
                       160::SMALLINT AS light_level
            ),
            viewspace AS (SELECT * FROM test_viewspace)
        """
        for sid, x1, y1, x2, y2, fsec, bsec in segments:
            self.con.execute("INSERT INTO test_viewspace VALUES (?,1,1,?,?,?,?)",
                             [sid, x1, y1, x2, y2])
            self.con.execute("""
                INSERT INTO render_segs VALUES
                (?,1,?,?,0,128,160,'NONE',?,?,?,'NONE','-')
            """, [sid, fsec, bsec, None if bsec is None else 24,
                  None if bsec is None else 96, None if bsec is None else 100])
        return setup

    def crossings(self, setup):
        query = section("viewspace", "column_crossings", setup,
                        "SELECT * FROM column_crossings ORDER BY col_x, seg_id")
        res = self.con.execute(query)
        self.assertEqual(tuple(d[0] for d in res.description), FIELDS)
        self.assertEqual(tuple(str(d[1]) for d in res.description),
                         ("INTEGER", "DOUBLE", "INTEGER", "INTEGER", "INTEGER"))
        return res.fetchall()

    def compare(self, segments, actual):
        expected = ray_reference(segments)
        self.assertEqual(len(expected), len(actual))
        for e, a in zip(expected, actual):
            self.assertEqual((e[0], *e[2:]), (a[0], *a[2:]))
            self.assertTrue(math.isclose(e[1], a[1], rel_tol=1e-10, abs_tol=1e-10))
            self.assertGreaterEqual(a[1], NEAR * (1 - 1e-10))

    def test_fractional_edges_keep_wall_coverage(self):
        segments = [(1, 160, -9.8, 160, -7.2, 1, None)]
        setup = self.geometry(segments)
        rows = self.crossings(setup)
        self.compare(segments, rows)
        self.assertEqual([r[0] for r in rows], [151, 152])
        wall_sql = section("viewspace", "segment_columns", setup,
                           "SELECT col_x, is_crossing FROM segment_columns ORDER BY col_x")
        self.assertEqual(self.con.execute(wall_sql).fetchall(),
                         [(150, False), (151, True), (152, True), (153, False)])
        bound_sql = section("viewspace", "column_boundaries", setup,
                            "SELECT * FROM column_boundaries ORDER BY col_x")
        result = self.con.execute(bound_sql)
        self.assertNotIn("is_crossing", [d[0] for d in result.description])
        self.assertEqual([r[3] for r in result.fetchall()], [150, 151, 152, 153])

    def test_portal_chain(self):
        segments = [(12, 100, -100, 100, 100, 1, 2),
                    (24, 250, -250, 250, 250, 2, 3),
                    (37, 400, -400, 400, 400, 3, None)]
        actual = self.crossings(self.geometry(segments))
        self.compare(segments, actual)
        center = [r for r in actual if r[0] == 160]
        self.assertEqual(center, [(160, 100.0, 12, 1, 2),
                                  (160, 250.0, 24, 2, 3),
                                  (160, 400.0, 37, 3, None)])

    def test_shared_vertex_and_duplicates_are_preserved(self):
        segments = [(1, 160, -40, 160, 0, 1, 2),
                    (2, 160, 0, 160, 40, 1, 3),
                    (3, 160, 0, 160, 40, 1, 3)]
        actual = self.crossings(self.geometry(segments))
        self.compare(segments, actual)
        self.assertEqual([r[2] for r in actual if r[0] == 160], [1, 2, 3])

    def test_perspective_reversed_offscreen_and_same_sector(self):
        segments = [(1, 90, -32, 235, 90, 1, 2),
                    (2, 235, 90, 90, -32, 2, 1),
                    (3, 100, -200, 200, -300, 1, None),
                    (4, 100, 200, 200, 300, 1, None),
                    (5, 200, -40, 200, 41, 5, 5)]
        self.compare(segments, self.crossings(self.geometry(segments)))

    def test_near_clip_and_degenerate(self):
        segments = [(1, -30, -21, 100, 30, 1, 2),
                    (2, 0.0002, -1, 50, 20, 2, None),
                    (3, -20, -8, -5, 6, 1, None),
                    (4, 20, 0, 80, 0, 1, 2),
                    (5, 20, 0, 20, 0, 1, None)]
        self.compare(segments, self.crossings(self.geometry(segments)))

    def test_empty(self):
        self.assertEqual(self.crossings(self.geometry([])), [])


if __name__ == "__main__":
    unittest.main()
