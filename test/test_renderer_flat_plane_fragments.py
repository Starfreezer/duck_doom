"""One fragment per covered sample of each plane span.

Standalone unittest tests require only DuckDB; the real-map pytest test
uses the project's existing con fixture. The input contract excludes
the horizon, so division by zero is not a valid plane_spans input.
"""
from collections import Counter
import math
from pathlib import Path
import random
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_late.sql"
WIDTH, HEIGHT, CY = 320, 168, 84.0
BASE = 1 << 40
FIELDS = ("pixel_id", "depth", "stable_id", "color")
TYPES = ("USMALLINT", "DOUBLE", "BIGINT", "UTINYINT")


def cut(stage):
    marker = f"-- @test-cut: {stage}"
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def reference_fragments(spans, cy=CY):
    """Enumerate inclusive integer rows independently of the SQL."""
    return [
        (y * WIDTH + col, numerator / (y - cy), sid, color)
        for col, lo, hi, numerator, sid, color in spans
        for y in range(lo, hi + 1)
    ]


def fetch_fragments(con, query, params=()):
    result = con.execute(query, params)
    assert tuple(d[0] for d in result.description) == FIELDS
    assert tuple(str(d[1]) for d in result.description) == TYPES
    rows = result.fetchall()
    for pixel, depth, sid, color in rows:
        assert 0 <= pixel < WIDTH * HEIGHT
        assert pixel // WIDTH != CY
        assert math.isfinite(depth) and depth > 0
        assert sid >= BASE and 0 <= color <= 255
    return rows


def compare_fragments(actual, spans, cy=CY):
    expected = reference_fragments(spans, cy)
    assert len(actual) == sum(hi - lo + 1 for _, lo, hi, *_ in spans)
    # Multiset comparison preserves overlaps and duplicate candidates;
    # depth resolution is deliberately not this CTE's job.
    assert Counter(actual) == Counter(expected)


class TestPlaneFragments(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TEMP TABLE test_spans (
                col_x USMALLINT, y_start UTINYINT, y_end UTINYINT,
                depth_numerator DOUBLE, stable_id BIGINT, color UTINYINT
            )
        """)

    def evaluate(self, spans):
        self.con.execute("DELETE FROM test_spans")
        if spans:
            self.con.executemany("INSERT INTO test_spans VALUES (?,?,?,?,?,?)", spans)
        setup = """
            WITH render_settings AS (SELECT 84.0::DOUBLE cy),
            plane_spans AS (SELECT * FROM test_spans)
        """
        start, end = cut("plane_spans"), cut("plane_fragments")
        assert end.startswith(start)
        q = setup + "\n" + end[len(start):] + "\nSELECT * FROM plane_fragments"
        actual = fetch_fragments(self.con, q)
        compare_fragments(actual, spans)
        return sorted(actual)

    def test_floor_depth_decreases_toward_bottom(self):
        actual = self.evaluate([(160, 100, 102, 1600.0, BASE, 160)])
        self.assertEqual(actual, [
            (32160, 100.0, BASE, 160),
            (32480, 1600.0 / 17, BASE, 160),
            (32800, 1600.0 / 18, BASE, 160),
        ])

    def test_ceiling_depth_increases_toward_horizon(self):
        actual = self.evaluate([(0, 66, 68, -1600.0, BASE+1, 200)])
        self.assertEqual(actual, [
            (21120, 1600.0 / 18, BASE+1, 200),
            (21440, 1600.0 / 17, BASE+1, 200),
            (21760, 100.0, BASE+1, 200),
        ])

    def test_screen_edges_and_single_pixel_spans(self):
        self.assertEqual(self.evaluate([
            (0, 0, 0, -84.0, BASE+1, 0),
            (319, 167, 167, 83.0, BASE, 255),
        ]), [(0, 1.0, BASE+1, 0), (53759, 1.0, BASE, 255)])

    def test_rows_adjacent_to_horizon(self):
        self.assertEqual(self.evaluate([
            (319, 83, 83, -4000.0, BASE+1, 204),
            (319, 85, 85, 4000.0, BASE, 153),
        ]), [(26879, 4000.0, BASE+1, 204), (27519, 4000.0, BASE, 153)])

    def test_full_height_both_sides(self):
        rows = self.evaluate([
            (42, 0, 83, -100.0, BASE+1, 100),
            (42, 85, 167, 100.0, BASE, 80),
        ])
        self.assertEqual(len(rows), HEIGHT-1)
        self.assertEqual({p//WIDTH for p, *_ in rows}, set(range(HEIGHT))-{84})

    def test_overlapping_candidates_and_duplicates_are_preserved(self):
        a = (12, 100, 104, 1000.0, BASE, 20)
        b = (12, 102, 105, 2000.0, BASE+2, 40)
        rows = self.evaluate([a, a, b])
        self.assertEqual(len(rows), 14)
        self.assertEqual(sum(p == 102*WIDTH+12 for p, *_ in rows), 3)

    def test_random_spans(self):
        rng = random.Random(20261218)
        spans = []
        for i in range(300):
            ceiling = bool(i % 2)
            lo, hi = sorted(rng.randint(0, 83) if ceiling else rng.randint(85, 167)
                            for _ in range(2))
            n = rng.uniform(.002, 1e7) * (-1 if ceiling else 1)
            spans.append((rng.randrange(WIDTH), lo, hi, n, BASE+i, rng.randrange(256)))
        self.evaluate(spans)

    def test_empty(self):
        self.assertEqual(self.evaluate([]), [])


def test_flat_plane_fragments_real_map(con):
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    x, y, angle = map(float, (x, y, angle))
    for px, py, pz, a in [(x, y, 41.0, angle),
                          (x, y, 41.0, (angle+90)%360),
                          (1104.4, -3323.2, 41.0, 84.0)]:
        params = (map_id, player_id, 2, px, py, pz, a)
        cy, = con.execute(cut("render_settings")+"SELECT cy FROM render_settings", params).fetchone()
        assert cy == CY
        spans = con.execute(cut("plane_spans")+"SELECT * FROM plane_spans", params).fetchall()
        fragments = fetch_fragments(con, cut("plane_fragments")+"SELECT * FROM plane_fragments", params)
        assert spans and fragments
        compare_fragments(fragments, spans, cy)
        print(f"pose {(px, py, a)}: {len(spans)} spans -> {len(fragments)} fragments", flush=True)


if __name__ == "__main__":
    unittest.main()
