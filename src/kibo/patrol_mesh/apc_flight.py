"""独立的三维飞行决策。只接收地图定位、原始网格、已确认落地和真实按键时间。

看人前方那一段剖面，按升降键的时长推算高度，速度分组。
坐标为地图像素，海拔为游戏世界 Y（米）。不读取画面，不发送按键。
"""
from dataclasses import dataclass
from math import ceil, dist, isfinite


class Hold(ValueError):
    """终止本段，松键，重新确认地面前不可再移动。"""


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def finite(*values):
    return all(type(x) in (float, int) and isfinite(x) for x in values)


@dataclass(frozen=True)
class Fix:
    region: str
    xy: tuple
    time: float
    scale: float
    confirmed: bool = True
    # 递增的连续会话编号，传送、重新召唤和重定位必须更换。
    epoch: int = 0


@dataclass(frozen=True)
class Rate:
    speed: float
    lag: float
    spread: float
    timing: float

    def __post_init__(self):
        require(finite(self.speed, self.lag, self.spread, self.timing)
                and 0 < self.spread < self.speed <= 30 and 0 <= self.lag <= 2
                and 0 < self.timing <= .5, "速度或误差参数无效")

    def travel(self, seconds):
        require(finite(seconds) and 0 <= seconds <= 4, "按键时长异常")
        active = max(0., seconds - self.lag)
        change = active * self.speed
        lo = max(0., active - self.timing) * (self.speed - self.spread)
        hi = max(0., seconds - max(0., self.lag - self.timing)) * (self.speed + self.spread)
        return change, max(change - lo, hi - change)


@dataclass(frozen=True)
class Calibration:
    mount: str
    rise: Rate
    drop: Rate
    forward: float
    verified: bool = False

    def __post_init__(self):
        require(isinstance(self.mount, str) and self.mount.strip() and finite(self.forward)
                and 0 < self.forward <= 35 and all(isinstance(r, Rate) for r in (self.rise, self.drop)),
                "缺少坐骑或速度参数")


@dataclass(frozen=True)
class Profile:
    start: float
    end: float
    peak: float
    valley: float
    bands: tuple
    vertical: tuple
    goal: tuple
    metres: float


@dataclass(frozen=True)
class Order:
    action: str
    seconds: float
    world_y: float
    agl: float
    error: float
    peak: float
    target_y: float
    goal: tuple


def coordinate(p):
    return (isinstance(p, (tuple, list)) and len(p) == 2 and finite(*p)
            and all(0 <= x < 8192 for x in p))


class Terrain:
    """单层非水面作参照。未验证的上层、空洞和原始体素缺口均不当作可飞。"""
    max_segment = 45.

    def __init__(self, mesh, bands, allowed):
        self.mesh, self.bands, self.allowed = mesh, bands, allowed
        self.region = mesh.region
        self.scale = float(mesh.map_params[2]) / 8192
        require(finite(self.scale) and self.scale > 0, "地图比例无效")

    def ground(self, p):
        require(coordinate(p), "地图定位无效")
        hits = self.mesh.hits(*self.mesh.world(*p))
        require(hits and all(tag != 1 and finite(h) for h, tag in hits), "地面缺失或水域，禁止下探")
        levels = {float(h) for h, tag in hits}
        require(len(levels) == 1, "地面层不唯一")
        return next(iter(levels))

    def profile(self, start, end):
        require(coordinate(start) and coordinate(end), "航段位置无效")
        length = dist(start, end) * self.scale
        require(length <= self.max_segment+1e-4, "航段需拆分")
        require(self.allowed(start, end), "航段未通过边界或禁飞检查")
        count = max(1, ceil(length / 2.5))
        levels = [self.ground(tuple(x + (y-x)*i/count for x, y in zip(start, end)))
                  for i in range(count+1)]
        a, b = self.mesh.world(*start), self.mesh.world(*end)
        openings = self.bands(a, b)
        vertical = self.bands(a, a)
        require(openings and vertical, "缺少连续通行空间")
        for lo, hi in (*openings, *vertical):
            require(finite(lo, hi) and lo < hi, "空间数据无效")
        return Profile(levels[0], levels[-1], max(levels), min(levels),
                       tuple(openings), tuple(vertical), tuple(end), length)


