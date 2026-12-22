"""Combine fragment streams without deduplication; resolve and pack once."""
from collections import Counter
import math
from pathlib import Path
import random
import unittest

import duckdb

ROOT = Path(__file__).resolve().parents[1]
SQL = ROOT / "sql" / "renderer_flat_late.sql"
SETUP = ROOT / "sql" / "renderer_flat_setup.sql"
SIZE = 320 * 168
BASE = 1 << 40
SPRITE_BASE = 1 << 41
FIELDS = ("pixel_id", "depth", "stable_id", "color")
TYPES = ("USMALLINT", "DOUBLE", "BIGINT", "UTINYINT")


def cut(stage):
    marker = f"-- @test-cut: {stage}"
    source = SQL.read_text(encoding="utf-8-sig")
    assert source.count(marker) == 1
    return source.split(marker)[0]


def fetch_fragments(con, sql, params=()):
    result = con.execute(sql, params)
    assert tuple(d[0] for d in result.description) == FIELDS
    assert tuple(str(d[1]) for d in result.description) == TYPES
    rows = result.fetchall()
    assert all(0 <= p < SIZE and math.isfinite(d) and d > 0
               and sid >= 0 and 0 <= color <= 255 for p,d,sid,color in rows)
    return rows


def reference_winners(rows):
    winners = {}
    for p, d, sid, color in rows:
        key = (d, sid, color)
        if p not in winners or key < winners[p]:
            winners[p] = key
    return winners


def reference_frame(rows):
    frame = bytearray(SIZE)
    for p, key in reference_winners(rows).items():
        frame[p] = key[2]
    return bytes(frame)


def check_pipeline(con, prefix, params, walls, planes, sprites=()):
    """Check production SQL and packing using independent Python winners."""
    candidates = walls + planes + list(sprites)
    combined = fetch_fragments(con, prefix("combined_fragments") +
                               "SELECT * FROM combined_fragments", params)
    assert Counter(combined) == Counter(candidates)
    winners = reference_winners(candidates)
    res = con.execute(prefix("resolved_pixels")+"SELECT * FROM resolved_pixels", params)
    assert tuple(d[0] for d in res.description) == ("pixel_id", "color")
    assert tuple(str(d[1]) for d in res.description) == ("USMALLINT","UTINYINT")
    actual = res.fetchall()
    assert sorted(actual) == sorted((p, k[2]) for p,k in winners.items())
    # Use production serialization, including the grid and LUT.
    result = con.execute(prefix(None), params)
    assert tuple(d[0] for d in result.description) == ("frame_gray",)
    assert tuple(str(d[1]) for d in result.description) == ("BLOB",)
    frame, = result.fetchone()
    assert result.fetchone() is None
    assert len(frame) == SIZE and frame == reference_frame(candidates)
    return frame


