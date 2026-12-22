#!/usr/bin/env python3
"""F-S07b.1 — offline accuracy and lookup-sizing sweep, not a performance benchmark."""
import argparse, base64, csv, datetime, hashlib, html, json, math, os, platform
import shutil, statistics, struct, tempfile, time, traceback, zlib
from collections import defaultdict, Counter
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

HERE=Path(__file__).resolve().parent
WIDTH,HEIGHT,BASE=320,168,1<<41
SIZE=WIDTH*HEIGHT
SQL=(HERE/'renderer_full.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
STATIC=(HERE/'renderer_static.sql').read_text(encoding='utf-8-sig').strip().rstrip(';')
SETUPS=['renderer_flat_setup.sql','renderer_flat_sprite_setup.sql','renderer_flat_sprite_runs_setup.sql']
STEPS=(.25,.5,1.,2.,4.,8.)
POLICIES=('global','height','extent','adaptive')
PHASES=(0.,1.,.5,.25)  # 0 = exact fractional anchor
FOCAL_LIMIT=40.000000000001
MASK_ROW=(1<<WIDTH)-1

@dataclass(frozen=True)
class Config:
    policy:str
    step:float
    phase:float
    @property
    def name(self):
        return f'{self.policy}_step{self.step:g}_phase{self.phase:g}'
    @property
    def finite(self):return self.policy!='exact' and self.phase>0

@dataclass(frozen=True)
class Sprite:
    ident:int
    lump:str
    flipped:bool
    w:int
    h:int
    left:int
    top:int
    depth:float
    scale:float
    anchor_x:float
    anchor_y:float
    color:int
    # Exact SQL's arithmetic order is retained for the exact reference.
    exact_bounds:tuple

def dump(p,obj):p.write_text(json.dumps(obj,indent=2,default=str),encoding='utf-8')
def csv_write(p,rows):
    fields=list(dict.fromkeys(k for r in rows for k in r)) or ['status']
    with p.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)
