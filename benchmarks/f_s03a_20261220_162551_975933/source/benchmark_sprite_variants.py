"""F-S03a: compare equivalent sprite metadata retrieval strategies.
Run from project root, e.g. python benchmarks/benchmark_sprite_variants.py --db duck_doom_test.db
No persistent database writes; no dependency beyond DuckDB.
"""
import argparse
import csv
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import statistics
import time
import traceback
import zipfile

import duckdb

HERE = Path(__file__).resolve().parent
VARIANTS = ("two_joins", "lateral", "window", "precomputed_full", "precomputed_keys")
META = ("lump_name", "flipped", "width", "height", "left_offset", "top_offset")
HEAD = ("thing_id", "depth", "side", "base_z", "sector_light", "fullbright")
FIELDS = HEAD + META
VIEW_FIELDS = ("thing_id","x","y","angle","sprite","frame","fullbright",
               "base_z","sector_light","depth","side")


def cut(source, stage):
    mark = "-- @test-cut: " + stage
    if source.count(mark) != 1:
        raise ValueError(f"Expected exactly one {mark}")
    return source.split(mark)[0]


def queries(source, scope):
    base = cut(source, "sprite_viewspace")
    end = cut(source, "sprite_variants")
    assert end.startswith(base)
    production = end[len(base):]
    # Extract the exact production rotation subquery, including near filtering.
    start = production.index("    FROM (\n        SELECT")
    stop = production.index("\n    LEFT JOIN sprite_frames d", start)
    wanted = production[start:stop]
    assert wanted.rstrip().endswith(") s")
    if scope == "lookup_only":
        base = cut(source, "cam") + """
        , sprite_viewspace AS (
            SELECT """ + ", ".join(VIEW_FIELDS) + """
            FROM sprite_viewspace_snapshot
            WHERE pose_id = $8::INTEGER
        )
        """
    selected = ", ".join("s."+c for c in HEAD)
    metadata = ", ".join("f."+c for c in META)
    opening = "\n, sprite_variants AS (\n    SELECT " + selected + ", " + metadata + "\n"
    close = "\n)\nSELECT * FROM sprite_variants"
    return {
        "two_joins": base + production + "\nSELECT * FROM sprite_variants",
        "lateral": base + opening + wanted + """
            JOIN LATERAL (
                SELECT f.* FROM sprite_frames f
                WHERE f.sprite=s.sprite AND f.frame=s.frame
                  AND f.rotation IN (0,s.wanted_rotation)
                ORDER BY CASE WHEN f.rotation=s.wanted_rotation THEN 0 ELSE 1 END
                LIMIT 1
            ) f ON TRUE
        """ + close,
        "window": base + opening + wanted + """
            JOIN sprite_frames f ON f.sprite=s.sprite AND f.frame=s.frame
                AND f.rotation IN (0,s.wanted_rotation)
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY s.thing_id
                ORDER BY CASE WHEN f.rotation=s.wanted_rotation THEN 0 ELSE 1 END
            )=1
        """ + close,
        "precomputed_full": base + opening + wanted + """
            JOIN sprite_rotation_lookup f
              ON f.sprite=s.sprite AND f.frame=s.frame
             AND f.wanted_rotation=s.wanted_rotation
        """ + close,
        "precomputed_keys": base + opening + wanted + """
            JOIN sprite_rotation_keys k
              ON k.sprite=s.sprite AND k.frame=s.frame
             AND k.wanted_rotation=s.wanted_rotation
            JOIN sprite_frames f
              ON f.sprite=k.sprite AND f.frame=k.frame
             AND f.rotation=k.resolved_rotation
        """ + close,
    }


KEY_SQL = """
CREATE TEMP TABLE sprite_rotation_keys AS
SELECT p.sprite,p.frame,r.wanted_rotation::SMALLINT AS wanted_rotation,
       COALESCE(d.rotation,f.rotation)::SMALLINT AS resolved_rotation
FROM (SELECT DISTINCT sprite,frame FROM sprite_frames) p
CROSS JOIN range(1,9) r(wanted_rotation)
LEFT JOIN sprite_frames d
  ON d.sprite=p.sprite AND d.frame=p.frame AND d.rotation=r.wanted_rotation
LEFT JOIN sprite_frames f
  ON f.sprite=p.sprite AND f.frame=p.frame AND f.rotation=0
 AND d.rotation IS NULL
WHERE COALESCE(d.rotation,f.rotation) IS NOT NULL
"""
FULL_SQL = """
CREATE TEMP TABLE sprite_rotation_lookup AS
SELECT k.sprite,k.frame,k.wanted_rotation,
       """ + ", ".join("f."+c for c in META) + """
FROM sprite_rotation_keys k
JOIN sprite_frames f
  ON f.sprite=k.sprite AND f.frame=k.frame AND f.rotation=k.resolved_rotation
"""


