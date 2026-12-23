"""从全部候选传送点找多站短线。只生成独立的本机复核数据，不接游戏控制器。"""
from collections import deque
from hashlib import sha256
from math import dist
from pathlib import Path
from tempfile import NamedTemporaryFile
import json
import sys

from .apc_network import nodes, edges, components, entrances, cover_sets, caution_cells, pixel, world
from .apc_batch import traverse, SCENARIOS
from .apc_local import cached, load, VERSION
from .apc_flight import Hold
from .apc_verify import verify, ensure

NAME="apc-short-tests.json"
EXTRA=((.85,.05),(.85,.10),(1.15,.05),(1.15,.10))


def visits(path, coverage, available):
    """只在能新增目标的位置停留。每个编号最多分配一次。"""
    claimed=set()
    result=[]
    for node in path[2:]:
        batch=available.intersection(coverage.get(node,()))-claimed
        if not batch or any(dist(world(node),world(v["node"]))<16. for v in result):
            continue
        claimed.update(batch)
        result.append(dict(node=node,ids=sorted(batch)))
    return result


def routes(terrain, graph, start, height, excluded, limit=250):
    queue=deque([[start]])
    visited={start}
    while queue and len(visited)<=limit:
        path=queue.popleft()
        yield path
        if len(path)>=21:
            continue
        p=path[-1]
        for q,_,(lo,hi) in sorted(graph[p],key=lambda link:(link[1],link[0])):
            if q in visited or q in excluded or not lo<=height<=hi:
                continue
            try:
                terrain.profile(pixel(terrain.mesh, world(p)),pixel(terrain.mesh, world(q)))
            except Hold:
                continue
            visited.add(q)
            queue.append(path+[q])


def simulate(t,xy,leg,scenarios=SCENARIOS):
    counts=len(leg["visits"])
    times=[]
    errors=[]
    for scale,lag in scenarios:
        # 将生成器全部消费到末尾，最后一次到达之后的异常同样判失败。
        states=list(traverse(t,xy,leg,scale,lag))
        ensure(len(states)==counts>=2 and states[-1][0]==len(leg["route"])-1,"短线未完整通过")
        times.append(states[-1][1])
        errors.extend(err for _,_,err in states)
    return dict(cases=len(times),max_seconds=round(max(times),2),max_error=round(max(errors),3))


def choose(t,graph,starts,gates,blocked,coverage,allowed_ids):
    options=[]
    for start,(gap,sid,y) in sorted(starts.items()):
        for path in routes(t,graph,start,y,blocked):
            stops=visits(path,coverage,allowed_ids)
            if len(stops)<2 or stops[-1]["node"]!=path[-1]:
                continue
            length=gap+sum(dist(world(a),world(b)) for a,b in zip(path,path[1:]))
            count=sum(len(v["ids"]) for v in stops)
            leg=dict(route=path,entry=dict(station=sid,y=y),visits=stops,spans=[(0,len(path)-1,y)])
            options.append(((-len(stops),-count,length,start,path[-1]),leg))
    for rank,leg in sorted(options,key=lambda x:x[0]):
        try:
            origin=gates[leg["entry"]["station"]]
            result=simulate(t,origin,leg)
        except Hold:
            continue
        # 交叉组合只对选定短线复验，禁止按复验成绩反复换样。
        try:
            extra=simulate(t,origin,leg,EXTRA)
        except Hold:
            return None
        leg.update(model=result,cross_check=extra,metres=round(rank[2],1))
        return leg
    return None


