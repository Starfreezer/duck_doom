"""One vertical span per visible side of a horizontal sector interval.

The reference enumerates screen rows and solves their intersection depth,
rather than projecting the two interval endpoints. Only the local-map
check requires the existing pytest con fixture.
"""
from collections import Counter
import math
from pathlib import Path
import random
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_late.sql"
BASE = 1 << 40
WIDTH, HEIGHT = 320, 168
CY, FOCAL = 84.0, 160.0
FIELDS = ("col_x", "y_start", "y_end", "depth_numerator", "stable_id", "color")
TYPES = ("USMALLINT", "UTINYINT", "UTINYINT", "DOUBLE", "BIGINT", "UTINYINT")


def cut(stage):
    marker = f"-- @test-cut: {stage}"
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def fetch_spans(con, query, params=()):
    res = con.execute(query, params)
    assert tuple(d[0] for d in res.description) == FIELDS
    assert tuple(str(d[1]) for d in res.description) == TYPES
    rows = res.fetchall()
    for col, lo, hi, numerator, sid, color in rows:
        assert 0 <= col < WIDTH and 0 <= lo <= hi < HEIGHT
        assert math.isfinite(numerator) and numerator != 0
        assert hi < CY if numerator < 0 else lo > CY
        assert sid >= BASE and 0 <= color <= 255
    return sorted(rows)


def candidates(intervals, sectors, eye, focal=FOCAL):
    # sectors: {sector_id: (floor, ceiling, light)} for the selected map.
    for col, near, far, sec_id in intervals:
        if sec_id not in sectors:
            continue
        floor, ceil, light = sectors[sec_id]
        level = max(0, min(255, light if light is not None else 0))
        for kind, z in enumerate((floor, ceil)):
            if z is None or (kind == 0 and z >= eye) or (kind == 1 and z <= eye):
                continue
            numerator = focal * (eye - z)
            yield col, near, far, numerator, BASE + sec_id * 2 + kind, level * (3 + kind) // 5


def reference_spans(intervals, sectors, eye, focal=FOCAL):
    result = []
    for col, near, far, n, sid, color in candidates(intervals, sectors, eye, focal):
        # Direct inverse perspective calculation for every sample row.
        ys = [y for y in range(HEIGHT) if y != CY and near <= n / (y - CY) <= far]
        if ys:
            assert len(ys) == ys[-1] - ys[0] + 1
            result.append((col, ys[0], ys[-1], n, sid, color))
    return sorted(result)


def compare_real_coverage(actual, intervals, sectors, eye, focal):
    # Floating-point endpoint projection vs inverse projection may differ
    # at an exact integer sample. Count definite and possible coverage
    # independently, allowing roundoff only at interval endpoints.
    lower, upper, observed = Counter(), Counter(), Counter()
    nums = {}
    for col, near, far, n, sid, color in candidates(intervals, sectors, eye, focal):
        nums[sid] = n
        for y in range(HEIGHT):
            if y == CY:
                continue
            d = n / (y - CY)
            if d <= 0:
                continue
            a = math.isclose(d, near, rel_tol=1e-12, abs_tol=1e-12)
            b = math.isclose(d, far, rel_tol=1e-12, abs_tol=1e-12)
            key = col, y, sid, color
            if near < d < far and not a and not b:
                lower[key] += 1
            if near <= d <= far or a or b:
                upper[key] += 1
    for col, lo, hi, n, sid, color in actual:
        assert math.isclose(n, nums[sid], rel_tol=1e-12, abs_tol=1e-12)
        for y in range(lo, hi + 1):
            observed[col, y, sid, color] += 1
    for key in lower.keys() | upper.keys() | observed.keys():
        assert lower[key] <= observed[key] <= upper[key], (
            key, lower[key], observed[key], upper[key]
        )
    assert len(actual) <= 2 * len(intervals)
    return sum(upper.values()) - sum(lower.values())


