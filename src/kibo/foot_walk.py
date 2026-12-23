"""按静态步行候选线走一趟往返的纯逻辑（试验）。

本模块不导入任何输入库或输入后端。调用方注入四个回调：
fix() 返回 (x, y, heading) 或 None；hold(name, seconds)、turn(pixels) 成功时返回 True；
release() 松开全部按键，旧回调可返回 None，新回调应明确返回成功位。约定见 SPEC.md「步行执行（试验）」。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import atan2, cos, degrees, hypot, radians, sin

FORWARD, BACK = "w", "s"
MAX_LEG_M = 6.
ORIGIN_SLACK_M = 1.
ARRIVE_M = .6
PASS_M = .3
MISS_M = ARRIVE_M
BASELINE_M = 2.0
STRIDE = 1.0
CENTER = .7
RATE_SCALE = .95
TAPER = .9
CORRECT_DEG = 30.
COURSE_TOLERANCE_DEG = 7.
COURSE_SHARE = .85
BIG_SHARE = .7
BIG_ANGLE = 15.
CROSS_LIMIT_M = 1.2
STALE_SECONDS = 1.5
SETTLE_SECONDS = .6
MAX_STEPS = 10
MAX_AIMS = 10
TOTAL_SECONDS = 60.
SPEED_M_S = 4.7          # 12-19 实测：0.3 秒约 1.6 米，1.0 秒约 4.9 米
START_M = .17
STEP_MIN, STEP_MAX = .08, .24
OUT_RATE, BACK_RATE = 7.32, 6.58  # 仅用作短步初值，不能当作已校准的上下界
NUDGE_SECONDS = .03      # 只为让角色转向镜头前方以读取朝向
AIM_TOLERANCE_DEG = 2.
AIM_STEP_DEG = 60.
GAIN_START = 6.          # 每度多少像素，首次转向后按实测修正
GAIN_MIN, GAIN_MAX = .5, 60.
TURN_LIMIT_PX = 900


class WalkStop(Exception):
    def __init__(self, code: str, issue: str) -> None:
        super().__init__(issue)
        self.code, self.issue = code, issue


@dataclass(frozen=True, slots=True)
class WalkResult:
    code: str                      # done 或中止原因代码
    issue: str | None
    out_error_m: float | None      # 到终点时离终点的水平距离
    back_error_m: float | None     # 返回后离起点的水平距离
    steps: int
    events: tuple[dict, ...]

    def summary(self) -> str:
        if self.code != "done":
            return f"步行中止 · {self.issue}"
        return (f"步行往返完成 · 终点误差 {self.out_error_m:.2f} 米，"
                f"返回误差 {self.back_error_m:.2f} 米，共 {self.steps} 步")


def wrap(angle: float) -> float:
    return (angle + 180.) % 360. - 180.


def bearing(east: float, north: float) -> float:
    """正北为 0，顺时针为正。"""
    return degrees(atan2(east, north)) % 360.


def step_seconds(remaining_m: float) -> float:
    return min(STEP_MAX, max(STEP_MIN, (remaining_m - START_M) / SPEED_M_S))


def expected_m(seconds: float) -> float:
    return SPEED_M_S * seconds + START_M


_Point = tuple[float, float]


def _number(value: object) -> bool:
    return type(value) in (float, int) and -1e100 < value < 1e100


def _distance(a: _Point, b: _Point) -> float:
    return hypot(a[0] - b[0], a[1] - b[1])


def _direction(a: _Point, b: _Point) -> float:
    return bearing(b[0] - a[0], b[1] - a[1])


def target_offset(line: object) -> _Point:
    """从候选线取终点相对原点的东、北位移（米）。"""
    points = getattr(line, "relative_xyz", None)
    if (type(points) is not tuple or len(points) != 3 or any(type(p) is not tuple or len(p) != 3 for p in points)
            or not all(_number(v) for p in points for v in p)
            or any(points[0]) or any(points[2])):
        raise WalkStop("line", "候选线形态不是原点、终点、原点")
    east, _, north = points[1]
    length = hypot(east, north)
    if not .5 < length <= MAX_LEG_M:
        raise WalkStop("line", "候选线单程长度超出步行范围")
    return east, north


def walk(line: object, origin: tuple[float, float], scale: float, io: object, *,
         stopped: object, clock: object, sleep: object, dwell: float = 0.) -> WalkResult:
    """按读数闭环往返。帧来源、同区和采集新鲜度仍由调用方核验。"""
    events: list[dict] = []
    steps = 0
    out_error = back_error = None
    code, issue = "done", None
    began = last = 0.

    def stamp() -> float:
        nonlocal last
        now = clock()
        if not _number(now) or now < last:
            raise WalkStop("clock", "计时异常或倒退")
        last = now
        return now

    def check() -> float:
        if stopped() is not False:
            raise WalkStop("cancelled", "已取消")
        now = stamp()
        if now - began > TOTAL_SECONDS:
            raise WalkStop("timeout", "全程超时")
        return now

    def reported_error(value: float) -> float:
        # 定位坐标按网格取整，单个读数最多带来一个 scale 的不确定性。
        return max(0., value - scale)

    def pause(seconds: float) -> None:
        # 有限分片，冻结时钟不能让缺测或停留变成无限等待。
        count = max(1, round(seconds / .1))
        for _ in range(count):
            before = check()
            sleep(seconds / count)
            if check() <= before:
                raise WalkStop("clock", "等待时计时没有推进")

    def read() -> tuple[_Point, float | None]:
        first = check()
        for _ in range(9):
            if check() - first > STALE_SECONDS:
                break
            value = io.fix()
            if check() - first > STALE_SECONDS:
                break
            if value is not None:
                if type(value) not in (tuple, list) or len(value) != 3:
                    raise WalkStop("lost", "定位格式无效")
                x, y, heading = value
                if not _number(x) or not _number(y):
                    raise WalkStop("lost", "位置读数无效")
                point = ((x - origin[0]) * scale, (origin[1] - y) * scale)
                return point, heading if _number(heading) else None
            pause(.2)
        raise WalkStop("lost", "定位超过 1.5 秒无有效读数")

    def press(name: str, seconds: float) -> None:
        check()
        if io.hold(name, seconds) is not True:
            raise WalkStop("refused", "按键操作被拒绝")
        pause(SETTLE_SECONDS)

    def rotate(pixels: float) -> int:
        check()
        delta = max(-TURN_LIMIT_PX, min(TURN_LIMIT_PX, round(pixels)))
        if not delta or io.turn(delta) is not True:
            raise WalkStop("refused", "转向操作被拒绝")
        pause(.3)
        return delta

    def corridor(point: _Point) -> float:
        cross = (point[0] * target[1] - point[1] * target[0]) / total
        if abs(cross) > CROSS_LIMIT_M:
            raise WalkStop("cross", "偏离原路线超过 1.2 米")
        return cross

    def aim(point: _Point) -> _Point:
        nonlocal gain, probe_e, probe_n
        last_heading = None
        pixels = 0
        for i in range(MAX_AIMS):
            press(FORWARD, NUDGE_SECONDS)
            new, heading = read()
            if _distance(point, new) > 2.2 * NUDGE_SECONDS * SPEED_M_S + .6:
                raise WalkStop("jump", "试探位移异常")
            corridor(new)
            if hypot(*new) > ORIGIN_SLACK_M:
                raise WalkStop("miss", "试探已离开诊断起点")
            if heading is None:
                raise WalkStop("heading", "试探后读不到朝向")
            if last_heading is not None:
                turned = wrap(heading - last_heading)
                if abs(turned) < .5 or abs(turned) >= 150.:
                    raise WalkStop("heading", "转向无响应或朝向翻转")
                measured = pixels / turned
                if not GAIN_MIN <= abs(measured) <= GAIN_MAX:
                    raise WalkStop("heading", "转向增益异常")
                gain = measured
            probe_e += NUDGE_SECONDS * sin(radians(heading))
            probe_n += NUDGE_SECONDS * cos(radians(heading))
            want = _direction(new, target)
            error = wrap(want - heading)
            events.append({"t": round(check() - began, 2), "aim": round(heading, 1),
                           "want": round(want, 1), "gain": round(gain, 2)})
            if abs(error) <= AIM_TOLERANCE_DEG:
                return new
            if i + 1 == MAX_AIMS:
                break
            last_heading, point = heading, new
            pixels = rotate(max(-AIM_STEP_DEG, min(AIM_STEP_DEG, error)) * gain)
        raise WalkStop("aim", "多次转向后仍未对准")

    def correct(error: float) -> None:
        if abs(error) > 78.:
            raise WalkStop("heading", "实际行程与目标方向矛盾")
        if abs(error) > COURSE_TOLERANCE_DEG:
            share = BIG_SHARE if abs(error) >= BIG_ANGLE else COURSE_SHARE
            rotate(max(-CORRECT_DEG, min(CORRECT_DEG, share * error)) * gain)

    def leg(name: str, goal: _Point, previous: _Point, forward: float | None = None) -> tuple[float, _Point, float]:
        nonlocal steps
        outward = name == FORWARD
        label = "out" if outward else "back"
        # 地图定位按网格取整，终点判定允许一个量化单元，但保留真实误差。
        arrival_limit = ARRIVE_M + scale
        start, start_heading = read()
        if start_heading is None:
            raise WalkStop("heading", "换段时方向不明")
        if _distance(start, previous) > ARRIVE_M:
            raise WalkStop("jump", "换段前定位不连续")
        corridor(start)
        if outward and hypot(*start) > ORIGIN_SLACK_M:
            raise WalkStop("origin", "对准后已离开诊断起点")
        if not outward and _distance(start, target) > arrival_limit:
            raise WalkStop("miss", "返程前已偏离终点")
        length = _distance(goal, start)
        if length <= ARRIVE_M:
            raise WalkStop("miss", "距离不足以确认独立行程")
        ue, un = (goal[0] - start[0]) / length, (goal[1] - start[1]) / length
        if not outward:
            if forward is None or abs(wrap(start_heading - forward)) >= 90.:
                raise WalkStop("heading", "缺少去程方向")
            error = wrap(_direction(start, goal) - forward - 180.)
            if abs(error) > COURSE_TOLERANCE_DEG:
                correct(error)
                fresh, facing = read()
                if (facing is None or _distance(start, fresh) > arrival_limit
                        or _distance(fresh, target) > arrival_limit):
                    raise WalkStop("heading", "返程校向后未确认原地定位")

        base = point = start
        prior_heading = start_heading if outward else None
        # 按每个有效位移的方向示数积分，和实测端点差分联合估算本段方向偏差。
        vector_e, vector_n = (probe_e, probe_n) if outward else (0., 0.)
        rate = OUT_RATE if outward else BACK_RATE
        held = along = dot = side = energy = 0.
        for step in range(MAX_STEPS):
            left = length - along
            pulse = STRIDE if left >= 1.65 else TAPER * left
            seconds = round(max(STEP_MIN, min(STEP_MAX, pulse / rate)), 3)
            press(name, seconds)
            steps += 1
            new, heading = read()
            moved = _distance(new, point)
            expect = expected_m(seconds)
            new_along = (new[0] - start[0]) * ue + (new[1] - start[1]) * un
            cross = (new[0] - start[0]) * un - (new[1] - start[1]) * ue
            events.append({"t": round(check() - began, 2), "leg": label, "hold": seconds,
                           "moved": round(moved, 2), "along": round(new_along, 2),
                           "cross": round(cross, 2)})
            if moved > 2.2 * expect + .6:
                raise WalkStop("jump", "位移异常偏大")
            corridor(new)
            if abs(cross) > CROSS_LIMIT_M:
                raise WalkStop("cross", "横向偏离超过 1.2 米")
            if moved < .25 * expect or new_along <= along:
                raise WalkStop("blocked", "进展不足或方向相反")
            if heading is None:
                raise WalkStop("heading", "行进中朝向丢失")
            if prior_heading is not None and abs(wrap(heading - prior_heading)) >= 120.:
                raise WalkStop("heading", "行进朝向翻转")
            prior_heading = heading
            held += seconds
            point, along = new, new_along
            remaining = _distance(point, goal)
            span = _distance(base, point)
            vector_e += seconds * sin(radians(heading))
            vector_n += seconds * cos(radians(heading))
            anchor = initial if outward else start
            de, dn = point[0] - anchor[0], point[1] - anchor[1]
            # 最小二乘拟合平面旋转和尺度。估计点仅用于纠偏，原始位置独立验收。
            dot += vector_e * de + vector_n * dn
            side += vector_n * de - vector_e * dn
            energy += vector_e ** 2 + vector_n ** 2
            if energy <= 1e-10:
                raise WalkStop("heading", "行进方向矛盾")
            predicted = (anchor[0] + (dot * vector_e + side * vector_n) / energy,
                         anchor[1] + (dot * vector_n - side * vector_e) / energy)
            center = (point[0] + CENTER * max(-scale, min(scale, predicted[0] - point[0])),
                      point[1] + CENTER * max(-scale, min(scale, predicted[1] - point[1])))
            course = heading + bearing(side, dot)
            if remaining <= arrival_limit:
                if outward and span < max(.8, 3 * scale):
                    raise WalkStop("heading", "转向后去程位移不足，不能判断返程方向")
                if outward and abs(wrap(course - _direction(base, point))) > 50.:
                    raise WalkStop("heading", "末段实测方向与累计航向冲突")
                return remaining, point, course
            if length - along <= PASS_M:
                raise WalkStop("miss", "已接近终点垂线但未在 0.6 米内到位")
            if along >= BASELINE_M:
                rate = max(5., min(9., along / held * RATE_SCALE))
            early = span >= .95 and abs(cross) >= .68
            if step + 1 < MAX_STEPS and remaining >= 1.25 and (span >= BASELINE_M or early):
                error = wrap(_direction(center, goal) - course)
                if abs(error) > COURSE_TOLERANCE_DEG:
                    correct(error)
                    base = point
        raise WalkStop("steps", "单程步数用尽仍未到位")

    try:
        target = target_offset(line)
        total = hypot(*target)
        if not (type(origin) is tuple and len(origin) == 2 and all(_number(v) for v in origin)
                and _number(scale) and 0 < scale < 5 and _number(dwell) and 0 <= dwell <= TOTAL_SECONDS):
            raise WalkStop("input", "原点、比例或停留时长无效")
        began = stamp()
        point, _ = read()
        if hypot(*point) > ORIGIN_SLACK_M:
            raise WalkStop("origin", "当前位置离诊断原点超过 1 米")
        gain = GAIN_START
        probe_e = probe_n = 0.
        initial = point
        point = aim(point)
        out_error, point, forward = leg(FORWARD, target, point)
        if dwell:
            pause(dwell)
        back_error, _, _ = leg(BACK, (0., 0.), point, forward)
        out_error = reported_error(out_error)
        back_error = reported_error(back_error)
        check()
    except WalkStop as stop:
        # 朝向核对阶段无法确认时，以 miss 结束并保持安全失败语义。行进中的 jump 仍保留为异常位移。
        if stop.code == "heading":
            code, issue = "miss", stop.issue
        else:
            code, issue = stop.code, stop.issue
    finally:
        try:
            released = io.release()
        except Exception:
            released = False
        if released is not True and released is not None:
            code, issue = "release", (f"{issue}，且" if issue else "") + "松键未确认"
    if code == "done":
        try:
            check()
        except WalkStop as stop:
            code, issue = stop.code, stop.issue
    return WalkResult(code, issue, out_error, back_error, steps, tuple(events))


def simulate_offset(east: float, north: float, heading_deg: float, metres: float) -> _Point:
    """测试用：沿给定方位前进后的东、北位移。"""
    return east + metres * sin(radians(heading_deg)), north + metres * cos(radians(heading_deg))

