"""Generate exact stage replacements; never edit the project's production SQL."""
import re

VARIANTS = {
    # (interval method, plane candidate generation, intended equivalence)
    'wall_control': ('wall', 'lateral', 'wall_only'),
    'def_window_lateral': ('def_window', 'lateral', 'exact'),
    'def_window_union': ('def_window', 'union', 'exact'),
    'def_window_case': ('def_window', 'case', 'exact'),
    'def_single_group': ('def_group', 'lateral', 'exact'),
    'def_min_block': ('def_min', 'lateral', 'exact'),
    'def_ordered_list': ('def_list', 'lateral', 'exact'),
    'def_self_join': ('def_join', 'lateral', 'exact'),
    'simple_group_lateral': ('simple_group', 'lateral', 'exploratory'),
    'simple_raw_lateral': ('simple_raw', 'lateral', 'exploratory'),
    'simple_raw_union': ('simple_raw', 'union', 'exploratory'),
    'simple_raw_case': ('simple_raw', 'case', 'exploratory'),
    'simple_raw_list': ('simple_list', 'lateral', 'exploratory'),
    'simple_raw_group_stop': ('simple_stop', 'lateral', 'exploratory'),
}
BASELINE = 'def_window_lateral'


def marker(stage):
    return f'-- @test-cut: {stage}'


def prefix(sql, stage):
    mark = marker(stage)
    if sql.count(mark) != 1:
        raise ValueError(f'Expected exactly one {mark}')
    return sql.split(mark)[0].rstrip() + '\n'


def replace_section(sql, after, end, replacement):
    a, b = marker(after), marker(end)
    if sql.count(a) != 1 or sql.count(b) != 1:
        raise ValueError(f'Missing/duplicate markers {a}, {b}')
    left, right = sql.index(a) + len(a), sql.index(b) + len(b)
    if left >= right:
        raise ValueError('Markers out of order')
    return sql[:left] + '\n\n' + replacement.strip() + '\n' + b + sql[right:]


GROUP = """
, crossing_events AS (
    SELECT col_x, depth_x, MIN(fsec) fsec, MIN(bsec) bsec,
           COUNT(DISTINCT STRUCT_PACK(fsec := fsec, bsec := bsec)) AS transition_count,
           (COUNT(fsec)=COUNT(*) AND MIN(fsec)=MAX(fsec)) AS front_unambiguous
    FROM column_crossings
    WHERE fsec IS DISTINCT FROM bsec
    GROUP BY col_x, depth_x
)
"""

MIN_BLOCK = """
, sector_interval_checks AS (
    SELECT c.*,
           depth_far <= COALESCE(
               MIN(depth_far) FILTER (WHERE event_kind <> 'portal')
                    OVER (PARTITION BY col_x),
               'Infinity'::DOUBLE
           ) AS reachable
    FROM crossing_continuity c
)
"""

LIST = """
, ordered_crossings AS (
    SELECT col_x,
           cur.depth_x AS depth_x, cur.fsec AS fsec, cur.bsec AS bsec,
           cur.transition_count AS transition_count,
           cur.front_unambiguous AS front_unambiguous,
           prev.depth_x AS previous_depth, prev.bsec AS previous_sector
    FROM (
        SELECT col_x,
               LIST(STRUCT_PACK(depth_x := depth_x, fsec := fsec, bsec := bsec,
                                transition_count := transition_count,
                                front_unambiguous := front_unambiguous)
                    ORDER BY depth_x) AS events
        FROM crossing_events
        GROUP BY col_x
    ) l
    CROSS JOIN LATERAL (
        SELECT LIST_EXTRACT(l.events, n) AS cur,
               CASE WHEN n > 1 THEN LIST_EXTRACT(l.events, n-1) END AS prev
        FROM UNNEST(RANGE(1, LEN(l.events)+1)) AS idx(n)
    ) e
)
"""

