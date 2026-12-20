#!/usr/bin/env python3
"""DoomDB P02: stock DuckDB cross-version prepared-plan benchmark.
Run with Python 3.9+ (3.12 recommended). No dependencies in parent environment.
Only installs pinned DuckDB wheels into fresh virtual environments. In-memory SQL.
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
import traceback
import venv
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

VERSIONS = ('2.0.1', '2.0.0', '1.5.0', '1.4.5', '1.4.0', '1.3.2',
            '1.2.2', '1.1.3', '1.0.0', '0.10.3')
CASES = {
    'constant': ('SELECT 42::BIGINT', False),
    'parameter': ('SELECT $1::BIGINT + 1', True),
    'table_aggregate': ('SELECT sum(i) FROM a', False),
    'table_filter': ('SELECT count(*) FROM a WHERE i < $1::BIGINT', True),
    'table_join': ('SELECT count(*) FROM a JOIN b USING (i) WHERE a.i < $1::BIGINT', True),
    'range_aggregate': ('SELECT sum(i) FROM range(10000) r(i)', False),
    'table_fixed_filter': ('SELECT count(*) FROM a WHERE i < 100', False),
}
VALUES = (1, 100, 9999, -1, 5000, 10001, 1)
MODES = ('direct_literal', 'sql_prepared')
METRICS = {'optimizer_us': (('optimizer','total_time'), ('all_optimizers',)),
           'planner_us': (('planner','total_time'), ('planner',)),
           'binding_us': (('planner','binding_time'), ('planner_binding',)),
           'physical_planner_us': (('physical_planner','total_time'), ('physical_planner',)),
           'physical_create_us': (('physical_planner','create_plan'), ('physical_planner_create_plan',)),
           'latency_us': (('query','total_time'), ('latency',)),
           'cpu_us': (('query','cpu_time'), ('cpu_time',))}
SAMPLE_FIELDS = ['version','case','optimizer','round','mode','value','ms']
PROFILE_FIELDS = ['version','case','optimizer','mode','ordinal','value','sql','reported_query','query_matches','correct','error','file','plan_signature','filters','metric_paths'] + list(METRICS)


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, default=str) + '\n', encoding='utf-8')


def write_csv(path, rows, fields=None):
    rows = list(rows)
    if fields is None:
        fields = list(dict.fromkeys(k for row in rows for k in row)) or ['version']
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(rows)


def percentile(values, p):
    s = sorted(values)
    return s[max(0, math.ceil(len(s)*p)-1)] if s else None


def expected(case, value):
    return {'constant':42, 'parameter':value+1, 'table_aggregate':49995000,
            'table_filter':max(0,min(value,10000)),
            'table_join':(max(0,min(value,10000))+1)//2,
            'range_aggregate':49995000, 'table_fixed_filter':100}[case]


def validate(rows, case, value):
    if rows != [(expected(case,value),)]:
        raise ValueError(f'Incorrect result: {case}, value={value}, result={rows!r}; expected {expected(case,value)}')


def sql_for(case, mode, value):
    query, parameterized = CASES[case]
    if mode == 'direct_literal':
        return query.replace('$1', f'({value})') if parameterized else query
    return f'EXECUTE p({value}::BIGINT)' if parameterized else 'EXECUTE p'


def timed(con, sql):
    t = time.perf_counter_ns()
    rows = con.execute(sql).fetchall()
    return (time.perf_counter_ns()-t)/1e6, rows


def norm_sql(s):
    return re.sub(r'\s+', '', str(s)).rstrip(';').lower()


def normalized_profile(obj):
    # DuckDB 2.0 uses nested phase metrics; older versions use flat fields.
    # Do NOT turn missing metrics into zero or add overlapping phase totals.
    out, paths = {}, {}
    for key, alternatives in METRICS.items():
        out[key] = None
        for path in alternatives:
            val = obj
            for part in path:
                val = val.get(part) if isinstance(val,dict) else None
            if isinstance(val,(float,int)) and not isinstance(val,bool) and math.isfinite(val):
                out[key] = val*1e6
                paths[key] = '.'.join(path)
                break
    # Legacy 0.10/1.0 JSON uses a list of annotated phase timings.
    legacy = {r.get('annotation'):r.get('timing') for r in obj.get('timings',[]) if isinstance(r,dict)}
    legacy_keys = {'optimizer_us':'optimizer','planner_us':'planner',
                   'binding_us':'planner > binder','physical_planner_us':'physical_planner',
                   'physical_create_us':'physical_planner > create_plan'}
    for key, annotation in legacy_keys.items():
        val=legacy.get(annotation)
        if out[key] is None and isinstance(val,(int,float)) and not isinstance(val,bool) and math.isfinite(val):
            out[key]=val*1e6; paths[key]='timings:'+annotation
    if out['latency_us'] is None and isinstance(obj.get('timing'),(int,float)) and obj.get('name')=='Query':
        out['latency_us']=obj['timing']*1e6; paths['latency_us']='timing'
    out['metric_paths'] = json.dumps(paths, sort_keys=True)
    q = obj.get('query', {})
    out['reported_query'] = q.get('sql') if isinstance(q,dict) else None
    out['reported_query'] = out['reported_query'] or obj.get('query_name') or (obj.get('extra-info') if obj.get('name')=='Query' else None)
    return out


def plan_info(obj):
    # Diagnostic fingerprint excludes timings, row counts, and estimates.
    # A stable fingerprint is evidence of stable shape, NOT proof of reuse.
    filters = []
    def walk(node):
        if not isinstance(node, dict): return None
        extra = node.get('extra_info', {})
        if isinstance(extra,dict):
            selected = {k:v for k,v in extra.items() if 'estimated' not in k.lower()}
            for k,v in selected.items():
                if 'filter' in k.lower() or 'condition' in k.lower(): filters.append([k,v])
        else:
            selected = re.sub(r'(?m)^EC:.*$', '', extra).strip() if isinstance(extra,str) else extra
            if selected: filters.append(['legacy_extra_info',selected])
        return [node.get('operator_type',node.get('type',node.get('name'))),
                node.get('operator_name',node.get('name')),selected,
                [walk(c) for c in node.get('children',[])]]
    roots = obj.get('operator') or obj.get('children') or []
    if isinstance(roots,dict): roots=[roots]
    if not roots: return None, json.dumps(filters)
    shape = [walk(node) for node in roots]
    return hashlib.sha256(json.dumps(shape,sort_keys=True,default=str).encode()).hexdigest(),json.dumps(filters)


def profile(con, sql, path, case, value):
    capture = path.with_suffix('.capture.json').resolve()
    row = dict(sql=sql, correct=None, error=None, file=None, query_matches=None)
    notes=[]
    capture.unlink(missing_ok=True)
    try:
        con.execute("SET enable_profiling='json'")
        try: con.execute("SET profiling_mode='detailed'")
        except Exception as e: notes.append('detailed setting: '+repr(e))
        escaped = str(capture).replace("'", "''")
        con.execute(f"SET profiling_output='{escaped}'")
        capture.unlink(missing_ok=True)
        rows=con.execute(sql).fetchall()
        row['correct']=(rows==[(expected(case,value),)])
        if not capture.exists(): raise RuntimeError('No JSON profile produced')
        raw=capture.read_bytes()
        path.write_bytes(raw); row['file']='profiles/'+path.name
        obj=json.loads(raw)
        row.update(normalized_profile(obj))
        reported=row.get('reported_query')
        if reported is not None:
            row['query_matches']=norm_sql(reported)==norm_sql(sql)
            if not row['query_matches']: notes.append('Profile query name differs from requested SQL; inspect raw profile')
        row['plan_signature'],row['filters']=plan_info(obj)
    except Exception as e: notes.append(repr(e))
    finally:
        try: con.execute('PRAGMA disable_profiling')
        except Exception as e: notes.append('disable profiling: '+repr(e))
        capture.unlink(missing_ok=True)
    if notes: row['error']='; '.join(notes)
    return row


def setup(duckdb, optimizer):
    con=duckdb.connect(':memory:')
    try:
        con.execute('SET threads=1')
        con.execute('CREATE TABLE a AS SELECT i FROM range(10000) r(i)')
        con.execute('CREATE TABLE b AS SELECT i FROM range(0,10000,2) r(i)')
        # PRAGMAs work on older releases where the SET flag may be absent.
        con.execute('PRAGMA enable_optimizer' if optimizer else 'PRAGMA disable_optimizer')
        return con
    except Exception:
        con.close(); raise


def worker(args):
    import duckdb
    root=args.worker_out.resolve(); root.mkdir(parents=True,exist_ok=True)
    (root/'profiles').mkdir(exist_ok=True)
    version=duckdb.__version__
    if args.expected_version and version != args.expected_version:
        raise RuntimeError(f'Expected {args.expected_version}, loaded {version}')
    metadata=dict(version=version, python=sys.version, executable=sys.executable,
                  module=duckdb.__file__, platform=platform.platform(), rounds=args.rounds,
                  threads=1, values=VALUES, cases=CASES, seed=args.seed,
                  expected_samples=len(CASES)*2*len(MODES)*args.rounds)
    with duckdb.connect(':memory:') as con:
        metadata['pragma_version']=con.execute('PRAGMA version').fetchall()
        try: metadata['settings']=con.execute('SELECT name,value FROM duckdb_settings() ORDER BY name').fetchall()
        except Exception as e: metadata['settings_error']=repr(e)
    dump(root/'metadata.json',metadata)
    samples=[]; prep=[]; diagnostics=[]; errors=[]
    rng=random.Random(args.seed)
    groups=[(case,opt) for case in CASES for opt in (True,False)]
    rng.shuffle(groups)
    for case,opt in groups:
        label=f'{case}_{"on" if opt else "off"}'
        print(version,label,flush=True)
        common=dict(version=version,case=case,optimizer=opt)
        query,parameterized=CASES[case]; vals=VALUES if parameterized else (0,)
        try:
            with setup(duckdb,opt) as con:
                t,_=timed(con,'PREPARE p AS '+query)
                first,rows=timed(con,sql_for(case,'sql_prepared',vals[0])); validate(rows,case,vals[0])
                prep.append(dict(**common,prepare_ms=t,first_execute_ms=first))
                for value in vals:
                    for mode in MODES:
                        _,rows=timed(con,sql_for(case,mode,value)); validate(rows,case,value)
                for i in range(args.rounds):
                    value=vals[i%len(vals)]; modes=list(MODES); rng.shuffle(modes)
                    for mode in modes:
                        elapsed,rows=timed(con,sql_for(case,mode,value)); validate(rows,case,value)
                        samples.append(dict(**common,round=i,mode=mode,value=value,ms=elapsed))
        except Exception as e:
            errors.append(dict(**common,stage='timing',error=repr(e),traceback=traceback.format_exc()))
            print('TIMING ERROR:',repr(e),flush=True)
        # Separate connection and sequential prepared executions (no direct query between them).
        for mode in MODES:
            try:
                with setup(duckdb,opt) as con:
                    if mode=='sql_prepared': con.execute('PREPARE p AS '+query)
                    profile_vals=(1,1,100,9999,1) if parameterized else (0,)*5
                    for j,value in enumerate(profile_vals):
                        p=root/'profiles'/f'{label}_{mode}_{j}.json'
                        row=profile(con,sql_for(case,mode,value),p,case,value)
                        diagnostics.append(dict(**common,mode=mode,ordinal=j,value=value,**row))
                        if row['correct'] is False:
                            errors.append(dict(**common,stage='profile_correctness',mode=mode,value=value,error='Incorrect result'))
            except Exception as e:
                errors.append(dict(**common,stage='profile_setup',mode=mode,error=repr(e)))
        # Checkpoint after every case, even if a later case crashes or times out.
        write_csv(root/'samples.csv',samples,SAMPLE_FIELDS)
        write_csv(root/'preparation.csv',prep)
        write_csv(root/'profiles.csv',diagnostics,PROFILE_FIELDS)
        dump(root/'errors.json',errors)
    metadata.update(actual_samples=len(samples),profile_attempts=len(diagnostics),
                    profile_errors=sum(bool(r['error']) for r in diagnostics),case_errors=len(errors))
    dump(root/'metadata.json',metadata)
    return int(bool(errors) or len(samples)!=metadata['expected_samples'])


def run_logged(command, path, timeout):
    print('  '+ ' '.join(map(str,command)),flush=True)
    with path.open('w',encoding='utf-8') as log:
        try:
            return subprocess.run(list(map(str,command)),stdout=log,stderr=subprocess.STDOUT,
                                  timeout=timeout,check=False).returncode
        except subprocess.TimeoutExpired:
            log.write('\nTIMEOUT\n'); return 124
        except OSError as e:
            log.write(repr(e)+'\n'); return 125


def read_csv(path):
    if not path.exists(): return []
    with path.open(newline='',encoding='utf-8') as f: return list(csv.DictReader(f))


def summarize(root):
    samples=[]; profiles=[]; prep=[]
    for d in sorted((root/'versions').iterdir()):
        if not d.is_dir(): continue
        samples.extend(read_csv(d/'samples.csv')); profiles.extend(read_csv(d/'profiles.csv'))
        prep.extend(read_csv(d/'preparation.csv'))
    write_csv(root/'all_samples.csv',samples,SAMPLE_FIELDS)
    write_csv(root/'all_profiles.csv',profiles,PROFILE_FIELDS)
    write_csv(root/'all_preparation.csv',prep)
    groups={}
    for r in samples: groups.setdefault((r['version'],r['case'],r['optimizer']),[]).append(r)
    summary=[]
    for (ver,case,opt),rows in sorted(groups.items()):
        bymode={m:[float(r['ms'])*1000 for r in rows if r['mode']==m] for m in MODES}
        d,p=(bymode[m] for m in MODES)
        if not d or not p: continue
        pairs={}
        for r in rows: pairs.setdefault((r['round'],r['value']),{})[r['mode']]=float(r['ms'])
        reductions=[100*(v[MODES[0]]-v[MODES[1]])/v[MODES[0]] for v in pairs.values() if all(m in v for m in MODES) and v[MODES[0]]>0]
        summary.append(dict(version=ver,case=case,optimizer=opt,direct_n=len(d),prepared_n=len(p),paired_n=len(reductions),
                            direct_median_us=statistics.median(d),prepared_median_us=statistics.median(p),
                            direct_p95_us=percentile(d,.95),prepared_p95_us=percentile(p,.95),
                            paired_median_reduction_pct=statistics.median(reductions) if reductions else None,
                            prepared_pair_wins=sum(x>0 for x in reductions)))
    write_csv(root/'timing_summary.csv',summary)
    psummary=[]; pgroups={}
    for r in profiles: pgroups.setdefault((r['version'],r['case'],r['optimizer'],r['mode']),[]).append(r)
    for (ver,case,opt,mode),rows in sorted(pgroups.items()):
        # Exclude first, errors, mismatched SQL, and profiles without validated results.
        good=[r for r in rows if r['ordinal']!='0' and r['correct']=='True' and not r['error'] and r['query_matches']!='False']
        result=dict(version=ver,case=case,optimizer=opt,mode=mode,attempted=len(rows),steady_usable=len(good),
                    distinct_steady_shapes=len({r['plan_signature'] for r in good if r['plan_signature']}) )
        for key in METRICS:
            values=[float(r[key]) for r in good if r[key]!='']
            result[key+'_median']=statistics.median(values) if values else None
            result[key+'_n']=len(values)
        psummary.append(result)
    write_csv(root/'profile_summary.csv',psummary)
    return len(samples),len(profiles)


def self_test():
    nested={'query':{'sql':'EXECUTE p','total_time':.002},'optimizer':{'total_time':.0001},'physical_planner':{'total_time':.00001}}
    flat={'query_name':'EXECUTE p','latency':.002,'all_optimizers':.0001,'physical_planner':.00001,'planner':0.0}
    a,b=normalized_profile(nested),normalized_profile(flat)
    for k in ['optimizer_us','physical_planner_us','latency_us','reported_query']:
        assert a[k]==b[k],(k,a,b)
    assert a['planner_us'] is None and b['planner_us']==0
    legacy=normalized_profile({'name':'Query','extra-info':'EXECUTE p','timing':.002,'timings':[{'annotation':'optimizer','timing':.0001},{'annotation':'physical_planner','timing':.00001}]})
    assert all(legacy[k]==a[k] for k in ('optimizer_us','physical_planner_us','latency_us','reported_query'))
    assert expected('table_join',9999)==5000 and expected('table_filter',-1)==0
    assert norm_sql('  EXECUTE p;')==norm_sql('execute p')
    node={'name':'FILTER','extra_info':{'Filters':'i < $1','Estimated Cardinality':'12'},'timing':.1}
    sig,_=plan_info({'operator':[node]}); node['timing']=.2; node['extra_info']['Estimated Cardinality']='99'
    assert plan_info({'operator':[node]})[0]==sig
    node['extra_info']['Filters']='i < 9'; assert plan_info({'operator':[node]})[0]!=sig
    print('P02 self-test passed (normalization, expected results, fingerprints).')
    return 0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--versions',nargs='+',default=list(VERSIONS),help='Pinned PyPI release versions')
    parser.add_argument('--rounds',type=int,default=70,help='Paired timing rounds per case/optimizer (default 70)')
    parser.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    parser.add_argument('--seed',type=int,default=20261210)
    parser.add_argument('--install-timeout',type=int,default=300)
    parser.add_argument('--worker-timeout',type=int,default=300)
    parser.add_argument('--keep-envs',action='store_true')
    parser.add_argument('--self-test',action='store_true')
    parser.add_argument('--worker-out',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--expected-version',help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.rounds<1 or args.install_timeout<1 or args.worker_timeout<1: parser.error('rounds and timeouts must be positive')
    if args.self_test: return self_test()
    if args.worker_out: return worker(args)
    if len(set(args.versions))!=len(args.versions) or any(not re.fullmatch(r'\d+\.\d+\.\d+',v) for v in args.versions): parser.error('Use unique pinned X.Y.Z versions')
    root=(args.out_dir / ('p02_'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S_%f'))).resolve()
    root.mkdir(parents=True); (root/'versions').mkdir(); envroot=root/'venvs'; envroot.mkdir()
    script=root/Path(__file__).name; shutil.copyfile(__file__,script)
    metadata=dict(python=sys.version,platform=platform.platform(),processor=platform.processor(),
                  cpu_count=os.cpu_count(),versions=args.versions,rounds=args.rounds,seed=args.seed,
                  expected_samples_per_version=len(CASES)*2*len(MODES)*args.rounds,
                  note='Single-thread in-memory; no writes after setup; missing profile metrics are not zero; profile shapes are not cache-hit counters.')
    dump(root/'run_metadata.json',metadata)
    statuses=[]; interrupted=False
    try:
        for version in args.versions:
            print(f'\n=== DuckDB {version} ===',flush=True)
            d=root/'versions'/version; d.mkdir(); e=envroot/version
            status=dict(version=version,stage='venv',returncode=None); statuses.append(status)
            try:
                # New environment per version; no existing projects or databases touched.
                venv.EnvBuilder(with_pip=True).create(e)
                py=e/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
                status['stage']='install'
                rc=run_logged([py,'-m','pip','--disable-pip-version-check','install','--only-binary=:all:',
                               '--retries','1','--timeout','20',f'duckdb=={version}'],d/'install.log',args.install_timeout)
                status['returncode']=rc
                if rc: print('  Installation failed; moving on. See install.log.',flush=True); continue
                status['stage']='benchmark'
                rc=run_logged([py,script,'--worker-out',d,'--expected-version',version,'--rounds',args.rounds,'--seed',args.seed],d/'worker.log',args.worker_timeout)
                status['returncode']=rc
                status['stage']='complete' if rc==0 else 'benchmark_failed'
                if (d/'metadata.json').exists():
                    m=json.loads((d/'metadata.json').read_text()); status.update({k:m.get(k) for k in ('pragma_version','actual_samples','profile_attempts','profile_errors','case_errors')})
                print(f'  {status["stage"]}; samples={status.get("actual_samples","unknown")}; profile warnings={status.get("profile_errors","unknown")}',flush=True)
            except Exception as exc:
                status['error']=repr(exc); (d/'runner_error.log').write_text(traceback.format_exc(),encoding='utf-8')
            finally:
                dump(root/'version_status.json',statuses)
                if not args.keep_envs: shutil.rmtree(e,ignore_errors=True)
    except KeyboardInterrupt:
        interrupted=True; print('\nInterrupted; packaging partial results.',flush=True)
    finally:
        dump(root/'version_status.json',statuses)
        counts=summarize(root)
        metadata.update(actual_samples=counts[0],actual_profiles=counts[1],interrupted=interrupted)
        dump(root/'run_metadata.json',metadata)
        archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for path in sorted(root.rglob('*')):
                if path.is_file() and envroot not in path.parents: z.write(path,path.relative_to(root.parent))
        with ZipFile(archive) as z:
            bad=z.testzip()
            if bad: raise RuntimeError('ZIP CRC failure: '+bad)
        print(f'\nArchive: {archive}\nTiming rows: {counts[0]}; profile attempts: {counts[1]}',flush=True)
    return int(interrupted or any(s['stage']!='complete' for s in statuses))


if __name__=='__main__':
    raise SystemExit(main())

