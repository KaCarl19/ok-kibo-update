"""只读解析旧航线及手绘分笔，按原生体素做空间预检。输出不可交给游戏执行。"""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

from .corridor import Surface, load, guarded, check, PACKS, VERSION


def strokes(route, mesh, spacing, with_anchors=False):
    check(route['region']==mesh.region and spacing>0 and math.isfinite(spacing),'区域或采样间隔错误')
    current=[]
    anchors=[]
    for w in route['waypoints']:
        check(type(w.get('stroke_start',False)) is bool,'笔画标志错误')
        xy=mesh.world(w['x'],w['y'])
        if w.get('stroke_start') and current:
            yield (current,anchors) if with_anchors else current
            current=[]
            anchors=[]
        if not current:
            current.append(xy)
            anchors.append(0)
            continue
        a=current[-1]
        n=max(1,math.ceil(math.dist(a,xy)/spacing))
        for i in range(1,n+1):
            current.append(tuple(u+(v-u)*i/n for u,v in zip(a,xy)))
        anchors.append(len(current)-1)
    if current:
        yield (current,anchors) if with_anchors else current


def nearest(intervals, value):
    return min((min(max(value,lo),hi) for lo,hi in intervals), key=lambda y:abs(y-value))


def propagate(points, allowed, slope, targets, start_y=None):
    """对每段同一连通开区传播可达区间。只在两段真实相交时允许换区。"""
    check(len(allowed)==len(points)-1 and len(targets)==len(points) and points,'航段不匹配')
    check(math.isfinite(slope) and slope>=0, '坡度错误')
    if not allowed:
        return None,'笔画仅一个点',0
    reachable=[[(start_y,start_y)] if start_y is not None else allowed[0]]
    transitions=[]
    for i,windows in enumerate(allowed):
        if windows is None:
            return None,'地图未覆盖',i
        if not windows:
            return None,'无共同开放高度',i
        limit=math.dist(points[i],points[i+1])*slope
        edges=[]
        for lo,hi in windows:
            for a,b in reachable[-1]:
                left,right=max(a,lo),min(b,hi)
                if left<=right:
                    edges.append((left,right,max(lo,left-limit),min(hi,right+limit)))
        if not edges:
            return None,'无法连续衔接',i
        transitions.append((limit,edges))
        merged=[]
        for a,b in sorted((e[2],e[3]) for e in edges):
            if merged and a<=merged[-1][1]:
                merged[-1]=(merged[-1][0],max(merged[-1][1],b))
            else:
                merged.append((a,b))
        reachable.append(merged)
    path=[nearest(reachable[-1],targets[-1])]
    for i in reversed(range(len(transitions))):
        step,edges=transitions[i]
        y=path[-1]
        candidates=[(max(a,y-step-1e-9),min(b,y+step+1e-9))
                    for a,b,l,h in edges if l-1e-9<=y<=h+1e-9]
        path.append(nearest(candidates,targets[i]))
    path.reverse()
    for i,windows in enumerate(allowed):
        lo,hi=sorted(path[i:i+2])
        check(any(l-1e-7<=lo<=hi<=h+1e-7 for l,h in windows),'回溯穿过障碍')
        check(hi-lo<=math.dist(points[i],points[i+1])*slope+1e-7,'回溯坡度错误')
    return path,'仅静态候选',None


def stroke_profile(points,mesh,volumes, radius, margin, slope, offset, start_y=None):
    check(all(math.isfinite(v) and v>0 for v in (radius,margin,offset)), '走廊余量错误')
    check(start_y is None or math.isfinite(start_y),'初始高度无效')
    levels=[mesh.levels(*p) for p in points]
    if not any(len(s)==1 for s in levels) and start_y is None:
        return dict(status='无参考层',anchored=False,points=len(points))
    ref=start_y if start_y is not None else next(s[0]+offset for s in levels if len(s)==1)
    targets=[]
    for q in levels:
        if len(q)==1:
            ref=q[0]+offset
        targets.append(ref)
    intervals=[]
    for a,b in zip(points,points[1:]):
        result=guarded(mesh,volumes,a,b,radius)
        intervals.append(None if result is None else [(l+margin,h-margin) for l,h in result if h-l>2*margin])
    path,status,failed=propagate(points,intervals,slope,targets,start_y)
    out=dict(status=status,anchored=start_y is not None,points=len(points),
             multi=sum(len(s)>1 for s in levels),no_surface=sum(not s for s in levels),
             failed_edge=failed,uncovered_edges=intervals.count(None),blocked_edges=intervals.count([]))
    if path is not None:
        out['profile_xyz']=[(float(x),float(y),float(z)) for (x,z),y in zip(points,path)]
    return out


def detour(points, anchors, report, mesh, volumes, args, start_y):
    """只替换一对原始锚点之间的插值，原始失败记录和锚点始终保留。"""
    idx=report['failed_edge']
    start=max(k for k in anchors if k<=idx)
    end=min(k for k in anchors if k>idx)
    a,b=points[start],points[end]
    length=math.dist(a,b)
    if length<1e-6:
        return dict(status='重合航点')
    for endpoint in (a,b):
        span=guarded(mesh,volumes,endpoint,endpoint,args.radius)
        if not any(h-l>2*args.margin for l,h in span or []):
            return dict(status='原航点无共同高度，拒绝移动')
    nx,nz=(a[1]-b[1])/length,(b[0]-a[0])/length
    for gap in (4,8,12,16,20,24,32):
        for shift in (gap,-gap):
            path=[a]
            for frac in (.25,.75,1.):
                dest=b if frac==1 else (a[0]+(b[0]-a[0])*frac+nx*shift,
                                         a[1]+(b[1]-a[1])*frac+nz*shift)
                source=path[-1]
                n=max(1,math.ceil(math.dist(dest,source)/args.spacing))
                for i in range(1,n):
                    path.append(tuple(u+(v-u)*i/n for u,v in zip(source,dest)))
                path.append(dest)
            candidate=points[:start]+path+points[end+1:]
            result=stroke_profile(candidate,mesh,volumes,args.radius,args.margin,args.slope,args.offset,start_y)
            if 'profile_xyz' in result:
                return dict(**result,offset_m=shift,between_anchors=[anchors.index(start),anchors.index(end)])
    return dict(status='局部绕行无解')


def verified_mesh(folder,region):
    filename=region+'.npz'
    meta=json.loads((folder/'manifest.json').read_text(encoding='utf8'))
    rows=[row for row in meta if row['region']==region and row['version']==VERSION]
    check(len(rows)==1 and hashlib.sha256((folder/filename).read_bytes()).hexdigest()
          ==rows[0]['file_sha256'][filename],'本地网格版本或文件摘要不符')
    mesh=Surface(folder/filename)
    check(mesh.region==region and mesh.version==VERSION,'本地网格不符')
    return mesh



