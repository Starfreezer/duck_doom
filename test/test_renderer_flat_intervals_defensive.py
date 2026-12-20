"""Conservative window-based sector interval baseline.

Synthetic tests use only unittest and DuckDB. The separate real-map test
uses the existing pytest con fixture and prints unresolved event counts.
"""
from collections import Counter, defaultdict
from pathlib import Path
import math
import random
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_defensive.sql"
NEAR = 0.001
FIELDS = ("col_x", "depth_near", "depth_far", "sector_id")


def cut(stage):
    marker = f"-- @test-cut: {stage}"
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def section(after, stage, setup, projection):
    start, end = cut(after), cut(stage)
    assert end.startswith(start)
    return setup.rstrip() + "\n" + end[len(start):] + "\n" + projection


def reference_intervals(crossings, camera_sector):
    """Stateful, procedural reference; no SQL/window logic.

    Exact coincident copies are deduplicated. Stop at a one-sided wall,
    a disconnected event, or an event with an ambiguous outgoing sector.
    Preserve the approach to ambiguous exits only if all fronts agree.
    """
    rays = defaultdict(lambda: defaultdict(set))
    for col, depth, _seg, front, back in crossings:
        if front != back:
            rays[col][depth].add((front, back))

    result = []
    for col in sorted(rays):
        sector, previous = camera_sector, NEAR
        for depth, transitions in sorted(rays[col].items()):
            incoming = {front for front, _ in transitions}
            if sector is None or incoming != {sector}:
                break
            if depth > previous:
                result.append((col, previous, depth, sector))
            if len(transitions) != 1:
                break
            [(front, back)] = transitions
            if back is None:
                break
            sector, previous = back, max(NEAR, depth)
    return result


def fetch_intervals(con, query, params=()):
    res = con.execute(query, params)
    assert tuple(d[0] for d in res.description) == FIELDS
    assert tuple(str(d[1]) for d in res.description) == (
        "INTEGER", "DOUBLE", "DOUBLE", "INTEGER"
    )
    rows = res.fetchall()
    assert all(0 <= col < 320 and math.isfinite(lo) and math.isfinite(hi)
               and NEAR <= lo < hi and sec is not None
               for col, lo, hi, sec in rows)
    return rows


