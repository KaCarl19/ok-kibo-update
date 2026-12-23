"""只读核对定位帧和三维地面候选。不把静止或骑乘状态当作触地。"""
from dataclasses import dataclass
import math
import time

from .apc_flight import require, finite, coordinate, Flight, Hold


@dataclass(frozen=True)
class Capture:
    generation: int
    received: float
    frame: float
    region: str
    xy: tuple
    scale: float
    valid: bool
    mounted: bool | None


def snapshot(service):
    # 同一把锁内读出同一代的实际定位帧。绝不能用每次查询都会变化的 state.t。
    with service._lock:
        state = service.state()
        fix = getattr(service, "fix", None)
        valid = (getattr(service, "has_capture_stamp", False) is True
                 and state.located and getattr(service, "_child_session", None) is True
                 and fix is not None and not getattr(fix, "provisional", False)
                 and not getattr(state, "provisional", False))
        return Capture(service.generation, service.fix_at, getattr(service, "fix_frame_at", None),
                       state.region, (state.x,state.y), state.m_per_px, valid, state.mounted)


def current_fix(fix, region, generation, now):
    """用于只读位置提示。使用画面采集时刻，不使用界面刷新时刻。"""
    from src.kibo.patrol import PROJECTIONS
    return (type(fix) is Capture and fix.valid is True and type(region) is str and region in PROJECTIONS
            and type(generation) is int and generation > 0 and type(fix.generation) is int
            and fix.generation == generation and fix.region == region and coordinate(fix.xy)
            and finite(fix.frame, fix.received, now, fix.scale)
            and 0 < fix.frame <= fix.received <= now <= fix.frame + .65
            and fix.received <= fix.frame + .15 and fix.scale == PROJECTIONS[region][2] / 8192)


class PreviewTrack:
    """仅在本次预览内显示定位接近顺序。无输入、持久化、执行或扫描接口。"""

    labels = ("等候起点定位", "起点附近 · 关注折返点", "折返附近 · 关注起点", "定位已回起点附近 · 未核实扫描")

    def __init__(self, route, point):
        from src.kibo.patrol import PROJECTIONS
        from src.kibo.foot_kernel import STEP
        require(route.key in ("sample-preview", "field-preview") and point.category == "kiboHabitat"
                and type(point.sid) is str and bool(point.sid) and route.region == point.region
                and route.region in PROJECTIONS and coordinate((point.x, point.y))
                and len(route.points) == 3 and all(coordinate(p) for p in route.points)
                and route.points[0] == route.points[2], "短线与群落不匹配")
        self.region = point.region
        self.points = tuple(tuple(p) for p in route.points)
        self.target = (point.sid, point.x, point.y)
        self.key = route.key
        self.scale = PROJECTIONS[self.region][2] / 8192
        self.length = math.dist(*self.points[:2])*self.scale
        require(abs(self.length - STEP) <= 1.e-6, "不是步行首段")
        self.clear()

    def matches(self, route, point):
        return (route is not None and point is not None and route.region == point.region == self.region
                and route.key == self.key and point.category == "kiboHabitat"
                and self.target == (point.sid, point.x, point.y)
                and self.points == tuple(tuple(p) for p in route.points))

    def clear(self):
        self.stage = 0
        self.last = self.clock = None
        self._dwell = []
        self._middle = False

    def observe(self, fix, generation, now, mono):
        """同轴去回，中途各有一个实测点。每端需至少三张不同帧，重复显示不计。"""
        if (not current_fix(fix, self.region, generation, now) or not finite(mono) or mono < 0
                or type(fix.xy) is not tuple or fix.mounted is not False):
            self.clear()
            return ""
        before = self.last
        if before is not None:
            wall, old_mono = self.clock
            if (before.generation != generation or not 0 <= mono-old_mono <= .65
                    or now < wall or abs((mono-old_mono)-(now-wall)) > .1):
                self.clear()
                return ""
            if fix == before:
                return self.labels[self.stage]
            # 过远的跳点不能把两个端点拼成一次连续接近。
            if (not before.frame < fix.frame <= before.frame + .65
                    or not before.received < fix.received <= before.received + .65
                    or math.dist(before.xy, fix.xy)*self.scale > self.length/2):
                self.clear()
                return ""
        self.last, self.clock = fix, (now, mono)
        start, turn = self.points[:2]
        dx, dy = (turn[0]-start[0])*self.scale, (turn[1]-start[1])*self.scale
        x, y = (fix.xy[0]-start[0])*self.scale, (fix.xy[1]-start[1])*self.scale
        along = (dx*x + dy*y)/self.length
        lateral = abs(dx*y - dy*x)/self.length
        near_start = math.hypot(x,y) <= 1.5
        near_turn = math.hypot(x-dx,y-dy) <= 1.5
        if (lateral > 1.5 or (along < 0 and not near_start) or (along > self.length and not near_turn)
                or (self.stage == 3 and not near_start)):
            self.clear()
            return "定位在短线外" if not 0 <= along <= self.length or lateral > 1.5 else self.labels[0]
        if self.stage == 3:
            return self.labels[3]
        if self.stage and 1.5 < along < self.length-1.5:
            self._middle = True
        if self.stage and (near_start if self.stage == 1 else near_turn):
            self._middle = False
        at_next = near_turn if self.stage == 1 else near_start
        if not at_next or (self.stage and not self._middle):
            self._dwell.clear()
            return self.labels[self.stage]
        if any(math.dist(old.xy, fix.xy)*self.scale > 1.5 for old in self._dwell):
            self._dwell.clear()
        self._dwell.append(fix)
        if len(self._dwell) >= 3 and fix.frame >= self._dwell[0].frame + .30:
            self.stage += 1
            self._dwell.clear()
            self._middle = False
        return self.labels[self.stage]


