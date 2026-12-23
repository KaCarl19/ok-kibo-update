"""由原生面和体素构造保守的上方飞行候选图。只做规划，不替代现场定位和控高。"""
from collections import defaultdict, Counter
from heapq import heappush, heappop
from math import dist, hypot, inf, floor, ceil
from pathlib import Path
import json
import sys
import cv2
import numpy as np

from .apc_local import load
from .apc_tour import improve
from .apc_flight import Flight, Hold, Terrain
from .space_cache import cached

SIDE = 8
ERROR = Flight.max_error
LOW = Flight.clearance
HIGH = Flight.limit
POLICY = '仅供离线复核。未证实传送可用、速度、扫描触发和动态障碍。禁止直接执行。'


def free_top(volume):
    """每个 8 米方格由原始整空块合并。混合块不许当空，两个精度独立取交。"""
    out = {}
    n = volume.side//4
    factor = n//8
    unit = volume.scale*4
    assert factor in (1,2) and volume.ny%4==0
    for (x,z),(full,*_) in volume.chunks.items():
        blank = np.unpackbits(full.view('u1'),bitorder='little').reshape(-1,8,factor,8,factor)
        solid = ~blank.all(axis=(2,4))
        stop = np.where(solid.any(axis=0), len(solid)-np.argmax(solid[::-1],axis=0),0)
        lower = volume.base + stop*unit
        for j,i in zip(*np.nonzero(stop<len(solid))):
            a,b = x*8+int(i),z*8+int(j)
            if (a*8>=volume.bounds[0] and (a+1)*8<=volume.bounds[3]
                    and b*8>=volume.bounds[2] and (b+1)*8<=volume.bounds[5]):
                out[a,b] = float(lower[j,i])
    return out


