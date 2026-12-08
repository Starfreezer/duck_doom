#!/usr/bin/env python3
"""DoomDB B09–B14: standalone wall-renderer optimization benchmark.

Place next to sql/renderer.sql, sql/renderer_helpers.sql, sql/wall_preview.sql.
  python benchmark_renderer_optimization.py duck_doom_test.db --quick
  python benchmark_renderer_optimization.py duck_doom_test.db --all
  python benchmark_renderer_optimization.py duck_doom_test.db --suite B11
  python benchmark_renderer_optimization.py duck_doom_test.db --all --resume

No production SQL edits. All experimental relations/macros are temporary.
Only DuckDB and the Python standard library are required. Uses actual game data.
A completed case is checkpointed atomically; an interrupted case is rerun.
Screening, combinations and final sweeps have distinct matched baselines.
"""
import argparse
import csv
import hashlib
import json
import math
import platform
import random
import re
import shutil
import statistics
import sys
import traceback
from dataclasses import dataclass, asdict, replace
from datetime import datetime
from pathlib import Path
from time import perf_counter_ns

import duckdb

ROOT = Path(__file__).resolve().parent
WIDTH, HEIGHT = 320, 168
FRAME_BYTES = WIDTH * HEIGHT * 3
SCREENSHOT_POSE = (1104.4, -3323.2, 41.0, 84.0)
SEED = 9142026
SUITES = ('B09','B10','B11','B12','B13','B14')
PARAM = re.compile(r'\$(\d+)\b')

def prefix_at(source, stage):
    marker = f"-- @test-cut: {stage}"
    lines = source.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == marker]
    if len(hits) != 1:
        raise ValueError(f"Expected exactly one {marker!r}, found {len(hits)}")
    return "\n".join(lines[:hits[0]]) + "\n"

def temp_helpers(source):
    # Our viewer may load persistent macros. Make only the benchmark's
    # in-memory copy temporary; do not edit the source or stored macros.
    sql, n = re.subn(
        r"(?im)^([ \t]*)CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?MACRO\b",
        r"\1CREATE OR REPLACE TEMP MACRO", source,
    )
    if n < 2:
        raise ValueError("Expected at least the two renderer lighting macros")
    return sql

def get_spawn(con, renderer, map_name, skill):
    row = con.execute("SELECT map_id FROM maps WHERE name = ?",
                      (map_name.upper(),)).fetchone()
    if row is None:
        raise ValueError(f"Unknown map: {map_name}")
    map_id = int(row[0])
    player = con.execute("""
        SELECT id, spawn_x, spawn_y, spawn_angle
        FROM things WHERE map_id = ? AND type = 1
        ORDER BY id LIMIT 1
    """, (map_id,)).fetchone()
    if player is None:
        raise ValueError("No player spawn found")
    pid, x, y, angle = player
    world = (map_id, int(pid), skill)
    floor = con.execute(prefix_at(renderer, "player_sector") +
                        "SELECT floor_height FROM player_sector",
                        world + (float(x), float(y), 0.0, float(angle))).fetchone()
    if floor is None or floor[0] is None:
        raise ValueError("Could not resolve spawn floor")
    return world, (float(x), float(y), float(floor[0]) + 41.0, float(angle))

def make_poses(spawn, second, angles):
    poses = []
    for name, p in (("spawn", spawn), ("screenshot", second)):
        for i in range(angles):
            poses.append(dict(pose_id=f"{name}_{i:02d}", position=name,
                              x=p[0], y=p[1], z=p[2],
                              angle=(p[3] + i*360.0/angles) % 360.0))
    return poses

def pose_params(world, p):
    return world + tuple(p[k] for k in ("x", "y", "z", "angle"))

def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    return s[lo]+(s[min(lo+1,len(s)-1)]-s[lo])*(i-lo)

def profile_metrics(data):
    def get(group, key, fallback=None):
        obj = data.get(group, {})
        val = obj.get(key) if isinstance(obj, dict) else None
        return val if isinstance(val,(int,float)) else data.get(fallback) if fallback else None
    def ms(v):
        return v*1000 if isinstance(v,(int,float)) else None
    result = dict(
        latency_ms=ms(get("query","total_time","latency")),
        planner_ms=ms(get("planner","total_time","planner_time")),
        optimizer_ms=ms(get("optimizer","total_time","all_optimizers")),
        physical_planner_ms=ms(get("physical_planner","total_time","physical_planner")),
        operator_cpu_ms=ms(get("query","cpu_time","cpu_time")),
        intermediate_rows=get("query","total_intermediate_rows","cumulative_cardinality"),
        intermediate_bytes=get("query","total_intermediate_size_bytes"),
        scanned_rows=get("query","total_rows_scanned","cumulative_rows_scanned"),
        peak_buffer_bytes=get("system","peak_buffer_memory","system_peak_buffer_memory"),
        peak_temp_bytes=get("system","peak_temp_dir_size","system_peak_temp_dir_size"),
        bytes_spilled=get("system","total_bytes_spilled"),
    )
    parts = [result[k] for k in ("planner_ms","optimizer_ms","physical_planner_ms")]
    result["preparation_ms"] = sum(parts) if all(v is not None for v in parts) else None
    return result

# Resolution keys from B08b. Packed depth/ID semantics intentionally differ.
RESOLUTION = {
    'window': '''SELECT x,y,light_index,palette_index FROM colored
        QUALIFY ROW_NUMBER() OVER (PARTITION BY x,y ORDER BY depth,stable_id,light_index,palette_index)=1''',
    'arg_min': '''SELECT x,y,winner.light_index AS light_index,winner.palette_index AS palette_index
        FROM (SELECT x,y,ARG_MIN(struct_pack(light_index := light_index,palette_index := palette_index),
        struct_pack(depth := depth,stable_id := stable_id,light_index := light_index,palette_index := palette_index)) AS winner
        FROM colored GROUP BY x,y) w''',
    'struct_min': '''SELECT x,y,winner.light_index AS light_index,winner.palette_index AS palette_index
        FROM (SELECT x,y,MIN(struct_pack(depth := depth,stable_id := stable_id,light_index := light_index,palette_index := palette_index)) AS winner
        FROM colored GROUP BY x,y) w''',
    'packed_min': '''SELECT (pix % rs.screen_w)::INT AS x,(pix // rs.screen_w)::INT AS y,
        ((winner_key >> 8) & 63)::INT AS light_index,(winner_key & 255)::INT AS palette_index
        FROM (SELECT y::BIGINT * rs.screen_w+x AS pix,
           MIN(((GREATEST(0.0::DOUBLE, LEAST(depth,131071.0))*4096)::BIGINT << 34)
           | (LEAST(65535::BIGINT,GREATEST(0::BIGINT,stable_id::BIGINT+32768)) << 14)
           | (light_index::BIGINT << 8) | palette_index::BIGINT) AS winner_key
           FROM colored CROSS JOIN render_settings rs GROUP BY pix) w CROSS JOIN render_settings rs''',
    'packed_linear': '''SELECT (pix % 320)::INT AS x,(pix // 320)::INT AS y,
        ((winner_key >> 8) & 63)::INT AS light_index,(winner_key & 255)::INT AS palette_index
        FROM (SELECT y::BIGINT*320+x AS pix,
           MIN(((GREATEST(0.0::DOUBLE, LEAST(depth,131071.0))*4096)::BIGINT << 34)
           | (LEAST(65535::BIGINT,GREATEST(0::BIGINT,stable_id::BIGINT+32768)) << 14)
           | (light_index::BIGINT << 8) | palette_index::BIGINT) AS winner_key
           FROM colored GROUP BY pix) w''',
}
# B08b's actual packed plan has a separate ranked CTE; retain it exactly.
PACK_RANKED = '''SELECT y::BIGINT * rs.screen_w + x AS pix,
    (((GREATEST(0.0::DOUBLE, LEAST(depth, 131071.0))*4096)::BIGINT) << 34)
    | ((LEAST(65535::BIGINT, GREATEST(0::BIGINT, stable_id::BIGINT + 32768))) << 14)
    | (light_index::BIGINT << 8) | palette_index::BIGINT AS winner_key
    FROM colored CROSS JOIN render_settings rs'''
