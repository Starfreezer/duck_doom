"""F-S04: load-time opaque vertical runs; reconstruct source masks exactly."""
from collections import defaultdict
from pathlib import Path
import random
import time

import duckdb
import pytest


SETUP = Path(__file__).resolve().parents[1] / "sql" / "renderer_flat_sprite_runs_setup.sql"
FIELDS = ("lump_name", "x", "y_start", "y_end")
TYPES = ("VARCHAR", "SMALLINT", "SMALLINT", "SMALLINT")


def init_runs(con):
    con.execute(SETUP.read_text(encoding="utf-8-sig"))


def fetch_runs(con):
    cur = con.execute("SELECT * FROM sprite_opaque_runs")
    assert tuple(c[0] for c in cur.description) == FIELDS
    assert tuple(str(c[1]) for c in cur.description) == TYPES
    return sorted(cur.fetchall())


def reference(pixels):
    """Independent sequential run construction, no SQL or window functions."""
    columns = defaultdict(list)
    for lump,x,y,_ in pixels:
        columns[lump,x].append(y)
    runs=[]
    for (lump,x),ys in sorted(columns.items()):
        ys=sorted(ys)
        assert len(ys)==len(set(ys))
        start=previous=ys[0]
        for y in ys[1:]:
            if y!=previous+1:
                runs.append((lump,x,start,previous+1))
                start=y
            previous=y
        runs.append((lump,x,start,previous+1))
    return runs


@pytest.fixture
def runs_con():
    db=duckdb.connect()
    try:
        db.execute("""
            CREATE TABLE sprite_pixels (
                lump_name VARCHAR NOT NULL,
                x SMALLINT NOT NULL,
                y SMALLINT NOT NULL,
                palette_index UTINYINT NOT NULL,
                PRIMARY KEY(lump_name,x,y)
            )
        """)
        yield db
    finally:
        db.close()


def evaluate(con,pixels):
    con.execute("DELETE FROM sprite_pixels")
    if pixels:
        con.executemany("INSERT INTO sprite_pixels VALUES (?,?,?,?)",pixels)
    init_runs(con)
    actual=fetch_runs(con)
    assert actual==reference(pixels)
    reconstructed=[(lump,x,y)
                   for lump,x,start,end in actual
                   for y in range(start,end)]
    assert len(reconstructed)==len(set(reconstructed))
    assert set(reconstructed)=={p[:3] for p in pixels}
    assert all(0<=start<end for _,_,start,end in actual)
    return actual


def test_flat_sprite_runs_gaps_and_singletons(runs_con):
    pixels=[("A",0,y,100) for y in (1,2,3,6,7,8,9,12)]
    assert evaluate(runs_con,pixels)==[
        ("A",0,1,4),("A",0,6,10),("A",0,12,13)
    ]


def test_flat_sprite_runs_partition_by_lump_and_column(runs_con):
    pixels=[("A",0,0,1),("A",0,1,2),("A",1,2,3),
            ("B",0,2,4),("B",0,3,5),("B",1,0,6)]
    assert evaluate(runs_con,pixels[::-1])==[
        ("A",0,0,2),("A",1,2,3),("B",0,2,4),("B",1,0,1)
    ]


def test_flat_sprite_runs_palette_zero_and_color_changes(runs_con):
    pixels=[("A",0,0,0),("A",0,1,255),("A",0,2,0),("A",0,3,7),
            ("A",0,5,0)]
    assert evaluate(runs_con,pixels)==[("A",0,0,4),("A",0,5,6)]


def test_flat_sprite_runs_rectangle_hole_and_checkerboard(runs_con):
    pixels=[]
    for x in range(8):
        for y in range(12):
            if not (2<=x<6 and 3<=y<9):
                pixels.append(("HOLE",x,y,(x+y)%256))
            if (x+y)%2==0:
                pixels.append(("CHECKER",x,y,0))
    actual=evaluate(runs_con,pixels)
    assert len([r for r in actual if r[0]=="HOLE"])==12
    assert len([r for r in actual if r[0]=="CHECKER"])==48


def test_flat_sprite_runs_long_run_and_endpoint(runs_con):
    # Largest valid coordinate in a positive signed-SMALLINT sprite height.
    pixels=[("A",0,y,1) for y in range(1024)]
    pixels.extend([("B",0,32765,1),("B",0,32766,2)])
    assert evaluate(runs_con,pixels)==[
        ("A",0,0,1024),("B",0,32765,32767)
    ]


