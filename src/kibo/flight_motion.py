"""坐骑在空中怎么动：照游戏自己的算法推算。只做计算，不读画面、不发按键。

2026-12-22 从游戏程序里读出的算法（森彩灵蝶这类悬挂坐骑，人挂在下面）：
  想去的方向 = 归一（镜头朝向 + 上或下）；只按前进时不管镜头俯仰，平着飞。
  每一帧：速度 += 20 米/秒² × 方向 × 时间，再压到速度上限；什么都不按就按 20 米/秒² 刹停。
同一天专门飞了两分钟核对（六次从平地起飞、做各种动作、再降回地面，每次升降 36 到 70 米）：
推出来的高度平均只差 2 米多，水平距离差 3 米以内。

要紧的是方向转过来需要时间：松开升降键以后人还会接着升降一段。停下原地升一次，会比「速度 × 时间」多走约 5 米；
2026-12-22 之前没算这一段，斜着升的比例也记低了，飞一分钟高度能差 28 米。

飞行坐骑（龙、鹰、鳐，骑在背上的）2026-12-23 标定过两只：停稳了再按升降，固定 5.5 米/秒；边飞边按、松开前进紧接着按，和悬挂坐骑一样算。
十六个动作，平均差 0.7 米，最多 1.7 米。那以前一律当 5.5：边飞边升多记三成半，边飞边降少记三成。
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque

HANG, FIXED = "吊挂", "固定"      # 两类坐骑：竖直方向也能飞到全速；停稳了再升降时竖直速度固定
ACCEL = BRAKE = 20.              # 米/秒²（游戏配置 maxAcceleration、brakingDecelerationFlying）
FIXED_MPS = 5.5
REST_S = .04                      # 空出过这么久什么都没按，就算停稳了（游戏一帧）。实机：只隔几毫秒的不算，隔 0.12 秒的算
REST_GAP_S = .12                  # 骑在背上的坐骑：松开前进后空这么久再按升降，游戏每次都当停稳了。不空的话全看碰没碰上换帧，时快时慢
STEP_S = .02
PITCH_MAX_DEG = 40.
CAP_MIN = 1.
SUMMON_S, SUMMON_MPS = .35, 8.9   # 长按空格召唤坐骑：按下这么久坐骑才出来；刚出来是最低一档速度
REST_BACK_S = 60.                 # 停没停稳往回看这么久的按键
DOUBLE_TAP_S = SUMMON_S + 1.2     # 能跑能飞的坐骑站在地上双击空格起飞，和长按召唤这么久带得一样高（12-10 标定过两只：按住上升 1.16、1.17 秒）


def _pitch(value):
    ok = type(value) in (int, float) and math.isfinite(value)
    return math.radians(min(PITCH_MAX_DEG, max(-PITCH_MAX_DEG, value))) if ok else 0.


def aim(pitch_deg, forward, vertical):
    """按着这些键时想往哪边飞：(水平, 竖直)，合起来长 1；什么都不按是 (0, 0)。pitch_deg 是镜头低头的角度。"""
    if not vertical:
        return (1., 0.) if forward else (0., 0.)
    if not forward:
        return 0., float(vertical)
    a = _pitch(pitch_deg)
    h, v = math.cos(a), vertical - math.sin(a)
    size = math.hypot(h, v)
    return h / size, v / size


def vertical_share(pitch_deg, direction):
    """按着前进再升（1）或降（-1），稳定以后竖直速度占飞行速度的比例，正数。"""
    return abs(aim(pitch_deg, True, direction)[1])


def slope(pitch_deg, direction):
    """按着前进升降时，每往前 1 米升降多少米，正数。"""
    share = vertical_share(pitch_deg, direction)
    return share / math.sqrt(max(.01, 1. - share * share))


def _rest_top(kind, cap):
    """站着升降，稳定以后多快：骑在背上的固定 5.5，悬挂的和平飞一样。"""
    return FIXED_MPS if kind == FIXED else max(CAP_MIN, cap)


def gain(kind, pitch_deg, cap, direction, seconds, forward, rest=False):
    """按升降键 seconds 秒，一共升降多少米（向上为正，松键后的惯性也算在内）。
    默认松开后接着往前飞。forward 表示边飞边按；rest 且不按前进时，从站稳按到松键后停稳。
    方向以 20 / 速度 的快慢转过去，速度大小不变，所以有现成的公式。"""
    if seconds <= 0:
        return 0.
    if rest and not forward:
        top = _rest_top(kind, cap)
        # 加速和刹车一样快，起步少走的距离正好由松键后的惯性补上。
        return direction * (top * seconds if seconds >= top / ACCEL else ACCEL * seconds ** 2)
    cap = max(CAP_MIN, cap)
    k = ACCEL / cap
    target = math.asin(vertical_share(pitch_deg, direction)) if forward else math.pi / 2
    left = max(1e-12, 2 * math.atan(math.tan(target / 2) * math.exp(-min(40., k * seconds))))   # 松键时离目标方向还差多少
    turned = target - left
    rise = math.sin(target) * math.log(math.sin(target) / math.sin(left)) - math.cos(target) * turned
    return direction * cap / k * (rise + turned)


def seconds_for(kind, pitch_deg, cap, direction, metres, forward, rest=False):
    """要升（降）metres 米该按多久。默认松开后接着往前飞；rest 且不按前进时，算从站稳到松键后停稳。"""
    if not metres > 0:
        return 0.
    if rest and not forward:
        top = _rest_top(kind, cap)
        return metres / top if metres >= top * top / ACCEL else math.sqrt(metres / ACCEL)
    low, high = 0., metres / (max(CAP_MIN, cap) * (vertical_share(pitch_deg, direction) if forward else 1.)) + .05
    for _ in range(24):
        middle = (low + high) / 2
        if abs(gain(kind, pitch_deg, cap, direction, middle, forward)) < metres:
            low = middle
        else:
            high = middle
    return high


def summon_rise(kind, held):
    """长按空格 held 秒召唤坐骑：坐骑出来以后空格还按着，人一共升了多少米（松键后的惯性算在内）。
    2026-12-22 实机：站在蛋旁边按 1.5 秒，低头看图标上写的米数，五次都是 10 米上下。"""
    return max(0., held - SUMMON_S) * (FIXED_MPS if kind == FIXED else SUMMON_MPS)


def summon_hold(kind, metres):
    """反过来：想让坐骑一出来就升到离脚下 metres 米，长按空格要按多久。"""
    return SUMMON_S + max(0., metres) / (FIXED_MPS if kind == FIXED else SUMMON_MPS)


class Motion:
    """现在的速度（米/秒）：水平一份、竖直一份（向上为正），还有停稳了没有。"""

    def __init__(self, vh=0., vz=0., rest=True):
        self.vh, self.vz = float(vh), float(vz)
        self.rest, self._idle = bool(rest), 0.          # 上次按前进以来，空出过一刻什么都没按没有；这会儿空了多久

    @property
    def state(self):
        """现在的样子，Motion(*state) 就能接着算。"""
        return self.vh, self.vz, self.rest

    def stop(self):
        self.vh = self.vz = 0.
        self.rest, self._idle = True, 0.

    def _press(self, seconds, forward, vertical):
        """按着这些键过了 seconds 秒，停稳了没有。"""
        self._idle = 0. if forward or vertical else self._idle + seconds
        self.rest = not forward and (self.rest or self._idle >= REST_S)

    def advance(self, seconds, forward, vertical, cap, pitch_deg, kind=HANG):
        """按着这些键过 seconds 秒，返回 (往前走了多少米, 升了多少米)。"""
        if not seconds > 0:
            return 0., 0.
        cap = max(CAP_MIN, cap)
        self._press(seconds, forward, vertical)
        steps = max(1, math.ceil(seconds / STEP_S - 1e-9))
        dt, far, rise = seconds / steps, 0., 0.
        if kind == FIXED and vertical and self.rest:
            for _ in range(steps):
                h, z = self.vh, self.vz
                self.vh += max(-BRAKE * dt, min(BRAKE * dt, -h))
                self.vz += max(-BRAKE * dt, min(ACCEL * dt, FIXED_MPS * vertical - z))
                far += (h + self.vh) / 2 * dt
                rise += (z + self.vz) / 2 * dt
            return far, rise
        dh, dz = aim(pitch_deg, forward, vertical)
        push = bool(forward or vertical)
        for _ in range(steps):
            h, z = self.vh, self.vz
            if push:
                nh, nz = h + ACCEL * dh * dt, z + ACCEL * dz * dt
                size = math.hypot(nh, nz)
                if size > cap:
                    nh, nz = nh * cap / size, nz * cap / size
            else:
                size = math.hypot(h, z)
                keep = max(0., 1. - BRAKE * dt / size) if size > 1e-9 else 0.
                nh, nz = h * keep, z * keep
            far += (h + nh) / 2 * dt
            rise += (z + nz) / 2 * dt
            self.vh, self.vz = nh, nz
        return far, rise

    def settle(self, cap, pitch_deg, forward=True, kind=HANG):
        """现在松开升降键，还会再升降多少米。forward：松开后接着往前飞。"""
        if abs(self.vz) < .02:
            return 0.
        return Motion(*self.state).advance(3.5, forward, 0, cap, pitch_deg, kind)[1]


class FlightKeys:
    """前进、上升、下降三个键各在什么时候按下、松开。真正按键的地方每次记一笔，高度就照着这个推。
    drop_s：子会话输入助手这么久没收到命令，会自己把键全部松开。可以在几个线程里同时用。"""
    NAMES = ("forward", "up", "down")
    KEEP = 800

    def __init__(self, clock=time.monotonic, drop_s=None):
        self.clock, self.drop_s = clock, drop_s
        self._lock = threading.RLock()
        self._held = set()
        self._heard = -math.inf
        self._on, self._off = {}, {}            # 每个键最近一次按下、松开的时刻
        self._base = (False, 0)                 # 最早那一笔之前按着什么
        self._events = deque()                  # (时刻, 按着前进, 升降)

    def __len__(self):
        return len(self._events)

    def _state(self):
        return "forward" in self._held, ("up" in self._held) - ("down" in self._held)

    def _write(self, t):
        state = self._state()
        if state == (self._events[-1][1:] if self._events else self._base):
            return
        self._events.append((t, *state))
        while len(self._events) > self.KEEP:
            self._base = self._events.popleft()[1:]

    def _hear(self, t):
        """收到新命令：上一条命令之后隔得太久，中间助手已经自己松过键了。"""
        if self.drop_s is not None and self._held and t > self._heard + self.drop_s:
            self._let_go(self._heard + self.drop_s)
            self._write(self._heard + self.drop_s)
        self._heard = max(self._heard, t)

    def _let_go(self, t):
        self._off.update(dict.fromkeys(self._held, t))
        self._held.clear()

    def key(self, name, on, t=None):
        if name not in self.NAMES:
            return
        with self._lock:
            t = self.clock() if t is None else t
            self._hear(t)
            if on and name not in self._held:
                self._held.add(name)
                self._on[name] = t
            elif not on and name in self._held:
                self._held.discard(name)
                self._off[name] = t
            self._write(t)

    def clear(self, t=None):
        with self._lock:
            t = self.clock() if t is None else t
            self._hear(t)
            self._let_go(t)
            self._write(t)

    def alive(self, t=None):
        """给助手发过别的命令：它的计时重新开始。"""
        with self._lock:
            self._hear(self.clock() if t is None else t)

    def since(self, name):
        """这个键从什么时候一直按到现在；没按着返回 None。"""
        with self._lock:
            dropped = self.drop_s is not None and self.clock() > self._heard + self.drop_s
            return self._on[name] if name in self._held and not dropped else None

    def pressed(self, name):
        """这个键最近一次按下的时刻；没按过返回 None。"""
        with self._lock:
            return self._on.get(name)

    def let_go(self, name):
        """这个键最近一次松开的时刻；没松过返回 None。"""
        with self._lock:
            return self._off.get(name)

    def spans(self, start, stop):
        """start 到 stop 之间按键没变的每一小段：(开始, 结束, 按着前进, 升降)。"""
        with self._lock:
            events = list(self._events)
            state = self._base
            if self.drop_s is not None and self._held and stop > self._heard + self.drop_s:
                events.append((self._heard + self.drop_s, False, 0))
        out, t = [], start
        for when, *new in events:
            if when >= stop:
                break
            if when > t:
                out.append((t, when, *state))
                t = when
            state = tuple(new)
        if stop > t:
            out.append((t, stop, *state))
        return out

    def rested(self, t=None):
        """现在按着的这一下升降，是停稳了才按的吗（见 Motion.rest）。"""
        t, motion = self.clock() if t is None else t, Motion()
        for start, stop, forward, vertical in self.spans(t - REST_BACK_S, t):
            motion._press(stop - start, forward, vertical)
        return motion.rest

    def forward_at(self, t):
        return self.spans(t, t + 1e-6)[0][2]