class TestPlaneSpans(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TEMP TABLE test_intervals (
                col_x INTEGER, depth_near DOUBLE, depth_far DOUBLE, sector_id INTEGER
            );
            CREATE TEMP TABLE sectors (
                map_id INTEGER, id INTEGER, floor_height SMALLINT,
                ceil_height SMALLINT, light_level SMALLINT
            )
        """)

    def evaluate(self, intervals, sectors, eye=41, other_map=()):
        self.con.execute("DELETE FROM test_intervals")
        self.con.execute("DELETE FROM sectors")
        if intervals:
            self.con.executemany("INSERT INTO test_intervals VALUES (?,?,?,?)", intervals)
        if sectors:
            self.con.executemany("INSERT INTO sectors VALUES (1,?,?,?,?)",
                                 [(i, *s) for i, s in sectors.items()])
        if other_map:
            self.con.executemany("INSERT INTO sectors VALUES (2,?,?,?,?)", other_map)
        setup = """
            WITH render_context AS (SELECT 1::INTEGER map_id),
            render_settings AS (SELECT 168::INTEGER screen_h, 84.0::DOUBLE cy,
                                       160.0::DOUBLE focal),
            cam AS (SELECT ?::DOUBLE pz),
            sector_intervals AS (SELECT * FROM test_intervals)
        """
        start, end = cut("sector_intervals"), cut("plane_spans")
        assert end.startswith(start)
        q = setup + "\n" + end[len(start):] + "\nSELECT * FROM plane_spans"
        actual = fetch_spans(self.con, q, (eye,))
        self.assertEqual(actual, reference_spans(intervals, sectors, eye))
        return actual

    def test_exact_projection(self):
        rows = self.evaluate([(160, 100, 250, 2)], {2: (16, 96, 200)})
        self.assertEqual(rows, [(160, 0, 48, -8800.0, BASE + 5, 160),
                                (160, 100, 124, 4000.0, BASE + 4, 120)])

    def test_near_clip_covers_edges(self):
        rows = self.evaluate([(0, .001, 100, 1)], {1: (16, 66, 255)})
        self.assertEqual(rows, [(0, 0, 44, -4000.0, BASE + 3, 204),
                                (0, 124, 167, 4000.0, BASE + 2, 153)])

    def test_offscreen_and_subpixel(self):
        self.assertEqual(self.evaluate([(160, 1, 2, 1)], {1: (0, 128, 160)}), [])
        self.assertEqual(self.evaluate([(319, 10000, 10001, 1)], {1: (16, 66, 160)}), [])

    def test_facing_and_equal_height(self):
        rows = self.evaluate([(10, 100, 250, 1)], {1: (41, 96, 160)})
        self.assertEqual(len(rows), 1)
        self.assertLess(rows[0][3], 0)
        rows = self.evaluate([(11, 100, 250, 1)], {1: (16, 41, 160)})
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0][3], 0)
        rows = self.evaluate([(11, 100, 250, 1)], {1: (50, 96, 160)})
        self.assertEqual(len(rows), 1)
        self.assertLess(rows[0][3], 0)
        rows = self.evaluate([(11, 100, 250, 1)], {1: (0, 30, 160)})
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0][3], 0)
        self.assertEqual(self.evaluate([(10, 100, 250, 1)], {1: (41, 41, 160)}), [])

    def test_horizon_never_included(self):
        self.assertEqual(self.evaluate([(10, 1e19, 1e20, 1)], {1: (16, 66, 160)}), [])

    def test_lighting_clamped_and_map_isolation(self):
        a = [(0, 100, 250, 1), (1, 100, 250, 2), (2, 100, 250, 3)]
        rows = self.evaluate(a, {1: (16, 66, -1), 2: (16, 66, 511),
                                 3: (16, 66, None)}, other_map=[(1, 0, 128, 255)])
        self.assertEqual([r[-1] for r in rows], [0, 0, 204, 153, 0, 0])

    def test_height_changes(self):
        a = [(160, 100, 250, 1), (160, 250, 600, 2)]
        one = self.evaluate(a, {1: (16, 96, 160), 2: (24, 128, 120)})
        two = self.evaluate(a, {1: (32, 96, 160), 2: (24, 128, 120)})
        self.assertNotEqual(one, two)

    def test_random_non_integer_boundaries(self):
        rng = random.Random(183)
        a = []
        sectors = {}
        for sec in range(1, 151):
            depth = rng.uniform(.002, 700)
            a.append((rng.randrange(WIDTH), depth, depth + rng.uniform(.001, 1000), sec))
            sectors[sec] = (rng.randrange(-64, 42), rng.randrange(42, 256), rng.randrange(256))
        self.evaluate(a, sectors, eye=41.25)

    def test_empty(self):
        self.assertEqual(self.evaluate([], {1: (0, 128, 160)}), [])


def test_flat_plane_spans_real_map(con):
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    x, y, angle = map(float, (x, y, angle))
    sectors = {i: (floor, ceil, light) for i, floor, ceil, light in con.execute("""
        SELECT id, floor_height, ceil_height, light_level
        FROM sectors WHERE map_id=?
    """, [map_id]).fetchall()}
    total = 0
    for px, py, pz, a in [(x, y, 41.0, angle), (x, y, 41.0, (angle + 90) % 360),
                          (1104.4, -3323.2, 41.0, 84.0)]:
        params = (map_id, player_id, 2, px, py, pz, a)
        focal, = con.execute(cut("render_settings") + "SELECT focal FROM render_settings", params).fetchone()
        intervals = con.execute(cut("sector_intervals") + "SELECT * FROM sector_intervals", params).fetchall()
        actual = fetch_spans(con, cut("plane_spans") + "SELECT * FROM plane_spans", params)
        boundary_samples = compare_real_coverage(actual, intervals, sectors, pz, focal)
        print(f"pose {(px, py, a)}: {len(intervals)} intervals, {len(actual)} spans, "
              f"{boundary_samples} boundary-tolerance samples", flush=True)
        total += len(actual)
    assert total > 0


if __name__ == "__main__":
    unittest.main()