def ms(start):
    return (time.perf_counter_ns()-start)/1e6


def frames_dict(con):
    rows = con.execute("SELECT sprite,frame,rotation,"+",".join(META)+" FROM sprite_frames").fetchall()
    result = {tuple(r[:3]):tuple(r[3:]) for r in rows}
    assert len(result)==len(rows)
    return result


def build_lookup(con, frames):
    t = time.perf_counter_ns()
    con.execute(KEY_SQL)
    key_ms = ms(t)
    t = time.perf_counter_ns()
    con.execute(FULL_SQL)
    full_extra_ms = ms(t)
    keys = {}
    full = {}
    for sprite, frame in sorted({k[:2] for k in frames}):
        for rotation in range(1,9):
            chosen = rotation if (sprite,frame,rotation) in frames else 0
            if (sprite,frame,chosen) in frames:
                keys[(sprite,frame,rotation)] = chosen
                full[(sprite,frame,rotation)] = frames[(sprite,frame,chosen)]
    actual_keys = con.execute("SELECT * FROM sprite_rotation_keys").fetchall()
    actual_full = con.execute("SELECT * FROM sprite_rotation_lookup").fetchall()
    assert len(actual_keys)==len(keys) and {r[:3]:r[3] for r in actual_keys}==keys
    assert len(actual_full)==len(full) and {r[:3]:r[3:] for r in actual_full}==full
    return dict(key_build_ms=key_ms, full_extra_build_ms=full_extra_ms,
                full_total_build_ms=key_ms+full_extra_ms,
                frame_rows=len(frames), key_rows=len(keys), full_rows=len(full))


def reference(viewrows, frames, p):
    expected = []
    px,py = p[3:5]
    for i,x,y,angle,sprite,frame,bright,z,light,depth,side in viewrows:
        if depth < 4.0:
            continue
        bearing = math.degrees(math.atan2(y-py,x-px))
        rotation = math.floor((bearing-angle+202.5)/45.0)%8+1
        metadata = frames.get((sprite,frame,rotation),frames.get((sprite,frame,0)))
        if metadata is not None:
            expected.append((i,depth,side,z,light,bright,*metadata))
    return sorted(expected)


def get_poses(con, args):
    found = con.execute("SELECT map_id FROM maps WHERE name=?", [args.map]).fetchone()
    if found is None:
        raise ValueError(f"Map {args.map} not loaded")
    map_id, = found
    player, x, y, angle = con.execute("""
        SELECT id,x,y,angle FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1
    """, [map_id]).fetchone()
    if args.map == "E1M1":
        poses = json.loads((HERE/"flat_poses.json").read_text())["poses"]
    else:
        poses = [dict(pose_id=f"spawn_{i:02}",x=float(x),y=float(y),z=41.,
                      angle=float(angle)+i*10.,position="spawn") for i in range(36)]
    if args.quick:
        poses = poses[::9]
    return [(p["pose_id"],(map_id,player,args.skill,*[float(p[k]) for k in ("x","y","z","angle")]))
            for p in poses]


def lit(v):
    if isinstance(v,int):
        return str(v)
    if not math.isfinite(float(v)):
        raise ValueError("Nonfinite parameter")
    return repr(float(v))


def execute(con, query, mode, name, params):
    if mode=="direct":
        return con.execute(query,params)
    return con.execute("EXECUTE "+name+"("+",".join(map(lit,params))+")")


def checked_rows(cur):
    if tuple(d[0] for d in cur.description)!=FIELDS:
        raise RuntimeError(f"Wrong columns: {cur.description}")
    rows = sorted(cur.fetchall())
    if len({r[0] for r in rows})!=len(rows):
        raise RuntimeError("Duplicate entity IDs")
    return rows