SELF_JOIN = """
, ordered_crossings AS (
    SELECT c.col_x, c.depth_x, c.fsec, c.bsec,
           c.transition_count, c.front_unambiguous,
           MAX(p.depth_x) AS previous_depth,
           (ARG_MAX(STRUCT_PACK(bsec := p.bsec), p.depth_x)).bsec AS previous_sector
    FROM crossing_events c
    LEFT JOIN crossing_events p
      ON p.col_x = c.col_x AND p.depth_x < c.depth_x
    GROUP BY c.col_x, c.depth_x, c.fsec, c.bsec,
             c.transition_count, c.front_unambiguous
)
"""

# Equal-depth solid sorts first. The later tied rows have zero length.
# No camera-sector, continuity, ambiguity, or deduplication check.
RAW_ORDER = "depth_x, (bsec IS NOT NULL), seg_id, fsec, bsec"
SIMPLE_RAW = f"""
, sector_intervals AS (
    SELECT col_x,
           GREATEST(rs.near, COALESCE(previous_depth, rs.near)) AS depth_near,
           depth_x AS depth_far,
           fsec AS sector_id
    FROM (
        SELECT col_x, depth_x, fsec, bsec,
               LAG(depth_x) OVER (PARTITION BY col_x ORDER BY {RAW_ORDER}) AS previous_depth,
               MIN(depth_x) FILTER (WHERE bsec IS NULL) OVER (PARTITION BY col_x) AS first_solid
        FROM column_crossings
        WHERE fsec IS DISTINCT FROM bsec
    ) c
    CROSS JOIN render_settings rs
    WHERE depth_x <= COALESCE(first_solid, 'Infinity'::DOUBLE)
      AND depth_near < depth_far
      AND fsec IS NOT NULL
)
"""

# Retain a deterministic representative for equal-depth events, no chain checks.
SIMPLE_GROUP = """
, simple_events AS (
    SELECT col_x, depth_x,
           ARG_MIN(STRUCT_PACK(fsec := fsec, bsec := bsec),
                   STRUCT_PACK(portal := bsec IS NOT NULL, sid := seg_id,
                               fsec := fsec, bsec := bsec)) AS transition
    FROM column_crossings
    WHERE fsec IS DISTINCT FROM bsec
    GROUP BY col_x, depth_x
)
, sector_intervals AS (
    SELECT col_x,
           GREATEST(rs.near, COALESCE(previous_depth, rs.near)) AS depth_near,
           depth_x AS depth_far,
           fsec AS sector_id
    FROM (
        SELECT col_x, depth_x, transition.fsec AS fsec,
               LAG(depth_x) OVER (PARTITION BY col_x ORDER BY depth_x) AS previous_depth,
               MIN(depth_x) FILTER (WHERE transition.bsec IS NULL)
                   OVER (PARTITION BY col_x) AS first_solid
        FROM simple_events
    ) c
    CROSS JOIN render_settings rs
    WHERE depth_x <= COALESCE(first_solid, 'Infinity'::DOUBLE)
      AND depth_near < depth_far
      AND fsec IS NOT NULL
)
"""

SIMPLE_LIST = f"""
, sector_intervals AS (
    SELECT l.col_x,
           GREATEST(rs.near, COALESCE(e.previous_depth, rs.near)) AS depth_near,
           e.cur.depth_x AS depth_far,
           e.cur.fsec AS sector_id
    FROM (
        SELECT col_x,
               LIST(STRUCT_PACK(depth_x := depth_x, fsec := fsec)
                    ORDER BY {RAW_ORDER}) AS events,
               MIN(depth_x) FILTER (WHERE bsec IS NULL) AS first_solid
        FROM column_crossings
        WHERE fsec IS DISTINCT FROM bsec
        GROUP BY col_x
    ) l
    CROSS JOIN LATERAL (
        SELECT LIST_EXTRACT(l.events, n) AS cur,
               CASE WHEN n > 1 THEN LIST_EXTRACT(l.events, n-1).depth_x END AS previous_depth
        FROM UNNEST(RANGE(1, LEN(l.events)+1)) AS idx(n)
    ) e
    CROSS JOIN render_settings rs
    WHERE e.cur.depth_x <= COALESCE(l.first_solid, 'Infinity'::DOUBLE)
      AND depth_near < depth_far
      AND e.cur.fsec IS NOT NULL
)
"""