def face_envelope(mesh):
    """取所有包围盒与网格相交的三角面的上下界。放宽覆盖区域只会收紧允许高度。"""
    tris = mesh.vertices[mesh.triangles]
    low,high = tris.min(axis=1),tris.max(axis=1)
    left,bottom = np.floor((low[:,[0,2]]-.002)/SIDE).astype(int).T
    right,top = np.floor((high[:,[0,2]]+.002)/SIDE).astype(int).T
    x0,z0 = left.min(),bottom.min()
    w,h = right.max()-x0+1,top.max()-z0+1
    counts=(right-left+1)*(top-bottom+1)
    if counts.max()>4096 or counts.sum()>20_000_000:
        raise ValueError('网格范围异常')
    seq = np.repeat(np.arange(len(tris)),counts)
    delta = np.arange(len(seq))-np.repeat(np.cumsum(counts)-counts,counts)
    div = (right-left+1)[seq]
    idx = (bottom[seq]-z0+delta//div)*w+left[seq]-x0+delta%div
    lo,hi = np.full(w*h,inf),np.full(w*h,-inf)
    np.minimum.at(lo,idx,low[seq,1])
    np.maximum.at(hi,idx,high[seq,1])
    return {(int(x0+k%w),int(z0+k//w)):(float(lo[k]),float(hi[k]))
            for k in np.flatnonzero(np.isfinite(lo))}


def world(node):
    return (node[0]*SIDE+4.,node[1]*SIDE+4.)


def pixel(mesh, position):
    cx,cz,side=map(float,mesh.map_params)
    return (4096+(position[0]-cx)*8192/side,4096-(position[1]-cz)*8192/side)


def allowed_area(terrain,catalog):
    from src.kibo.boundary import signed_distance
    from src.kibo.no_go import zones
    r,scale=terrain.region,terrain.scale
    borders = zones(r,scale)
    events = [(p.x,p.y,85) for p in catalog.points
              if p.region==r and p.category in ('地区首领','boss')]
    from src.kibo.sweep_store import region_index
    events.extend((p.x,p.y,85) for p in region_index(catalog,r).points if p.category=='地区首领')
    if not events or not borders:
        raise ValueError('缺少场景限制')
    def allowed(p):
        d=signed_distance(r,*p)
        if d is None or d*scale<36 or not all(0<=k<8192 for k in p):
            return False
        if any(cv2.pointPolygonTest(z.contour,p,True)>=-z.radius-6/scale for z in borders):
            return False
        return not any(hypot(p[0]-x,p[1]-y)*scale<radius+6 for x,y,radius in events)
    return allowed


def nodes(terrain,volumes,catalog):
    faces = face_envelope(terrain.mesh)
    barriers = [free_top(v) for v in volumes]
    roof = min(v.bounds[4] for v in volumes)
    allowed=allowed_area(terrain,catalog)
    result={}
    for key,(bottom,top) in faces.items():
        lo=max(top+LOW,max(m.get(key,inf) for m in barriers)+1.)+ERROR
        hi=min(bottom+HIGH,roof-1.)-ERROR
        if hi-lo<1 or not allowed(pixel(terrain.mesh,world(key))):
            continue
        result[key]=(lo,hi)
    return result


def intersect(ranges):
    lo=max(r[0] for r in ranges)
    hi=min(r[1] for r in ranges)
    return (lo,hi) if lo<=hi else None


def edges(cells, caution=()):
    graph={c:[] for c in cells}
    for a in cells:
        x,z=a
        for dx,dz in ((1,0),(0,1),(1,1),(1,-1)):
            b=(x+dx,z+dz)
            span=[a,b]
            if dx and dz:
                span.extend([(x+dx,z),(x,z+dz)])
            if not all(k in cells for k in span):
                continue
            joint=intersect([cells[k] for k in span])
            if joint:
                cost=hypot(dx,dz)*SIDE/9.+abs(sum(cells[b])-sum(cells[a]))/16.
                if a in caution or b in caution:
                    cost += 1.8
                graph[a].append((b,cost,joint))
                graph[b].append((a,cost,joint))
    return graph


def components(graph):
    labels={}
    for root in graph:
        if root in labels:
            continue
        stack=[root]
        labels[root]=root
        while stack:
            for b,_,_ in graph[stack.pop()]:
                if b not in labels:
                    stack.append(b)
                    labels[b]=root
    return labels


def cover_sets(mesh,cells,points,levels):
    """半径 82 米。目标所有候选层须同时覆盖，留 5 米平面及地表误差。"""
    out=defaultdict(set)
    for sid,p in points.items():
        ys=levels[sid]
        if not ys:
            continue
        x,z=p
        for i in range(floor(x/SIDE)-10,floor(x/SIDE)+11):
            for j in range(floor(z/SIDE)-10,floor(z/SIDE)+11):
                c=i,j
                if c not in cells:
                    continue
                lo,hi=cells[c]
                err=max(abs(hi-min(ys)),abs(lo-max(ys)))+ERROR+4.
                if hypot(dist(world(c),p)+5,err)<=82:
                    out[c].add(sid)
    return out


def assign(cells,targets):
    """对给定连通区做集合覆盖。每次选尚未覆盖目标最多的位置，保留同坐标不同编号。"""
    by_id=defaultdict(list)
    left={k:set(ids) for k,ids in targets.items() if k in cells and ids}
    for k,ids in left.items():
        for uid in ids:
            by_id[uid].append(k)
    heap=[]
    for k,ids in left.items():
        heappush(heap,(-len(ids),k))
    chosen={}
    while heap:
        v,k=heappop(heap)
        if not left[k]:
            continue
        if -v!=len(left[k]):
            heappush(heap,(-len(left[k]),k))
            continue
        chosen[k]=sorted(left[k])
        for uid in chosen[k]:
            for node in by_id[uid]:
                left[node].discard(uid)
    return chosen


def shortest(graph,origin,goals):
    queue=[(0.,origin)]
    costs={origin:0.}
    parent={}
    while queue:
        cost,node=heappop(queue)
        if cost!=costs[node]:
            continue
        if node in goals:
            path=[node]
            while path[-1]!=origin:
                path.append(parent[path[-1]])
            return path[::-1]
        for other,seconds,_ in graph[node]:
            g=seconds+cost
            if g<costs.get(other,inf):
                parent[other]=node
                costs[other]=g
                heappush(queue,(g,other))
    raise ValueError('扫描位不在同一可达区域')


def smooth(graph,path):
    """合并能保持同一世界高度的连续区间。高度变化只允许在共有格内悬停。"""
    spans=[]
    for a,b in zip(path,path[1:]):
        joint=next(s for k,_,s in graph[a] if k==b)
        if spans and (common:=intersect([spans[-1][2],joint])):
            spans[-1][1]+=1
            spans[-1][2]=common
        else:
            i=spans[-1][1] if spans else 0
            spans.append([i,i+1,joint])
    ranges=[]
    for a,b,(low,high) in spans:
        y=min(high,max(low,ranges[-1][2])) if ranges else (low+high)/2
        ranges.append((a,b,y))
    return ranges


def connect(graph,chosen,start):
    path=[start]
    remaining=set(chosen)-{start}
    while remaining:
        segment=shortest(graph,path[-1],remaining)
        path.extend(segment[1:])
        remaining.difference_update(segment)
    schedule=smooth(graph,path)
    return path,schedule


def entry_windows(terrain, station, node, span):
    """从指定地面垂直升空，再平移至第一格。到达首格后才允许衔接巡航高度。"""
    origin = (station.x, station.y)
    target = pixel(terrain.mesh, world(node))
    if dist(origin,target)*terrain.scale > Terrain.max_segment:
        return []
    try:
        profile = terrain.profile(origin, target)
    except Hold:
        return []
    choices = []
    for floor, roof in profile.vertical:
        if floor > profile.start+2. or roof <= profile.start:
            continue
        for bottom, top in profile.bands:
            lo = max(span[0], profile.peak+LOW+ERROR, max(floor,bottom)+ERROR+2.)
            hi = min(span[1], profile.valley+HIGH-ERROR, min(roof,top)-ERROR-2.)
            if hi-lo >= 3.:
                choices.append((lo+1.5,hi-1.5))
    return choices


def entrance(terrain, station, node, span):
    return min((lo for lo,hi in entry_windows(terrain,station,node,span)),default=None)


def entry_cells(terrain, station, cells, caution):
    position = terrain.mesh.world(station.x, station.y)
    east, north = (floor(value/SIDE) for value in position)
    radius = ceil(Terrain.max_segment/SIDE)
    keys = ((column, row) for column in range(east-radius, east+radius+1)
            for row in range(north-radius, north+radius+1))
    return sorted((dist(world(key), position), key) for key in keys
                  if key in cells and key not in caution and dist(world(key), position) <= Terrain.max_segment)


def entrances(terrain, catalog, cells, groups, caution):
    entries = defaultdict(dict)
    for p in catalog.points:
        if p.region!=terrain.region or p.category!='transfer' or p.sub=='sceneBorderTransfer':
            continue
        tried = set()
        for gap,node in entry_cells(terrain, p, cells, caution):
            component = groups[node]
            if component in tried:
                continue
            y = entrance(terrain, p, node, cells[node])
            if y is None:
                continue
            tried.add(component)
            option = (gap,p.sid,y)
            if node not in entries[component] or gap < entries[component][node][0]:
                entries[component][node] = option
    return entries


def starter(terrain, graph, path, spans, picks, targets, caution, station, height, score):
    """在首个扫描位之前寻找可保持接入高度的连续短线。只重分配本区域已有的目标。"""
    from .apc_batch import evaluate, SCENARIOS
    from collections import deque
    ids={uid for batch in picks.values() for uid in batch}
    first=next(i for i,p in enumerate(path) if p in picks)
    def passed(route,intervals,visits):
        trial=dict(entry=dict(y=height),route=route,spans=intervals,
                   visits=[dict(node=node) for node in visits])
        return len(evaluate(terrain,station,trial)[0])==len(SCENARIOS)
    if first==0 or passed(path,spans,picks):
        return path,spans,picks
    queue=deque([[path[0]]])
    seen={path[0]}
    choices=[]
    # 搜索范围只用于挑选实测起步段，不允许把范围外的网格推断成可通行。
    while queue and len(seen)<=160 and len(choices)<8:
        trail=queue.popleft()
        node=trail[-1]
        batch=ids.intersection(targets.get(node,()))
        if len(trail)>=3 and batch and node not in caution:
            initial=[(0,len(trail)-1,height)]
            if passed(trail,initial,[node]):
                new_picks={k:[uid for uid in v if uid not in batch] for k,v in picks.items()}
                new_picks={k:v for k,v in new_picks.items() if v}
                new_picks[node]=sorted(batch)
                join_at=next((i for i,p in enumerate(path) if p in new_picks and p!=node),None)
                route=trail.copy()
                plan=initial.copy()
                if join_at is not None:
                    rest=shortest(graph,node,{path[join_at]})+path[join_at+1:]
                    offset=len(route)-1
                    route.extend(rest[1:])
                    plan.extend((lo+offset,hi+offset,y) for lo,hi,y in smooth(graph,rest))
                if (set(new_picks)<=set(route) and passed(route,plan,new_picks)):
                    choices.append((route,plan,new_picks))
        if len(trail)>=10 or node in picks:
            continue
        for q,_,(lo,hi) in sorted(graph[node],key=lambda e:(e[1],e[0])):
            if q in seen or q in caution or not lo<=height<=hi:
                continue
            try:
                terrain.profile(pixel(terrain.mesh,world(node)),pixel(terrain.mesh,world(q)))
            except Hold:
                continue
            seen.add(q)
            queue.append(trail+[q])
    if not choices:
        return path,spans,picks
    return min(choices,key=lambda c:(score(c[:2]),len(c[2])))


def caution_cells(terrain,catalog):
    caution=set()
    for p in catalog.points:
        if p.category not in ('exploreChallenge','kiboDuel') or p.region!=terrain.region:
            continue
        x,z=terrain.mesh.world(p.x,p.y)
        for i in range(floor(x/8)-6,floor(x/8)+7):
            for j in range(floor(z/8)-6,floor(z/8)+7):
                if dist(world((i,j)),(x,z))<=46:
                    caution.add((i,j))
    return caution


def solve(terrain,volumes,catalog, *, optimize=True, target_levels=None,
          corridor_edges=()):
    """Plan read-only legs, optionally using validated target heights.

    ``target_levels`` and ``corridor_edges`` are explicit diagnostic inputs.
    The default keeps the original mesh-only behavior.  Corridor edges must
    have already been revalidated against the current terrain profile.  Neither
    mapping changes terrain cells, entry windows, or execution permissions.
    """
    cells=nodes(terrain,volumes,catalog)
    caution=caution_cells(terrain,catalog)
    graph=edges(cells,caution)
    for item in corridor_edges or ():
        try:
            a,b,joint=item
            if a not in graph or b not in graph or a == b:
                continue
            if (not isinstance(joint,(tuple,list)) or len(joint)!=2
                    or not all(isinstance(v,(int,float)) and np.isfinite(v) for v in joint)
                    or joint[1]-joint[0] < 3.):
                continue
            distance=dist(world(a),world(b))*terrain.scale
            if not np.isfinite(distance) or distance > Terrain.max_segment+1e-4:
                continue
            cost=distance/9.+abs(sum(cells[b])-sum(cells[a]))/16.
            if a in caution or b in caution:
                cost += 1.8
            graph[a].append((b,cost,(float(joint[0]),float(joint[1]))))
            graph[b].append((a,cost,(float(joint[0]),float(joint[1]))))
        except (TypeError,ValueError,IndexError):
            continue
    groups=components(graph)
    sizes=Counter(groups.values())
    region=terrain.region
    pts={p.sid:terrain.mesh.world(p.x,p.y) for p in catalog.points
         if p.category=='kiboHabitat' and p.region==region}
    overrides = target_levels if isinstance(target_levels, dict) else {}
    layers={uid:tuple(overrides.get(uid, terrain.mesh.levels(*p))) for uid,p in pts.items()}
    targets=cover_sets(terrain.mesh,cells,pts,layers)
    entrants=entrances(terrain,catalog,cells,groups,caution)
    candidates={uid for ids in targets.values() for uid in ids}
    covered=set()
    def score(candidate):
        route,spans=candidate
        horizontal=sum(dist(world(a),world(b)) for a,b in zip(route,route[1:]))/9
        vertical=sum(abs(a[2]-b[2]) for a,b in zip(spans,spans[1:]))/8
        access=entrants[groups[route[0]]][route[0]][0]/9
        return access+horizontal+vertical+sum(1.8 for a in route if a in caution)
    stations={p.sid:(p.x,p.y) for p in catalog.points if p.category=="transfer"
              and p.region==region and p.sub!="sceneBorderTransfer"}
    legs=[]
    for component in sorted(entrants,key=lambda k:(-sizes[k],k)):
        allowed={k for k,c in groups.items() if c==component}
        picks=assign(allowed,{k:ids-covered for k,ids in targets.items() if k in allowed})
        if not picks:
            continue
        options=[connect(graph,picks,start) for start in sorted(entrants[component])]
        path,spans=min(options,key=score)
        if optimize and len(picks)>=3:
            path,spans=improve(graph,path,picks,smooth,score,caution)
        if not spans:
            spans=[(0,0,sum(cells[path[0]])/2)]
        gap,station,entry_y=entrants[component][path[0]]
        if optimize:
            planned={uid for batch in picks.values() for uid in batch}
            path,spans,picks=starter(terrain,graph,path,spans,picks,targets,caution,
                                     stations[station],entry_y,score)
            if planned!={uid for batch in picks.values() for uid in batch}:
                raise ValueError('首站改序改变目标清单')
        if not set(picks)<=set(path):
            raise ValueError('航线缺少候选扫描点')
        for ids in picks.values():
            if covered.intersection(ids):
                raise ValueError('目标重复分配')
            covered.update(ids)
        legs.append(dict(route=path,spans=spans,entrances=len(options),
                         entry=dict(station=station,y=entry_y),
                         visits=[dict(node=k,ids=ids) for k,ids in picks.items()],
                         duration_model_s=round(score((path,spans)),2),
                         caution_cells=sum(p in caution for p in path)))
    print(region,'总数',len(pts),'可通行格',len(cells),'入口候选连通区',len(legs),
          '各区有扫描位',len(candidates),'连线候选',len(covered),
          '扫描位数',sum(len(g['visits']) for g in legs),
          '比较入口',sum(g['entrances'] for g in legs),'航迹格',sum(len(g['route']) for g in legs),
          '恒高段',sum(len(g['spans']) for g in legs),flush=True)
    return dict(region=region,legs=legs,missing=sorted(set(pts)-covered),
                isolated=sorted(candidates-covered),
                no_ground=sorted(k for k,heights in layers.items() if not heights))


def main(folder):
    from src.kibo import susu
    from .apc_verify import preflight, ensure
    catalog=susu.load()
    path=folder/'apc-network.json'
    original=path.read_bytes() if path.exists() else None
    previous=json.loads(original) if original is not None else {}
    if original is not None:
        ensure(previous.get('version')=='2868078' and previous.get('executable') is False
               and all(r in previous for r in ('xysg','fls')), '旧缓存不兼容，已保留')
    result={'executable':False,'description':POLICY,'version':'2868078'}
    for r in ('xysg','fls'):
        t=load(folder,r,catalog)
        volumes=cached(folder,r)
        result[r]=solve(t,volumes,catalog)
        summary=preflight(t,volumes,catalog,result[r],previous.get(r))
        print(r, "首站模拟通过",summary['simulations'],"组，未实飞",flush=True)
    encoded=json.dumps(result,allow_nan=False,ensure_ascii=False).encode("utf8")
    if encoded==original:
        return
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=folder,prefix="apc-",suffix=".pending",delete=False) as f:
        temp=Path(f.name)
        f.write(encoded)
    try:
        ensure((path.read_bytes() if path.exists() else None)==original,"计划已被更新，停止覆盖")
        if original is not None:
            from hashlib import sha256
            archive=folder/("apc-previous-"+sha256(original).hexdigest()[:16]+".json")
            if not archive.exists():
                with archive.open("xb") as output:
                    output.write(original)
            ensure(archive.read_bytes()==original,"旧计划备份校验失败")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)