def csv_out(path, rows):
    if not rows:
        path.write_text("")
        return
    with path.open("w",newline="",encoding="utf-8") as f:
        writer=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def percentile(values, p):
    ordered=sorted(values)
    at=(len(ordered)-1)*p
    lo=int(at)
    hi=min(lo+1,len(ordered)-1)
    return ordered[lo]+(ordered[hi]-ordered[lo])*(at-lo)


def write_results(out, raw, setup, validate, prepares, errors):
    csv_out(out/"timings.csv",raw)
    csv_out(out/"lookup_build.csv",setup)
    csv_out(out/"validations.csv",validate)
    csv_out(out/"prepare.csv",prepares)
    (out/"errors.json").write_text(json.dumps(errors,indent=2))
    groups={}
    for row in raw:
        k=tuple(row[x] for x in ("threads","scope","mode","variant"))
        groups.setdefault(k,[]).append(row["ms"])
    summary=[]
    for k,times in sorted(groups.items()):
        baseline=groups.get((*k[:3],"two_joins"))
        med=statistics.median(times)
        summary.append(dict(zip(("threads","scope","mode","variant"),k),
            samples=len(times),median_ms=med,mean_ms=statistics.mean(times),
            p95_ms=percentile(times,.95),p99_ms=percentile(times,.99),
            min_ms=min(times),max_ms=max(times),
            speedup_vs_two_joins=(statistics.median(baseline)/med if baseline and med else None)))
    csv_out(out/"summary.csv",summary)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True,type=Path)
    parser.add_argument("--renderer",type=Path,default=HERE.parent/"sql"/"renderer_flat_late.sql")
    parser.add_argument("--out",type=Path,default=Path("benchmarks"))
    parser.add_argument("--map",default="E1M1")
    parser.add_argument("--skill",type=int,choices=range(5),default=2)
    parser.add_argument("--threads",type=int,nargs="+",default=[1,2])
    parser.add_argument("--rounds",type=int,default=5)
    parser.add_argument("--quick",action="store_true")
    args=parser.parse_args()
    if args.rounds<1 or any(t<1 for t in args.threads):
        parser.error("rounds and threads must be positive")
    if not args.db.is_file():
        parser.error(f"Database not found: {args.db}")
    if Path(str(args.db)+".wal").exists():
        parser.error("Close database writers and cleanly close the database first (WAL present).")
    source=args.renderer.read_text(encoding="utf-8-sig")
    out=args.out/("f_s03a_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    out.mkdir(parents=True)
    (out/"source").mkdir()
    (out/"profiles").mkdir()
    (out/"source"/"renderer_flat_late.sql").write_text(source,encoding="utf-8")
    (out/"source"/"benchmark_sprite_variants.py").write_bytes(Path(__file__).read_bytes())
    (out/"source"/"flat_poses.json").write_bytes((HERE/"flat_poses.json").read_bytes())
    (out/"source"/"lookup_setup.sql").write_text(KEY_SQL+";\n"+FULL_SQL+";\n")
    scopes=("full_prefix","lookup_only")
    qs={scope:queries(source,scope) for scope in scopes}
    for scope in scopes:
        for name,q in qs[scope].items():
            (out/"source"/f"{scope}_{name}.sql").write_text(q)
    metadata=dict(duckdb=duckdb.__version__,python=platform.python_version(),
                  platform=platform.platform(),db=str(args.db.resolve()),args=vars(args),
                  sql_sha256=hashlib.sha256(source.encode()).hexdigest(),
                  timing="execute + fetchall; sort and correctness validation excluded")
    (out/"metadata.json").write_text(json.dumps(metadata,indent=2,default=str))
    raw,setup,validate,prepares,errors=[],[],[],[],[]
    rng=random.Random(20261220)
    try:
        for threads in args.threads:
            con=duckdb.connect(str(args.db),read_only=True,config={"threads":str(threads)})
            try:
                poses=get_poses(con,args)
                (out/"poses.json").write_text(json.dumps(poses,indent=2))
                frames=frames_dict(con)
                setup.append(dict(threads=threads,**build_lookup(con,frames)))
                viewq=cut(source,"sprite_viewspace")+"\nSELECT * FROM sprite_viewspace"
                expected={}
                con.execute("""
                    CREATE TEMP TABLE sprite_viewspace_snapshot (
                        pose_id INTEGER,thing_id INTEGER,x FLOAT,y FLOAT,angle FLOAT,
                        sprite VARCHAR,frame VARCHAR,fullbright BOOLEAN,base_z FLOAT,
                        sector_light SMALLINT,depth DOUBLE,side DOUBLE
                    )
                """)
                stock={}
                snapshot_rows=[]
                for idx,(label,p) in enumerate(poses):
                    view=con.execute(viewq,p).fetchall()
                    snapshot_rows.extend((idx,*r) for r in view)
                    expected[idx]=reference(view,frames,p)
                    stock[idx]=checked_rows(con.execute(qs["full_prefix"]["two_joins"],p))
                    assert stock[idx]==expected[idx], f"Python reference mismatch at {label}"
                if snapshot_rows:
                    con.executemany("INSERT INTO sprite_viewspace_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",snapshot_rows)
                for scope in scopes:
                    for mode in ("direct","prepared"):
                        names={v:f"sprite_{v}" for v in VARIANTS}
                        if mode=="prepared":
                            for v in VARIANTS:
                                t=time.perf_counter_ns()
                                con.execute("PREPARE "+names[v]+" AS "+qs[scope][v])
                                prepares.append(dict(threads=threads,scope=scope,variant=v,ms=ms(t)))
                        # Validate every strategy/pose before warm-up and timing.
                        for i,(label,p) in enumerate(poses):
                            params=p+(i,) if scope=="lookup_only" else p
                            for v in VARIANTS:
                                got=checked_rows(execute(con,qs[scope][v],mode,names[v],params))
                                assert got==stock[i], f"{scope}/{mode}/{v}/{label}: different output"
                                validate.append(dict(threads=threads,scope=scope,mode=mode,
                                                     variant=v,pose=label,rows=len(got),status="ok"))
                        for v in VARIANTS:
                            p=poses[0][1]+(0,) if scope=="lookup_only" else poses[0][1]
                            execute(con,qs[scope][v],mode,names[v],p).fetchall()
                        for rnd in range(args.rounds):
                            jobs=[(i,v) for i in range(len(poses)) for v in VARIANTS]
                            rng.shuffle(jobs)
                            for i,v in jobs:
                                label,p=poses[i]
                                params=p+(i,) if scope=="lookup_only" else p
                                t=time.perf_counter_ns()
                                rows=execute(con,qs[scope][v],mode,names[v],params).fetchall()
                                duration=ms(t)
                                assert sorted(rows)==stock[i], f"Timed mismatch: {v}, {label}"
                                raw.append(dict(threads=threads,scope=scope,mode=mode,variant=v,
                                                round=rnd,pose=label,rows=len(rows),ms=duration))
                            print(f"threads={threads} {scope} {mode} round {rnd+1}/{args.rounds}",flush=True)
                        # Profiles are deliberately outside timings.
                        for v in VARIANTS:
                            for i in sorted({0,len(poses)//2}):
                                p=poses[i][1]+(i,) if scope=="lookup_only" else poses[i][1]
                                stem=f"t{threads}_{scope}_{mode}_{v}_{i}"
                                try:
                                    if mode=="direct":
                                        plan=con.execute("EXPLAIN ANALYZE "+qs[scope][v],p).fetchall()
                                    else:
                                        plan=con.execute("EXPLAIN ANALYZE EXECUTE "+names[v]+"("+",".join(map(lit,p))+")").fetchall()
                                    (out/"profiles"/(stem+".txt")).write_text("\n".join(str(r[-1]) for r in plan))
                                except Exception as e:
                                    (out/"profiles"/(stem+"_error.txt")).write_text(repr(e))
                        if mode=="prepared":
                            for v in VARIANTS:
                                con.execute("DEALLOCATE "+names[v])
                        write_results(out,raw,setup,validate,prepares,errors)
            finally:
                con.close()
    except Exception:
        errors.append(traceback.format_exc())
        print(errors[-1],flush=True)
    finally:
        write_results(out,raw,setup,validate,prepares,errors)
        archive=out.with_suffix(".zip")
        with zipfile.ZipFile(archive,"w",compression=zipfile.ZIP_DEFLATED) as z:
            for file in sorted(out.rglob("*")):
                if file.is_file():
                    z.write(file,file.relative_to(out))
        print(f"Result ZIP: {archive}",flush=True)
    return 1 if errors else 0


if __name__=="__main__":
    raise SystemExit(main())