# Compute the blocking depth with GROUP BY instead of a second window,
# and remove events strictly beyond it before the adjacency window.
SIMPLE_STOP = f"""
, first_solid_crossings AS (
    SELECT col_x, MIN(depth_x) AS first_solid
    FROM column_crossings
    WHERE bsec IS NULL AND fsec IS NOT NULL
    GROUP BY col_x
)
, sector_intervals AS (
    SELECT col_x,
           GREATEST(rs.near, COALESCE(previous_depth, rs.near)) AS depth_near,
           depth_x AS depth_far,
           fsec AS sector_id
    FROM (
        SELECT c.col_x, c.depth_x, c.fsec,
               LAG(c.depth_x) OVER (
                   PARTITION BY c.col_x ORDER BY c.depth_x, (c.bsec IS NOT NULL),
                                                c.seg_id, c.fsec, c.bsec
               ) AS previous_depth
        FROM column_crossings c
        LEFT JOIN first_solid_crossings s ON s.col_x = c.col_x
        WHERE c.fsec IS DISTINCT FROM c.bsec
          AND c.depth_x <= COALESCE(s.first_solid, 'Infinity'::DOUBLE)
    ) c
    CROSS JOIN render_settings rs
    WHERE depth_near < depth_far AND fsec IS NOT NULL
)
"""

LATERAL = '''CROSS JOIN LATERAL (
                    VALUES
                        (sec.floor_height, 0),
                        (sec.ceil_height, 1)
                ) AS p(plane_z, plane_kind)'''


def plane_method(sql, method):
    if method == 'lateral':
        return sql
    if sql.count(LATERAL) != 1:
        raise ValueError('Expected exactly one lateral VALUES block')
    if method == 'case':
        sql = sql.replace(LATERAL, 'CROSS JOIN (VALUES (0), (1)) AS p(plane_kind)')
        expr = '(CASE WHEN p.plane_kind=0 THEN sec.floor_height ELSE sec.ceil_height END)'
        return sql.replace('p.plane_z', expr)
    if method == 'union':
        # Two branches with one common sector-settings relation (optimizer may
        # materialize or inline it). Projection/color logic remains identical.
        source = """FROM sector_intervals i
                CROSS JOIN render_context rc
                JOIN sectors sec
                  ON sec.map_id = rc.map_id
                 AND sec.id = i.sector_id
                CROSS JOIN render_settings rs
                CROSS JOIN cam c
                """ + LATERAL
        predicate = """WHERE (p.plane_kind = 0 AND p.plane_z < c.pz)
                   OR (p.plane_kind = 1 AND p.plane_z > c.pz)"""
        for s in (source, predicate):
            if sql.count(s) != 1:
                raise ValueError('Plane source no longer matches snapshot')
        common = """
, plane_sector_inputs AS (
    SELECT i.col_x, i.depth_near, i.depth_far, i.sector_id,
           sec.floor_height, sec.ceil_height, sec.light_level,
           rs.cy, rs.screen_h, rs.focal, c.pz
    FROM sector_intervals i
    CROSS JOIN render_context rc
    JOIN sectors sec ON sec.map_id=rc.map_id AND sec.id=i.sector_id
    CROSS JOIN render_settings rs
    CROSS JOIN cam c
)
, plane_candidates AS (
    SELECT *, floor_height AS plane_z, 0 AS plane_kind
    FROM plane_sector_inputs WHERE floor_height < pz
    UNION ALL
    SELECT *, ceil_height AS plane_z, 1 AS plane_kind
    FROM plane_sector_inputs WHERE ceil_height > pz
)
"""
        a, b = marker('sector_intervals'), ', plane_spans AS ('
        if sql.count(b) != 1:
            raise ValueError('Unexpected plane_spans')
        sql = sql.replace(b, common + '\n' + b, 1)
        # Qualifiers in the projection only; not earlier CTEs.
        start, end = sql.index(b), sql.index(marker('plane_spans'))
        stage = sql[start:end].replace(source, 'FROM plane_candidates p').replace(predicate, '')
        for old, new in [('i.', 'p.'), ('sec.light_level', 'p.light_level'),
                         ('rs.', 'p.'), ('c.pz', 'p.pz')]:
            stage = stage.replace(old, new)
        return sql[:start] + stage + sql[end:]
    raise ValueError(method)