class TestCombinedFragments(unittest.TestCase):
    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("SET threads=1")
        self.addCleanup(self.con.close)
        self.con.execute(SETUP.read_text(encoding="utf-8-sig"))
        for table in ("test_walls","test_planes","test_sprites"):
            self.con.execute(f"""CREATE TEMP TABLE {table} (
                pixel_id USMALLINT, depth DOUBLE, stable_id BIGINT, color UTINYINT
            )""")

    def evaluate(self, walls, planes, sprites=()):
        for table, rows in [("test_walls",walls),("test_planes",planes),("test_sprites",sprites)]:
            self.con.execute(f"DELETE FROM {table}")
            if rows:
                self.con.executemany(f"INSERT INTO {table} VALUES (?,?,?,?)",rows)
        setup = """WITH wall_fragments AS (SELECT * FROM test_walls),
                         plane_fragments AS (SELECT * FROM test_planes),
                         sprite_fragments AS (SELECT * FROM test_sprites)"""
        start = cut("wall_fragments")
        def prefix(stage):
            end = SQL.read_text(encoding="utf-8-sig") if stage is None else cut(stage)
            assert end.startswith(start)
            return setup + "\n" + end[len(start):]
        return check_pipeline(self.con, prefix, (), walls, planes, sprites)

    def test_empty(self):
        self.assertEqual(self.evaluate([], []), bytes(SIZE))

    def test_wall_only_and_plane_only(self):
        a = self.evaluate([(0,2,1,255)], [])
        b = self.evaluate([], [(53759,3,BASE,128)])
        self.assertEqual(a[0],255)
        self.assertEqual(b[-1],128)

    def test_nearest_surface_wins_regardless_of_kind(self):
        walls = [(100,10,1,200),(101,20,2,220),(102,2,3,240)]
        planes = [(100,20,BASE,120),(101,10,BASE,140),(102,1,BASE,0)]
        frame = self.evaluate(walls, planes)
        self.assertEqual(frame[100:103], bytes([200,140,0]))

    def test_exact_ties_and_adjacent_doubles(self):
        walls = [(100,10,1,220),(101,math.nextafter(10,math.inf),2,200)]
        planes = [(100,10,BASE,20),(101,10,BASE,100),
                  (102,10,BASE+3,10),(102,10,BASE+2,200),
                  (103,10,BASE+2,150),(103,10,BASE+2,100)]
        frame = self.evaluate(walls, planes)
        self.assertEqual(frame[100:104],bytes([220,100,200,100]))

    def test_duplicate_candidates_and_screen_edges(self):
        walls = [(0,2,1,10)]*3 + [(53759,5,4,50)]
        planes = [(319,2,BASE,40)]*2+[(320,1,BASE+2,30),(53759,3,BASE,60)]
        frame = self.evaluate(walls,planes)
        self.assertEqual([frame[i] for i in (0,319,320,53759)],[10,40,30,60])

    def test_random_overlap_and_order_independence(self):
        rng = random.Random(20261218)
        walls = [(rng.randrange(256),rng.choice([10.,20.,30.]),rng.randrange(32),
                  rng.randrange(256)) for _ in range(600)]
        planes = [(rng.randrange(256),rng.choice([10.,20.,30.]),BASE+rng.randrange(32),
                   rng.randrange(256)) for _ in range(600)]
        self.assertEqual(self.evaluate(walls,planes),self.evaluate(walls[::-1],planes[::-1]))


    def test_sprite_only(self):
        frame = self.evaluate([], [], [(0,4.,SPRITE_BASE,255),
                                       (53759,4.,SPRITE_BASE,42)])
        self.assertEqual(frame[0],255)
        self.assertEqual(frame[-1],42)
        self.assertEqual(sum(v!=0 for v in frame),2)

    def test_sprite_occlusion_and_transparent_gap(self):
        walls = [(p,10.,1,200) for p in range(100,105)]
        planes = [(100,20.,BASE,110),(103,4.,BASE,120)]
        sprites = [(100,2.,SPRITE_BASE,255),
                   (101,20.,SPRITE_BASE,255),
                   # No fragment at 102: transparent gap.
                   (103,8.,SPRITE_BASE,255),
                   (104,2.,SPRITE_BASE,0)]
        frame = self.evaluate(walls,planes,sprites)
        self.assertEqual(frame[100:105],bytes([255,200,200,120,0]))

    def test_sprite_depth_and_stable_id_ties(self):
        walls = [(100,5.,1,200),
                 (101,math.nextafter(5.,math.inf),1,201)]
        planes = [(102,5.,BASE,120)]
        sprites = [(100,5.,SPRITE_BASE,255),
                   (101,5.,SPRITE_BASE,255),
                   (102,5.,SPRITE_BASE,255),
                   (103,5.,SPRITE_BASE+2,250),
                   (103,5.,SPRITE_BASE+1,60),
                   (104,10.,SPRITE_BASE+1,240),
                   (104,3.,SPRITE_BASE+2,70)]
        frame=self.evaluate(walls,planes,sprites)
        self.assertEqual(frame[100:105],bytes([200,255,120,60,70]))

    def test_sprite_duplicates_and_order_independence(self):
        rng=random.Random(20261221)
        def candidates(base):
            return [(rng.randrange(256),rng.choice([4.,10.,20.,30.]),
                     base+rng.randrange(32),rng.randrange(256))
                    for _ in range(600)]
        walls,planes,sprites=(candidates(b) for b in (0,BASE,SPRITE_BASE))
        sprites += sprites[:30]
        self.assertEqual(self.evaluate(walls,planes,sprites),
                         self.evaluate(walls[::-1],planes[::-1],sprites[::-1]))
        # Retain exact old two-stream behavior with an empty sprite branch.
        self.assertEqual(self.evaluate(walls,planes,[]),reference_frame(walls+planes))


def test_flat_combined_real_map(con):
    con.execute(SETUP.read_text(encoding="utf-8-sig"))
    for name in ("renderer_flat_sprite_setup.sql", "renderer_flat_sprite_runs_setup.sql"):
        con.execute((SQL.parent/name).read_text(encoding="utf-8-sig"))
    map_id, = con.execute("SELECT map_id FROM maps WHERE name='E1M1'").fetchone()
    player_id,x,y,angle = con.execute("""
        SELECT id,spawn_x,spawn_y,spawn_angle FROM things
        WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """,[map_id]).fetchone()
    x,y,angle = map(float,(x,y,angle))
    sprite_winners = 0
    plane_changes = 0
    poses = [(x,y,41.0,(angle+offset)%360) for offset in range(0,360,45)]
    poses.append((1104.4,-3323.2,41.0,84.0))
    for px,py,pz,a in poses:
        params=(map_id,player_id,2,px,py,pz,a)
        prefix=lambda stage: SQL.read_text(encoding="utf-8-sig") if stage is None else cut(stage)
        walls=fetch_fragments(con,cut("wall_fragments")+"SELECT * FROM wall_fragments",params)
        planes=fetch_fragments(con,cut("plane_fragments")+"SELECT * FROM plane_fragments",params)
        sprites=fetch_fragments(con,cut("sprite_fragments")+"SELECT * FROM sprite_fragments",params)
        assert all(r[2]>=SPRITE_BASE for r in sprites)
        frame=check_pipeline(con,prefix,params,walls,planes,sprites)
        world_frame=reference_frame(walls+planes)
        plane_changes += sum(a!=b for a,b in zip(world_frame,reference_frame(walls)))
        winners=reference_winners(walls+planes+sprites)
        visible=sum(key[1]>=SPRITE_BASE for key in winners.values())
        sprite_winners+=visible
        changed=sum(a!=b for a,b in zip(frame,world_frame))
        print(f"pose {(px,py,a)}: {len(walls)} walls + {len(planes)} planes + "
              f"{len(sprites)} sprite candidates; {visible} sprite-winning pixels; "
              f"{changed} changed pixel values",flush=True)
    assert plane_changes>0, "No plane changed the wall-only framebuffer across sampled poses"
    assert sprite_winners>0, "No sprite won depth resolution across the sampled poses"


if __name__ == "__main__":
    unittest.main()
