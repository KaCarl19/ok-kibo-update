"""本机三维空间与 5 米半宽标定线路。只做静态检查，不触发任务。"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path

import numpy as np

from .extract import FILES, VERSION, check
from .terrain import Surface
from .guard import intervals, subtract
from .vol import load, DEFAULT, PACKS, OPEN, BLOCKED, UNKNOWN

# 仅保存在本地工作树的校准场地，不携带实际航迹。
SITES = {
    'S1': ('fls', (3988,2192), (3756,2140)),
    'S2': ('xysg', (2820,4486), (2670,4502)),
    'S3': ('xysg', (4638,2286), (4512,2004)),
    'S4': ('xysg', (1502,4246), (1872,4528)),
    'S5': ('fls', (3978,2228), (3924,2654)),
    'V1': ('xysg', (1502,4246), (1680,3804)),
    'V2': ('fls', (3714,3474), (4094,3666)),
}


def capsule_cells(a, b, radius, pitch):
    """包含与圆头走廊相交的每个网格。中心距额外放宽半对角线，允许多算。"""
    check(math.isfinite(radius) and radius >= 0 and pitch in (1, 2), '无效走廊参数')
    x,z = a
    u,v = b
    dx,dz = u-x,v-z
    d2 = dx*dx+dz*dz
    r = radius+math.sqrt(.5)*pitch
    for i in range(math.floor((min(x,u)-r)/pitch), math.floor((max(x,u)+r)/pitch)+1):
        for k in range(math.floor((min(z,v)-r)/pitch), math.floor((max(z,v)+r)/pitch)+1):
            rx,rz = (i+.5)*pitch-x,(k+.5)*pitch-z
            t = max(0.,min(1.,(rx*dx+rz*dz)/d2)) if d2 else 0.
            if (rx-t*dx)**2+(rz-t*dz)**2 <= r*r+1e-8:
                yield i,k


def column(volume, ix, iz):
    """按世界网格列返回从低到高的通行状态。未知列整列拒绝。"""
    x,z = ix*volume.scale,iz*volume.scale
    lo,_,near,hi,_,far = volume.bounds
    if x < lo or z < near or x+volume.scale > hi or z+volume.scale > far:
        return None
    cx,lx = divmod(ix,volume.side)
    cz,lz = divmod(iz,volume.side)
    chunk = volume.chunks.get((cx,cz))
    if chunk is None:
        return None
    full,mixed,prefix,parts = chunk
    w = volume.side//4
    group = (lz//4)*w + lx//4
    word,bit = divmod(group,64)
    stride = w*w//64
    mask = 1 << bit
    sub = (lz%4)*4 + lx%4
    result = np.repeat((full[word::stride] & mask)!=0, 4)
    for j in np.flatnonzero(mixed[word::stride] & mask):
        k = word+int(j)*stride
        part = int(prefix[k])+(int(mixed[k]) & (mask-1)).bit_count()
        bits = int(parts[part]) >> sub
        result[j*4:j*4+4] = [not (bits & (1 << (16*i))) for i in range(4)]
    return result


def bands(volume, a, b, radius=5.):
    flags = np.ones(volume.ny, dtype=bool)
    n = 0
    for i,k in capsule_cells(a,b,radius,volume.scale):
        n += 1
        data = column(volume,i,k)
        if data is None:
            return None
        flags &= data
    check(n>0, '空走廊')
    edges = np.flatnonzero(np.diff(np.r_[False,flags,False].astype(np.int8)))
    return [(volume.base+int(i)*volume.scale,volume.base+int(j)*volume.scale)
            for i,j in edges.reshape(-1,2)]


def overlap(sets):
    if not sets or any(seq is None for seq in sets):
        return None
    curr = sets[0]
    for next_set in sets[1:]:
        curr = [(max(a,c), min(b,d)) for a,b in curr for c,d in next_set if max(a,c)<min(b,d)]
    return curr


def top_bound(v, spans):
    if spans is None or not spans:
        return None
    if abs(spans[-1][1]-v.bounds[4]) > .001:
        return None
    return round(spans[-1][0],3)


def floor_candidates(v,x,z):
    flags = column(v, math.floor(x/v.scale), math.floor(z/v.scale))
    if flags is None:
        return None
    # 由受阻转为空的上表面，可能是树冠、屋檐等，绝不当作角色接地。
    return [v.base+int(i+1)*v.scale for i in np.flatnonzero(flags[1:] & ~flags[:-1])]


def guarded(mesh,volumes,a,b,radius):
    raw=overlap([bands(v,a,b,radius) for v in volumes])
    return subtract(raw,intervals(mesh,a,b,radius)) if raw else raw


def inspect_site(name, mesh, volumes, sites=SITES,radius=5.):
    region,p,q = sites[name]
    check(mesh.region == region, '候选区域错误')
    a,b = mesh.world(*p),mesh.world(*q)
    ys = [mesh.levels(*v) for v in (a,b)]
    check(all(len(h)==1 for h in ys) and ys[0][0]>ys[1][0], '端点不满足单层台阶')
    high,low = ys[0][0],ys[1][0]
    spans = [bands(v,a,b,radius) for v in volumes]
    faces = intervals(mesh,a,b,radius)
    common = subtract(overlap(spans),faces)
    ends = [guarded(mesh,volumes,pos,pos,radius) for pos in (a,b)]
    # 端点以上最低连通开区间的下边界。用于识别起落区障碍，非安全认证。
    first = [next(((lo,hi) for lo,hi in seq or [] if hi>y+.35),None)
             for seq,y in zip(ends,(high,low))]
    margins = [round(s[0]-y,3) if s else None for s,y in zip(first,(high,low))]
    same = overlap([common, *[([s] if s else None) for s in first]])
    min_y = next((max(lo, high)+2 for lo,hi in same or [] if hi-max(lo,high)>4),None)
    return dict(site=name, region=region, high_m=high, low_m=low, distance_m=round(math.dist(a,b),2),
                delta_m=round(high-low,3), radius_m=radius,
                highest_nav_surface_m=round(faces[-1][1],3) if faces else None,
                top_obstacle_m=[top_bound(v,seq) for v,seq in zip(volumes,spans)],
                common_open_m=common, end_floor_offsets_m=margins, end_bands=first,
                first_shared_with_2m_margin_m=round(min_y,3) if min_y is not None else None)


def coverage(mesh, volumes, pixels):
    count = Counter()
    for p in pixels:
        x,z = mesh.world(*p)
        levels = mesh.levels(x,z)
        count['total'] += 1
        if levels:
            count['single' if len(levels)==1 else 'multi'] += 1
            continue
        count['missing'] += 1
        sets = [floor_candidates(v,x,z) for v in volumes]
        if not all(sets):
            count['unresolved'] += 1
        elif any(len(s)>1 for s in sets):
            count['multiple_boundaries'] += 1
        else:
            heights = [s[0] for s in sets]
            count['one_candidate' if max(heights)-min(heights)<=2 else 'disagree'] += 1
    return dict(count)


def trace_pixels(path, region):
    """仅在内存按同区、有效定位、坐标去重，导出计数。"""
    samples = set()
    with path.open(encoding='utf-8-sig') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get('region') != region or not (row.get('located') or row.get('located_fix')):
                continue
            x,z = row.get('x'),row.get('y')
            if x is not None and z is not None and 0<=x<8192 and 0<=z<8192:
                samples.add((x,z))
    return samples


def audit(folder,root,trace=None):
    result = {}
    for region in PACKS:
        volumes,versions = load(region,root)
        path = folder/(region+'.npz')
        mesh = Surface(path)
        with np.load(path,allow_pickle=False) as data:
            check(mesh.region==region and mesh.version==VERSION and
                  data['source_sha256'].tolist()==[h for _,h in FILES[region]],'版本或来源错误')
        result[region] = dict(versions=versions,
            volumes=[dict(metres=v.scale, nodes=v.verify_nodes(), edges=len(v.edges),
                          chunks=len(v.chunks), source_sha256=h) for v,(_,h) in zip(volumes,PACKS[region])],
            sites=[inspect_site(k,mesh,volumes) for k,site in SITES.items() if site[0]==region])
        if trace:
            result[region]['trace_counts'] = coverage(mesh,volumes,trace_pixels(trace,region))
    return result



