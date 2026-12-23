"""三维空中通道。不能从格子高度反推角色已接触地面。"""
from math import ceil,dist,floor
from dataclasses import dataclass
from src.kibo.patrol_mesh.apc_flight import coordinate,finite,require,Flight


@dataclass(frozen=True)
class AirStep:
    point: tuple
    low: float
    high: float
    y: float
    source: int = 1


def footprint(a,b,side=8.,margin=2.):
    """在世界 XZ 平面按扩展方格裁剪，保留所有相交格，包含恰好接触的角。"""
    require(finite(*a,*b,side,margin) and 0<side<=32 and 0<=margin<=4
            and dist(a,b)<=31,"通道检查区间无效")
    ranges=[range(floor((min(x,y)-margin-1e-6)/side),floor((max(x,y)+margin+1e-6)/side)+1)
            for x,y in zip(a,b)]
    for i in ranges[0]:
        for j in ranges[1]:
            first,last=0.,1.
            for x,y,k in zip(a,b,(i,j)):
                bottom,top=k*side-margin,(k+1)*side+margin
                if abs(y-x)<1.e-9:
                    if not bottom-1.e-6<=x<=top+1.e-6:
                        last=-1.
                        break
                else:
                    t,u=sorted(((bottom-x)/(y-x),(top-x)/(y-x)))
                    first=max(first,t)
                    last=min(last,u)
            if first<=last+1.e-8:
                yield i,j


def projected(mesh, position):
    result = tuple(map(float, mesh.world(*position)))
    require(len(result) == 2 and finite(*result), "网格投影无效")
    return result


def crosses_caution(terrain, blocked, origin, destination):
    start = projected(terrain.mesh, origin)
    end = projected(terrain.mesh, destination)
    distance = dist(start, end)
    require(finite(distance) and distance <= 250., "避让检查区间无效")
    parts = max(1, ceil(distance/30.))
    previous = start
    for part in range(1, parts+1):
        point = tuple(left+(right-left)*part/parts for left, right in zip(start, end))
        if not blocked.isdisjoint(footprint(previous, point)):
            return True
        previous = point
    return False


def air_plan(sketch,t,cells,stopped=lambda:False):
    require(sketch.region==t.region and 2<=len(sketch.points)<=4096 and
            all(coordinate(p) for p in sketch.points),"手绘点无效")
    segments=[]
    spans=[]
    for index,(a,b) in enumerate(zip(sketch.points,sketch.points[1:]),1):
        require(dist(a,b)>0,"航点重复")
        n=max(1,ceil(dist(a,b)*t.scale/8.))
        require(len(segments)+n<=8192,"请缩短手绘路线")
        start=a
        for j in range(1,n+1):
            require(not stopped(),"已取消")
            end=tuple(x+(y-x)*j/n for x,y in zip(a,b))
            require(t.allowed(start,end),f"第 {index} 段进入限制区")
            cover=tuple(footprint(tuple(map(float,t.mesh.world(*start))),tuple(map(float,t.mesh.world(*end)))))
            require(cover and all(p in cells for p in cover),f"第 {index} 段缺少安全通道")
            lo=max(float(cells[p][0]) for p in cover)
            hi=min(float(cells[p][1]) for p in cover)
            require(finite(lo,hi) and lo<=hi,f"第 {index} 段高度区间不相交")
            if spans and max(lo,spans[-1][1])<=min(hi,spans[-1][2]):
                _,low,high=spans[-1]
                spans[-1]=(len(segments)+1,max(lo,low),min(hi,high))
            else:
                spans.append((len(segments)+1,lo,hi))
            segments.append((end,lo,hi,index))
            start=end
    result=[]
    height=None
    for stop,low,high in spans:
        height=(low+high)/2 if height is None else max(low,min(high,height))
        for end,lo,hi,index in segments[len(result):stop]:
            result.append(AirStep(end,lo,hi,height,index))
    return tuple(result)


def verify_altitude(step,estimated_y,error):
    """只消费速度积分得出的世界高度，区间已预留 Flight.max_error。"""
    require(finite(estimated_y,error) and 0<=error<=Flight.max_error and
            step.low<=step.y<=step.high and abs(estimated_y-step.y)+error<=Flight.max_error,
            "未达到安全高度或估高误差超限")


@dataclass(frozen=True)
class AirFix:
    position: object
    mount: str
    y: float
    error: float
    distance: float
    origin: float