class Flight:
    # 工程限值，非实测精度。区间超过任一限值必须停止。
    clearance = 10.
    limit = 50.
    max_error = 6.
    max_tap = 1.8  # v6 输入助手，不自动续按
    overrun = .15
    max_delay = 1.5
    drift = .012
    def __init__(self, terrain, calibration, *, simulation=False):
        self.terrain, self.cal = terrain, calibration
        require(simulation is True or calibration.verified is True, "坐骑升降速度未经验证")
        self.simulation = simulation
        self.receipt = None
        self.receipt_error = False
        if simulation is False and getattr(terrain, "verified_folder", None) is not None:
            try:
                from .apc_receipt import Receipt
                self.receipt = Receipt.open(self)
            except Exception:
                # 统计失败不得改变飞控、松键或停止逻辑。
                self.receipt_error = True
        self.clear()

    def clear(self):
        self.last = self.y = self.pending = None
        self.error = self.distance = 0.
        self.stalls = 0

    def validate(self, fix):
        require(isinstance(fix, Fix) and fix.confirmed is True and coordinate(fix.xy)
                and type(fix.epoch) is int and fix.epoch >= (0 if self.simulation is True else 1)
                and finite(fix.scale, fix.time) and fix.region == self.terrain.region
                and abs(fix.scale - self.terrain.scale) < 1e-6, "定位丢失或地图不匹配")

    def land(self, fix, mount, *, grounded):
        self.clear()
        self.validate(fix)
        require(grounded is True and mount == self.cal.mount, "需要同一坐骑的可靠触地确认")
        self.y = self.terrain.ground(fix.xy)
        self.error = 1.
        self.last = fix
        self.origin = fix.time

    def observe(self, fix, mount, action, held):
        """每个指令须有唯一实际回执。只支持悬停升降，不混用前进时的速度。"""
        try:
            self.validate(fix)
            prev, order = self.last, self.pending
            require(prev and order and order.action == action and mount == self.cal.mount
                    and fix.epoch == prev.epoch, "缺少地面锚点、动作不匹配或会话已变")
            dt = fix.time - prev.time
            require(finite(held) and 0 < held <= order.seconds+self.overrun and held <= dt+.02
                    and 0 < dt <= order.seconds+self.max_delay, "按键计时失真或定位超时")
            require(self.simulation is True or held >= order.seconds - .001, "按键提前结束，重新确认地面")
            moved = dist(prev.xy, fix.xy) * fix.scale
            require(moved <= max(3., 1.5*self.cal.forward*dt+1), "位置跳变")
            if action in ("rise", "drop"):
                require(moved <= 2., "悬停升降时偏航")
                rate = self.cal.rise if action == "rise" else self.cal.drop
                change, uncertainty = rate.travel(held)
                self.y += change if action == "rise" else -change
                self.error += uncertainty
            else:
                require(action == "forward", "到达后不得再移动")
                a = dist(prev.xy, order.goal)*fix.scale
                b = dist(fix.xy, order.goal)*fix.scale
                require(moved <= order.seconds*self.cal.forward+2 and b <= a+1, "偏离目标")
                vx, vz = (t-s for s, t in zip(prev.xy, order.goal))
                denom = vx*vx+vz*vz
                frac = min(1., max(0., sum((p-s)*v for p,s,v in zip(fix.xy,prev.xy,(vx,vz)))/denom))
                projection = (prev.xy[0]+frac*vx, prev.xy[1]+frac*vz)
                require(dist(fix.xy, projection)*fix.scale <= 2., "离开核验走廊")
                self.stalls = self.stalls + 1 if a-b < .4 else 0
                require(self.stalls < 3, "连续受阻，停止并请求重算")
            self.distance += moved
            self.error += self.drift*dt
            self.last, self.pending = fix, None
            self.agl()
        except Exception:
            self.clear()
            raise

        if self.receipt is not None:
            try:
                self.receipt.action(self)
                self.receipt_error = False
            except Exception:
                self.receipt_error = True

    def confirm_scan(self, observer, feedback):
        """只接受当前趟的连续观察与现场反馈，不将到达、切人或离线候选视为扫描。"""
        if self.receipt is None:
            return False
        try:
            return self.receipt.scan(self, observer, feedback)
        except Exception:
            return False

    def agl(self):
        require(self.last is not None, "需要重新确认地面")
        h = self.y - self.terrain.ground(self.last.xy)
        require(self.error <= self.max_error and self.last.time-self.origin <= 60
                and self.distance <= 250, "估高误差或锚点寿命超限")
        require(0 <= h and h+self.error <= self.limit, "估算离地高度越界")
        return h

    def decide(self, destination, *, planned_y=None):
        try:
            require(self.pending is None, "上一个动作尚未确认")
            require((self.simulation is True and planned_y is None) or finite(planned_y),
                    "缺少有效的三维航段高度")
            agl = self.agl()
            frame = self.last
            profile = self.terrain.profile(frame.xy, destination)
            # 以整条短航段的峰谷限制世界高度，不把相对离地高度累加到下一段。
            e = self.error + .5
            low = profile.peak + self.clearance + e
            high = profile.valley + self.limit - e
            current = self.y
            choices = []
            for floor, roof in profile.vertical:
                # 起飞处允许地面与体素有小量栅格化误差，不能穿越上层。
                if not (floor <= max(profile.start+2., current-self.error) and current+e < roof):
                    continue
                for base, top in profile.bands:
                    lo = max(low, base+e+2, floor+e+2)
                    hi = min(high, top-e-2, roof-e-2)
                    if hi-lo >= 3:
                        if planned_y is None:
                            y = min(hi-1.5, max(lo+1.5, profile.peak+18.))
                        else:
                            if not lo <= planned_y <= hi:
                                continue
                            y = planned_y
                        choices.append((abs(current-y), y, lo, hi, roof))
            require(choices, "无可用净空，停止并重规划")
            _, target, lo, hi, roof = min(choices)
            delta = target-current
            # 小于可分辨松键余程的反复升降会耗尽误差预算。仍须通过实际高度区间检查。
            tolerance = 4.
            if planned_y is not None:
                rate = self.cal.rise if delta > 0 else self.cal.drop
                tolerance = min(1.5,rate.speed*self.overrun,self.max_error-self.error)
            # 按世界高度比较，避免两次相减把恰好等于松键余程的差值放大成越界。
            if current < lo or current > hi or not target - tolerance <= current <= target + tolerance:
                rising = delta > 0
                rate = self.cal.rise if rising else self.cal.drop
                action = "rise" if rising else "drop"
                seconds = min(self.max_tap, rate.lag+abs(delta)/rate.speed)
                # 先用最迟松键和最晚回执核验，不等到动作完成才发现越界。
                travel, spread = rate.travel(seconds+self.overrun)
                require(seconds > rate.lag and self.error+spread+self.drift*(seconds+self.max_delay)
                        <= self.max_error, "需要重新确认高度")
                predicted = current+(travel if rising else -travel)
                require(predicted+e+spread < min(roof,profile.start+self.limit)
                        and (rising or predicted-e-spread > profile.peak+self.clearance),
                        "升降余量不足，停止并重算")
            elif profile.metres <= 2:
                action, seconds = "arrived", 0.
            else:
                action = "forward"
                seconds = min(.85, profile.metres/self.cal.forward-self.overrun)
                require(seconds > 0, "余程不足以覆盖松键延迟")
                require(self.error+(abs(delta) if planned_y is not None else 0.)+self.drift*(seconds+self.max_delay) <= self.max_error, "需要重新确认高度")
            if action != "arrived":
                span = seconds+self.max_delay
                motion = min(profile.metres, seconds*self.cal.forward+2.) if action == "forward" else 0.
                require(frame.time-self.origin+span <= 60 and self.distance+motion+2. <= 250,
                        "本次动作可能超过锚点寿命")
            result = Order(action, seconds, current, agl, self.error, profile.peak, target, profile.goal)
            if action != "arrived":
                self.pending = result
            return result
        except Exception:
            self.clear()
            raise

