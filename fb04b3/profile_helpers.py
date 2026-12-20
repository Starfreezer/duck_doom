import hashlib,json,math,re
METRICS = {'optimizer_us': (('optimizer','total_time'), ('all_optimizers',)),
           'planner_us': (('planner','total_time'), ('planner',)),
           'binding_us': (('planner','binding_time'), ('planner_binding',)),
           'physical_planner_us': (('physical_planner','total_time'), ('physical_planner',)),
           'physical_create_us': (('physical_planner','create_plan'), ('physical_planner_create_plan',)),
           'latency_us': (('query','total_time'), ('latency',)),
           'cpu_us': (('query','cpu_time'), ('cpu_time',))}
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