class TestSectorIntervals(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute("""
            CREATE TEMP TABLE test_crossings (
                col_x INTEGER, depth_x DOUBLE, seg_id INTEGER,
                fsec INTEGER, bsec INTEGER
            );
            CREATE TEMP TABLE test_player_sector (id INTEGER);
        """)

    def evaluate(self, crossings, camera=1):
        self.con.execute("DELETE FROM test_crossings")
        self.con.execute("DELETE FROM test_player_sector")
        if crossings:
            self.con.executemany("INSERT INTO test_crossings VALUES (?,?,?,?,?)", crossings)
        if camera is not None:
            self.con.execute("INSERT INTO test_player_sector VALUES (?)", [camera])
        setup = """
            WITH render_settings AS (SELECT 0.001::DOUBLE near),
            player_sector AS (SELECT * FROM test_player_sector),
            column_crossings AS (SELECT * FROM test_crossings)
        """
        query = section("column_crossings", "sector_intervals", setup,
                        "SELECT * FROM sector_intervals ORDER BY col_x, depth_near")
        rows = fetch_intervals(self.con, query)
        self.assertEqual(rows, reference_intervals(crossings, camera))
        checks = self.con.execute(section(
            "column_crossings", "sector_interval_checks", setup,
            "SELECT col_x, depth_far, event_kind, reachable "
            "FROM sector_interval_checks ORDER BY col_x, depth_far"
        )).fetchall()
        return rows, checks

    def test_portals_solid_and_independent_columns(self):
        a = [(160, 100, 12, 1, 2), (160, 250, 24, 2, 3),
             (160, 400, 37, 3, None), (160, 500, 48, 3, 4),
             (160, 600, 49, 4, None),
             (161, 125, 12, 1, None)]
        rows, checks = self.evaluate(a[::-1])
        self.assertEqual(rows, [(160, NEAR, 100, 1), (160, 100, 250, 2),
                               (160, 250, 400, 3), (161, NEAR, 125, 1)])
        self.assertEqual([x[-1] for x in checks], [True, True, True, False, False, True])

    def test_same_sector_and_duplicate_crossings(self):
        a = [(0, 25, 1, 1, 1), (0, 100, 2, 1, 2),
             (0, 100, 3, 1, 2), (0, 180, 4, 2, 2),
             (0, 250, 5, 2, None), (0, 250, 6, 2, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [(0, NEAR, 100, 1), (0, 100, 250, 2)])
        self.assertEqual(checks, [(0, 100, "portal", True), (0, 250, "solid", True)])

    def test_disconnected_stops_even_if_later_events_match(self):
        a = [(100, 100, 1, 1, 2), (100, 200, 2, 7, 8),
             (100, 300, 3, 8, 9), (100, 400, 4, 9, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [(100, NEAR, 100, 1)])
        self.assertEqual(checks[1], (100, 200, "disconnected", True))
        self.assertFalse(checks[2][-1])

    def test_wrong_camera_and_missing_camera(self):
        a = [(1, 100, 1, 2, 3), (1, 200, 2, 3, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [])
        self.assertEqual(checks[0], (1, 100, "disconnected", True))
        rows, checks = self.evaluate(a, camera=None)
        self.assertEqual(rows, [])
        self.assertEqual(checks[0], (1, 100, "missing_sector", True))

    def test_ambiguous_exit_keeps_known_approach(self):
        a = [(160, 100, 1, 1, 2), (160, 100, 2, 1, 3),
             (160, 200, 3, 2, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [(160, NEAR, 100, 1)])
        self.assertEqual(checks[0], (160, 100, "ambiguous_exit", True))
        self.assertFalse(checks[1][-1])

    def test_ambiguous_front_stops_conservatively(self):
        a = [(160, 100, 1, 1, 2), (160, 100, 2, 2, 3),
             (160, 200, 3, 3, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [])
        self.assertEqual(checks[0], (160, 100, "ambiguous_front", True))

    def test_tied_solid_and_portal(self):
        a = [(160, 100, 1, 1, None), (160, 100, 2, 1, 2),
             (160, 200, 3, 2, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [(160, NEAR, 100, 1)])
        self.assertEqual(checks[0], (160, 100, "ambiguous_exit", True))

    def test_near_boundary_and_adjacent_doubles(self):
        farther = math.nextafter(NEAR, math.inf)
        a = [(319, NEAR, 1, 1, 2), (319, farther, 2, 2, 3),
             (319, 20, 3, 3, None)]
        rows, checks = self.evaluate(a)
        self.assertEqual(rows, [(319, NEAR, farther, 2), (319, farther, 20, 3)])
        self.assertTrue(all(c[-1] for c in checks))

    def test_empty_and_same_sector_only(self):
        self.assertEqual(self.evaluate([]), ([], []))
        self.assertEqual(self.evaluate([(160, 10, 1, 1, 1)]), ([], []))

    def test_random_permutations(self):
        rng = random.Random(18012)
        a = []
        for col in range(32):
            sec = 1
            for i in range(1, 9):
                depth = i * 10 + col / 10
                back = None if i == 8 else rng.randint(2, 12)
                a.append((col, depth, i, sec, back))
                if rng.randrange(4) == 0:
                    a.append((col, depth, i + 100, sec, back))
                if rng.randrange(9) == 0:
                    a.append((col, depth, i + 200, sec, 20))
                sec = back
        first, _ = self.evaluate(a)
        shuffled = rng.sample(a, len(a))
        self.assertEqual(self.evaluate(shuffled)[0], first)


def direct_camera_sector(con, map_id, x, y):
    """Follow actual BSP node links using floating point camera coordinates.

    Does not use visible_children, bsp_order, or the precomputed path keys.
    """
    nodes = {nid: (nx, ny, dx, dy) for nid, nx, ny, dx, dy in con.execute(
        "SELECT id, x, y, dx, dy FROM nodes WHERE map_id = ?", [map_id]
    ).fetchall()}
    children = {(nid, side): (kind, child_node, child_ss)
                for nid, side, kind, child_node, child_ss in con.execute(
        """SELECT node_id, side, child_kind::VARCHAR, child_node_id, child_ssector_id
           FROM node_children WHERE map_id = ?""", [map_id]
    ).fetchall()}
    roots = set(nodes) - {node for kind, node, _ in children.values() if kind == "NODE"}
    assert len(roots) == 1, f"Unexpected BSP roots: {roots}"
    node = next(iter(roots))
    visited = set()
    while True:
        assert node not in visited, "BSP cycle"
        visited.add(node)
        nx, ny, dx, dy = nodes[node]
        side = "R" if (x - nx) * dy - (y - ny) * dx > 0 else "L"
        kind, child_node, child_ss = children[node, side]
        if kind == "SSECTOR":
            ids = con.execute(
                "SELECT DISTINCT fsec FROM render_segs WHERE map_id=? AND ssector_id=?",
                [map_id, child_ss]
            ).fetchall()
            assert len(ids) == 1 and ids[0][0] is not None
            return ids[0][0]
        assert kind == "NODE"
        node = child_node


def test_flat_sector_intervals_real_map(con):
    """Local project database diagnostic, not exercised by unittest."""
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id, x, y, angle = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    x, y, angle = map(float, (x, y, angle))
    poses = [(x, y, 41.0, angle), (x, y, 41.0, (angle + 90) % 360),
             (1104.4, -3323.2, 41.0, 84.0)]
    problems = Counter()
    total = 0
    for px, py, pz, a in poses:
        params = (map_id, player_id, 2, px, py, pz, a)
        camera = direct_camera_sector(con, map_id, px, py)
        reported = con.execute(cut("player_sector") + "SELECT id FROM player_sector", params).fetchall()
        assert reported == [(camera,)], f"Camera sector mismatch at {(px, py, a)}: {reported} vs {camera}"
        crossings = con.execute(cut("column_crossings") + "SELECT * FROM column_crossings", params).fetchall()
        actual = fetch_intervals(con, cut("sector_intervals") +
                                 "SELECT * FROM sector_intervals ORDER BY col_x, depth_near", params)
        assert actual == reference_intervals(crossings, camera)
        diagnostics = con.execute(cut("sector_interval_checks") + """
            SELECT event_kind, COUNT(*) FROM sector_interval_checks
            WHERE reachable GROUP BY event_kind
        """, params).fetchall()
        counts = dict(diagnostics)
        problems.update({k: v for k, v in counts.items() if k not in ("portal", "solid")})
        total += len(actual)
        print(f"pose {(px, py, a)}: {len(actual)} intervals, "
              f"{len({r[0] for r in actual})}/320 columns; reachable events={counts}", flush=True)
    assert total > 0
    print(f"Unresolved reachable events: {dict(problems)}", flush=True)


if __name__ == "__main__":
    unittest.main()
