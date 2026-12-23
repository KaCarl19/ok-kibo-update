"""高度账本：现在的绝对高度大约多少、有多大把握。只做计算，不读画面、不发按键。

传送落地、碰到地面时用真实高度定准（anchor、land），之后照着按键记录（flight_motion.FlightKeys）和游戏自己的算法
一直往下推：谁按的键、为什么按都不重要，看的时候总是「现在」的高度。松键后的惯性也在里面，settled 直接给出
现在松开升降键会停在哪儿。
接口和 terrain_floor.AltitudeTrack 相同（value、fresh、moves、up、down、anchor、climbed、descended），旧代码可以直接用。
"""
from __future__ import annotations

import math
import threading
from collections import deque

from src.kibo.flight_motion import Motion

ANCHOR_SIGMA_M = 1.      # 传送点、平地上的真实高度也有这么点误差
HOVER_ERROR = .015       # 停下来升降：每走 1 米多出这么多误差
SLANT_ERROR = .03        # 边飞边升降：还受镜头俯角影响
PRESS_ERROR_M = .4       # 每按一次，按下松开的时刻差一点
DISTURB_M = 8.           # 顶住、被推了一下
FLOOR_FREE_M = 3.        # 离开地面这么高以后，脚下的地面就不再托着
CHUNK_S = .1
LID_SLACK_M = 4.         # 推算只比头顶的底面高出这么点：是位置慢半拍、多算了一下，不是真的在它上面
PAST_KEEP = 300          # 记住最近这么多小步（约半分钟）的高度，落地时要查碰到那一刻有多高
GAME_STEP_S = .4         # 游戏卡住一下，里面的时间最多只走这么久。2026-12-22 量了 40 次：卡 g 秒，水平就少走 g - 0.4 秒的路
FROZE_ERROR_S = .35      # 卡了多久只能量到这么准