PACK_RESOLVED = '''SELECT (w.pix % rs.screen_w)::INT AS x,
    (w.pix // rs.screen_w)::INT AS y, ((w.winner_key >> 8) & 63)::INT AS light_index,
    (w.winner_key & 255)::INT AS palette_index
    FROM (SELECT pix, MIN(winner_key) AS winner_key FROM preview_ranked GROUP BY pix) w
    CROSS JOIN render_settings rs'''


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, indent=2, allow_nan=False), encoding='utf-8')
    tmp.replace(path)


def csv_out(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(rows)


def lit(value):
    if isinstance(value, int):
        return f'CAST({value} AS INTEGER)'
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Non-finite parameter')
    return f'CAST({value!r} AS DOUBLE)'


def compact_params(sql):
    # Each split query may depend on only some of the seven original inputs.
    ids = sorted({int(m.group(1)) for m in PARAM.finditer(sql)})
    if any(i < 1 or i > 7 for i in ids):
        raise ValueError(f'Unexpected parameter IDs: {ids}')
    renumber = {i:j+1 for j,i in enumerate(ids)}
    return PARAM.sub(lambda m: '$'+str(renumber[int(m.group(1))]), sql), ids


def strip_comments(sql):
    # The archived renderer uses line comments, no quoted '--' or block comments.
    # Keep quoted strings untouched. Also supports SQL escaped single quotes.
    return re.sub(r"'(?:''|[^'])*'|--[^\n]*|/\*[\s\S]*?\*/",
                  lambda m: m.group(0) if m.group(0).startswith("'") else ' ', sql)


def parse_ctes(sql):
    """Split top-level WITH definitions, not nested queries or strings."""
    s = strip_comments(sql).strip()
    m = re.match(r'WITH\s+(?:RECURSIVE\s+)?', s, re.I)
    if not m:
        raise ValueError('Expected WITH')
    pos = m.end(); out = {}
    while True:
        m = re.match(r'\s*([a-z_]\w*)\s+AS\s*\(', s[pos:], re.I)
        if not m:
            raise ValueError('Unsupported CTE header: '+s[pos:pos+100])
        name = m.group(1); start = pos+m.end(); i=start; depth=1; quoted=None
        while i<len(s) and depth:
            ch=s[i]
            if quoted:
                if ch==quoted:
                    if i+1<len(s) and s[i+1]==quoted:
                        i+=2; continue
                    quoted=None
            elif ch in "'\"": quoted=ch
            elif ch=='(': depth+=1
            elif ch==')': depth-=1
            i+=1
        if depth or name in out:
            raise ValueError('Malformed or duplicate CTE '+name)
        out[name]=s[start:i-1].strip()
        pos=i
        while pos<len(s) and s[pos].isspace(): pos+=1
        if pos==len(s) or s[pos]!=',':
            return out,s[pos:].strip()
        pos+=1


def build_sql(ctes, final, hints=()):
    materialization=dict(hints)
    items=[f'{name} AS {materialization.get(name, "")} (\n{body}\n)' for name,body in ctes.items()]
    return ('WITH RECURSIVE '+',\n'.join(items)+'\n' if items else '')+final.strip().rstrip(';')+'\n'


def replace_once(body, pattern, replacement):
    result,n=re.subn(pattern,replacement,body,flags=re.I|re.S)
    if n!=1:
        raise ValueError(f'Expected one transformation, got {n}: {pattern[:140]}')
    return result


def scalar_rewrite(c, which):
    """Remove a scalar lateral subquery, preserving the original arithmetic."""
    if which=='bsp':
        s=c['bsp_order']; m=re.search(r'CROSS JOIN LATERAL\s*\(\s*SELECT\s+(CASE.*?END) AS front_side\s*\) fs',s,re.S|re.I)
        if not m: raise ValueError('BSP lateral not found')
        c['bsp_order']=s.replace(m.group(0),'').replace('fs.front_side','('+m.group(1)+')')
    elif which=='bounds':
        s=c['columns']; m=re.search(r'CROSS JOIN LATERAL\s*\(\s*SELECT\s+(.*?)\) b\s*\n',s,re.S|re.I)
        if not m: raise ValueError('bounds lateral not found')
        s=s.replace(m.group(0),'')
        s=replace_once(s,r'FROM wall_parts_tex w\s+CROSS JOIN render_settings rs',
                       'FROM (SELECT w.*, '+m.group(1)+' FROM wall_parts_tex w CROSS JOIN render_settings rs) w')
        # Do not let the bounds helper columns leak out of w.*.
        s=s.replace('w.*,','w.* EXCLUDE (on_screen,x_lo,x_hi),',1)
        c['columns']=re.sub(r'\bb\.(on_screen|x_lo|x_hi)\b',r'w.\1',s)
    elif which=='interp':
        s=c['per_column']; m=re.search(r'CROSS JOIN LATERAL\s*\(\s*SELECT\s+(.*?)\) iv\s*$',s,re.S|re.I)
        if not m: raise ValueError('interpolation lateral not found')
        s=s[:m.start()]; s=replace_once(s,r'FROM columns c','FROM (SELECT c.*, '+m.group(1)+' FROM columns c) c')
        s=replace_once(s,r'iv\.invx,\s*iv\.u_over_x,','')
        c['per_column']=s.replace('iv.','c.')
    elif which=='u':
        s=c['wall_columns_tex']; m=re.search(r'CROSS JOIN LATERAL\s*\(\s*SELECT\s+(.*?)\) uv\s*',s,re.S|re.I)
        if not m: raise ValueError('U lateral not found')
        s=s.replace(m.group(0),''); s=replace_once(s,r'FROM clamped_spans_lit c','FROM (SELECT c.*, '+m.group(1)+' FROM clamped_spans_lit c) c')
        s=replace_once(s,r'uv\.u_i,',''); c['wall_columns_tex']=s.replace('uv.','c.')
    else: raise ValueError(which)


def series_rewrite(c, which, table=False):
    if which=='occlusion':
        s=c['occlusion_cols']; pat=r'CROSS JOIN LATERAL generate_series\(\s*(GREATEST\(.*?\)),\s*(LEAST\(.*?\))\s*\) AS gs\(x\)'
        m=re.search(pat,s,re.S|re.I)
        if not m: raise ValueError('occlusion series not found')
        rel='bopt_x gs' if table else 'range(0,320) gs(x)'
        c['occlusion_cols']=s.replace(m.group(0),f'JOIN {rel} ON gs.x BETWEEN {m.group(1)} AND {m.group(2)}')
    elif which=='columns':
        rel='bopt_x gs' if table else 'range(0,320) gs(x)'
        c['columns']=replace_once(c['columns'],r'CROSS JOIN LATERAL\s*generate_series\(([bw])\.x_lo,\s*\1\.x_hi\) AS gs\(x\)',
            lambda m:f'JOIN {rel} ON gs.x BETWEEN {m.group(1)}.x_lo AND {m.group(1)}.x_hi')
    elif which=='fragments':
        rel='bopt_y gs' if table else 'range(0,168) gs(y)'
        c['fragments']=replace_once(c['fragments'],r'CROSS JOIN LATERAL\s*generate_series\(c.y_start,\s*c.y_end\) AS gs\(y\)',f'JOIN {rel} ON gs.y BETWEEN c.y_start AND c.y_end')
    else: raise ValueError(which)


def narrow(c, which):
    if which=='columns':
        names='seg_id part tex y_offset z_bot z_top v_anchor_base v_anchor_add_tex_h f_light fsec invx1 invx2 tex_w tex_h'
        c['columns']=replace_once(c['columns'],r'^SELECT\s+w\.\*(?:\s+EXCLUDE\s*\(on_screen,x_lo,x_hi\))?,','SELECT '+', '.join('w.'+x for x in names.split())+',')
    elif which=='spans':
        names='seg_id part tex tex_w tex_h u_col y_start y_end v0 v_step screen_x_clamped depth_x f_light fsec'
        c['clamped_spans_lit']=replace_once(c['clamped_spans_lit'],r'c\.\*,',', '.join('c.'+x for x in names.split())+',')
    else: raise ValueError(which)


def texture_rewrite(c, which):
    if which=='late':
        c['wall_columns_tex']=replace_once(c['wall_columns_tex'],r',\s*m\.palette_indices AS tex_column','')
        c['wall_columns_tex']=replace_once(c['wall_columns_tex'],r'LEFT JOIN wall_texture_columns m\s+ON m.name = c.tex\s+AND m.col = (?:uv|c)\.u_i','')
        c['fragments']=replace_once(c['fragments'],r'c\.tex_column,','')
        c['wall_tex']=c['wall_tex'].replace('f.tex_column[','m.palette_indices[')
        c['wall_tex'] += '\nLEFT JOIN wall_texture_columns m ON m.name=f.tex AND m.col=f.u_i'
    elif which=='list_extract':
        c['wall_tex']=replace_once(c['wall_tex'],r'f\.tex_column\[f\.v_i \+ 1\]','list_extract(f.tex_column, f.v_i + 1)')
    elif which=='list_sample':
        # Two side-by-side UNNESTs of equal lengths. Compute UV samples per span.
        c['wall_tex']='''SELECT c.screen_x_clamped AS x,
            UNNEST(generate_series(c.y_start,c.y_end)) AS y,
            c.depth_x AS depth, c.light_index, c.stable_id,
            UNNEST(list_transform(generate_series(c.y_start,c.y_end), lambda yy:
                COALESCE(c.tex_column[((FLOOR(c.v0+(yy-c.y_start)*c.v_step)::int % c.tex_h+c.tex_h)%c.tex_h)+1],0)::UTINYINT)) AS palette_index
            FROM wall_columns_tex c'''
    else: raise ValueError(which)


def dependencies(body, names):
    # The archived renderer uses explicit FROM/JOIN references (no comma joins).
    return {m.group(1).lower() for m in re.finditer(r'\b(?:FROM|JOIN)\s+([a-z_]\w*)\b',strip_comments(body),re.I) if m.group(1).lower() in names}


def closure(ctes, final, available=()):
    """Take the transitive dependency closure, substituting materialized cuts."""
    needed=set(); names=set(ctes); available=set(available)
    def visit(name):
        if name in needed: return
        needed.add(name)
        if name not in available:
            for dep in dependencies(ctes[name],names): visit(dep)
    for dep in dependencies(final,names): visit(dep)
    return {k:(f'SELECT * FROM bopt_cut_{k}' if k in available else v) for k,v in ctes.items() if k in needed}


@dataclass(frozen=True)
class Config:
    pack: str='hex_xy'
    grid: str='series'
    resolution: str='arg_min'
    scalar: tuple=()
    series: tuple=()
    narrow: tuple=()
    texture: str='early'
    trim: bool=False
    early_filter: bool=False
    cuts: tuple=()
    storage: str='reuse'
    prepared: bool=False
    transaction: bool=False
    disabled: tuple=()
    hints: tuple=()
    threads: int=1


BASE=Config()


def variant(source, cfg):
    c=dict(source)
    # Ensure only the selected resolution exists, whatever preview version user has.
    c.pop('preview_ranked',None)
    if cfg.resolution=='packed_min':
        new={}
        for k,v in c.items():
            if k=='preview_resolved': new['preview_ranked']=PACK_RANKED; v=PACK_RESOLVED
            new[k]=v
        c=new
    else: c['preview_resolved']=RESOLUTION[cfg.resolution]
    for x in cfg.scalar: scalar_rewrite(c,x)
    for x in cfg.series:
        name,_,mode=x.partition(':'); series_rewrite(c,name,table=(mode=='table'))
    for x in cfg.narrow: narrow(c,x)
    if cfg.early_filter:
        # Valid only for wall-only output. Clip-only spans are needed for visplanes.
        c['wall_parts_tex'] += "\nWHERE wp.tex IS NOT NULL AND wp.tex <> '-'"
    if cfg.texture!='early': texture_rewrite(c,cfg.texture)
    if cfg.grid=='range':
        c['preview_framebuffer']='''SELECT (g.pix % 320) AS x, (g.pix // 320) AS y,
            COALESCE(c.rgb,unhex('000000')) AS rgb
            FROM range(53760) g(pix) LEFT JOIN preview_colored c
            ON c.x=(g.pix % 320) AND c.y=(g.pix // 320)'''
    elif cfg.grid=='table':
        c['preview_framebuffer']='''SELECT g.x,g.y,COALESCE(c.rgb,unhex('000000')) AS rgb
            FROM bopt_grid g LEFT JOIN preview_colored c ON c.x=g.x AND c.y=g.y'''
    elif cfg.grid=='linear_join':
        c['preview_framebuffer']='''SELECT g.x,g.y,COALESCE(c.rgb,unhex('000000')) AS rgb
            FROM bopt_grid g LEFT JOIN preview_colored c ON g.pix=c.y::BIGINT*320+c.x'''
    if cfg.pack=='hex_xy': final="SELECT unhex(string_agg(hex(rgb), '' ORDER BY y,x)) AS frame_rgb FROM preview_framebuffer"
    elif cfg.pack=='hex_linear': final="SELECT unhex(string_agg(hex(rgb), '' ORDER BY y::BIGINT*320+x)) AS frame_rgb FROM preview_framebuffer"
    elif cfg.pack=='hex_rows':
        c['bopt_rows']="SELECT y,string_agg(hex(rgb), '' ORDER BY x) AS row_hex FROM preview_framebuffer GROUP BY y"
        final="SELECT unhex(string_agg(row_hex,'' ORDER BY y)) AS frame_rgb FROM bopt_rows"
    elif cfg.pack=='blob_rows':
        c['bopt_rows']="SELECT y,list_reduce(list(rgb ORDER BY x), lambda a,b: a || b) AS row_blob FROM preview_framebuffer GROUP BY y"
        final="SELECT list_reduce(list(row_blob ORDER BY y), lambda a,b: a || b) AS frame_rgb FROM bopt_rows"
    elif cfg.pack=='hex_blob_rows':
        c['bopt_rows']="SELECT y,unhex(string_agg(hex(rgb),'' ORDER BY x)) AS row_blob FROM preview_framebuffer GROUP BY y"
        final="SELECT list_reduce(list(row_blob ORDER BY y), lambda a,b: a || b) AS frame_rgb FROM bopt_rows"
    else: raise ValueError(cfg.pack)
    return c,final


def statements(source,cfg):
    c,final=variant(source,cfg)
    cuts=[]; available=[]
    for cut in cfg.cuts:
        if cut not in c: raise ValueError('Unknown cut '+cut)
        select='SELECT * FROM '+cut
        # All dependencies of the cut; previously materialized cuts are reused.
        q=build_sql(closure(c,select,available),select,cfg.hints)
        cuts.append((cut,q)); available.append(cut)
    chosen=closure(c,final,available) if cfg.trim or cfg.cuts else c
    return cuts,build_sql(chosen,final,cfg.hints)


# Each screening case changes one concern or a documented group of related changes.
def suite_cases(suite):
    cases=[]
    def add(name,**kw): cases.append((name,replace(BASE,**kw)))
    if suite=='B09':
        for p in ('hex_linear','hex_rows','blob_rows','hex_blob_rows'): add(p,pack=p)
        for g in ('range','table','linear_join'): add('grid_'+g,grid=g)
        add('grid_linear_rows',grid='linear_join',pack='hex_rows')
    elif suite=='B10':
        for s in ('bsp','bounds','interp','u'): add('scalar_'+s,scalar=(s,))
        add('scalar_all',scalar=('bsp','bounds','interp','u'))
        for s in ('occlusion','columns','fragments'): add('range_'+s,series=(s,))
        add('range_all',series=('occlusion','columns','fragments'))
        add('table_all',series=('occlusion:table','columns:table','fragments:table'))
        add('narrow_columns',narrow=('columns',))
        add('narrow_spans',narrow=('spans',))
        add('narrow_both',narrow=('columns','spans'))
        add('trim_unused_ctes',trim=True)
        add('early_texture_filter_wall_only',early_filter=True)
        add('simplify_all',scalar=('bsp','bounds','interp','u'),series=('occlusion','columns','fragments'),narrow=('columns','spans'),trim=True)
    elif suite=='B11':
        for name,cuts in [('2_colored',('colored',)),('2_spans',('clamped_spans_lit',)),('2_columns',('columns',)),('2_bsp',('bsp_order',)),('2_heights',('heights',)),('3_bsp_heights',('bsp_order','heights')),('3_heights_spans',('heights','clamped_spans_lit')),('4_bsp_heights_colored',('bsp_order','heights','colored')),('3_columns_colored',('columns','colored')),('3_spans_colored',('clamped_spans_lit','colored')),('4_columns_spans_colored',('columns','clamped_spans_lit','colored'))]:
            add('reuse_'+name,cuts=cuts)
            if name in ('2_colored','3_columns_colored','4_columns_spans_colored'):
                add('ctas_'+name,cuts=cuts,storage='ctas')
                add('txn_'+name,cuts=cuts,transaction=True)
    elif suite=='B12':
        add('prepared',prepared=True)
        add('prepared_split2',prepared=True,cuts=('colored',))
        add('prepared_split3',prepared=True,cuts=('columns','colored'))
        add('prepared_split4',prepared=True,cuts=('columns','clamped_spans_lit','colored'))
        add('prepared_bsp_heights_colored',prepared=True,cuts=('bsp_order','heights','colored'))
        add('prepared_split3_txn',prepared=True,cuts=('columns','colored'),transaction=True)
        for name in ('join_order','build_side_probe_side','projection_pullup','statistics_propagation','expression_rewriter','projection_placement','unused_columns','filter_pushdown','deliminator','cte_inlining','common_subplan'):
            add('off_'+name,disabled=(name,))
        add('off_join_pair',disabled=('join_order','build_side_probe_side'))
        add('prepared_off_join_pair',prepared=True,disabled=('join_order','build_side_probe_side'))
        for name in ('heights','bsp_order','columns','clamped_spans_lit','colored'):
            add('materialize_'+name,hints=((name,'MATERIALIZED'),))
        for name in ('heights','bsp_order'):
            add('inline_'+name,hints=((name,'NOT MATERIALIZED'),))
        add('packed_min',resolution='packed_min')
        add('packed_prepared',resolution='packed_min',prepared=True)
        add('packed_linear',resolution='packed_linear')
        add('struct_min',resolution='struct_min')
        add('window_control',resolution='window')
    elif suite=='B13':
        add('late_texture_join',texture='late')
        add('list_extract',texture='list_extract')
        add('list_sample_span',texture='list_sample',trim=True)
        add('late_narrow',texture='late',narrow=('spans',))
        add('early_narrow',narrow=('spans',))
    elif suite=='B14':
        for t in (2,4,8,16): add('threads_'+str(t),threads=t)
        for t in (1,2,4,8,16): add('packed_threads_'+str(t),threads=t,resolution='packed_min')
    return cases


def combine(a,b):
    # Overlay only non-default settings, union compatible tuple transformations.
    # Cut layouts and texture/packing modes are alternatives, not additive.
    d=asdict(a)
    for k,v in asdict(b).items():
        if v==getattr(BASE,k): continue
        if k in ('scalar','narrow','disabled'):
            d[k]=tuple(dict.fromkeys((*d[k],*v)))
        elif k=='series':
            choices={x.split(':')[0]:x for x in (*d[k],*v)}; d[k]=tuple(choices.values())
        elif k=='hints':
            d[k]=tuple(dict((*d[k],*v)).items())
        else: d[k]=v
    # CTAS recreates schemas, incompatible with preprepared downstream statements.
    if d['prepared'] and d['storage']=='ctas': d['storage']='reuse'
    return Config(**d)


def config_from(d):
    d=dict(d)
    for k in ('scalar','series','narrow','cuts','disabled'): d[k]=tuple(d[k])
    d['hints']=tuple(tuple(x) for x in d['hints'])
    return Config(**d)


def open_connection(args, helpers, cfg):
    con=duckdb.connect(str(args.db.resolve()),read_only=not args.writable,config={'threads':str(cfg.threads)})
    try:
        con.execute('RESET disabled_optimizers')
        con.execute(helpers)
        # Setup is identical for all variants and excluded from measured frames.
        con.execute('CREATE TEMP TABLE bopt_x AS SELECT x FROM range(320) t(x)')
        con.execute('CREATE TEMP TABLE bopt_y AS SELECT y FROM range(168) t(y)')
        con.execute('CREATE TEMP TABLE bopt_grid AS SELECT pix, pix%320 AS x, pix//320 AS y FROM range(53760) t(pix)')
        if cfg.disabled:
            con.execute("SET disabled_optimizers = '"+','.join(cfg.disabled)+"'")
        return con
    except BaseException:
        con.close(); raise


@dataclass
class Statement:
    name: str
    sql: str
    indices: list
    prepared_name: str=''

    @classmethod
    def make(cls,name,sql):
        q,ids=compact_params(sql)
        return cls(name,q,ids)

    def command(self,params):
        values=tuple(params[i-1] for i in self.indices)
        if self.prepared_name:
            return 'EXECUTE '+self.prepared_name+('('+','.join(map(lit,values))+')' if values else ''), ()
        return self.sql,values


class Runner:
    """One connection per configuration; setup is excluded and separately recorded."""
    def __init__(self,args,helpers,source,cfg,params,sql_dir):
        self.cfg=cfg
        self.con=None
        self.steps=[]
        self.setup_ms=None
        self.prepare_ms=None
        self.settings={}
        sql_dir.mkdir(parents=True,exist_ok=True)
        start=perf_counter_ns()
        cuts,final=statements(source,cfg)
        for cut,q in cuts:
            if cfg.storage=='reuse':
                self.steps.extend([Statement.make('clear_'+cut,f'DELETE FROM bopt_cut_{cut}'),
                    Statement.make('write_'+cut,f'INSERT INTO bopt_cut_{cut}\n'+q)])
            elif cfg.storage=='ctas':
                self.steps.append(Statement.make('write_'+cut,f'CREATE OR REPLACE TEMP TABLE bopt_cut_{cut} AS\n'+q))
            else: raise ValueError(cfg.storage)
        self.steps.append(Statement.make('frame',final))
        for i,s in enumerate(self.steps):
            (sql_dir/f'{i:02d}_{s.name}.sql').write_text(s.sql,encoding='utf-8')
        try:
            self.con=open_connection(args,helpers,cfg)
            self.settings={key:self.con.execute(f"SELECT current_setting('{key}')").fetchone()[0]
                for key in ('threads','disabled_optimizers')}
            # Initialize all cut schemas, in dependency order, outside timing.
            for cut,q in cuts:
                s=Statement.make('init_'+cut,f'CREATE TEMP TABLE bopt_cut_{cut} AS\n'+q)
                (sql_dir/f'init_{cut}.sql').write_text(s.sql,encoding='utf-8')
                self.execute(s,params)
            self.setup_ms=(perf_counter_ns()-start)/1e6
            prep_start=perf_counter_ns()
            if cfg.prepared:
                if cfg.storage=='ctas' and cfg.cuts: raise ValueError('Prepared CTAS not enabled')
                for i,s in enumerate(self.steps):
                    name=f'bopt_stmt_{i}'
                    command='PREPARE '+name+' AS '+s.sql
                    (sql_dir/f'prepare_{i:02d}.sql').write_text(command,encoding='utf-8')
                    self.con.execute(command)
                    s.prepared_name=name
            self.prepare_ms=(perf_counter_ns()-prep_start)/1e6
            dump(sql_dir/'statement_parameters.json',[dict(name=s.name,original_parameter_ids=s.indices,prepared_name=s.prepared_name) for s in self.steps])
        except BaseException:
            self.close(); raise

    def execute(self,s,params):
        q,p=s.command(params)
        cur=self.con.execute(q,p) if p else self.con.execute(q)
        # Consume results of INSERT/DELETE/CTAS too. Count rows returned by DML,
        # not game data. For the frame only, fetch and validate the single BLOB.
        result=cur.fetchall()
        if s.name=='frame':
            if len(result)!=1 or len(result[0])!=1:
                raise AssertionError('Expected exactly one framebuffer value')
            return result[0][0]
        return result

    def frame(self,params):
        t=perf_counter_ns(); parts={}
        if self.cfg.transaction:
            t0=perf_counter_ns(); self.con.execute('BEGIN TRANSACTION'); parts['begin_ms']=(perf_counter_ns()-t0)/1e6
        try:
            for s in self.steps:
                t0=perf_counter_ns(); result=self.execute(s,params); parts[s.name+'_ms']=(perf_counter_ns()-t0)/1e6
            if self.cfg.transaction:
                t0=perf_counter_ns(); self.con.execute('COMMIT'); parts['commit_ms']=(perf_counter_ns()-t0)/1e6
        except BaseException:
            if self.cfg.transaction:
                try:self.con.execute('ROLLBACK')
                except Exception:pass
            raise
        elapsed=(perf_counter_ns()-t)/1e6
        return result,elapsed,parts

    def profile(self,params,expected,folder):
        """Profile each SQL statement in a separate frame, never timed samples."""
        folder.mkdir(parents=True,exist_ok=True)
        metrics=[]; errors=[]
        try:
            try:self.con.execute("SET profiling_mode='detailed'")
            except duckdb.Error:pass
            try:self.con.execute("SET profiling_coverage='ALL'")
            except duckdb.Error:pass
            if self.cfg.transaction:self.con.execute('BEGIN TRANSACTION')
            for i,s in enumerate(self.steps):
                path=folder/f'{i:02d}_{s.name}.json'
                path.unlink(missing_ok=True)
                escaped=str(path.resolve()).replace("'","''")
                active=False
                try:
                    self.con.execute("PRAGMA enable_profiling='json'");active=True
                    self.con.execute(f"SET profiling_output='{escaped}'")
                except Exception as exc:
                    errors.append(dict(statement=s.name,error='profiling setup: '+repr(exc)))
                    if active:self.con.execute('PRAGMA disable_profiling');active=False
                try:
                    result=self.execute(s,params)
                finally:
                    if active:self.con.execute('PRAGMA disable_profiling')
                if s.name=='frame' and result!=expected:
                    raise AssertionError('Profiled frame differs from validated output')
                if active:
                    try:
                        data=json.loads(path.read_text(encoding='utf-8'))
                        metrics.append(dict(statement=s.name,**profile_metrics(data)))
                    except Exception as exc:
                        errors.append(dict(statement=s.name,error='profile read: '+repr(exc)))
            if self.cfg.transaction:self.con.execute('COMMIT')
        except Exception as exc:
            if self.cfg.transaction:
                try:self.con.execute('ROLLBACK')
                except Exception:pass
            errors.append(dict(statement='pipeline',error=repr(exc)))
        finally:
            try:self.con.execute('PRAGMA disable_profiling')
            except Exception:pass
        return metrics,errors

    def close(self):
        if self.con is not None:self.con.close(); self.con=None


def synthetic_packing(con,source):
    # Sparse RGB values containing all 256 byte values, including NUL, backslash
    # and invalid UTF-8. Also an explicitly missing color and black holes.
    # This tests the same assembly expressions used by the full renderer.
    expected=bytearray(FRAME_BYTES); values=[]
    for i in range(256):
        pix=(i*197+19) % (WIDTH*HEIGHT)
        x,y=pix%WIDTH,pix//WIDTH
        rgb=bytes((i,(i*17)%256,255-i));expected[pix*3:pix*3+3]=rgb
        values.append(f"({x},{y},unhex('{rgb.hex()}'))")
    values.append('(0,0,NULL::BLOB)')
    records=[]
    for pack in ('hex_xy','hex_linear','hex_rows','blob_rows','hex_blob_rows'):
        for grid in ('series','range','table','linear_join'):
            cfg=replace(BASE,pack=pack,grid=grid)
            row=dict(pack=pack,grid=grid,status='failed')
            try:
                c,final=variant(source,cfg)
                c['preview_colored']='SELECT * FROM (VALUES '+','.join(values)+') v(x,y,rgb)'
                sql=build_sql(closure(c,final),final)
                frame=con.execute(sql).fetchone()[0]
                diff=frame_diff(frame,bytes(expected))
                row.update(status='ok' if not diff else 'mismatch',different_rgb_pixels=diff,sha256=sha(frame))
            except Exception as exc:row['error']=repr(exc)
            records.append(row)
    return records


def frame_diff(actual,expected):
    if not isinstance(actual,bytes):
        raise AssertionError(f'Framebuffer type {type(actual).__name__}, expected bytes')
    if len(actual)!=FRAME_BYTES:
        raise AssertionError(f'Framebuffer length {len(actual)}, expected {FRAME_BYTES}')
    return 0 if actual==expected else sum(actual[i:i+3]!=expected[i:i+3] for i in range(0,FRAME_BYTES,3))


def stats(values):
    return dict(samples=len(values),median_ms=statistics.median(values),mean_ms=statistics.mean(values),
        min_ms=min(values),p95_ms=percentile(values,.95),p99_ms=percentile(values,.99),max_ms=max(values),
        over_50ms_pct=100*sum(v>50 for v in values)/len(values),
        over_28_57ms_pct=100*sum(v>1000/35 for v in values)/len(values)) if values else {}


def stable_rng(seed,label):
    return random.Random(seed+int(sha(label.encode())[:12],16))


def run_case(ctx,phase,name,cfg,poses,rounds,warmup):
    args=ctx['args'];out=ctx['out']; key=f'{phase}__{name}'
    checkpoint=out/'cases'/f'{key}.json'
    identity=dict(config=asdict(cfg),poses=[p['pose_id'] for p in poses],rounds=rounds,warmup=warmup)
    identity=json.loads(json.dumps(identity))
    if checkpoint.exists():
        record=json.loads(checkpoint.read_text(encoding='utf-8'))
        if record['identity']!=identity:raise RuntimeError('Resume configuration mismatch: '+key)
        if record['status']=='ok' or not args.retry_failed:
            print(f'[{key}] resumed: {record["status"]}',flush=True)
            ctx['records'][key]=record; return record
    print(f'[{key}] {len(poses)} poses x {rounds} rounds',flush=True)
    record=dict(phase=phase,name=name,identity=identity,status='failed',samples=[],checks=[],profiles=[],profile_errors=[])
    runner=None
    sql_dir=out/'sql'/key
    try:
        synthetic=ctx['packing_checks'].get((cfg.pack,cfg.grid))
        if synthetic is None or synthetic['status']!='ok':
            raise AssertionError('Framebuffer assembly failed synthetic check: '+repr(synthetic))
        runner=Runner(args,ctx['helpers'],ctx['source'],cfg,pose_params(ctx['world'],poses[0]),sql_dir)
        record.update(setup_ms=runner.setup_ms,prepare_ms=runner.prepare_ms,settings=runner.settings)
        # Every pose has an independently computed exact WINDOW reference.
        for p in poses:
            pid=p['pose_id']; expected=ctx['refs'][pid]
            frame,_,_=runner.frame(pose_params(ctx['world'],p))
            diff=frame_diff(frame,expected)
            record['checks'].append(dict(pose_id=pid,different_rgb_pixels=diff,sha256=sha(frame),reference_sha256=sha(expected)))
        mismatches=sum(x['different_rgb_pixels'] for x in record['checks'])
        if mismatches:
            record['status']='mismatch'
            record['error']=f'{mismatches} differing RGB pixels across {len(poses)} poses; excluded from timing/ranking'
        else:
            rng=stable_rng(args.seed,key)
            warmposes=list(poses);rng.shuffle(warmposes)
            for i in range(warmup):
                p=warmposes[i%len(warmposes)]
                frame,_,_=runner.frame(pose_params(ctx['world'],p))
                if frame_diff(frame,ctx['refs'][p['pose_id']]):raise AssertionError('Warmup mismatch')
            # Matched pose/round sets for all configurations in this phase.
            # Shuffling is per-case to avoid persistent ordering bias.
            for r in range(rounds):
                order=list(poses);rng.shuffle(order)
                for p in order:
                    pid=p['pose_id']
                    frame,elapsed,parts=runner.frame(pose_params(ctx['world'],p))
                    if frame_diff(frame,ctx['refs'][pid]):raise AssertionError('Timed framebuffer mismatch: '+pid)
                    record['samples'].append(dict(round=r+1,pose_id=pid,position=p['position'],angle=p['angle'],total_ms=elapsed,**parts))
            record['status']='ok'
            record['summary']=stats([r['total_ms'] for r in record['samples']])
            if not args.no_profiles:
                # Separate representative and busiest measured poses, not timed.
                selected=[poses[0],max(poses,key=lambda p:ctx['nfrags'][p['pose_id']])]
                seen=set()
                for p in selected:
                    pid=p['pose_id']
                    if pid in seen:continue
                    seen.add(pid)
                    pm,pe=runner.profile(pose_params(ctx['world'],p),ctx['refs'][pid],out/'profiles'/key/pid)
                    record['profiles'] += [dict(pose_id=pid,**m) for m in pm]
                    record['profile_errors'] += [dict(pose_id=pid,**e) for e in pe]
            print(f'  median {record["summary"]["median_ms"]:.3f} ms; p95 {record["summary"]["p95_ms"]:.3f} ms',flush=True)
    except Exception as exc:
        record['status']='failed';record['error']=repr(exc);record['traceback']=traceback.format_exc()
        print(f'  FAILED: {exc}',flush=True)
    finally:
        if runner is not None:runner.close()
    if record['status']=='mismatch':print('  MISMATCH: '+record['error'],flush=True)
    dump(checkpoint,record);ctx['records'][key]=record
    # Export after each case, so a stopped run still has useful data.
    export(ctx,archive=False)
    return record


def ranking(records):
    return sorted((r for r in records if r['status']=='ok'),key=lambda r:(r['summary']['median_ms'],r['summary']['p95_ms'],r['name']))


def case_config(record):return config_from(record['identity']['config'])


def unique_candidates(candidates):
    seen=set(); result=[]
    for name,cfg in candidates:
        if cfg in seen:continue
        seen.add(cfg);result.append((name,cfg))
    return result


def export(ctx,archive=False):
    out=ctx['out'];records=list(ctx['records'].values())
    samples=[];summaries=[];checks=[];profiles=[];errors=[];status=[]
    for r in records:
        tags=dict(phase=r['phase'],case=r['name'],status=r['status'])
        cfg=r['identity']['config']
        status.append(dict(**tags,error=r.get('error',''),profiles=len(r['profiles']),profile_errors=len(r['profile_errors']),configuration=json.dumps(cfg,sort_keys=True)))
        samples.extend(dict(**tags,**s) for s in r['samples'])
        checks.extend(dict(**tags,**s) for s in r['checks'])
        profiles.extend(dict(**tags,**s) for s in r['profiles'])
        errors.extend(dict(**tags,**s) for s in r['profile_errors'])
        if r['status']=='ok':
            summaries.append(dict(**tags,**r['summary'],setup_ms=r.get('setup_ms'),prepare_ms=r.get('prepare_ms'),threads=cfg['threads'],resolution=cfg['resolution'],cuts=','.join(cfg['cuts']),prepared=cfg['prepared'],configuration=json.dumps(cfg,sort_keys=True)))
    # Compare within the same phase only; use both baseline blocks where present.
    for s in summaries:
        baseline=[r['summary']['median_ms'] for r in records if r['phase']==s['phase'] and r['status']=='ok' and r['name'] in ('baseline_start','baseline_end')]
        if baseline:
            s['baseline_median_ms']=statistics.mean(baseline)
            s['speedup_vs_phase_baseline']=s['baseline_median_ms']/s['median_ms']
    for filename,rows in [('samples.csv',samples),('summary.csv',summaries),('correctness.csv',checks),('profiles_summary.csv',profiles),('case_status.csv',status)]:csv_out(out/filename,rows)
    dump(out/'profile_errors.json',errors)
    dump(out/'progress.json',dict(cases=len(records),ok=sum(r['status']=='ok' for r in records),failed=sum(r['status']=='failed' for r in records),mismatch=sum(r['status']=='mismatch' for r in records),timed_samples=len(samples),profile_records=len(profiles),profile_errors=len(errors)))
    if archive:
        target=shutil.make_archive(str(out),'zip',root_dir=out.parent,base_dir=out.name)
        print('Results archive:',target,flush=True)


def phase_run(ctx,phase,candidates,poses,rounds,warmup):
    results=[run_case(ctx,phase,'baseline_start',BASE,poses,rounds,warmup)]
    if results[0]['status']!='ok':raise RuntimeError(f'{phase} baseline failed: {results[0].get("error")}')
    order=unique_candidates(candidates)
    order=[(n,c) for n,c in order if c!=BASE]
    stable_rng(ctx['args'].seed,phase).shuffle(order)
    for name,cfg in order:results.append(run_case(ctx,phase,name,cfg,poses,rounds,warmup))
    results.append(run_case(ctx,phase,'baseline_end',BASE,poses,rounds,warmup))
    if results[-1]['status']!='ok':raise RuntimeError(f'{phase} ending baseline failed')
    return results


def choose_combinations(screen):
    # Pick up to two independently successful winners per suite (not baseline),
    # then test cumulative candidates, alternative resolution and plan reuse.
    winners={}
    for suite,records in screen.items():
        ranked=ranking(records)
        baseline=statistics.mean(r['summary']['median_ms'] for r in ranked if r['name'].startswith('baseline_'))
        winners[suite]=[r for r in ranked if not r['name'].startswith('baseline_') and r['summary']['median_ms']<baseline][:2]
    combos=[]; current=BASE
    for suite in SUITES[:-1]:
        if winners.get(suite):
            w=case_config(winners[suite][0]);current=combine(current,w)
            combos.append(('cumulative_'+suite,current))
    # Orthogonal, high-value architectural combinations regardless of screening rank.
    simpl=replace(BASE,scalar=('bsp','bounds','interp','u'),series=('occlusion','columns','fragments'),narrow=('columns','spans'),trim=True)
    pack=case_config(winners['B09'][0]) if winners.get('B09') else replace(BASE,pack='hex_rows',grid='table')
    split=case_config(winners['B11'][0]) if winners.get('B11') else replace(BASE,cuts=('columns','colored'))
    combos += [('simplified_packing',combine(simpl,pack)),('simplified_split',combine(simpl,split)),
        ('simplified_split_packing',combine(combine(simpl,split),pack)),('winner_packed',replace(current,resolution='packed_min')),
        ('winner_exact',replace(current,resolution='arg_min')),('winner_prepared',replace(current,prepared=True,storage='reuse')),
        ('winner_direct',replace(current,prepared=False)),('winner_no_split',replace(current,cuts=(),storage='reuse')),
        ('winner_default_optimizers',replace(current,disabled=())),
        ('packed_rows_table',replace(BASE,resolution='packed_min',pack='hex_rows',grid='table')),
        ('packed_simplified_prepared',replace(combine(simpl,pack),resolution='packed_min',prepared=True)),
        ('packed_split_prepared',replace(combine(split,pack),resolution='packed_min',prepared=True,storage='reuse'))]
    for suite,ws in winners.items():
        if suite!='B14' and len(ws)>1:combos.append(('alternate_'+suite,combine(current,case_config(ws[1]))))
    for t in (1,2,4,8,16):
        combos.append(('winner_threads_'+str(t),replace(current,threads=t)))
    return unique_candidates(combos),{s:[r['name'] for r in rs] for s,rs in winners.items()}


def read_sources(root):
    renderer=(root/'sql'/'renderer.sql').read_text(encoding='utf-8')
    preview=(root/'sql'/'wall_preview.sql').read_text(encoding='utf-8')
    helpers=(root/'sql'/'renderer_helpers.sql').read_text(encoding='utf-8')
    prefix=prefix_at(renderer,'colored')
    source,tail=parse_ctes(prefix+'\n'+preview)
    required={'render_context','pos','render_settings','columns','clamped_spans_lit','wall_columns_tex','fragments','wall_tex','colored','preview_resolved','preview_colored','preview_framebuffer'}
    if not required<=source.keys():raise ValueError('Renderer does not match B08b stages: '+str(required-source.keys()))
    # Do not silently reinterpret a modified framebuffer implementation.
    if not re.search(r'unhex\s*\(\s*string_agg\s*\(\s*hex\s*\(rgb\)',tail,re.I):
        raise ValueError('Expected B08b hexadecimal framebuffer tail. Use the archived source for this experiment.')
    return renderer,preview,helpers,prefix,source


def main():
    ap=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('db',type=Path); ap.add_argument('--root',type=Path,default=ROOT)
    ap.add_argument('--all',action='store_true',help='Run all six suites, combinations, full sweep (default)')
    ap.add_argument('--suite',choices=SUITES);ap.add_argument('--quick',action='store_true')
    ap.add_argument('--resume',nargs='?',const='latest',help='Resume latest matching run, or specify directory')
    ap.add_argument('--retry-failed',action='store_true',help='Rerun previously failed/mismatched cases on resume')
    ap.add_argument('--no-profiles',action='store_true');ap.add_argument('--writable',action='store_true',help='Compatibility option; still only TEMP objects')
    ap.add_argument('--map',default='E1M1');ap.add_argument('--skill',type=int,default=2)
    ap.add_argument('--second-pose',nargs=4,type=float,default=SCREENSHOT_POSE)
    ap.add_argument('--seed',type=int,default=SEED);ap.add_argument('--rounds',type=int)
    ap.add_argument('--warmup',type=int);ap.add_argument('--out',type=Path,default=ROOT/'benchmarks')
    args=ap.parse_args()
    if args.all and args.suite:ap.error('--all and --suite are mutually exclusive')
    if args.rounds is not None and args.rounds<1:ap.error('--rounds must be positive')
    if args.warmup is not None and args.warmup<0:ap.error('--warmup must be nonnegative')
    if not args.db.is_file():ap.error('Database not found: '+str(args.db))
    renderer,preview,helpers,prefix,source=read_sources(args.root)
    rounds=args.rounds if args.rounds is not None else (1 if args.quick else 3)
    warmup=args.warmup if args.warmup is not None else (2 if args.quick else 12)
    angles=4 if args.quick else 36
    # Full run screen: 6 angles per position including E1M1 spawn+170° (busy B08b pose).
    indices=(0,2) if args.quick else (0,6,12,17,24,30)
    suites=[args.suite] if args.suite else list(SUITES)
    args.out.mkdir(parents=True,exist_ok=True)
    identity=dict(experiment='B09-B14',database=str(args.db.resolve()),database_sha256=file_sha(args.db),database_wal_sha256=file_sha(Path(str(args.db)+'.wal')) if Path(str(args.db)+'.wal').exists() else None,
        script_sha256=sha(Path(__file__).read_bytes()),renderer_sha256=sha(renderer.encode()),preview_sha256=sha(preview.encode()),helpers_sha256=sha(helpers.encode()),
        duckdb_version=duckdb.__version__,python_version=sys.version,platform=platform.platform(),quick=args.quick,suites=suites,
        map=args.map,skill=args.skill,second_pose=list(args.second_pose),seed=args.seed,rounds=rounds,warmup=warmup,angles=angles,screen_indices=list(indices),
        profiles=not args.no_profiles,writable=args.writable)
    if args.resume:
        if args.resume=='latest':
            candidates=sorted(args.out.glob('b09_b14_*'),reverse=True)
            out=next((p for p in candidates if p.is_dir() and (p/'identity.json').exists() and json.loads((p/'identity.json').read_text())==identity),None)
            if out is None:raise RuntimeError('No matching resumable directory; use the same source, database, script and CLI options')
        else:out=Path(args.resume).resolve()
        if json.loads((out/'identity.json').read_text())!=identity:raise RuntimeError('Resume identity mismatch (source/database/options/version changed)')
    else:
        out=args.out/('b09_b14_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'));out.mkdir()
        dump(out/'identity.json',identity)
    if args.resume and args.retry_failed and (out/'selection.json').exists():
        raise RuntimeError('Retrying failed screening cases could change downstream selection. Start a new run instead; ordinary --resume remains supported.')
    ctx=dict(args=args,out=out,helpers=temp_helpers(helpers),source=source,records={})
    for path in sorted((out/'cases').glob('*.json')):
        ctx['records'][path.stem]=json.loads(path.read_text(encoding='utf-8'))
    source_dir=out/'source';source_dir.mkdir(exist_ok=True)
    for name,sql in [('renderer',renderer),('wall_preview',preview),('renderer_helpers',helpers),('renderer_helpers_used',ctx['helpers']),('colored_prefix',prefix)]:
        (source_dir/(name+'.sql')).write_text(sql,encoding='utf-8')
    shutil.copyfile(Path(__file__).resolve(),out/Path(__file__).name)
    error=None;con=None
    try:
        con=open_connection(args,ctx['helpers'],BASE)
        packing_checks=synthetic_packing(con,source)
        dump(out/'synthetic_packing.json',packing_checks)
        ctx['packing_checks']={(r['pack'],r['grid']):r for r in packing_checks}
        if ctx['packing_checks'][('hex_xy','series')]['status']!='ok':
            raise AssertionError('Synthetic framebuffer baseline failed: '+repr(ctx['packing_checks'][('hex_xy','series')]))
        print(f"Synthetic packing: {sum(r['status']=='ok' for r in packing_checks)}/{len(packing_checks)} configurations passed",flush=True)
        world,spawn=get_spawn(con,renderer,args.map,args.skill)
        dims_query,ids=compact_params(build_sql(closure(source,'SELECT screen_w,screen_h FROM render_settings'),'SELECT screen_w,screen_h FROM render_settings'))
        dims=con.execute(dims_query,tuple((world+spawn)[i-1] for i in ids)).fetchone()
        if dims!=(WIDTH,HEIGHT):raise AssertionError(f'Expected 320x168, got {dims}')
        poses=make_poses(spawn,tuple(args.second_pose),angles)
        screenposes=[p for p in poses if int(p['pose_id'].rsplit('_',1)[1]) in indices]
        # Individual suites use the full pose sweep rather than screening only.
        if args.suite:screenposes=poses
        _,reference_sql=statements(source,replace(BASE,resolution='window'))
        ref_q,ref_ids=compact_params(reference_sql)
        count_sql,count_ids=compact_params(build_sql(closure(source,'SELECT COUNT(*) FROM colored'),'SELECT COUNT(*) FROM colored'))
        refs={};nfrags={};refrows=[]
        print('Building exact WINDOW references for',len(poses),'poses',flush=True)
        for p in poses:
            params=pose_params(world,p);pid=p['pose_id']
            frame=con.execute(ref_q,tuple(params[i-1] for i in ref_ids)).fetchone()[0]
            frame_diff(frame,frame);refs[pid]=frame
            nfrags[pid]=con.execute(count_sql,tuple(params[i-1] for i in count_ids)).fetchone()[0]
            refrows.append(dict(**p,fragments=nfrags[pid],sha256=sha(frame)))
        if not any(nfrags.values()):raise AssertionError('All reference poses have zero wall fragments; invalid benchmark')
        (source_dir/'reference_window.sql').write_text(ref_q,encoding='utf-8')
        csv_out(out/'reference_poses.csv',refrows)
        ctx.update(world=world,refs=refs,nfrags=nfrags)
        try:optimizers=[r[0] for r in con.execute('SELECT name FROM duckdb_optimizers()').fetchall()]
        except duckdb.Error:optimizers=[]
        dump(out/'metadata.json',dict(**identity,world=world,spawn=spawn,poses=poses,screen_poses=[p['pose_id'] for p in screenposes],available_optimizers=optimizers,
            timing='wall clock: execute + fetch + every split DELETE/INSERT/CTAS + optional transaction; setup/validation/warmup/profiling excluded',
            correctness='Every tested frame must exactly equal independent WINDOW RGB BLOB. Packed MIN uses quantized depth and clamped stable ID. RGB comparison does not imply exact resolved tuple equality.',
            profile_note='Individual stage JSON, DML profiling may be unavailable; profiling errors do not invalidate timed samples',
            ranking='Median per phase on identical pose/round set; case order shuffled, start/end baselines; final sweep reranks screened candidates',
            connection='read-only with temporary objects' if not args.writable else 'writable connection, only temporary objects intended'))
        con.close();con=None
        screen={}
        for suite in suites:
            screen[suite]=phase_run(ctx,suite,suite_cases(suite),screenposes,rounds,warmup)
        if not args.suite:
            combos,winners=choose_combinations(screen)
            dump(out/'selection.json',dict(screen_winners=winners,combined_candidates=[dict(name=n,config=asdict(c)) for n,c in combos]))
            combined=phase_run(ctx,'combined',combos,screenposes,rounds,warmup)
            # Final selection: best distinct screening/combined configurations plus
            # best exact and packed candidate. Screening uses the same pose set.
            blocks={**screen,'combined':combined}
            phase_baselines={p:statistics.mean(r['summary']['median_ms'] for r in rs if r['status']=='ok' and r['name'].startswith('baseline_')) for p,rs in blocks.items()}
            pool=sorted([r for rs in blocks.values() for r in rs if r['status']=='ok'],key=lambda r:(r['summary']['median_ms']/phase_baselines[r['phase']],r['summary']['p95_ms']/phase_baselines[r['phase']],r['name']))
            chosen=[];seen={BASE}
            for r in pool:
                cfg=case_config(r)
                if cfg in seen:continue
                seen.add(cfg);chosen.append((f'{r["phase"]}_{r["name"]}',cfg))
                if len(chosen)>=6:break
            for kind in ('arg_min','packed_min'):
                r=next((r for r in pool if (r['identity']['config']['resolution']==kind or kind=='packed_min' and r['identity']['config']['resolution']=='packed_linear') and case_config(r)!=BASE),None)
                if r:chosen.append((f'best_{kind}',case_config(r)))
            chosen=unique_candidates(chosen)
            dump(out/'final_candidates.json',[dict(name=n,config=asdict(c)) for n,c in chosen])
            final=phase_run(ctx,'final',chosen,poses,rounds,warmup)
            base_rows=[r for r in final if r['status']=='ok' and r['name'].startswith('baseline_')]
            base_summary=stats([s['total_ms'] for r in base_rows for s in r['samples']])
            eligible=[dict(name='pooled_baseline',configuration=asdict(BASE),summary=base_summary)]
            eligible.extend(dict(name=r['name'],configuration=r['identity']['config'],summary=r['summary'])
                for r in final if r['status']=='ok' and not r['name'].startswith('baseline_'))
            best=min(eligible,key=lambda r:(r['summary']['median_ms'],r['summary']['p95_ms'],r['name']))
            dump(out/'best_final.json',dict(**best,phase='final',baseline_summary=base_summary,note='Wall-only measurements, not full-game FPS; baseline pools start/end blocks'))
            print(f'Best final median: {best["name"]} {best["summary"]["median_ms"]:.3f} ms',flush=True)
        print('All scheduled phases finished.',flush=True)
    except BaseException as exc:
        error=repr(exc);traceback.print_exc()
    finally:
        if con is not None:con.close()
        dump(out/'status.json',dict(completed=error is None,error=error,case_failures=sum(r['status']!='ok' for r in ctx['records'].values())))
        export(ctx,archive=True)
    return 1 if error else 0


if __name__=='__main__':
    sys.exit(main())