def file_hash(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def cut(sql,stage):
    m='-- @test-cut: '+stage+'\n'
    if sql.count(m)!=1:raise RuntimeError('Missing/ambiguous cut '+stage)
    return sql.split(m)[0]
def query_dict(con,q,values=None):
    c=con.execute(q) if values is None else con.execute(q,values)
    names=[d[0] for d in c.description]
    return [dict(zip(names,r)) for r in c.fetchall()]
def snapshot(src,dst):
    wal=Path(str(src)+'.wal')
    if wal.exists():raise RuntimeError('Source WAL present: close database/game writers first')
    h=file_hash(src);shutil.copyfile(src,dst)
    if wal.exists() or file_hash(src)!=h or file_hash(dst)!=h:raise RuntimeError('Database changed while copying')
    return h
def round_grid(v,g):return math.floor(v/g+0.5)*g if g else v
def extent(w,h,left,top):return max(1,w,h,abs(left),abs(w-left),abs(top),abs(h-top))

def projection(s,c,global_extent):
    # Quantize the sprite shape, NEVER forward depth or exact projected world anchor.
    exact_height=s.h*s.scale
    quantum=c.step
    if c.policy=='exact':
        scale=s.scale;index=None;fallback=False
    else:
        divisor=global_extent if c.policy=='global' else extent(s.w,s.h,s.left,s.top) if c.policy=='extent' else s.h
        if c.policy=='adaptive':
            # Avoid coarse tiny sprites and oversized near sprites; this is one explicit candidate.
            quantum=min(c.step, .5 if exact_height<8 else 1. if exact_height<16 or exact_height>168 else c.step)
        interval=quantum/divisor
        index=math.floor(s.scale/interval+.5)
        fallback=index==0
        scale=s.scale if fallback else index*interval
    ax=round_grid(s.anchor_x,c.phase);ay=round_grid(s.anchor_y,c.phase)
    if c.policy=='exact' and not c.phase:
        bounds=s.exact_bounds
    else:
        bounds=(ax-scale*s.left,ax+scale*(s.w-s.left),ay-scale*s.top,ay+scale*(s.h-s.top))
    key=None
    if c.finite and not fallback:
        # Distinguish metadata variants and adaptive effective steps; anchor phase not integer position.
        nx=round((ax-math.floor(ax))/c.phase)
        ny=round((ay-math.floor(ay))/c.phase)
        key=(s.lump,s.flipped,s.w,s.h,s.left,s.top,quantum,index,nx,ny)
    return scale,bounds,key,fallback

def mask(s,scale,bounds,asset_rows):
    """Independent inverse nearest-neighbour opaque sampling; row bitsets are diagnostic only."""
    xl,xr,yt,yb=bounds
    if xr<=0 or xl>=WIDTH or yb<=0 or yt>=HEIGHT:return 0
    xlo,xhi=max(0,math.floor(xl)),min(WIDTH,math.ceil(xr))
    ylo,yhi=max(0,math.floor(yt)),min(HEIGHT,math.ceil(yb))
    if xlo>=xhi or ylo>=yhi:return 0
    source_rows=asset_rows.get(s.lump,{})
    # One screen horizontal bitmask for each source column.
    cols={}
    for x in range(xlo,xhi):
        u=max(0,min(s.w-1,math.floor((x-xl)/scale)))
        if s.flipped:u=s.w-1-u
        cols[u]=cols.get(u,0)|(1<<x)
    row_cache={};out=0
    for y in range(ylo,yhi):
        v=max(0,min(s.h-1,math.floor((y-yt)/scale)))
        if v not in row_cache:
            source=source_rows.get(v,0);r=0
            for u,xb in cols.items():
                if (source>>u)&1:r|=xb
            row_cache[v]=r
        out|=row_cache[v]<<(WIDTH*y)
    return out

def pixels(bits):
    # Enumerate rows with nonzero bits; avoid repeated shifts of a 53k-bit integer for every pixel.
    while bits:
        low=(bits&-bits).bit_length()-1
        y=low//WIDTH
        r=(bits>>(WIDTH*y))&MASK_ROW
        bits^=r<<(WIDTH*y)
        while r:
            bit=r&-r;yield y*WIDTH+bit.bit_length()-1;r^=bit

def sql_masks(rows):
    out=defaultdict(int)
    for p,d,i,c in rows:
        if not (0<=p<SIZE and d>=4 and i>=BASE and 0<=c<=255):raise ValueError('Bad sprite reference candidate')
        bit=1<<p
        if out[i-BASE]&bit:raise ValueError('Duplicate sprite fragment')
        out[i-BASE]|=bit
    return dict(out)

def world_winners(rows):
    winners={}
    for p,d,i,c in rows:
        if not (0<=p<SIZE and math.isfinite(d) and 0<=c<=255 and i<BASE):raise ValueError('Bad world fragment')
        key=(d,i,c)
        if p not in winners or key<winners[p]:winners[p]=key
    return winners

def sprite_winners(world,ss,masks):
    out={}
    for s in ss:
        key=(s.depth,BASE+s.ident,s.color)
        for p in pixels(masks.get(s.ident,0)):
            base=out.get(p,world.get(p))
            if base is None or key<base:out[p]=key
    return out

def frame(world,sprites):
    b=bytearray(SIZE)
    for p,k in world.items():b[p]=k[2]
    for p,k in sprites.items():b[p]=k[2]
    return bytes(b)

def differences(world,ref,cand):
    # Compare only union of sprite-winning locations, since world winners are identical.
    changed=owner=visible_lost=visible_gained=0; absdiff=0
    for p in ref.keys()|cand.keys():
        a=ref.get(p,world.get(p));b=cand.get(p,world.get(p))
        ac=a[2] if a else 0;bc=b[2] if b else 0
        changed+=ac!=bc;absdiff+=abs(ac-bc)
        owner+=(a[1] if a else None)!=(b[1] if b else None)
        visible_lost+=p in ref and p not in cand;visible_gained+=p in cand and p not in ref
    return dict(changed_frame_pixels=changed,changed_owner_pixels=owner,frame_abs_error=absdiff,
                visible_lost_pixels=visible_lost,visible_gained_pixels=visible_gained,
                exact_visible_pixels=len(ref),approx_visible_pixels=len(cand))

def bbox(m):
    if not m:return None
    ymin=(m&-m).bit_length()-1;ymin//=WIDTH
    ymax=(m.bit_length()-1)//WIDTH
    union=0
    for y in range(ymin,ymax+1):union|=(m>>(y*WIDTH))&MASK_ROW
    return ((union&-union).bit_length()-1,ymin,union.bit_length()-1,ymax)

def compare_masks(ref,cand):
    inter=union=changed=lost=gained=0;ious=[];maxedge=0
    for i in ref.keys()|cand.keys():
        a,b=ref.get(i,0),cand.get(i,0)
        if not (a|b):continue
        n=(a&b).bit_count();u=(a|b).bit_count()
        inter+=n;union+=u;changed+=(a^b).bit_count()
        lost+=bool(a and not b);gained+=bool(b and not a)
        if a and b:
            x,y=bbox(a),bbox(b);maxedge=max(maxedge,max(abs(i-j) for i,j in zip(x,y)))
        ious.append(n/u)
    return dict(intersection=inter,union=union,silhouette_changed_pixels=changed,
                missing_sprites=lost,gained_sprites=gained,sprite_iou_sum=sum(ious),
                sprite_iou_n=len(ious),max_bbox_edge_delta=maxedge)

def png(frame):
    def chunk(t,b):return struct.pack('>I',len(b))+t+b+struct.pack('>I',zlib.crc32(t+b)&0xffffffff)
    data=b''.join(b'\x00'+frame[y*WIDTH:(y+1)*WIDTH] for y in range(HEIGHT))
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',WIDTH,HEIGHT,8,0,0,0,0))+chunk(b'IDAT',zlib.compress(data))+chunk(b'IEND',b'')
def preview_html(path,tiles):
    def img(b):return 'data:image/png;base64,'+base64.b64encode(png(b)).decode()
    parts=['<!doctype html><meta charset="utf-8"><title>Sprite quantization comparisons</title><style>body{font:16px system-ui;background:#171717;color:#eee;margin:24px}section{display:flex;flex-wrap:wrap;gap:12px;margin:12px 0 32px}figure{margin:0}img{width:320px;height:168px;image-rendering:pixelated}figcaption{max-width:320px;font-size:13px}</style><h1>Sprite quantization: local frame comparisons</h1><p>Exact frame, approximations and absolute grayscale difference (brightened 4x). These frames are rendered from your own local database.</p>']
    for pid,base,variants in tiles:
        parts.append('<h2>'+html.escape(pid)+'</h2><section>')
        parts.append(f'<figure><img src="{img(base)}"><figcaption>Exact</figcaption></figure>')
        for name,b in variants:
            diff=bytes(min(255,abs(x-y)*4) for x,y in zip(base,b))
            parts.append(f'<figure><img src="{img(b)}"><figcaption>{html.escape(name)}</figcaption></figure><figure><img src="{img(diff)}"><figcaption>Difference</figcaption></figure>')
        parts.append('</section>')
    path.write_text(''.join(parts),encoding='utf-8')

def load_sprites(con,values):
    q=cut(SQL,'sprite_variants')+'''SELECT v.*, rs.focal,rs.cx,rs.cy,c.pz
 FROM sprite_variants v CROSS JOIN cam c CROSS JOIN render_settings rs'''
    exact_projected={r['thing_id']:r for r in query_dict(con,cut(SQL,'sprite_projected')+'SELECT * FROM sprite_projected',values)}
    result=[]
    for r in query_dict(con,q,values):
        sc=r['focal']/r['depth'];ax=r['cx']+sc*r['side'];ay=r['cy']-sc*(r['base_z']-r['pz'])
        l,t,w,h=int(r['left_offset']),int(r['top_offset']),int(r['width']),int(r['height'])
        if w<=0 or h<=0:raise ValueError('Nonpositive metadata extent')
        exact=(ax-sc*l,ax+sc*(w-l),r['cy']-sc*(r['base_z']+t-r['pz']),r['cy']-sc*(r['base_z']+t-h-r['pz']))
        # Use the measured SQL rectangle for the independent exact rasterizer;
        # calculate the same rectangle for variants rejected before rasterization.
        ep=exact_projected.get(r['thing_id'])
        if ep is not None:
            measured=tuple(ep[k] for k in ('x_left','x_right','y_top','y_bottom'))
            if any(not math.isclose(a,b,abs_tol=1e-8,rel_tol=1e-12) for a,b in zip(exact,measured)):
                raise RuntimeError('Exact projection discrepancy')
            exact=measured
        color=255 if r['fullbright'] else max(0,min(255,int(r['sector_light'])))
        result.append(Sprite(int(r['thing_id']),r['lump_name'],bool(r['flipped']),w,h,l,t,float(r['depth']),sc,ax,ay,color,exact))
    if len({s.ident for s in result})!=len(result):raise ValueError('Duplicate entity variants')
    return result

def configs(quick):
    ss=(1.,2.,4.,8.) if quick else STEPS
    pp=('height','global') if quick else POLICIES
    ph=(0.,1.) if quick else PHASES
    return [Config('exact',0.,x) for x in ph]+[Config(p,s,x) for p in pp for s in ss for x in ph]

def measure_real(con,poses,world,cs,asset_rows,g,root,errors,keys):
    records=[];tiles=[];validation=[]
    static_frag=cut(STATIC,'combined_fragments')+'SELECT pixel_id,depth,stable_id,color FROM combined_fragments'
    # Actual cut at combined_fragments includes the named CTE.
    sprite_frag=cut(SQL,'sprite_fragments')+'SELECT pixel_id,depth,stable_id,color FROM sprite_fragments'
    for j,p in enumerate(poses):
        pid=p['pose_id'];values=(*world,*(float(p[k]) for k in ('x','y','z','angle')))
        try:
            ss=load_sprites(con,values)
            wr=world_winners(con.execute(static_frag,values).fetchall())
            exact_rows=con.execute(sprite_frag,values).fetchall();sql_ref=sql_masks(exact_rows)
            ref={}
            by_id={s.ident:s for s in ss}
            for p_id,d,i,c in exact_rows:
                s=by_id[i-BASE]
                if (s.depth,s.color)!=(d,c):raise RuntimeError('Exact sprite depth/color mismatch')
            for s in ss:
                m=mask(s,s.scale,s.exact_bounds,asset_rows)
                if m:ref[s.ident]=m
            if sql_ref!=ref:
                mm=compare_masks(sql_ref,ref)
                raise RuntimeError(f'Exact independent sampler mismatch: {mm}')
            exact_win=sprite_winners(wr,ss,ref);exact_frame=frame(wr,exact_win)
            real_frame=con.execute(SQL,values).fetchone()[0]
            if exact_frame!=real_frame:raise RuntimeError('Independent composite vs SQL full framebuffer mismatch')
            validation.append(dict(pose_id=pid,correct=True,exact_candidates=len(exact_rows),visible=len(exact_win),sha256=hashlib.sha256(exact_frame).hexdigest()))
            previews=[]
            for c in cs:
                cm={};fallback=0;max_geom=0.;used=set()
                for s in ss:
                    scale,b,k,fb=projection(s,c,g)
                    m=mask(s,scale,b,asset_rows)
                    if m:
                        cm[s.ident]=m;fallback+=fb
                        if k is not None:used.add(k)
                    if m or ref.get(s.ident):max_geom=max(max_geom,max(abs(x-y) for x,y in zip(b,s.exact_bounds)))
                keys[c.name].update(used)
                cw=sprite_winners(wr,ss,cm)
                row=dict(config=c.name,policy=c.policy,step=c.step,phase=c.phase,pose_id=pid,position=p['position'],
                    exact_sprite_candidates=sum(x.bit_count() for x in ref.values()),approx_sprite_candidates=sum(x.bit_count() for x in cm.values()),
                    visible_exact_entities=len(ref),visible_approx_entities=len(cm),exact_fallback_entities=fallback,
                    distinct_used_keys=len(used),max_unclipped_bound_delta=max_geom,
                    **compare_masks(ref,cm),**differences(wr,exact_win,cw))
                records.append(row)
                if pid in ('spawn_00','busy_00','complex_00') and c.policy=='height' and c.step in (1,2,4,8) and c.phase in (0,1):
                    previews.append((c.name,frame(wr,cw)))
            if previews:tiles.append((pid,exact_frame,previews))
        except Exception:
            errors.append(dict(stage='real',pose_id=pid,error=traceback.format_exc()))
            validation.append(dict(pose_id=pid,correct=False))
        csv_write(root/'real_metrics.csv',records);csv_write(root/'reference_validation.csv',validation)
        if (j+1)%5==0 or j+1==len(poses):print(f'Real poses: {j+1}/{len(poses)}',flush=True)
    if tiles:preview_html(root/'visual_comparisons.html',tiles)
    return records,validation

def synthetic(metadata,asset_rows,cs,g,root,quick):
    # Select distinct asset metadata by size, exercise several offset/mirroring shapes.
    unique=sorted(metadata,key=lambda m:(m[2]*m[3],m))
    selected=[]
    for k in (len(unique)//10,len(unique)//2,9*len(unique)//10):
        if unique[k] not in selected:selected.append(unique[k])
    steps=20 if quick else 48
    sequences=[]
    for i,m in enumerate(selected):
        for path in ('approach','near_clip','pan','tiny_far'):
            sequence=[]
            for j in range(steps):
                f=j/(steps-1)
                if path=='approach': d=320-288*f;ax=160.;ay=115.
                elif path=='near_clip':d=40-36*f;ax=8+15*f;ay=120.
                elif path=='pan':d=160.;ax=-12+48*f;ay=105+0.25*j
                else:d=128+1900*f;ax=160+0.15*j;ay=95.
                lump,flip,w,h,l,t=m;scale=160./d
                b=(ax-scale*l,ax+scale*(w-l),ay-scale*t,ay+scale*(h-t))
                sequence.append(Sprite(i,lump,flip,w,h,l,t,d,scale,ax,ay,170,b))
            sequences.append((f'asset{i}_{path}',sequence))
    rows=[]
    for seq,ss in sequences:
        refs=[mask(s,s.scale,s.exact_bounds,asset_rows) for s in ss]
        for c in cs:
            prev_ref=prev=None;changed=inter=union=missing=gained=extra_motion=transition_delta=ref_motion=approx_motion=0
            max_jump=max_bound=0.;fallback=0;max_edge=0
            for s,ref in zip(ss,refs):
                sc,b,k,fb=projection(s,c,g);m=mask(s,sc,b,asset_rows)
                changed+=(ref^m).bit_count();inter+=(ref&m).bit_count();union+=(ref|m).bit_count()
                missing+=bool(ref and not m);gained+=bool(m and not ref);fallback+=bool(fb and m)
                if ref or m:max_bound=max(max_bound,max(abs(x-y) for x,y in zip(b,s.exact_bounds)))
                if ref and m:max_edge=max(max_edge,max(abs(x-y) for x,y in zip(bbox(ref),bbox(m))))
                if prev is not None:
                    a=prev^m;r=prev_ref^ref;an=a.bit_count();rn=r.bit_count()
                    transition_delta+=(a^r).bit_count();extra_motion+=max(0,an-rn);ref_motion+=rn;approx_motion+=an;max_jump=max(max_jump,an-rn)
                prev,prev_ref=m,ref
            rows.append(dict(config=c.name,policy=c.policy,step=c.step,phase=c.phase,sequence=seq,frames=len(ss),
                intersection=inter,union=union,silhouette_changed_pixels=changed,missing_frames=missing,gained_frames=gained,
                exact_fallback_frames=fallback,transition_delta=transition_delta,extra_motion=extra_motion,
                exact_motion=ref_motion,approx_motion=approx_motion,max_excess_transition=max_jump,max_unclipped_bound_delta=max_bound,max_bbox_edge_delta=max_edge))
        csv_write(root/'synthetic_metrics.csv',rows);print('Synthetic sequence:',seq,flush=True)
    dump(root/'synthetic_manifest.json',dict(metadata=selected,sequence_count=len(sequences),frames_per_sequence=steps,paths=['approach','near_clip','pan','tiny_far']))
    return rows

def estimate(metadata,cs,g,root,keys):
    # Estimate finite lookup counts and deliberately conservative bbox pixel upper bound.
    # No actual table materialization, no assertion about compressed disk bytes.
    rows=[]
    for c in cs:
        combos=pixel_upper=0
        if c.finite:
            multiplier=round(1/c.phase)**2
            for lump,flip,w,h,l,t in metadata:
                divisor=g if c.policy=='global' else extent(w,h,l,t) if c.policy=='extent' else h
                if c.policy=='adaptive':
                    bands=[(0,8,min(c.step,.5)),(8,16,min(c.step,1)),(16,168,c.step),(168,h*FOCAL_LIMIT,min(c.step,1))]
                    # Boundaries can overlap; a conservative sum, not an exact distinct count.
                else:bands=[(0,h*FOCAL_LIMIT,c.step)]
                for lo,hi,q in bands:
                    hi=min(hi,h*FOCAL_LIMIT)
                    if hi<=lo:continue
                    delta=q/divisor
                    i0=max(1,math.floor(lo/h/delta+.5));i1=math.floor(hi/h/delta+.5)
                    if i1<i0:continue
                    n=i1-i0+1;su=(i0+i1)*n/2
                    sq=i1*(i1+1)*(2*i1+1)/6-(i0-1)*i0*(2*i0-1)/6
                    # For fractional endpoints, floor/ceil rectangle is <= width+2 on each axis.
                    combos+=n*multiplier
                    pixel_upper+=math.ceil((w*h*delta*delta*sq+2*(w+h)*delta*su+4*n)*multiplier)
        rows.append(dict(config=c.name,policy=c.policy,step=c.step,phase=c.phase,finite_lookup=c.finite,
                         metadata_variants=len(metadata),estimated_max_lookup_keys_upper=combos if c.finite else None,
                         bbox_pixel_rows_upper=pixel_upper if c.finite else None,observed_nonempty_keys=len(keys[c.name]),
                         note='upper estimate, includes phase and metadata variants; excludes exact zero-bin fallback' if c.finite else 'exact scale or phase is not finite'))
    csv_write(root/'lookup_estimates.csv',rows)

def aggregate(records,synthetic_records,cs,root,poses):
    rows=[]
    for c in cs:
        r=[x for x in records if x['config']==c.name];s=[x for x in synthetic_records if x['config']==c.name]
        if not r:continue
        def total(rr,k):return sum(x[k] for x in rr)
        def iou(rr):return total(rr,'intersection')/total(rr,'union') if total(rr,'union') else None
        rows.append(dict(config=c.name,policy=c.policy,step=c.step,phase=c.phase,real_poses=len(r),real_complete=len(r)==len(poses),
            real_iou=iou(r),mean_entity_iou=total(r,'sprite_iou_sum')/total(r,'sprite_iou_n') if total(r,'sprite_iou_n') else None,
            mean_changed_frame_pixels=statistics.mean(x['changed_frame_pixels'] for x in r),
            max_changed_frame_pixels=max(x['changed_frame_pixels'] for x in r),
            max_changed_owner_pixels=max(x['changed_owner_pixels'] for x in r),
            real_silhouette_changed_pixels=total(r,'silhouette_changed_pixels'),
            max_unclipped_bound_delta=max(x['max_unclipped_bound_delta'] for x in r),
            real_exact_visible_pixels=total(r,'exact_visible_pixels'),
            real_approx_visible_pixels=total(r,'approx_visible_pixels'),
            total_changed_frame_pixels=total(r,'changed_frame_pixels'),total_changed_owner_pixels=total(r,'changed_owner_pixels'),
            missing_sprites=total(r,'missing_sprites'),gained_sprites=total(r,'gained_sprites'),
            exact_fallback_entities=total(r,'exact_fallback_entities'),max_bbox_edge_delta=max(x['max_bbox_edge_delta'] for x in r),
            synthetic_iou=iou(s) if s else None,synthetic_missing_frames=total(s,'missing_frames'),
            synthetic_extra_motion=total(s,'extra_motion'),synthetic_transition_delta=total(s,'transition_delta'),
            synthetic_max_excess_transition=max((x['max_excess_transition'] for x in s),default=None)))
    csv_write(root/'summary.csv',rows)

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('--db',type=Path,default=Path('duck_doom_test.db'));a.add_argument('--out-dir',type=Path,default=Path('benchmarks'))
    a.add_argument('--map',default='E1M1');a.add_argument('--poses',type=Path,default=HERE/'flat_poses.json')
    a.add_argument('--threads',type=int,default=2);a.add_argument('--quick',action='store_true')
    a=a.parse_args()
    if not a.db.is_file():raise SystemExit('DB missing: '+str(a.db))
    if a.threads<1:raise SystemExit('threads must be positive')
    poses=json.loads(a.poses.read_text());poses=poses['poses'] if isinstance(poses,dict) else poses
    if a.quick:poses=[p for p in poses if p['pose_id'] in ('spawn_00','spawn_17','busy_00','busy_28','complex_00')] or poses[:5]
    if not poses or len({p['pose_id'] for p in poses})!=len(poses):raise SystemExit('Poses missing or duplicate')
    cs=configs(a.quick);keys=defaultdict(set);errors=[];records=[];validation=[];synth=[]
    root=(a.out_dir/('f_s07b1_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))).resolve();root.mkdir(parents=True)
    dump(root/'poses.json',poses)
    dump(root/'configs.json',[dict(name=c.name,policy=c.policy,step=c.step,phase=c.phase) for c in cs])
    meta=dict(map=a.map,threads=a.threads,python=platform.python_version(),platform=platform.platform(),quick=a.quick,
              config_count=len(cs),pose_count=len(poses),sql_sha256={f.name:file_hash(f) for f in HERE.glob('*.sql')},
              purpose='accuracy and capacity estimates only; Python latency is NOT renderer latency')
    try:
        import duckdb
        meta['duckdb']=duckdb.__version__
        with tempfile.TemporaryDirectory(prefix='doomdb_quant_',dir=root.parent) as tmp:
            db=Path(tmp)/'snapshot.db';meta['source_sha256']=snapshot(a.db.resolve(),db)
            con=duckdb.connect(str(db),read_only=True,config={'threads':str(a.threads)})
            try:
                for s in SETUPS:con.execute((HERE/s).read_text(encoding='utf-8-sig'))
                map_id,=con.execute('SELECT map_id FROM maps WHERE name=?',[a.map]).fetchone()
                player,=con.execute('SELECT id FROM things WHERE map_id=? AND type=1 ORDER BY id LIMIT 1',[map_id]).fetchone()
                world=(int(map_id),int(player),2)
                metadata=[(n,bool(f),int(w),int(h),int(l),int(t)) for n,f,w,h,l,t in con.execute('SELECT DISTINCT lump_name,flipped,width,height,left_offset,top_offset FROM sprite_rotation_lookup ORDER BY ALL').fetchall()]
                if not metadata or any(w<=0 or h<=0 for _,_,w,h,_,_ in metadata):raise RuntimeError('Missing or invalid asset metadata')
                g=max(extent(w,h,l,t) for _,_,w,h,l,t in metadata);meta['global_extent']=g;meta['metadata_variants']=len(metadata)
                meta['world']=world
                rows=defaultdict(dict)
                for lump,x,y in con.execute('SELECT lump_name,x,y FROM sprite_pixels').fetchall():
                    if x<0 or y<0:raise ValueError('Invalid source pixel')
                    rows[lump][y]=rows[lump].get(y,0)|(1<<x)
                dump(root/'metadata.json',meta)
                records,validation=measure_real(con,poses,world,cs,rows,g,root,errors,keys)
                synth=synthetic(metadata,rows,cs,g,root,a.quick)
                estimate(metadata,cs,g,root,keys)
            finally:con.close()
    except KeyboardInterrupt:errors.append(dict(stage='interrupt',error='Interrupted'))
    except Exception:errors.append(dict(stage='main',error=traceback.format_exc()))
    finally:
        if 'source_sha256' in meta:
            try:meta['source_unchanged']=file_hash(a.db.resolve())==meta['source_sha256'] and not Path(str(a.db.resolve())+'.wal').exists()
            except Exception:meta['source_unchanged']=False
        # Recover incremental CSV files if interrupted before returning from a stage.
        if records:aggregate(records,synth,cs,root,poses)
        dump(root/'metadata.json',meta);dump(root/'errors.json',errors)
        dump(root/'run_status.json',dict(complete=not errors and len(records)==len(poses)*len(cs) and bool(synth) and meta.get('source_unchanged') is True,
            expected_real_rows=len(poses)*len(cs),observed_real_rows=len(records),reference_passes=sum(x['correct'] for x in validation),
            synthetic_rows=len(synth),errors=len(errors)))
        source=root/'benchmark_source';source.mkdir()
        for f in HERE.iterdir():
            if f.is_file() and f.suffix in ('.sql','.py','.json','.md'):shutil.copyfile(f,source/f.name)
        archive=root.with_suffix('.zip')
        with ZipFile(archive,'w',ZIP_DEFLATED) as z:
            for f in sorted(root.rglob('*')):
                if f.is_file():z.write(f,f.relative_to(root))
        with ZipFile(archive) as z:
            if z.testzip():raise RuntimeError('ZIP CRC failed')
        print('Archive:',archive,flush=True)
        if errors:print('See errors.json. Some results may be incomplete.',flush=True)

if __name__=='__main__':main()
