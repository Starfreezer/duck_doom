"""Simplified interval semantics; defensive checks live in the reference tests."""
from collections import Counter, defaultdict
from pathlib import Path
import math
import random
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_late.sql"
DEFENSIVE = ROOT / "sql" / "renderer_flat_defensive.sql"
NEAR = 0.001


def cut(stage, path=SQL):
    marker = f"-- @test-cut: {stage}"
    source = path.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def reference_intervals(crossings):
    """Procedural reference for the raw policy, not geometric ground truth."""
    rays = defaultdict(list)
    for col, depth, seg, front, back in crossings:
        if front != back:
            rays[col].append((depth, back is not None, seg, front, back))
    result = []
    for col, events in sorted(rays.items()):
        previous = NEAR
        # NULLS LAST for the final tie-break fields, matching SQL.
        key = lambda e: (e[0], e[1], e[2], e[3] is None, e[3] or 0,
                         e[4] is None, e[4] or 0)
        for depth, portal, seg, front, back in sorted(events, key=key):
            if depth > previous and front is not None:
                result.append((col, previous, depth, front))
            previous = max(previous, depth)
            if not portal:
                break
    return sorted(result)


def fetch_intervals(con, query, params=()):
    res = con.execute(query, params)
    assert tuple(d[0] for d in res.description) == (
        "col_x", "depth_near", "depth_far", "sector_id")
    assert tuple(str(d[1]) for d in res.description) == (
        "INTEGER", "DOUBLE", "DOUBLE", "INTEGER")
    rows = sorted(res.fetchall())
    assert all(0 <= col < 320 and math.isfinite(lo) and math.isfinite(hi)
               and NEAR <= lo < hi and sec is not None
               for col, lo, hi, sec in rows)
    return rows


class TestSectorIntervals(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute("""CREATE TEMP TABLE test_crossings (
            col_x INTEGER, depth_x DOUBLE, seg_id INTEGER,
            fsec INTEGER, bsec INTEGER)""")

    def evaluate(self, crossings):
        self.con.execute("DELETE FROM test_crossings")
        if crossings:
            self.con.executemany("INSERT INTO test_crossings VALUES (?,?,?,?,?)", crossings)
        prefix, end = cut("column_crossings"), cut("sector_intervals")
        assert end.startswith(prefix)
        query = """WITH render_settings AS (SELECT 0.001::DOUBLE near),
            column_crossings AS (SELECT * FROM test_crossings)
        """ + end[len(prefix):] + "\nSELECT * FROM sector_intervals"
        actual = fetch_intervals(self.con, query)
        self.assertEqual(actual, reference_intervals(crossings))
        return actual

    def test_portals_solid_and_independent_columns(self):
        a = [(160,100,12,1,2), (160,250,24,2,3), (160,400,37,3,None),
             (160,500,48,3,4), (160,600,49,4,None), (161,125,12,1,None)]
        self.assertEqual(self.evaluate(a[::-1]), [(160,NEAR,100,1),
            (160,100,250,2), (160,250,400,3), (161,NEAR,125,1)])

    def test_same_sector_and_duplicates(self):
        a = [(0,25,1,1,1), (0,100,2,1,2), (0,100,3,1,2),
             (0,180,4,2,2), (0,250,5,2,None), (0,250,6,2,None)]
        self.assertEqual(self.evaluate(a), [(0,NEAR,100,1),(0,100,250,2)])

    def test_disconnected_is_deliberately_not_rejected(self):
        a = [(100,100,1,1,2),(100,200,2,7,8),(100,300,3,8,9),
             (100,400,4,9,None)]
        self.assertEqual(self.evaluate(a), [(100,NEAR,100,1),
            (100,100,200,7),(100,200,300,8),(100,300,400,9)])

    def test_solid_wins_coincident_portal(self):
        a = [(160,100,99,1,None),(160,100,1,2,3),(160,200,2,3,None)]
        self.assertEqual(self.evaluate(a), [(160,NEAR,100,1)])

    def test_coincident_portals_order_by_segment(self):
        a = [(160,100,2,3,4),(160,100,1,1,2),(160,200,3,4,None)]
        self.assertEqual(self.evaluate(a), [(160,NEAR,100,1),(160,100,200,4)])
        self.assertEqual(self.evaluate(a[::-1]), self.evaluate(a))

    def test_no_solid_no_extrapolation(self):
        self.assertEqual(self.evaluate([(1,100,1,2,3)]), [(1,NEAR,100,2)])

    def test_near_boundary(self):
        d = math.nextafter(NEAR, math.inf)
        self.assertEqual(self.evaluate([(319,NEAR,1,1,2),(319,d,2,2,3),
            (319,20,3,3,None)]), [(319,NEAR,d,2),(319,d,20,3)])

    def test_missing_front_and_empty(self):
        self.assertEqual(self.evaluate([]), [])
        self.assertEqual(self.evaluate([(0,20,1,1,1),(1,30,1,None,2)]), [])

    def test_random_permutations(self):
        rng = random.Random(18012)
        a = []
        for col in range(32):
            for i in range(1,9):
                d = i*10+col/10
                a.append((col,d,i,i,None if i==8 else i+1))
                if rng.randrange(4)==0:
                    a.append((col,d,i+100,i,i+2))
                if rng.randrange(9)==0:
                    a.append((col,d,i+200,i,None))
        first = self.evaluate(a)
        self.assertEqual(self.evaluate(rng.sample(a,len(a))), first)


def test_flat_sector_intervals_real_map(con):
    """Check current policy on the project's local map, not the old policy."""
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id,x,y,angle = con.execute("""SELECT id,spawn_x,spawn_y,spawn_angle
        FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1""",[map_id]).fetchone()
    for px,py,a in [(float(x),float(y),float(angle)),
                    (float(x),float(y),(float(angle)+90)%360),
                    (1104.4,-3323.2,84.0)]:
        params = (map_id,player_id,2,px,py,41.0,a)
        crossings = con.execute(cut("column_crossings")+"SELECT * FROM column_crossings",params).fetchall()
        actual = fetch_intervals(con,cut("sector_intervals")+"SELECT * FROM sector_intervals",params)
        assert actual == reference_intervals(crossings)
        assert len({r[0] for r in actual}) == 320
        print(f"pose {(px,py,a)}: {len(actual)} intervals",flush=True)


def test_flat_spawn_00_differential(con):
    """Known F-B03 difference on the same static E1M1 asset snapshot."""
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, = con.execute("SELECT id FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1",[map_id]).fetchone()
    params = (map_id,player_id,2,1056.0,-3616.0,41.0,90.0)
    def compare(stage):
        a = Counter(con.execute(cut(stage,DEFENSIVE)+f"SELECT * FROM {stage}",params).fetchall())
        b = Counter(con.execute(cut(stage)+f"SELECT * FROM {stage}",params).fetchall())
        return sum(a.values()),sum(b.values()),sum((a-b).values()),sum((b-a).values())
    assert compare("sector_intervals") == (1065,1066,0,1)
    assert compare("plane_spans") == (2095,2097,0,2)


if __name__ == "__main__":
    unittest.main()
