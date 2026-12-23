"""独立复核每条轨迹的扫掠空间、换高处、扫描范围和点位清单。"""
from collections import Counter
from math import dist, isfinite, hypot
from pathlib import Path
import json
import sys

from .apc_network import nodes, world, ERROR, entrance
from .apc_local import load, cached


def ensure(test, why):
    if not test:
        raise ValueError(why)


def check_path(cells, leg):
    path = [tuple(p) for p in leg['route']]
    spans = leg['spans']
    ensure(path and spans and all(p in cells for p in path),'路径不在允许区域')
    high, low = {},{}
    last=0
    for start,end,y in spans:
        ensure(type(start) is int and type(end) is int and isfinite(y)
               and start==last and start<=end<len(path) and (start<end or len(path)==len(spans)==1),
               '航段分界不连续')
        for i in range(start,end+1):
            p=path[i]
            affected=[p]
            if i>start:
                q=path[i-1]
                dx,dz=abs(p[0]-q[0]),abs(p[1]-q[1])
                ensure(max(dx,dz)==1,'路径跳跃')
                if dx and dz:
                    affected.extend(((p[0],q[1]),(q[0],p[1])))
            for c in affected:
                ensure(c in cells and cells[c][0]<=y<=cells[c][1],'切角、障碍或净空超限')
            high[p]=max(high.get(p,y),y)
            low[p]=min(low.get(p,y),y)
        last=end
    ensure(last==len(path)-1,'高度计划缺失')
    return path, {p:(low[p],high[p]) for p in low}


def verify(terrain,volumes,catalog,report):
    region=terrain.region
    ensure(region==report['region'],'地图不匹配')
    cells=nodes(terrain,volumes,catalog)
    pts={p.sid:terrain.mesh.world(p.x,p.y) for p in catalog.points
         if p.region==region and p.category=='kiboHabitat'}
    seen=set()
    status=Counter()
    stations={p.sid:p for p in catalog.points
              if p.region==region and p.category=='transfer' and p.sub!='sceneBorderTransfer'}
    for leg in report['legs']:
        path,bounds=check_path(cells,leg)
        entry = leg.get("entry", {})
        station = stations.get(entry.get("station"))
        ensure(station is not None, '传送入口缺失或地图错误')
        y = entrance(terrain, station, path[0], cells[path[0]])
        ensure(y is not None and entry.get("y")==y, '入口不连通或接入高度不符')
        for cell in path:
            hits=terrain.mesh.hits(*world(cell))
            key=('gap' if not hits else 'layers' if len({h for h,_ in hits})>1
                 else 'water' if any(tag==1 for _,tag in hits) else 'dry')
            status[key]+=1
        for visit in leg['visits']:
            p=tuple(visit['node'])
            ensure(p in bounds and visit['ids'],'扫描位缺失')
            for uid in visit['ids']:
                ensure(uid in pts and uid not in seen,'未知或重复目标')
                seen.add(uid)
                heights=terrain.mesh.levels(*pts[uid])
                ensure(heights,'群落位置缺面')
                for h in heights:
                    for y in bounds[p]:
                        ensure(hypot(dist(world(p),pts[uid])+5,abs(h-y)+ERROR+4.)<=82.,
                               '有一层超出扫描半径')
    missing=report['missing']
    ensure(len(missing)==len(set(missing)) and set(missing)==set(pts)-seen,'目标清单不守恒')
    return dict(total=len(pts),planned=len(seen),missing=len(missing),**status)


def preflight(terrain,volumes,catalog,report,previous=None):
    """缓存发布前对可达图、目标清单及连续飞行模型交叉复核。"""
    from .apc_batch import evaluate, SCENARIOS
    result=verify(terrain,volumes,catalog,report)
    legs=report["legs"]
    ensure(legs,"没有接入段")
    if previous is not None:
        def ids(plan):
            return {k for leg in plan["legs"] for v in leg["visits"] for k in v["ids"]}
        ensure(previous["region"]==report["region"] and ids(previous)==ids(report)
               and set(previous["missing"])==set(report["missing"]),"本次优化改变目标，保留原计划")
    gates={p.sid:(p.x,p.y) for p in catalog.points if p.region==terrain.region
           and p.category=="transfer" and p.sub!="sceneBorderTransfer"}
    tested=0
    for leg in legs:
        answers,failures=evaluate(terrain,gates[leg["entry"]["station"]],leg)
        ensure(len(answers)==len(SCENARIOS) and not failures,"首站连续模拟未通过，保留原计划")
        tested+=len(answers)
    return dict(result,simulations=tested)