class AirTracker:
    """只给出目标和纠偏信息，禁止以通道高度代替实测速度积分。"""
    def __init__(self,sketch,terrain,cells,store,stopped=lambda:False,*,planned_y=None):
        self.steps=air_plan(sketch,terrain,cells,stopped)
        if planned_y is not None:
            require(finite(planned_y) and all(s.low<=planned_y<=s.high for s in self.steps),
                    "原航段高度不在通道内")
            self.steps=tuple(AirStep(s.point,s.low,s.high,planned_y,s.source) for s in self.steps)
        self.store=store
        self.sketch=sketch
        self.stopped=stopped
        self.scale=terrain.scale
        self.index=0
        self.previous=None
        self.closed=False
        self.best=None
        self.progress=None

    def update(self,sample,now):
        from math import atan2,degrees
        from src.kibo.patrol_mesh.apc_flight import Fix
        try:
            require(not self.closed and not self.stopped() and self.store.snapshot(self.sketch.region)==self.sketch,
                    "草稿已失效")
            p=sample.position
            require(isinstance(p,Fix) and p.confirmed is True and type(p.epoch) is int and p.epoch>0
                    and p.region==self.sketch.region and coordinate(p.xy) and p.scale==self.scale
                    and isinstance(sample.mount,str) and sample.mount.strip()
                    and finite(now,p.time,sample.y,sample.error,sample.distance,sample.origin)
                    and 0<=now-p.time<=.65 and 0<=p.time-sample.origin<=60
                    and 0<=sample.distance<=250 and 0<=sample.error<=Flight.max_error,"定位或高度锚点失效")
            prev=self.previous
            if prev is None:
                require(dist(self.sketch.points[0],p.xy)*p.scale<=1.,"未到起点")
            else:
                prior=prev.position
                dt=p.time-prior.time
                moved=dist(p.xy,prior.xy)*p.scale
                require(p.epoch==prior.epoch and sample.mount==prev.mount and sample.origin==prev.origin
                        and 0<dt<=.65 and moved<=35*dt+.25 and abs(sample.y-prev.y)<=30*dt+.25
                        and sample.error>=prev.error and sample.distance>=prev.distance
                        and abs(sample.distance-prev.distance-moved)<=.05,"坐骑、会话、位移或高度跳变")
            self.previous=sample
            while self.index<len(self.steps):
                step=self.steps[self.index]
                start=self.steps[self.index-1].point if self.index else self.sketch.points[0]
                dx,dy=(b-a for a,b in zip(start,step.point))
                u=((p.xy[0]-start[0])*dx+(p.xy[1]-start[1])*dy)/(dx*dx+dy*dy)
                u=min(1.,max(0.,u))
                offset=dist((start[0]+u*dx,start[1]+u*dy),p.xy)*p.scale
                require(offset<=2.,"偏离通道")
                remaining=dist(p.xy,step.point)*p.scale
                if self.best is None or remaining<self.best-.2:
                    self.best=remaining
                    self.progress=now
                require(now-self.progress<=3.,"进度停滞")
                verify_altitude(step,sample.y,sample.error)
                if remaining>1.:
                    bearing=degrees(atan2(step.point[0]-p.xy[0],p.xy[1]-step.point[1]))%360
                    return dict(bearing=bearing,remaining=remaining,offset=offset,index=self.index)
                self.index+=1
                self.best=None
            self.closed=True
            return None
        except Exception:
            self.closed=True
            raise


def anchor_stops(t,sketch,steps,stopped=lambda:False):
    """为长段标注待实测的再锚点，绝不重置飞行状态。每次只在原线上搜索。"""
    from math import sin,cos,tau
    from src.kibo.patrol_mesh.apc_entry import vertical_issue
    walked=[0.]
    points=[sketch.points[0]]
    for step in steps:
        walked.append(walked[-1]+dist(step.point,points[-1])*t.scale)
        points.append(step.point)
    stops=[]
    start=0
    while walked[-1]-walked[start]>225.:
        for k in range(len(steps)-1,start,-1):
            if not 16.<=walked[k]-walked[start]<=210.:
                continue
            require(not stopped(),"已取消")
            x,y=points[k]
            ring=[(x,y)]+[(x+1.5*cos(tau*i/8)/t.scale,y+1.5*sin(tau*i/8)/t.scale) for i in range(8)]
            if not all(map(coordinate,ring)) or vertical_issue(t,ring):
                continue
            levels=[t.ground(p) for p in ring]
            if max(levels)-min(levels)>.5:
                continue
            high=max(steps[k-1].y,steps[k].y)+Flight.max_error+2.
            if not all(any(lo<=t.ground(p)+2. and roof>high for lo,roof in t.profile(p,p).vertical)
                       for p in ring):
                continue
            stops.append(k)
            start=k
            break
        else:
            return None
    return tuple(stops)
