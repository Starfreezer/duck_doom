#!/usr/bin/env python3
"""DoomDB F-B02b.1: exact framebuffer serialization benchmark.
Run from project root: python benchmark_flat_serialization.py duck_doom_test.db
No production edits. Uses exact F-B02a source hashes, poses and reference hashes.
Isolated and complete-query timings are separate; unsupported probes are reported.
"""
import argparse
import csv
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import statistics as st
import sys
import traceback
import threading
from contextlib import contextmanager
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter_ns

import duckdb

WIDTH, HEIGHT = 320, 168
FRAME_SIZE = WIDTH * HEIGHT
MARKERS = ('inputs', 'render_settings', 'cam', 'visible_children', 'bsp_order',
           'player_sector', 'segs_with_verts', 'viewspace', 'visible', 'clipped',
           'projected', 'on_screen', 'heights', 'segment_columns', 'column_boundaries',
           'wall_spans', 'clamped_spans', 'wall_fragments', 'resolved_pixels', 'framebuffer')


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str, allow_nan=False), encoding='utf-8')


def csv_out(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def prefix(sql, stage):
    lines = sql.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == f'-- @test-cut: {stage}']
    if len(hits) != 1:
        raise ValueError(f'Expected exactly one marker for {stage}, found {len(hits)}')
    return '\n'.join(lines[:hits[0]]) + '\n'


