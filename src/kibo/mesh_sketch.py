"""地图只维护草稿。路线任务取得不可变快照，变更时作废。"""
from dataclasses import dataclass
from math import ceil,dist,isfinite
from threading import RLock

@dataclass(frozen=True)
class Sketch:
    region: str
    version: int
    points: tuple


class Drafts:
    def __init__(self):
        self.lock=RLock()
        self.strokes={}
        self.version=0

    def snapshot(self,region):
        with self.lock:
            return Sketch(region,self.version,tuple(p for s in self.strokes.get(region,()) for p in s))

    def commit(self,region,points):
        with self.lock:
            if region not in ("xysg","fls"):
                return False
            old=self.snapshot(region).points
            fresh=[]
            for x,y in points:
                if not (0<=x<8192 and 0<=y<8192):
                    return False
                if not (fresh or old) or dist((fresh or old)[-1],(x,y))>1e-5:
                    fresh.append((float(x),float(y)))
                if len(fresh)+len(old)>4096:
                    return False
            if not fresh:
                return False
            self.strokes.setdefault(region,[]).append(tuple(fresh))
            self.version+=1
            return True

    def undo(self,region,clear=False):
        with self.lock:
            if self.strokes.get(region):
                if clear:
                    self.strokes.pop(region)
                else:
                    self.strokes[region].pop()
                self.version+=1

drafts=Drafts()


def from_screen(x,y,center,zoom,w,h):
    if not isfinite(zoom) or zoom<=0:
        raise ValueError("地图缩放无效")
    return center[0]+(x-w/2)/zoom,center[1]+(y-h/2)/zoom


@dataclass(frozen=True)
class Leg:
    start: tuple
    end: tuple
    height: float
    metres: float


def compile_line(sketch,terrain,stopped=lambda:False):
    from src.kibo.patrol_mesh.apc_flight import Flight,Hold,require,coordinate
    require(sketch.region==terrain.region and 2<=len(sketch.points)<=4096
            and all(coordinate(p) for p in sketch.points),"请在当前区域画出至少两个有效点")
    legs=[]
    height=None
    for index,(a,b) in enumerate(zip(sketch.points,sketch.points[1:]),1):
        n=max(1,ceil(dist(a,b)*terrain.scale/30.))
        require(len(legs)+n<=8192,"路线过长，请拆分")
        for j in range(1,n+1):
            require(not stopped(),"已取消")
            start=legs[-1].end if legs else a
            end=b if j==n else tuple(x+(y-x)*j/n for x,y in zip(a,b))
            try:
                profile=terrain.profile(start,end)
                options=[]
                for bottom,roof in profile.vertical:
                    origin=profile.start if height is None else height
                    if bottom>origin+(2 if height is None else 0) or roof<=origin+2:
                        continue
                    for lo,hi in profile.bands:
                        low=max(profile.peak+Flight.clearance+3,bottom+5,lo+5)
                        high=min(profile.valley+Flight.limit-3,roof-5,hi-5)
                        if high-low>=3:
                            goal=min(high-1.5,max(low+1.5,profile.peak+18 if height is None else height))
                            options.append((abs(goal-origin),goal))
                require(options,"下降或前进通道不连续")
                height=min(options)[1]
                legs.append(Leg(start,end,height,profile.metres))
            except Hold as exc:
                raise Hold(f"手绘路线第 {index} 段受阻，{exc}") from exc
    require(legs and sum(l.metres for l in legs)>2,"路线不足 2 米")
    return tuple(legs)


class Follower:
    """每次只给出一条飞控指令，实际位移由 Flight.observe 回执推进。"""
    def __init__(self,sketch,flight,store=drafts,stopped=lambda:False):
        self.flight=flight
        self.sketch=sketch
        self.store=store
        self.stopped=stopped
        self.legs=compile_line(sketch,flight.terrain,stopped)
        self.index=0
        self.closed=False
        self.epoch=flight.last.epoch if flight.last else None
        self.started=False

    def next_order(self,now):
        from src.kibo.patrol_mesh.apc_flight import require,finite
        f=self.flight
        try:
            require(not self.closed and not self.stopped() and self.store.snapshot(self.sketch.region)==self.sketch,
                    "草稿已改变或任务已停")
            require(f.last and f.last.epoch==self.epoch and self.epoch>0 and finite(now)
                    and 0<=now-f.last.time<=.65 and f.pending is None,"定位过期或动作尚未确认")
            while self.index<len(self.legs):
                leg=self.legs[self.index]
                p=f.last.xy
                a,b=leg.start,leg.end
                v=(b[0]-a[0],b[1]-a[1])
                norm=v[0]**2+v[1]**2
                u=0 if not norm else max(0.,min(1.,sum((p[k]-a[k])*v[k] for k in (0,1))/norm))
                offset=dist(p,(a[0]+v[0]*u,a[1]+v[1]*u))*f.last.scale
                require(offset<=2. and (self.started or dist(p,a)*f.last.scale<=2.),"已偏离手绘路线")
                self.started=True
                order=f.decide(b,planned_y=leg.height)
                if order.action!="arrived":
                    return order
                self.index+=1
            self.closed=True
            return None
        except Exception:
            self.closed=True
            f.clear()
            raise