def build(t,volumes,catalog,plan):
    verify(t,volumes,catalog,plan)
    pts={p.sid:t.mesh.world(p.x,p.y) for p in catalog.points
         if p.category=="kiboHabitat" and p.region==t.region}
    gates={p.sid:(p.x,p.y) for p in catalog.points if p.region==t.region
           and p.category=="transfer" and p.sub!="sceneBorderTransfer"}
    cells=nodes(t,volumes,catalog)
    blocked=caution_cells(t,catalog)
    graph=edges(cells,blocked)
    groups=components(graph)
    starts=entrances(t,catalog,cells,groups,blocked)
    layers={uid:t.mesh.levels(*p) for uid,p in pts.items()}
    coverage=cover_sets(t.mesh,cells,pts,layers)
    legs=[]
    used=set()
    for index,old in enumerate(plan["legs"]):
        group=groups[tuple(old["route"][0])]
        available={uid for v in old["visits"] for uid in v["ids"]}
        leg=choose(t,graph,starts[group],gates,blocked,coverage,available)
        if leg is None:
            continue
        leg["area"]=index+1
        legs.append(leg)
        used.update(uid for v in leg["visits"] for uid in v["ids"])
    result=dict(region=t.region,legs=legs,missing=sorted(set(pts)-used))
    verify(t,volumes,catalog,result)
    return result


def checked(source,report,terrain,volumes,catalog):
    """旧计划、目标换代或模拟结果不一致均不得沿用复核结论。"""
    ensure(report.get("executable") is False and report.get("scanned")==0
           and report.get("version")==VERSION and report.get("source")==sha256(source).hexdigest(),
           "短线与主计划版本不匹配")
    plan=json.loads(source)
    ensure(plan["executable"] is False and plan["version"]==VERSION,"主计划用途错误")
    region=terrain.region
    current=plan[region]["legs"]
    subset=report[region]
    verify(terrain,volumes,catalog,subset)
    gates={p.sid:(p.x,p.y) for p in catalog.points if p.region==region and p.category=="transfer"
           and p.sub!="sceneBorderTransfer"}
    blocked=caution_cells(terrain,catalog)
    areas=set()
    for leg in subset["legs"]:
        index=leg["area"]
        ensure(type(index) is int and 1<=index<=len(current) and index not in areas,"短线区域错误")
        areas.add(index)
        points={uid for v in current[index-1]["visits"] for uid in v["ids"]}
        route=list(map(tuple,leg["route"]))
        ensure(len(set(route))==len(route) and not blocked.intersection(route),"短线重复或进入慎行区")
        stops=[]
        prev=1
        for visit in leg["visits"]:
            node=tuple(visit["node"])
            position=route.index(node)
            ensure(position>prev and set(visit["ids"])<=points,"扫描位顺序或目标错误")
            ensure(all(dist(world(node),world(p))>=16. for p in stops),"扫描位间距过小")
            stops.append(node)
            prev=position
        origin=gates[leg["entry"]["station"]]
        length=dist(terrain.mesh.world(*origin),world(route[0]))
        length+=sum(dist(world(a),world(b)) for a,b in zip(route,route[1:]))
        ensure(round(length,1)==leg["metres"],"短线长度不符")
        ensure(simulate(terrain,origin,leg)==leg["model"] and
               simulate(terrain,origin,leg,EXTRA)==leg["cross_check"],"重新模拟结果不一致")
    return subset["legs"]


def generate(folder):
    from src.kibo import susu
    source=folder/"apc-network.json"
    raw=source.read_bytes()
    plan=json.loads(raw)
    ensure(plan.get("executable") is False and plan.get("version")==VERSION,"主计划版本不符")
    report=dict(version=VERSION,executable=False,source=sha256(raw).hexdigest(),scanned=0)
    catalog=susu.load()
    for r in ("xysg","fls"):
        t=load(folder,r,catalog)
        data=build(t,cached(folder,r),catalog,plan[r])
        report[r]=data
        checked(raw,report,t,cached(folder,r),catalog)
        print(r,"可复核区域",len(data["legs"]),"/",len(plan[r]["legs"]),flush=True)
        for item in data["legs"]:
            print(item["area"],len(item["visits"]),"站",sum(len(v["ids"]) for v in item["visits"]),
                  "候选",item["metres"],"米",item["model"],item["cross_check"],flush=True)
    encoded=json.dumps(report,allow_nan=False,separators=(",",":")).encode()
    with NamedTemporaryFile(dir=folder,suffix=".pending",delete=False) as f:
        temp=Path(f.name)
        f.write(encoded)
    try:
        ensure(raw==source.read_bytes(),"主计划已改变")
        temp.replace(folder/NAME)
    finally:
        temp.unlink(missing_ok=True)