class AltitudeLedger:
    def __init__(self, rates, keys):
        self.rates, self.keys = rates, keys
        self.fresh, self.moves = False, 0
        self._lock = threading.RLock()
        self._motion = Motion()
        self._value = None
        self._past = deque(maxlen=PAST_KEEP)      # 每一小步走完时的样子：(时刻, 高度, 速度, 落脚面, 一共飞了多远, 各种误差)
        self._gaps = []                   # 游戏卡住、里面的时间没走的那些段：[(开始, 结束)]，按先后排好、互不重叠
        self._floor = None                # 站在（落在）这个高度上：不会再往下
        self._lids = [(-math.inf, None)]  # 从什么时候起头顶有东西、最多能到多高：[(时刻, 高度或 None)]
        self._far = 0.
        self._t = self._counted = keys.clock()     # 推到了什么时候；往前飞的路加到了什么时候（重推高度时不再加一遍）
        self._reset_errors(0.)
        self._start = None                # 上次静止着定准（起飞）时的样子：速度和坐骑类别要起飞以后才读得到

    def _reset_errors(self, sigma):
        self._hover = self._slant = 0.    # 上次定准以来各走了多少米（升和降都算）
        self._presses = 0
        self._was_moving = False
        self._other = float(sigma) ** 2
        self._spoiled = False

    # ---- 照按键往前推 ----

    def _sync(self):
        now = self.keys.clock()
        if self._start is not None and self.rates.seen > self._start[2]:
            # 起飞后第一次读到真实速度（传送后坐骑从最低一档起步，和之前记住的不一样；也可能换了一类坐骑）：从起飞重新推一遍
            self._t, ground, _, lifted = self._start
            self._start = None
            self._stand(ground, lifted)
            self._past.clear()
            self._motion.stop()
            self._reset_errors(math.sqrt(self._other))
            self._mark(self._t)
        if now <= self._t:
            return
        for start, stop, forward, vertical in self._running(self.keys.spans(self._t, now)):
            if vertical and not self._was_moving:
                self._presses += 1
            self._was_moving = bool(vertical)
            left = stop - start
            while left > 1e-9:
                step = min(CHUNK_S, left)
                left -= step
                far, rise = self._motion.advance(step, forward, vertical, self.rates.cap, self.rates.pitch, self.rates.model)
                if stop - left > self._counted + 1e-9:
                    self._far += far
                if self._value is None:
                    continue
                lid = self._lid_at(stop - left)
                if lid is not None and rise > 0:
                    rise = max(0., min(rise, lid - self._value)) if self._value <= lid + LID_SLACK_M else rise
                self._value += rise
                if forward:
                    self._slant += abs(rise)
                else:
                    self._hover += abs(rise)
                if self._floor is not None:
                    self._value = max(self._value, self._floor)
                    if self._value > self._floor + FLOOR_FREE_M:
                        self._floor = None
                self._mark(stop - left)
        self._t = now
        self._counted = max(self._counted, now)

    def _mark(self, t):
        self._past.append((t, self._value, self._motion.state, self._floor, self._far,
                           (self._hover, self._slant, self._presses, self._was_moving)))

    def _running(self, spans):
        """按键的每一小段里，去掉游戏卡住的那些时间。"""
        for start, stop, *held in spans:
            for a, b in self._gaps:
                if b <= start or a >= stop:
                    continue
                if a > start:
                    yield (start, a, *held)
                start = min(b, stop)
            if start < stop:
                yield (start, stop, *held)

    def froze(self, start, stop):
        """从 start 到 stop 画面一动不动：游戏卡住了，里面的时间几乎没走，按着的键也没起作用。
        从卡住那一刻重新推一遍。同一次卡顿可以报好几回，只算一次。"""
        try:
            ok = math.isfinite(start) and math.isfinite(stop)
        except TypeError:
            ok = False
        with self._lock:
            self._sync()
            if not ok or self._value is None or not self._past:
                return
            start, stop = max(start + GAME_STEP_S, self._past[0][0]), min(stop, self._t)     # 上次定准以前的不用管
            if any(a <= start and stop <= b for a, b in self._gaps) or not start < stop:
                return
            joined = [(a, b) for a, b in self._gaps if b >= start and a <= stop]
            known = sum(min(b, stop) - max(a, start) for a, b in joined)
            self._gaps = sorted([g for g in self._gaps if g not in joined]
                                + [(min([start, *(a for a, _ in joined)]), max([stop, *(b for _, b in joined)]))])
            self._far -= next(p[4] for p in reversed(self._past) if p[0] <= stop + 1e-9)
            while self._past[-1][0] > start:
                self._past.pop()
            t, self._value, speed, self._floor, far, errors = self._past[-1]
            self._far += far
            self._hover, self._slant, self._presses, self._was_moving = errors
            self._motion = Motion(*speed)
            self._t = t
            if not known:
                held = next((v for a, b, _, v in self.keys.spans(start, stop) if v), 0)
                self._other += (FROZE_ERROR_S * (abs(speed[1]) if held else 0.)) ** 2
            self._sync()

    @property
    def value(self):
        with self._lock:
            self._sync()
            return self._value

    def at(self, when):
        """上次定准以来，when 那一刻推算有多高。落地后要过大半秒才认得出来，这段时间推算还在往下掉。"""
        with self._lock:
            self._sync()
            later = None
            for t, height, *_ in reversed(self._past):
                if t <= when:
                    return height if later is None else height + (later[1] - height) * (when - t) / (later[0] - t)
                later = t, height
            return self._value if later is None else later[1]

    def _lid_at(self, when):
        return next((lid for t, lid in reversed(self._lids) if t < when), None)

    def lid(self, metres):
        """头顶有东西：人到不了 metres 以上，按多久都一样；None 是头顶空着。
        推算比它高出一点，是刚才多算了，压回来；高出很多，说明人在它上面，不管它。"""
        with self._lock:
            self._sync()
            metres = None if metres is None else float(metres)
            if metres != self._lids[-1][1]:
                oldest = min(self._t, self._start[0]) if self._start else self._t
                while len(self._lids) > 1 and self._lids[1][0] < oldest:
                    self._lids.pop(0)
                self._lids.append((self._t, metres))
            if metres is not None and self._value is not None and metres < self._value <= metres + LID_SLACK_M:
                self._value = metres
                self._start = None

    def lowest(self, seconds):
        """最近这么久里推算到过的最低处（上次定准以来）；不知道高度时返回 None。"""
        with self._lock:
            self._sync()
            return None if self._value is None else min([self._value, *(h for t, h, *_ in self._past if t >= self._t - seconds)])

    @property
    def far(self):
        """按算法一共往前飞了多少米（没被挡住的话）。"""
        with self._lock:
            self._sync()
            return self._far

    def settled(self, forward=True):
        """现在就松开升降键，会停在多高。forward：松开后接着往前飞。"""
        with self._lock:
            self._sync()
            if self._value is None:
                return None
            end = self._value + self._motion.settle(self.rates.cap, self.rates.pitch, forward, self.rates.model)
            lid = self._lids[-1][1]
            if lid is not None and self._value <= lid + LID_SLACK_M:
                end = min(end, max(lid, self._value))
            return end if self._floor is None else max(end, self._floor)

    @property
    def sigma(self):
        """推算高度的误差（米，约三分之二的把握在这以内）。"""
        with self._lock:
            self._sync()
            if self._value is None:
                return math.inf
            steady = HOVER_ERROR * self._hover + SLANT_ERROR * self._slant
            return math.sqrt(self._other + steady ** 2 + self._presses * PRESS_ERROR_M ** 2)

    # ---- 定准 ----

    def _stand(self, ground, lifted):
        """静止在 ground 这么高的地面上；lifted() 是召唤坐骑已经把人带高了多少，带高了脚下就没有东西托着。"""
        rise = lifted() if lifted else 0.
        self._value, self._floor = ground + rise, None if rise > 0 else ground

    def anchor(self, metres, sigma=ANCHOR_SIGMA_M, rest=False, lifted=None):
        """现在的高度就是 metres。rest：人是静止的（传送落地、刚骑上），metres 是脚下；
        lifted：召唤坐骑带高了多少，要看是哪一类坐骑，起飞认出来以后会再问一遍。"""
        if type(metres) not in (int, float) or not math.isfinite(metres):
            return
        with self._lock:
            self._sync()
            self._value, self.fresh, self._floor = float(metres), True, None
            self._lids = [(-math.inf, None)]
            self._past.clear()
            self._reset_errors(sigma)
            self._start = None
            if rest:
                self._motion.stop()
                self._stand(float(metres), lifted)
                self._start = self._t, float(metres), self.rates.seen, lifted
            self._mark(self._t)
            self.moves += 1

    def land(self, metres, sigma=ANCHOR_SIGMA_M, stood=False):
        """垂直降到了地面：游戏里的速度还在往下，只是被地面挡着，再起飞时要先转过来。stood：游戏已经让人站住，速度是 0。"""
        if type(metres) not in (int, float) or not math.isfinite(metres):
            return
        with self._lock:
            self.anchor(metres, sigma)
            if stood:
                self._motion.stop()
            self._floor = self._value
            self._past.clear()
            self._mark(self._t)

    def bump(self, metres, sigma):
        """停下来升时顶到了头上的东西：就停在 metres 高，松键后的惯性也被挡着。"""
        with self._lock:
            self.anchor(metres, sigma)
            self._motion.stop()
            self._past.clear()
            self._mark(self._t)

    def at_least(self, metres):
        """人不可能在地面以下：推算低于这里的地面就抬上来。"""
        with self._lock:
            self._sync()
            if self._value is not None and metres > self._value:
                self._value = float(metres)
                self._start = None

    def lose(self):
        with self._lock:
            self._sync()
            self._value, self.fresh, self._floor, self._start = None, False, None, None
            self._lids = [(-math.inf, None)]
            self._past.clear()
            self._reset_errors(0.)
            self.moves += 1

    def disturb(self, metres=DISTURB_M):
        """顶住、被推了一下：高度没那么有把握了。同一次定准之后只加一回。"""
        with self._lock:
            if self._value is not None and not self._spoiled:
                self._other += metres ** 2
            self._spoiled, self._start = True, None

    def undo(self, since):
        """从 since 起按的升降键没起作用（人卡住了，游戏没让动）：高度退回那时候，也没那么有把握了。"""
        with self._lock:
            self._sync()
            if self._value is None:
                return
            self._value = self.at(since)
            self._motion.stop()
            self._past.clear()
            self._mark(self._t)
            self.disturb()

    # ---- 旧接口：照按键已经推过了，只记「动过」 ----

    @property
    def up(self):
        return self.rates.vertical(1, False, rest=True)

    @property
    def down(self):
        return self.rates.vertical(-1, False, rest=True)

    def moved(self, hold=None, forward=None):
        self.fresh = False
        self.moves += 1

    def climbed(self, seconds):
        self.moved()

    def descended(self, seconds, rate=None):
        self.moved()