class Stationary:
    def __init__(self, terrains, cancelled):
        self.terrains = terrains
        self.cancelled = cancelled
        self.samples = []
        self.closed = False

    def check(self):
        require(not self.closed and not self.cancelled(), "本次观察已结束")

    def add(self, sample, wall, monotonic):
        try:
            self.check()
            require(sample.valid is True and coordinate(sample.xy) and sample.region in self.terrains,
                    "定位丢失或尚未确认")
            require(type(sample.generation) is int and sample.generation > 0 and
                    finite(sample.frame,sample.received,wall,monotonic,sample.scale)
                    and 0 < sample.frame <= sample.received <= wall and wall-sample.frame <= .65,
                    "定位时间戳缺失或过期")
            terrain = self.terrains[sample.region]
            require(abs(terrain.scale-sample.scale)<1e-6, "地图比例不符")
            if self.samples:
                last,stamp,when = self.samples[-1]
                first = self.samples[0][0]
                require(first.region == sample.region and first.generation == sample.generation
                        and first.mounted is sample.mounted, "切图、重定位或骑乘状态改变")
                require(0 <= monotonic-when <= .85 and abs((wall-stamp)-(monotonic-when)) <= .1,
                        "时钟或定位中断")
                if sample.frame == last.frame:
                    require(sample.xy == last.xy and sample.received == last.received, "同帧位置矛盾")
                    return False
                require(0 < sample.frame-last.frame <= .85 and last.received < sample.received,
                        "帧倒序或断档")
                require(math.dist(first.xy,sample.xy)*terrain.scale <= 1.5, "观察期位置不稳定")
            self.samples.append((sample,wall,monotonic))
            return len(self.samples)>=12 and sample.frame-self.samples[0][0].frame >= 3.
        except Exception:
            self.closed = True
            self.samples.clear()
            raise

    def finish(self, wall, *, transfer_origin=False):
        try:
            self.check()
            require(len(self.samples)>=12,"连续帧不足")
            last = self.samples[-1][0]
            duration = last.frame-self.samples[0][0].frame
            require(duration >= 3. and finite(wall) and 0 <= wall-last.frame <= .65,"持续时间或新鲜度不足")
            terrain = self.terrains[last.region]
            levels = []
            for s,_,_ in self.samples:
                hits = terrain.mesh.hits(*terrain.mesh.world(*s.xy))
                require(hits and all(tag!=1 and finite(h) for h,tag in hits),"水面或缺面")
                layers=tuple(sorted(set(h for h,_ in hits)))
                require(len(layers)==1 or transfer_origin is True,"地面层不唯一")
                require(not levels or len(layers)==len(levels[0]),"观察期内地面层数变化")
                levels.append(layers)
            spread=max(max(group)-min(group) for group in zip(*levels))
            require(spread<=1., "脚下网格高差过大")
            self.check()
            return dict(continuous_frames=len(levels),duration=round(duration,2),
                        max_age=round(max(t-s.frame for s,t,_ in self.samples),3),
                        ground_spread=round(spread,3),layered=len(levels[0])>1,
                        region=last.region, height=None, grounded=False, scanned=0)
        finally:
            self.closed=True
            self.samples.clear()



