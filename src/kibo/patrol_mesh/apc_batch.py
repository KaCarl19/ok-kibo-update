"""逐条检验从传送点到扫描位的连续高度交接。全部使用合成速度，不接触账号。"""
import json
from collections import Counter
from math import dist
from pathlib import Path
import sys

from .apc_flight import Flight, Fix, Rate, Calibration, Hold, require
from .apc_local import load, cached, VERSION
from .apc_network import world, pixel
from .apc_entry import vertical_issue
from .apc_verify import verify


def model(scale):
    # 仅用来暴露对不同速度的敏感性，不认为 PC 实际坐骑上下行倍率相同。
    return Calibration("模拟",Rate(8.*scale,.18,.5,.06),Rate(8.*scale,.42,.5,.06),9.*scale)


def follow(flight, goal, height, delay, *, check_motion=None):
    require(flight.simulation is True and not flight.cal.verified, "仅允许未标定的离线模型")
    require(0 <= delay <= flight.overrun, "延迟不在试验范围")
    for _ in range(32):
        order = flight.decide(goal,planned_y=height)
        pos = flight.last.xy
        if order.action == "arrived":
            require(dist(pos,goal)*flight.terrain.scale<=2. and
                    abs(flight.y-height)+flight.error <= Flight.max_error,"交接误差超限")
            return
        held = order.seconds+delay
        if order.action == "forward":
            ratio = held*flight.cal.forward/(dist(pos,goal)*flight.terrain.scale)
            pos = tuple(a+(b-a)*ratio for a,b in zip(pos,goal))
            if check_motion is not None:
                check_motion(flight.last.xy, pos)
        fix = Fix(flight.terrain.region,pos,flight.last.time+held+.1,flight.terrain.scale)
        flight.observe(fix,flight.cal.mount,order.action,held)
    raise Hold("指令未收敛")


def traverse(t, origin, leg, scale=1., delay=0., *, stopped=lambda: False, approach=None,
             check_motion=None, check_finish=None):
    # 一次传送只建立一次模拟地面锚点。航段切换也不允许重置。
    cal=model(scale)
    flight=Flight(t,cal,simulation=True)
    issue=vertical_issue(t,[origin])
    require(issue is None,issue)
    flight.land(Fix(t.region,origin,0.,t.scale),cal.mount,grounded=True)
    route=list(map(tuple,leg["route"]))
    visits={tuple(v["node"]) for v in leg["visits"]}
    follow(flight,pixel(t.mesh,world(route[0])),leg["entry"]["y"],delay,check_motion=check_motion)
    last=0
    for start,end,y in leg["spans"]:
        require(start==last and start<=end<len(route),"高度段断开")
        for i in range(start,end+1):
            require(not stopped(), "已停止")
            follow(flight,pixel(t.mesh,world(route[i])),y,delay,check_motion=check_motion)
            if route[i] in visits:
                visits.remove(route[i])
                yield i,flight.last.time,flight.error
        last=end
    require(last==len(route)-1 and not visits,"路线或扫描位未走完")
    if approach is not None:
        require(not stopped(), "已停止")
        follow(flight, approach, leg["spans"][-1][2], delay, check_motion=check_motion)
    if check_finish is not None:
        check_finish(flight.last.xy, flight.y)


def trial(t, origin, leg, scale=1., delay=0.):
    reached=next(traverse(t,origin,leg,scale,delay),None)
    require(reached is not None,"未到首个扫描位")
    return reached


def continuity(t, origin, leg):
    outcomes=Counter()
    for scale,delay in SCENARIOS:
        reached=0
        try:
            for _ in traverse(t,origin,leg,scale,delay):
                reached+=1
            result="完整模拟通过"
        except Hold as exc:
            result=str(exc)
        outcomes[reached,result]+=1
    return outcomes


SCENARIOS=((1.,0.),(.85,0.),(1.15,0.),(1.,.05),(1.,.10))


def evaluate(t,origin,leg):
    passed=[]
    rejected=Counter()
    for scale,delay in SCENARIOS:
        try:
            passed.append(trial(t,origin,leg,scale,delay))
        except Hold as exc:
            rejected[str(exc)]+=1
    return passed,rejected


def check(folder):
    from src.kibo import susu
    data=json.loads((folder/"apc-network.json").read_bytes())
    require(data.get("executable") is False and data.get("version")==VERSION,"只允许同版离线候选")
    catalog=susu.load()
    for region in ("xysg","fls"):
        t=load(folder,region,catalog)
        verify(t,cached(folder,region),catalog,data[region])
        gates={p.sid:(p.x,p.y) for p in catalog.points if p.region==region
               and p.category=="transfer" and p.sub!="sceneBorderTransfer"}
        for idx,leg in enumerate(data[region]["legs"],1):
            counts=continuity(t,gates[leg["entry"]["station"]],leg)
            for (reached,result),amount in sorted(counts.items()):
                print(region,idx,amount,"组合成模拟连续到达",reached,"/",len(leg["visits"]),
                      "个扫描位，",result,flush=True)