def test_flat_sprite_runs_random_masks_permutations(runs_con):
    rng=random.Random(20261220)
    pixels=[]
    for lump in ("A","B","C","D"):
        probability=rng.random()
        for x in range(12):
            for y in range(30):
                if rng.random()<probability:
                    pixels.append((lump,x,y,rng.randrange(256)))
    a=evaluate(runs_con,pixels)
    rng.shuffle(pixels)
    assert evaluate(runs_con,pixels)==a


def test_flat_sprite_runs_refresh_and_empty(runs_con):
    assert evaluate(runs_con,[])==[]
    pixels=[("A",0,1,42),("A",0,3,0)]
    assert evaluate(runs_con,pixels)==[("A",0,1,2),("A",0,3,4)]
    init_runs(runs_con)
    assert fetch_runs(runs_con)==reference(pixels)
    runs_con.execute("INSERT INTO sprite_pixels VALUES ('A',0,2,255)")
    # Static snapshot only changes when deliberately rebuilt.
    assert fetch_runs(runs_con)==reference(pixels)
    init_runs(runs_con)
    assert fetch_runs(runs_con)==[("A",0,1,4)]
    assert evaluate(runs_con,[])==[]


def test_flat_sprite_runs_real_assets(con):
    """Check all imported sprite assets and report actual row compression."""
    t=time.perf_counter_ns()
    init_runs(con)
    build_ms=(time.perf_counter_ns()-t)/1e6
    source_rows,=con.execute("SELECT COUNT(*) FROM sprite_pixels").fetchone()
    run_rows,covered,max_length,avg_length=con.execute("""
        SELECT COUNT(*),
          COALESCE(SUM(y_end::INTEGER-y_start),0),
          MAX(y_end::INTEGER-y_start),
          AVG(y_end::INTEGER-y_start)
        FROM sprite_opaque_runs
    """).fetchone()
    assert source_rows>0 and run_rows>0
    assert covered==source_rows
    assert run_rows<=source_rows

    # A previous run ending at the next start means two runs should have
    # been merged. A previous end beyond it indicates overlap.
    invalid,=con.execute("""
        WITH ordered AS (
            SELECT *, LAG(y_end) OVER (
                PARTITION BY lump_name,x ORDER BY y_start,y_end
            ) AS previous_end
            FROM sprite_opaque_runs
        )
        SELECT COUNT(*) FROM ordered
        WHERE y_start<0 OR y_end<=y_start OR previous_end>=y_start
    """).fetchone()
    assert invalid==0

    # Check exact multiset reconstruction in both directions. Count the
    # differences in SQL rather than transferring every source pixel to Python.
    missing,extra=con.execute("""
        WITH expanded AS (
            SELECT r.lump_name,r.x,y::SMALLINT AS y
            FROM sprite_opaque_runs r
            CROSS JOIN LATERAL range(r.y_start::BIGINT,r.y_end::BIGINT) p(y)
        ),
        missing AS (
            SELECT lump_name,x,y FROM sprite_pixels
            EXCEPT ALL
            SELECT lump_name,x,y FROM expanded
        ),
        extra AS (
            SELECT lump_name,x,y FROM expanded
            EXCEPT ALL
            SELECT lump_name,x,y FROM sprite_pixels
        )
        SELECT (SELECT COUNT(*) FROM missing),(SELECT COUNT(*) FROM extra)
    """).fetchone()
    assert (missing,extra)==(0,0)

    sprite_count,=con.execute("SELECT COUNT(DISTINCT lump_name) FROM sprite_pixels").fetchone()
    print("\nF-S04 — opaque run compression",flush=True)
    print(f"  Sprite lumps:       {sprite_count:,}",flush=True)
    print(f"  Opaque pixel rows:  {source_rows:,}",flush=True)
    print(f"  Run rows:           {run_rows:,}",flush=True)
    print(f"  Row reduction:      {100*(1-run_rows/source_rows):.2f}%",flush=True)
    print(f"  Compression ratio:  {source_rows/run_rows:.3f}x",flush=True)
    print(f"  Mean run length:    {avg_length:.3f}",flush=True)
    print(f"  Longest run:        {max_length}",flush=True)
    print(f"  Setup time:         {build_ms:.3f} ms (single observation)",flush=True)
    print(f"  Missing/extra:      {missing}/{extra}",flush=True)