def vertical_issue(terrain, positions):
    """报告首个不满足静态起飞条件的原因。空值也不证明已触地。"""
    for p in dict.fromkeys(positions):
        if hasattr(terrain,"restriction"):
            restricted = terrain.restriction(p,p)
            if restricted:
                return restricted
        try:
            profile = terrain.profile(p,p)
        except Hold as exc:
            return str(exc)
        target = profile.start+Flight.clearance+Flight.max_error+2.
        reachable = [hi for lo,hi in profile.vertical if lo <= profile.start+2. < hi]
        if not reachable:
            return "近地面没有连续通道"
        if max(reachable) <= target+Flight.max_error+2.:
            return "头顶连续净空不足"
    return None


def nearby(terrain, position, cancelled):
    """在附近找一个可复测位置，仅在内存中使用。没有验证从当前位置到该点的移动路径。"""
    for radius in (4,8,12,16,20,24):
        for i in range(12):
            require(not cancelled(), "本次观察已结束")
            theta = math.tau*i/12
            p = (position[0]+radius*math.cos(theta)/terrain.scale,
                 position[1]+radius*math.sin(theta)/terrain.scale)
            if not coordinate(p) or vertical_issue(terrain,[p]):
                continue
            delta = 1.5/terrain.scale
            probes = [(p[0]+dx,p[1]+dy) for dx,dy in
                      ((delta,0),(-delta,0),(0,delta),(0,-delta))]
            if not all(map(coordinate,probes)) or vertical_issue(terrain,probes):
                continue
            levels = [terrain.ground(q) for q in [p,*probes]]
            if max(levels)-min(levels)<=1.:
                return radius
    return None


def collect(service, terrains, cancelled, *, timeout=10., tick=None,
            clock=time.monotonic, wall=time.time, sleep=time.sleep, with_fix=False, transfer_origin=False, wait_mount=False):
    """只取当前服务的快照，绝不启动定位或换区。停用、超时、失去已建立的锚点立即作废。"""
    require(finite(timeout) and 0 < timeout <= 60., "观察期限无效")
    end = clock()+timeout
    stream = Stationary(terrains,cancelled)
    while clock()<end:
        stream.check()
        if tick is not None:
            tick()
        sample = snapshot(service)
        # 框架先发布定位结果，异步识别的首个骑乘结果可能晚到。
        ready=not wait_mount or type(sample.mounted) is bool
        if stream.samples or (ready and sample.valid and sample.frame is not None and sample.region in terrains):
            if stream.add(sample,wall(),clock()):
                positions = [s.xy for s,_,_ in stream.samples]
                report = stream.finish(wall(),transfer_origin=transfer_origin)
                terrain = terrains[sample.region]
                reason = "地面层不唯一" if report["layered"] else vertical_issue(terrain,positions)
                report["vertical_clear"] = reason is None
                report["vertical_reason"] = reason
                if reason and not report["layered"] and hasattr(terrain,"ground"):
                    report["nearby_m"] = nearby(terrain, sample.xy, cancelled)
                if tick is not None:
                    tick()
                current = snapshot(service)
                require(not cancelled() and clock()<end and current.valid is True and type(current.generation) is int and
                        current.region == sample.region and current.generation == sample.generation
                        and current.mounted is sample.mounted and finite(current.frame,current.received)
                        and current.scale==sample.scale and sample.frame<=current.frame<=current.received<=wall()
                        and (current==sample or (current.frame>sample.frame and current.received>sample.received))
                        and 0 <= wall()-current.frame <= .65
                        and current.xy in positions, "核对期间现场已变化")
                return (report,current) if with_fix else report
        sleep(.085)
    raise Hold("未收到连续的有效定位")