def connect(args, setup):
    con = duckdb.connect(str(args.db), read_only=True, config={'threads': str(args.threads)})
    try:
        con.execute("SET disabled_optimizers = ''")
        con.execute(setup)
        actual = con.execute("SELECT current_setting('threads'), current_setting('disabled_optimizers')").fetchone()
        if int(actual[0]) != args.threads or actual[1]:
            raise RuntimeError(f'Unexpected settings: {actual}')
        grid = con.execute('SELECT pixel_id,x,y FROM flat_pixel_grid ORDER BY pixel_id')
        if tuple(str(d[1]) for d in grid.description) != ('USMALLINT','USMALLINT','UTINYINT'):
            raise AssertionError('Unexpected grid types')
        if grid.fetchall() != [(i,i%WIDTH,i//WIDTH) for i in range(FRAME_SIZE)]:
            raise AssertionError('Incorrect static grid')
        return con
    except BaseException:
        con.close()
        raise


def params(world,p):
    return world+tuple(p[k] for k in ('x','y','z','angle'))


class QueryTimeout(RuntimeError):
    pass


@contextmanager
def query_guard(con, seconds, label):
    # DuckDB supports interrupting a running query from another thread.
    # Start/stop the watchdog outside the measured execute/fetch interval.
    fired = threading.Event() if seconds > 0 else None
    timer = None
    if fired is not None:
        def interrupt():
            fired.set()
            con.interrupt()
        timer = threading.Timer(seconds, interrupt)
        timer.daemon = True
        timer.start()
    try:
        yield
    except Exception as exc:
        if fired is not None and fired.is_set():
            raise QueryTimeout(f'{label}: exceeded {seconds:g} s') from exc
        # DuckDB may translate Ctrl+C into RuntimeError: Query interrupted.
        if ('query interrupted' in str(exc).lower()
                or type(exc).__name__ == 'InterruptException'):
            raise KeyboardInterrupt(f'{label}: query interrupted') from exc
        raise
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
    if fired is not None and fired.is_set():
        raise QueryTimeout(f'{label}: exceeded {seconds:g} s')


def run_frame(con, sql, par, timeout=0, label='frame'):
    with query_guard(con, timeout, label):
        t0=perf_counter_ns()
        cur=con.execute(sql,par)
        t1=perf_counter_ns()
        row=cur.fetchone()
        t2=perf_counter_ns()
        if tuple((d[0],str(d[1])) for d in cur.description) != (('frame_gray','BLOB'),):
            raise AssertionError(f'Unexpected frame schema: {cur.description}')
        if row is None or not isinstance(row[0],bytes) or len(row[0])!=FRAME_SIZE or cur.fetchone() is not None:
            raise AssertionError('Expected exactly one 53760-byte BLOB')
    return row[0],dict(execute_ms=(t1-t0)/1e6,fetch_ms=(t2-t1)/1e6,total_ms=(t2-t0)/1e6)


def verify(actual,expected,label):
    if not isinstance(actual,bytes) or len(actual)!=len(expected):
        raise AssertionError(f'{label}: expected {len(expected)} raw bytes, got {type(actual).__name__} of length {len(actual) if hasattr(actual,"__len__") else "unknown"}')
    if actual!=expected:
        i=next(i for i,(a,b) in enumerate(zip(actual,expected)) if a!=b)
        raise AssertionError(f'{label}: pixel ({i%WIDTH},{i//WIDTH}) expected {expected[i]}, got {actual[i]}')


def metrics(data):
    # DuckDB 2.x nested profile and older flat profile formats.
    def get(section, key, legacy):
        obj = data.get(section, {})
        value = obj.get(key) if isinstance(obj, dict) else None
        if value is None:
            value = data.get(legacy)
        return value if isinstance(value, (int, float)) and math.isfinite(value) else None
    result = {}
    for name, section, key, legacy in [
        ('latency_ms','query','total_time','latency'),
        ('planner_ms','planner','total_time','planner_time'),
        ('binding_ms','planner','binding_time','planner_binding'),
        ('optimizer_ms','optimizer','total_time','all_optimizers'),
        ('physical_planner_ms','physical_planner','total_time','physical_planner'),
        ('cpu_ms','query','cpu_time','cpu_time'),
        ('rows_scanned','query','total_rows_scanned','cumulative_rows_scanned'),
        ('intermediate_rows','query','total_intermediate_rows','cumulative_cardinality'),
        ('intermediate_bytes','query','total_intermediate_size_bytes','cumulative_result_set_size'),
        ('peak_buffer_bytes','system','peak_buffer_memory','system_peak_buffer_memory'),
        ('peak_temp_bytes','system','peak_temp_dir_size','system_peak_temp_dir_size'),
        ('bytes_read','io','total_bytes_read','total_bytes_read'),
        ('bytes_written','io','total_bytes_written','total_bytes_written')]:
        value = get(section, key, legacy)
        result[name] = value * 1000 if value is not None and name.endswith('_ms') else value
    parts = [result[k] for k in ('planner_ms','optimizer_ms','physical_planner_ms')]
    result['planning_total_ms'] = sum(parts) if all(v is not None for v in parts) else None
    for k in ('join_order','build_side_probe_side','unused_columns','cte_inlining',
              'projection_pullup','projection_placement','statistics_propagation','filter_pushdown'):
        value = get('optimizer', k, 'optimizer_'+k)
        result['opt_'+k+'_ms'] = None if value is None else value*1000
    return result


def operator_rows(data, label):
    result = []
    def walk(node, path):
        if not isinstance(node, dict):
            return
        result.append(dict(**label, path=path,
            operator=node.get('type', node.get('operator_type', node.get('name'))),
            rows=node.get('intermediate_rows', node.get('operator_cardinality')),
            bytes=node.get('intermediate_size_bytes', node.get('result_set_size')),
            rows_scanned=node.get('rows_scanned', node.get('operator_rows_scanned')),
            cpu_seconds=node.get('timing', node.get('operator_timing')),
            extra_info=json.dumps(node.get('extra_info', {}), default=str)))
        for i, child in enumerate(node.get('children', [])):
            walk(child, f'{path}.{i}')
    for i, node in enumerate(data.get('operator', data.get('children', []))):
        walk(node, str(i))
    return result


def percentile(values, p):
    s = sorted(values)
    i = (len(s)-1)*p
    lo = int(i)
    return s[lo]+(s[min(lo+1,len(s)-1)]-s[lo])*(i-lo)


def stats(values):
    return dict(n=len(values), min_ms=min(values), median_ms=st.median(values),
                mean_ms=st.mean(values), stdev_ms=st.stdev(values) if len(values)>1 else 0,
                p95_ms=percentile(values,.95), p99_ms=percentile(values,.99), max_ms=max(values))


def profile_one(con,sql,par,expected,folder,label,timeout=0):
    path=folder/'profile.json'
    try:
        con.execute("SET profiling_mode = 'detailed'")
        con.execute("SET profiling_coverage = 'ALL'")
        con.execute("SET enable_profiling = 'json'")
        escaped=str(path.resolve()).replace("'","''")
        con.execute(f"SET profiling_output = '{escaped}'")
        # Consume all rows before reading the profile; unlike the timed path,
        # this guarantees completion even if fetchone does not finalize it.
        with query_guard(con,timeout,f"profile {label}"):
            cur=con.execute(sql,par)
            rows=cur.fetchall()
        if len(rows)!=1 or len(rows[0])!=1 or tuple((d[0],str(d[1])) for d in cur.description) != (('frame_gray','BLOB'),):
            raise AssertionError('Invalid profiled result')
        verify(rows[0][0],expected,str(label))
        data=json.loads(path.read_text(encoding='utf-8'))
        query=data.get('query',{})
        captured=query.get('sql',data.get('query_name')) if isinstance(query,dict) else data.get('query_name')
        if not isinstance(captured,str) or not captured.lstrip().upper().startswith('WITH') or 'frame_gray' not in captured.lower():
            raise RuntimeError('Profile query identity could not be verified')
        ops=operator_rows(data,label)
        result=dict(**label,**metrics(data))
        result['group_by_operators']=';'.join(str(o['operator']) for o in ops if 'GROUP_BY' in str(o['operator']).upper())
        return result,ops
    finally:
        con.execute('PRAGMA disable_profiling')



# Frozen F-B02a manifest; values are unchanged.
REFERENCE = {'sql_sha256': {'renderer_flat_late.sql': 'b933680319139110382a8d2c72ef45edea6c03903f6e76ba3d6dca2f4cde6a73',
                'renderer_flat_setup.sql': '43c7457fa4dda7c7e07949345bc8c97c01723a79559e6b58a13f15c96495b30e'},
 'world': [1, 0, 2],
 'poses': [{'pose_id': 'spawn_00',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 90.0},
           {'pose_id': 'spawn_01',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 100.0},
           {'pose_id': 'spawn_02',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 110.0},
           {'pose_id': 'spawn_03',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 120.0},
           {'pose_id': 'spawn_04',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 130.0},
           {'pose_id': 'spawn_05',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 140.0},
           {'pose_id': 'spawn_06',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 150.0},
           {'pose_id': 'spawn_07',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 160.0},
           {'pose_id': 'spawn_08',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 170.0},
           {'pose_id': 'spawn_09',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 180.0},
           {'pose_id': 'spawn_10',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 190.0},
           {'pose_id': 'spawn_11',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 200.0},
           {'pose_id': 'spawn_12',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 210.0},
           {'pose_id': 'spawn_13',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 220.0},
           {'pose_id': 'spawn_14',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 230.0},
           {'pose_id': 'spawn_15',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 240.0},
           {'pose_id': 'spawn_16',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 250.0},
           {'pose_id': 'spawn_17',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 260.0},
           {'pose_id': 'spawn_18',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 270.0},
           {'pose_id': 'spawn_19',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 280.0},
           {'pose_id': 'spawn_20',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 290.0},
           {'pose_id': 'spawn_21',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 300.0},
           {'pose_id': 'spawn_22',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 310.0},
           {'pose_id': 'spawn_23',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 320.0},
           {'pose_id': 'spawn_24',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 330.0},
           {'pose_id': 'spawn_25',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 340.0},
           {'pose_id': 'spawn_26',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 350.0},
           {'pose_id': 'spawn_27',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 0.0},
           {'pose_id': 'spawn_28',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 10.0},
           {'pose_id': 'spawn_29',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 20.0},
           {'pose_id': 'spawn_30',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 30.0},
           {'pose_id': 'spawn_31',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 40.0},
           {'pose_id': 'spawn_32',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 50.0},
           {'pose_id': 'spawn_33',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 60.0},
           {'pose_id': 'spawn_34',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 70.0},
           {'pose_id': 'spawn_35',
            'position': 'spawn',
            'x': 1056.0,
            'y': -3616.0,
            'z': 41.0,
            'angle': 80.0},
           {'pose_id': 'busy_00',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 84.0},
           {'pose_id': 'busy_01',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 94.0},
           {'pose_id': 'busy_02',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 104.0},
           {'pose_id': 'busy_03',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 114.0},
           {'pose_id': 'busy_04',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 124.0},
           {'pose_id': 'busy_05',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 134.0},
           {'pose_id': 'busy_06',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 144.0},
           {'pose_id': 'busy_07',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 154.0},
           {'pose_id': 'busy_08',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 164.0},
           {'pose_id': 'busy_09',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 174.0},
           {'pose_id': 'busy_10',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 184.0},
           {'pose_id': 'busy_11',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 194.0},
           {'pose_id': 'busy_12',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 204.0},
           {'pose_id': 'busy_13',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 214.0},
           {'pose_id': 'busy_14',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 224.0},
           {'pose_id': 'busy_15',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 234.0},
           {'pose_id': 'busy_16',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 244.0},
           {'pose_id': 'busy_17',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 254.0},
           {'pose_id': 'busy_18',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 264.0},
           {'pose_id': 'busy_19',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 274.0},
           {'pose_id': 'busy_20',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 284.0},
           {'pose_id': 'busy_21',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 294.0},
           {'pose_id': 'busy_22',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 304.0},
           {'pose_id': 'busy_23',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 314.0},
           {'pose_id': 'busy_24',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 324.0},
           {'pose_id': 'busy_25',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 334.0},
           {'pose_id': 'busy_26',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 344.0},
           {'pose_id': 'busy_27',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 354.0},
           {'pose_id': 'busy_28',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 4.0},
           {'pose_id': 'busy_29',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 14.0},
           {'pose_id': 'busy_30',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 24.0},
           {'pose_id': 'busy_31',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 34.0},
           {'pose_id': 'busy_32',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 44.0},
           {'pose_id': 'busy_33',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 54.0},
           {'pose_id': 'busy_34',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 64.0},
           {'pose_id': 'busy_35',
            'position': 'busy',
            'x': 1104.4,
            'y': -3323.2,
            'z': 41.0,
            'angle': 74.0},
           {'pose_id': 'complex_00',
            'position': 'complex',
            'x': 1223.4,
            'y': -3159.7,
            'z': 41.0,
            'angle': 345.7}],
 'profile_poses': ['spawn_00', 'busy_00', 'complex_00', 'busy_18', 'busy_28', 'spawn_30'],
 'database_version': 'v2.0.1',
 'db_bytes': 58208256,
 'settings': [['default_null_order', 'NULLS_LAST'],
              ['disabled_optimizers', ''],
              ['memory_limit', '12.1 GiB'],
              ['perfect_ht_threshold', '12'],
              ['preserve_insertion_order', 'true'],
              ['threads', '1']],
 'frame_sha256': {'spawn_00': '37eed7dac0c0bed53d500a1f8d84e93aa207cc9cd635291dfcdade13a7aca6a6',
                  'spawn_01': '92c3960a489086890f6070672a193dcc2285d6fda75da9311b4a46b8758e6df8',
                  'spawn_02': 'd04152d01e600f3a977693588e6dcaa84517c9209a7292c3df1986f12be6f265',
                  'spawn_03': '50ce17fc67ca206975e91f55bbd5dfcd4eb12994f24c45a96658bea9dbd019c3',
                  'spawn_04': 'fce5ead4fe913f752f82804e5e5831a3947880bdf7e222903135566292b646fd',
                  'spawn_05': '97423b8e6989828d7d10262981730d1e2ad87cd6c2647c79f8abfd651c057638',
                  'spawn_06': '11943fd1743c951424054fa7aacfefef7b5deb86cae368bbe0330f40166fa696',
                  'spawn_07': '280c3207bde77fce58785053f126d7458bbe547d5c4a3198a12a430e55ea5926',
                  'spawn_08': 'fc6c38b6c698796f86b48c9c9999e35d874dc9803cff87af17604a53ed91333c',
                  'spawn_09': 'a5a822b01904baa41d4515b1ec8284641575ce465551ef0b63f48000948bcab0',
                  'spawn_10': '21ea25c1b262c0a489c4a7800c8a06ec772f4e292a1ea5ab2b322ef533dc1449',
                  'spawn_11': '365e5d7ca045f80bd1518df727185ad202f2db9f87c78eadeaf567b002d3996b',
                  'spawn_12': '2cf8ca71efbc5fcee699f5a13628cf0948691cf1a3e6650ffaf2e252df0f8f4e',
                  'spawn_13': '703a7c53192b41b52b810a6f43e60ea5f46877828715459fd6480979e13b14c6',
                  'spawn_14': 'c5eb7cf4a3765c69645a74688f252338332524add5222ba80cb3da203cd574fe',
                  'spawn_15': 'a9055b99332b3f53781cb297ad52fb783aaaf4ff31e20c8816252a97a211c8d9',
                  'spawn_16': 'e19708dcb264b4b56e3943310ce07bc77e1b160376b0882b50b122e3a697126b',
                  'spawn_17': '0055c1e0ee4d3dcd651e50d3b4c40322bdc8eec9023c02604ae0ebed174c1ede',
                  'spawn_18': '6ea6de445393e9a203c3a076323035b3062e518fbad75fdb3d471c86fa6ca252',
                  'spawn_19': 'daba9801f16928aa91dd1ccff8243263beb63ed98e55f7734a3b8f7c9a07379e',
                  'spawn_20': 'e7aa53935580bd76b513d35e3f5bd2db74b8ac738b570e31bfc82cdd6be53d93',
                  'spawn_21': '4093c64e6052b21a0fe0c523bf60f7baadd258d3b980f003969274524d39e3db',
                  'spawn_22': '47e38259501aff79a45a2206f27b163136965d6048c98f10869c7017259e86c1',
                  'spawn_23': 'ca9aaf71f52c5a013edbbc4edce3564c838c6015d9fff3021306c1cbae9a4a8a',
                  'spawn_24': '43d6b6ec99aa4eefbf5c662ba6ed2e2aa82ea85627588cdcd6ce256008bfb420',
                  'spawn_25': 'c3776de51e0154cf043830c59d7b4286014975784a88691eb8384e2211f5941e',
                  'spawn_26': 'a6960c536ced7b6600deb7fc0b10adcc728c8410a2de9bb3e6700710d8c7699a',
                  'spawn_27': 'bcb4163331c10b89a8da7ce84cd9627ef5b12193e8e938afcd703c29a09f3e9f',
                  'spawn_28': '99b6046ba465867a2beb05f13a1f7574f3eb0b936730ca5bcc5e337d29bf783a',
                  'spawn_29': '258f7a0456d58558fbba3db4b7e6a08cd9a1243271ae36068922c6857d4a46b2',
                  'spawn_30': '04bc87bad2a8b1b55967168d3aac35efc32fca70b6ca01c9af116f994d3dbbf3',
                  'spawn_31': '9a77ea3da9eef43c5a398b49539be4baf117e0abe4cfb50b015133cdf0e5c9a8',
                  'spawn_32': 'a8bcee55d88ae80880ab30ffc237b9d43272f1a766c36f8bd975837b015c14f6',
                  'spawn_33': '8c738072a49ea94772a78b3ffbcf9fb81dc7ea8cd72f19d633f09b58a6e21c12',
                  'spawn_34': '20c8d606cf92315734204c55b073aeb6b0c3e563ce03651630a37a176a12e6a3',
                  'spawn_35': '66494af431fb73ce1141713e98b7b648a3ecf5dd97f80a37e1102e967dadd7c7',
                  'busy_00': 'd56f07987c0b874dc60d906bad0fd2d472020052d74db6f38dbc1795297069c7',
                  'busy_01': '7acabffd959639e0be41ab507f503647c8d6050195e19da2ca8cb78a82e804df',
                  'busy_02': '87908d7b546858d7ce5c8e20ca5b4edc4f2b34b246851cd578735aca9a073d7d',
                  'busy_03': '3b0aae8ee89fefa558d3560b7b1cbb36c4db8b7fb6aabd90082fc57326c849f2',
                  'busy_04': 'b9417955a5204f75fe97e8a25377fa2181bdcf9586f32f2f19633c7189f788a0',
                  'busy_05': 'b836d23e8bd0f0cb4f9901727262f13ea838eb0a067436426ae1ecbf90d6d25a',
                  'busy_06': 'e3c6b5e9462e2ccb94a37e27784e9c7cd360dcb0b2fa186354daace3af4a220e',
                  'busy_07': 'f1d1ad7dad5e784f08b239df8c390de1fe6d723baa83ea6d2126a82a85ce93c5',
                  'busy_08': 'c0df7005aafaddf50828dd6f4a9cc1e52cd735573286f030ee137a28d7bf78a7',
                  'busy_09': '89eae6c901aba4119f355d0b0a17aa32ea328a6512b5f474977043992ca79807',
                  'busy_10': '3bf81938391131599803a790ec5968913258249ab54b9f9c69381a55501f0ca2',
                  'busy_11': '0d0fe2d6149a61db5b7bc64d76a07e5c329314850c815790f3dc92bef01d7d90',
                  'busy_12': 'ffee212dece4c8f66431914766ebafb83178064eb808fea2699bdd51d67823f8',
                  'busy_13': '2653f93d3a1c00bacbc204e0bcf3f9cff89c36a6a08a017482b296ecf178185c',
                  'busy_14': 'ae4a69280738b5f3f212308910d72ce6663ebd43e5af5b24bbebc1e0f0c50930',
                  'busy_15': '8cf46b0dfa5f7d5fca0c6b15a2f48ddcbecc2371cd669ba359c917deefad3f5d',
                  'busy_16': 'cb38f93935b3be259bb51e0d74d7b41885267597ad53cfc34ce2ea62ab2f107b',
                  'busy_17': '5f0414c80194263d178a631f11e07af8665b3288ef3763b9960c3b4c86b18417',
                  'busy_18': 'e74d1f4e2070c00b758b98a75f68339a7d5d44fb255610e694221c5f304beda5',
                  'busy_19': '3b8ffdd2b04434f095f00f43644dec6318cd9b6fe3d738df840159f266412905',
                  'busy_20': '0a855d492c083228891e4f346399656632d2da8f3c33e66a5247cf783ea3d470',
                  'busy_21': 'b243b73bc72a553aa5168a4848002d8ca470537aaa5d0166946b49b8375b25c5',
                  'busy_22': '08b9c0e02136d75e76919a383138888070ab565c58b33b7a02bdafb576868af2',
                  'busy_23': '898682fd0177371f9838fc79ea5eedeabd0fed5e06303bf6b4c2418659659b2b',
                  'busy_24': '9f402a29f128e8fd74dfcb2f88305e81d8d537b77320ed25c4eb6e8af150988d',
                  'busy_25': '10de9ec6f93bd765edad118075e11e46f097d6b5bb3d2c5c153621bd1838e7e3',
                  'busy_26': 'de3ea649985ccf4a0ae7faa64985836a4adfcaf8bcdeefd971951ff6ab05ea24',
                  'busy_27': 'd3805ba1f4b21a044f00431fe0e7d5b2cba5bbd9aaca55d9de5cf379ec8564d6',
                  'busy_28': '2796c3859cb4f814a5f5b5eb929b4f3a49a286bc630f3ac48ff7db3cfad7d53f',
                  'busy_29': '0712b5fc38c4b7464c7e41f2d199f94b24f7690023002d6a31eb6bfdd4ae971a',
                  'busy_30': '6be3d74d3a4605ce90ded8f0b242ddbf31809c8fda3cd3f83073845de5ae0889',
                  'busy_31': 'bd8ab22a785cbb7c23815e7c109a7902b261287e906e60dd623b07e4998d3dc5',
                  'busy_32': 'cafa2d300fda4bf0dd43413b502473704aef92a5d0055be5cf147fa2745fb6d9',
                  'busy_33': 'ae73c4c98c4116e7931124b6142e909e3e3f0cedc5de49162ea9aa8cc8b5d1a8',
                  'busy_34': 'b70abf79164a348c9e772e26ba6172f33ad96531538856912f213ae5a496f47a',
                  'busy_35': '43a5816d87f3844b3deeacf23ea3efb459354aa0fc0b9d797455627b2f6e167c',
                  'complex_00': 'cf9b73f7e40d65ceda8198d30d93bc8099100279b45b1ceccfd8758528fb0a24'},
 'archive': 'f_b02a_20261209_030542_534743.zip',
 'archive_sha256': '63536cfa9104646675fc9c5f620d9a2b438be9d4835f87b2a7c5f26eff00eca4'}

# All variants consume the same (x,y,color) relation. No pixel-ID or depth changes.
BITS_LITERAL = "[" + ",".join(f"'{i:08b}'" for i in range(256)) + "]::VARCHAR[]"
LOOKUP_SETUP = f"""
CREATE TEMP TABLE fb02b1_colors AS
SELECT i::UTINYINT AS color, PRINTF('%02x', i) AS hex_color,
       UNHEX(PRINTF('%02x', i)) AS byte_color,
       LIST_EXTRACT({BITS_LITERAL}, i + 1) AS bits
FROM range(256) r(i);
CREATE TEMP TABLE fb02b1_lut AS
SELECT LIST(hex_color ORDER BY color) AS hex_colors FROM fb02b1_colors;
"""
LITERAL = '[' + ','.join("'%02x'" % i for i in range(256)) + ']::VARCHAR[]'
JOIN = 'framebuffer f JOIN fb02b1_colors l ON f.color = l.color'


def whole(expr, source='framebuffer f'):
    return f"SELECT UNHEX(STRING_AGG({expr}, '' ORDER BY f.y, f.x)) AS frame_gray\nFROM {source};\n"


def rows_hex(expr, source='framebuffer f', binary=False):
    row = f"STRING_AGG({expr}, '' ORDER BY f.x)"
    if binary:
        row = f'UNHEX({row})'
    final = ('LIST_REDUCE(LIST(row_value ORDER BY y), lambda a,b: a || b)' if binary
             else "UNHEX(STRING_AGG(row_value, '' ORDER BY y))")
    return (f', packed_rows AS (\n SELECT f.y, {row} AS row_value\n'
            f' FROM {source} GROUP BY f.y\n)\nSELECT {final} AS frame_gray FROM packed_rows;\n')


def variants(sql):
    # Preserve the exact baseline tail, including its original formatting.
    tail = sql.split('-- @test-cut: framebuffer', 1)[1]
    return {
        'printf': tail,
        'hex_lpad': whole("LPAD(HEX(f.color), 2, '0')"),
        'hex_offset': whole('SUBSTR(HEX(256 + f.color::INTEGER), 2, 2)'),
        'lookup_join': whole('l.hex_color', JOIN),
        'lookup_literal': whole(f'LIST_EXTRACT({LITERAL}, f.color::INTEGER + 1)'),
        'lookup_table_list': whole('LIST_EXTRACT(l.hex_colors, f.color::INTEGER + 1)',
                                   'framebuffer f CROSS JOIN fb02b1_lut l'),
        'row_printf': rows_hex("PRINTF('%02x', f.color)"),
        'row_lookup_join': rows_hex('l.hex_color', JOIN),
        'list_hex': "SELECT UNHEX(ARRAY_TO_STRING(LIST(LPAD(HEX(color),2,'0') ORDER BY y,x),'')) AS frame_gray FROM framebuffer;\n",
        'blob_rows': f''', packed_rows AS (
 SELECT f.y, LIST_REDUCE(LIST(l.byte_color ORDER BY f.x), lambda a,b: a || b) AS row_value
 FROM {JOIN} GROUP BY f.y
)
SELECT LIST_REDUCE(LIST(row_value ORDER BY y), lambda a,b: a || b) AS frame_gray FROM packed_rows;
''',
        'hex_blob_rows': rows_hex('l.hex_color', JOIN, binary=True),
        'bit_cast': f"SELECT CAST(CAST(STRING_AGG(l.bits,'' ORDER BY f.y,f.x) AS BIT) AS BLOB) AS frame_gray FROM {JOIN};\n",
        'list_cast': 'SELECT CAST(LIST(color ORDER BY y,x) AS BLOB) AS frame_gray FROM framebuffer;\n',
    }


# Candidate-specific setup uses only temporary tables. The binary probes must
# prove their semantics; no assumption that a LIST or BIT cast yields raw bytes.
def init(con):
    con.execute(LOOKUP_SETUP)
    actual=con.execute('SELECT color,hex_color,byte_color,bits FROM fb02b1_colors ORDER BY color').fetchall()
    expected=[(i,f'{i:02x}',bytes([i]),f'{i:08b}') for i in range(256)]
    if actual != expected:
        raise AssertionError('Invalid lookup table')
    if con.execute('SELECT hex_colors FROM fb02b1_lut').fetchall()!=[([f'{i:02x}' for i in range(256)],)]:
        raise AssertionError('Invalid list lookup')


def isolated_sql(table, tail):
    # Table names are generated internally from the archived pose IDs.
    if not re.fullmatch(r'[a-z0-9_]+',table):
        raise ValueError('Unsafe temporary table name')
    return f'WITH framebuffer AS (SELECT x,y,color FROM {table})\n'+tail


def make_isolated(con, sql, world, poses, refs, timeout=0):
    for p in poses:
        table='fb02b1_'+p['pose_id']
        print(f'Materializing isolated input: {p["pose_id"]}',flush=True)
        with query_guard(con,timeout,f'materialize {table}'):
            con.execute(f'CREATE TEMP TABLE {table} AS '+prefix(sql,'framebuffer')+'SELECT x,y,color FROM framebuffer',params(world,p))
            rows=con.execute(f'SELECT x,y,color FROM {table}').fetchall()
        if len(rows)!=FRAME_SIZE:
            raise AssertionError(f'Incorrect isolated cardinality: {table}')
        frame=bytearray(FRAME_SIZE); seen=set()
        for x,y,c in rows:
            if not (0<=x<WIDTH and 0<=y<HEIGHT and 0<=c<=255):
                raise AssertionError('Invalid framebuffer tuple')
            i=y*WIDTH+x
            if i in seen: raise AssertionError('Duplicate framebuffer coordinate')
            seen.add(i);frame[i]=c
        verify(bytes(frame),refs[p['pose_id']],table)


def synthetic_probe(con, tails, out, status, timeout=0):
    # Scrambled physical order, all byte values, then an all-black frame.
    # 37 is coprime to 53760, so the ordering expression is a permutation.
    con.execute('''CREATE TEMP TABLE fb02b1_synthetic AS
        SELECT x,y,(pixel_id % 256)::UTINYINT AS color FROM flat_pixel_grid
        ORDER BY (pixel_id::INTEGER * 37) % 53760''')
    con.execute('CREATE TEMP TABLE fb02b1_black AS SELECT x,y,0::UTINYINT AS color FROM flat_pixel_grid')
    expected=bytes(i%256 for i in range(FRAME_SIZE))
    accepted=[]
    for name,tail in tails.items():
        print(f"Preflight: {name}",flush=True)
        try:
            for table,ref in [('fb02b1_synthetic',expected),('fb02b1_black',bytes(FRAME_SIZE))]:
                actual,_=run_frame(con,isolated_sql(table,tail),[],timeout,f"preflight {name} {table}")
                verify(actual,ref,f'{name} {table}')
        except (duckdb.Error,AssertionError,QueryTimeout) as exc:
            status.append(dict(variant=name,status='rejected_preflight',reason=repr(exc)))
            print(f'  REJECTED {name}: {str(exc).splitlines()[0]}',flush=True)
            if name=='printf': raise
        else:
            accepted.append(name)
            status.append(dict(variant=name,status='synthetic_pass',reason=''))
            print('  PASS',flush=True)
        csv_out(out/'candidate_status.csv',status)
    return accepted


def summarize_pairs(samples):
    groups=defaultdict(list)
    baseline={(r['phase'],r['round'],r['pose_id']):r['total_ms'] for r in samples if r['variant']=='printf'}
    for r in samples:
        for pos in ('all',r['position']):
            groups[r['phase'],r['variant'],pos].append(r)
    results=[]
    for (phase,variant,pos),rows in groups.items():
        pairs=[(r['total_ms'],baseline[(phase,r['round'],r['pose_id'])]) for r in rows
               if (phase,r['round'],r['pose_id']) in baseline]
        results.append(dict(phase=phase,variant=variant,position=pos,
            **stats([r['total_ms'] for r in rows]),
            median_execute_ms=st.median(r['execute_ms'] for r in rows),
            median_fetch_ms=st.median(r['fetch_ms'] for r in rows),
            paired_n=len(pairs),
            paired_median_delta_ms=st.median(a-b for a,b in pairs) if pairs else None,
            paired_median_reduction_pct=st.median(100*(b-a)/b for a,b in pairs) if pairs else None,
            paired_win_pct=100*sum(a<b for a,b in pairs)/len(pairs) if pairs else None))
    return sorted(results,key=lambda r:(r['phase'],r['position'],r['median_ms']))


def timed_phase(con, phase, queries, world, poses, refs, args, rng, samples, out):
    names=list(queries)
    def run(name,p):
        q=queries[name](p)
        par=params(world,p) if phase=='full' else []
        try:
            frame,times=run_frame(con,q,par,args.query_timeout if args.timed_watchdog else 0,f'{phase} {name} {p["pose_id"]}')
        except Exception as exc:
            raise RuntimeError(f'{phase} {name} {p["pose_id"]}: {exc}') from exc
        verify(frame,refs[p['pose_id']],f'{phase} {name} {p["pose_id"]}')
        return times
    # Warm each candidate equally, then interleave within each pose/round block.
    print(f"{phase}: warming {len(names)} variants ({args.warmup} blocks)",flush=True)
    for _ in range(args.warmup):
        order=names.copy();rng.shuffle(order);p=rng.choice(poses)
        for name in order: run(name,p)
    for r in range(1,args.rounds+1):
        order=poses.copy();rng.shuffle(order)
        for i,p in enumerate(order,1):
            if i==1 or i%10==0 or i==len(order):
                print(f"{phase}: round {r}/{args.rounds}, pose {i}/{len(order)} ({p['pose_id']})",flush=True)
            variants_order=names.copy();rng.shuffle(variants_order)
            for name in variants_order:
                times=run(name,p)
                samples.append(dict(phase=phase,variant=name,round=r,sequence=len(samples)+1,**p,**times))
        csv_out(out/'samples.csv',samples)
        base=[s['total_ms'] for s in samples if s['phase']==phase and s['round']==r and s['variant']=='printf']
        print(f'{phase}: round {r}/{args.rounds}; baseline median {st.median(base):.3f} ms',flush=True)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('db',type=Path,nargs='?',default=Path('duck_doom_test.db'))
    ap.add_argument('--sql-dir',type=Path,default=Path('sql'))
    ap.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    ap.add_argument('--rounds',type=int,default=5)
    ap.add_argument('--warmup',type=int,default=3,help='warmup blocks per phase, one execution per candidate')
    ap.add_argument('--seed',type=int,default=20261210)
    ap.add_argument('--no-profiles',action='store_true')
    ap.add_argument('--quick',action='store_true',help='one timing round; still validate all 73 poses')
    ap.add_argument('--variants',help='comma-separated candidates; printf always included (default: all)')
    ap.add_argument('--validate-only',action='store_true',help='preflight and full reference validation, no timings or profiles')
    ap.add_argument('--query-timeout',type=float,default=10.0,help='seconds per validation/profile query; 0 disables watchdog')
    ap.add_argument('--timed-watchdog',action='store_true',help='also guard timed queries (may introduce scheduling noise)')
    args=ap.parse_args();args.threads=1
    if args.quick: args.rounds=1
    if args.rounds<1 or args.warmup<0: ap.error('Invalid rounds or warmup')
    if not math.isfinite(args.query_timeout) or args.query_timeout<0: ap.error('Invalid query timeout')
    args.db=args.db.resolve()
    out=(args.out_dir/f'f_b02b1_{datetime.now():%Y%m%d_%H%M%S_%f}').resolve()
    for d in ('sql','profiles','frames'): (out/d).mkdir(parents=True,exist_ok=False)
    shutil.copy2(Path(__file__).resolve(),out/'benchmark_flat_serialization.py')
    dump(out/'reference_manifest.json',REFERENCE)
    samples,checks,status,profiles,operators,errors=[],[],[],[],[],[]
    meta=dict(benchmark='F-B02b.1',status='running',args=vars(args),started_utc=datetime.now(timezone.utc).isoformat(),
              python=sys.version,duckdb=duckdb.__version__,platform=platform.platform(),logical_cpus=os.cpu_count(),
              method='direct',optimizer='default',threads=1,planned_samples=0,
              timing_design='randomized candidate order within each pose/round block; separate isolated/full phases',
              watchdog_seconds=args.query_timeout, timed_watchdog=args.timed_watchdog,
              watchdog_note='timed watchdog disabled by default; if enabled, timer start/cancel/join outside measured execute/fetch interval')
    rng=random.Random(args.seed);exit_code=0
    try:
        meta['db_bytes']=args.db.stat().st_size
        meta['db_mtime_ns']=args.db.stat().st_mtime_ns
        cpuinfo=Path('/proc/cpuinfo')
        if cpuinfo.is_file(): meta['cpu_model']=next((l.split(':',1)[1].strip() for l in cpuinfo.read_text().splitlines() if l.startswith('model name')),None)
        meta['sql_sha256']={}
        for name,h in REFERENCE['sql_sha256'].items():
            b=(args.sql_dir/name).read_bytes();(out/'sql'/name).write_bytes(b)
            actual=hashlib.sha256(b).hexdigest();meta['sql_sha256'][name]=actual
            if actual!=h: raise ValueError(f'{name} differs from F-B02a (including whitespace). Restore archived source before benchmarking.')
        sql=(out/'sql'/'renderer_flat_late.sql').read_text(encoding='utf-8-sig')
        setup=(out/'sql'/'renderer_flat_setup.sql').read_text(encoding='utf-8-sig')
        tails=variants(sql);pfx=prefix(sql,'framebuffer')
        if args.variants is not None:
            requested={n.strip() for n in args.variants.split(',') if n.strip()} | {'printf'}
            unknown=requested-set(tails)
            if unknown: raise ValueError(f'Unknown variants: {sorted(unknown)}; choose from {list(tails)}')
            tails={n:t for n,t in tails.items() if n in requested}
        meta['requested_variants']=list(tails)
        print(f'Candidates: {", ".join(tails)}',flush=True)
        full={n:(sql if n=='printf' else pfx+t) for n,t in tails.items()}
        for n,q in full.items(): (out/'sql'/f'full_{n}.sql').write_text(q,encoding='utf-8')
        for n,t in tails.items(): (out/'sql'/f'isolated_{n}.sql').write_text(isolated_sql('fb02b1_spawn_00',t),encoding='utf-8')
        (out/'sql'/'lookup_setup.sql').write_text(LOOKUP_SETUP,encoding='utf-8')
        meta['variant_sql_sha256']={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (out/'sql').glob('*.sql')}
        world=tuple(REFERENCE['world']);poses=REFERENCE['poses'];by_id={p['pose_id']:p for p in poses}
        selected=[by_id[i] for i in REFERENCE['profile_poses']]
        refs={}
        with connect(args,setup) as con:
            meta['database_version']=con.execute('SELECT version()').fetchone()[0]
            meta['settings']=con.execute("SELECT name,value FROM duckdb_settings() WHERE name IN ('threads','memory_limit','disabled_optimizers','preserve_insertion_order','default_null_order','perfect_ht_threshold') ORDER BY name").fetchall()
            if meta['database_version']!=REFERENCE['database_version']:
                print('WARNING: DuckDB version differs from F-B02a; use matched current baseline.',flush=True)
            if meta['db_bytes']!=REFERENCE['db_bytes']:
                print('WARNING: database size differs from F-B02a; exact frame hashes still required.',flush=True)
            print(f'Validating baseline against {len(poses)} archived hashes...',flush=True)
            for i,p in enumerate(poses,1):
                pid=p['pose_id'];par=params(world,p)
                if i==1 or i%10==0 or i==len(poses):
                    print(f'  printf {i}/{len(poses)}: {pid}',flush=True)
                frame,times=run_frame(con,sql,par,args.query_timeout,f'baseline {pid}')
                if times['total_ms'] > 250:
                    print(f'  SLOW baseline {pid}: {times["total_ms"]:.1f} ms',flush=True)
                h=hashlib.sha256(frame).hexdigest()
                if h!=REFERENCE['frame_sha256'][pid]:
                    raise AssertionError(f'Baseline differs from F-B02a at {pid}: {h}')
                refs[pid]=frame;(out/'frames'/f'{pid}.bin').write_bytes(frame)
                checks.append(dict(variant='printf',**p,sha256=h))
            print('  Baseline PASS',flush=True)
            csv_out(out/'validation.csv',checks)
        # Probe candidates in a fresh connection, after the unchanged baseline.
        with connect(args,setup) as con:
            init(con)
            preflight=synthetic_probe(con,tails,out,status,args.query_timeout)
            accepted=['printf']
            status_by_name={row['variant']:row for row in status}
            status_by_name['printf'].update(status='validated',validated_poses=len(poses))
            csv_out(out/'validation.csv',checks)
            csv_out(out/'candidate_status.csv',status)
            for name in preflight:
                if name=='printf':
                    continue
                count=0
                print(f'Validating {name}: {len(poses)} poses',flush=True)
                try:
                    for i,p in enumerate(poses,1):
                        pid=p['pose_id'];par=params(world,p)
                        if i==1 or i%10==0 or i==len(poses):
                            print(f'  {name} {i}/{len(poses)}: {pid}',flush=True)
                        actual,times=run_frame(con,full[name],par,args.query_timeout,f'validation {name} {pid}')
                        if times['total_ms'] > 250:
                            print(f'  SLOW {name} {pid}: {times["total_ms"]:.1f} ms',flush=True)
                        verify(actual,refs[pid],f'validation {name} {pid}')
                        checks.append(dict(variant=name,**p,sha256=REFERENCE['frame_sha256'][pid]))
                        count+=1
                except (duckdb.Error,AssertionError,QueryTimeout) as exc:
                    status_by_name[name].update(status='rejected_validation',reason=repr(exc),
                                                failed_pose=pid,validated_poses=count)
                    print(f'  REJECTED {name} at {pid}: {str(exc).splitlines()[0]}',flush=True)
                else:
                    accepted.append(name)
                    status_by_name[name].update(status='validated',validated_poses=count)
                    print(f'  PASS {name}: {count}/{len(poses)}',flush=True)
                finally:
                    csv_out(out/'candidate_status.csv',status)
                    csv_out(out/'validation.csv',checks)
            meta['accepted_variants']=accepted;meta['rejected_variants']=[n for n in tails if n not in accepted]
            meta['planned_samples']=0 if args.validate_only else len(accepted)*(len(poses)+len(selected))*args.rounds
            dump(out/'metadata.json',meta)
        # Separate connections for timed phases; table creation and validation untimed.
        for phase,phase_poses in ([] if args.validate_only else [('isolated',selected),('full',poses)]):
            with connect(args,setup) as con:
                init(con)
                if phase=='isolated': make_isolated(con,sql,world,selected,refs,args.query_timeout)
                queries={n:(lambda p,n=n: isolated_sql('fb02b1_'+p['pose_id'],tails[n])) if phase=='isolated'
                         else (lambda p,n=n:full[n]) for n in accepted}
                timed_phase(con,phase,queries,world,phase_poses,refs,args,rng,samples,out)
        # Profile all accepted variants on the same six poses, outside timing.
        if not args.no_profiles and not args.validate_only:
            with connect(args,setup) as con:
                init(con);make_isolated(con,sql,world,selected,refs,args.query_timeout)
                for phase in ('isolated','full'):
                    for name in accepted:
                        for p in selected:
                            q=full[name] if phase=='full' else isolated_sql('fb02b1_'+p['pose_id'],tails[name])
                            par=params(world,p) if phase=='full' else []
                            label=dict(phase=phase,variant=name,**p,threads=1,method='direct',optimizer='default')
                            folder=out/'profiles'/phase/name/p['pose_id'];folder.mkdir(parents=True)
                            try:
                                plan=con.execute('EXPLAIN '+q,par).fetchall()
                                (folder/'explain.txt').write_text('\n\n'.join(f'{k}\n{v}' for k,v in plan),encoding='utf-8')
                            except Exception as exc: errors.append(dict(**label,diagnostic='explain',error=repr(exc)))
                            try:
                                pr,ops=profile_one(con,q,par,refs[p['pose_id']],folder,label,args.query_timeout)
                                profiles.append(pr);operators.extend(ops)
                            except AssertionError: raise
                            except Exception as exc: errors.append(dict(**label,diagnostic='profile',error=repr(exc)))
        meta['status']='complete_with_diagnostic_warnings' if errors else ('validated_only' if args.validate_only else 'complete')
    except BaseException as exc:
        exit_code=130 if isinstance(exc,KeyboardInterrupt) else 1
        meta['status']='interrupted' if exit_code==130 else 'failed'
        errors.append(dict(phase='fatal',error=repr(exc),traceback=traceback.format_exc()));traceback.print_exc()
    finally:
        meta.update(finished_utc=datetime.now(timezone.utc).isoformat(),actual_samples=len(samples),validated_frames=len(checks),profile_count=len(profiles),diagnostic_errors=len(errors))
        dump(out/'metadata.json',meta);dump(out/'errors.json',errors)
        summary=summarize_pairs(samples)
        for name,rows in [('samples',samples),('validation',checks),('candidate_status',status),('summary',summary),('profile_summary',profiles),('operators',operators)]:
            csv_out(out/f'{name}.csv',rows)
        archive=shutil.make_archive(str(out),'zip',root_dir=out.parent,base_dir=out.name)
        print(f'\nStatus: {meta["status"]}\nValidated frames: {len(checks)}\nSamples: {len(samples)}/{meta["planned_samples"]}\nZIP: {archive}',flush=True)
        for r in summary:
            if r['position']=='all': print(f'{r["phase"]:8} {r["variant"]:20} {r["median_ms"]:8.3f} ms')
    return exit_code


if __name__=='__main__':
    sys.exit(main())