def build(sql, name):
    interval, plane, _ = VARIANTS[name]
    if interval == 'wall':
        # Remove the unused plane branch entirely, measuring an actual
        # wall-only control rather than binding dead CTEs.
        a = sql.index(marker('column_crossings')) + len(marker('column_crossings'))
        b = sql.index(marker('plane_spans')) + len(marker('plane_spans'))
        return sql[:a] + '\n' + sql[b:]
    if interval == 'def_group':
        sql = replace_section(sql, 'column_crossings', 'crossing_events', GROUP)
    elif interval == 'def_min':
        sql = replace_section(sql, 'crossing_continuity', 'sector_interval_checks', MIN_BLOCK)
    elif interval == 'def_list':
        sql = replace_section(sql, 'crossing_events', 'ordered_crossings', LIST)
    elif interval == 'def_join':
        sql = replace_section(sql, 'crossing_events', 'ordered_crossings', SELF_JOIN)
    elif interval.startswith('simple'):
        sql = replace_section(sql, 'column_crossings', 'sector_intervals',
                              {'simple_group': SIMPLE_GROUP, 'simple_raw': SIMPLE_RAW,
                               'simple_list': SIMPLE_LIST, 'simple_stop': SIMPLE_STOP}[interval])
    return plane_method(sql, plane)


SPAN_FIELDS = 'col_x,y_start,y_end,depth_numerator,stable_id,color'
SPAN_STRUCT = 'STRUCT_PACK(col_x := col_x, y_start := y_start, y_end := y_end, depth_numerator := depth_numerator, stable_id := stable_id, color := color)'
SPAN_DIGEST = f"""COUNT(*) AS span_count,
    COALESCE(SUM(y_end::INTEGER - y_start::INTEGER + 1),0) AS candidate_pixels,
    COALESCE(SUM(HASH({SPAN_FIELDS})),0) AS span_hash_sum,
    COALESCE(BIT_XOR(HASH({SPAN_FIELDS})),0) AS span_hash_xor"""
INTERVAL_FIELDS = 'col_x,depth_near,depth_far,sector_id'
INTERVAL_STRUCT = 'STRUCT_PACK(col_x := col_x, depth_near := depth_near, depth_far := depth_far, sector_id := sector_id)'
INTERVAL_DIGEST = f"""COUNT(*) AS interval_count,
    COALESCE(SUM(HASH({INTERVAL_FIELDS})),0) AS interval_hash_sum,
    COALESCE(BIT_XOR(HASH({INTERVAL_FIELDS})),0) AS interval_hash_xor"""


def query(sql, workload, wall=False):
    if workload == 'combined':
        if wall:
            return sql
        tail = sql.split(marker('framebuffer'))[1].strip().rstrip(';')
        return prefix(sql, 'framebuffer') + f"""
, wall_frame AS ({tail})
, plane_summary AS (SELECT {SPAN_DIGEST} FROM plane_spans)
SELECT w.frame_gray, p.* FROM wall_frame w CROSS JOIN plane_summary p;
"""
    if workload == 'spans':
        return prefix(sql, 'plane_spans') + f'SELECT {SPAN_DIGEST} FROM plane_spans;'
    if workload == 'intervals':
        return prefix(sql, 'sector_intervals') + f'SELECT {INTERVAL_DIGEST} FROM sector_intervals;'
    if workload == 'raw_spans':
        return prefix(sql, 'plane_spans') + f'SELECT LIST({SPAN_STRUCT}), {SPAN_DIGEST} FROM plane_spans;'
    if workload == 'raw_intervals':
        return prefix(sql, 'sector_intervals') + f'SELECT LIST({INTERVAL_STRUCT}), {INTERVAL_DIGEST} FROM sector_intervals;'
    raise ValueError(workload)
