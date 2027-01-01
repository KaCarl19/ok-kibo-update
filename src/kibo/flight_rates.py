"""这只坐骑现在飞多快、是哪一类：从画面上的速度读数认出来。只做计算，不读画面、不发按键。

速度读数（speed_gauge.read_speed，厘米/秒）是游戏想让角色飞的速度，不是真的移动了多少：2026-12-22 标定飞行里
人已经落到地面、还按着下降，读数仍是 935、1024。所以它只用来知道「飞多快」，有没有碰到东西看画面和小地图。
- 悬挂坐骑（笑面蝠、森彩灵蝶、怯影之翼、飞信雀）：往哪个方向飞都是同一个速度。读数会自己一档一档往上涨（891、935、980、1024，每档 5%，
  约 10 秒一档），不是换了坐骑。
- 飞行坐骑（龙、鹰、鳐，一共 9 只）：停稳了再升降时固定 550，飞着接着按还是飞行速度。所以只有停稳了按的那一下才看得出是哪一类。
- 苗鸡、菜鸡只能滑翔，往上飞不了，用来跑图只会一直往下掉（ClimbProof）。
升降多少米由 flight_motion 按游戏的算法推，约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import json
import math
import os
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path

from src.kibo import flight_motion as motion
from src.kibo.flight_motion import FIXED, FIXED_MPS, HANG
from src.kibo.sky_view import sees_sky
from src.kibo.still_watch import SETTLE_S, SLOWED

LEVEL_DEFAULT_MPS = 10.
MIN_CM, MAX_CM = 200, 2500
FIXED_BAND_CM = 12
READ_LAG_S = .9          # 按下这么久以后读数才跟得上（画面上的数字是慢慢变过去的）
STOP_CONFIRM_S = .12     # 往下降：画面停住这么久就算碰到了
SLOW_CONFIRM_S = .35     # ……只是慢到刚才的四分之一，要这么久：眼前晃过近的东西以后也会一下子慢下来。2026-12-23 实飞这样错过几次，一次把高度改低二十多米
UP_CONFIRM_S = .2        # 往上升：慢下来不算，要真的停住、停这么久
NEVER_MOVED_S = 1.2      # 按了这么久画面一直没动过：本来就顶着东西、站在地上
IDLE_CM = 100            # 读数不到这么多：游戏没让人动（卡在枝叶里、按键没生效）
IDLE_S, IDLE_COUNT = 1.2, 5   # 按了这么久、连着这么多次都是这样才算。实飞 441 次按键：正常的 0.66 秒内都涨到 200 以上
MOVED_S = 1.             # 读数是按了这么久以后才掉下去的：不是没起作用，是到限高、落地站住了。按下之前平飞剩下的读数半秒就没了
BLIND_S = .45            # 隔了这么久才又读到数，中间升降过没有就不知道了
EVEN_S, EVEN_SHARE = .75, .025  # 升的时候，读数要有这么久没变过（差不到这个比例），画面停住才说明头顶有东西。
                                # 刚落地就升：人先掉头，镜头又正好停稳，画面会静一下。2026-12-22 三趟里十次当成了到顶，高度少算 10–17 米


class FlightRates:
    """这只坐骑现在的速度（米/秒）。速度涨档、换坐骑都跟着读数走。"""

    def __init__(self, store=None):
        self.level = None
        self.kind = None              # HANG 或 FIXED，停下来升降过才知道
        self.sure = False             # 类别是这一趟亲眼认的，不是从文件里读来的上一趟
        self.pitch = 0.               # 镜头低头多少度
        self.seen = 0                 # 读数一共确认过多少次速度
        self.starts = 0               # 从最低一档重新起步过几次
        self.store = Path(store) if store else None
        self._recent = deque(maxlen=10)
        last = self._read().get("last")
        if (isinstance(last, list) and len(last) == 2 and last[0] in (HANG, FIXED)
                and type(last[1]) in (int, float) and MIN_CM <= last[1] * 100 <= MAX_CM):
            self.kind, self.level = last[0], float(last[1])   # 多半还是上次那只：先这么用，读数会马上改过来

    def _read(self):
        try:
            raw = json.loads(self.store.read_text(encoding="utf-8")) if self.store else {}
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self):
        if self.store is None or self.level is None or self.kind is None:
            return
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            temp = self.store.with_name(self.store.name + ".tmp")
            temp.write_text(json.dumps({"last": [self.kind, round(self.level, 3)]}, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, self.store)
        except OSError:
            pass  # 存不下只是下次重新认

    # ---- 认速度 ----

    def fresh_start(self):
        """传送、重新骑乘：坐骑从最低一档速度起步，之前的读数不能再用。"""
        self._recent.clear()
        self.starts += 1

    def learn_level(self, reading):
        """飞行中的读数。最近 10 次里同一个值出现 3 次才采信。"""
        if type(reading) is not int or not MIN_CM <= reading <= MAX_CM:
            return
        self._recent.append(reading)
        value, count = max(Counter(self._recent).items(), key=lambda row: (row[1], self._recent[-1] == row[0]))
        if list(self._recent)[-3:] == [reading] * 3:
            value, count = reading, 3            # 刚涨了一档：连着三次一样就跟上，不等旧读数过期
        if count >= 3:
            self.level = value / 100
            self.seen += 1

    def learn_hover(self, reading):
        """停稳了再升降、读数已经稳定：看得出是哪一类坐骑。"""
        if type(reading) is not int or not MIN_CM <= reading <= MAX_CM:
            return
        if abs(reading - FIXED_MPS * 100) <= FIXED_BAND_CM:
            self.kind = FIXED
        else:
            self.kind, self.level = HANG, reading / 100
        self.sure = True
        self.seen += 1

    def learn_slanted(self, reading):
        """飞着升降、读数已经稳定：哪一类都是全速，看不出是哪一类。"""
        if type(reading) is int and MIN_CM <= reading <= MAX_CM:
            self.level = reading / 100
            self.seen += 1

    # ---- 用速度 ----

    @property
    def cap(self):
        return self.level or LEVEL_DEFAULT_MPS

    @property
    def model(self):
        """flight_motion 要的坐骑类别；还没认出来先当悬挂坐骑。"""
        return self.kind or HANG

    @property
    def pauses(self):
        """停下来升降之前要不要先空一下（REST_GAP_S）：认准了是骑在背上的才要。"""
        return self.kind == FIXED

    def vertical(self, direction, forward, rest=False):
        """按着升降键、稳定以后的竖直速度（米/秒，正数）。rest：停稳了才按的。"""
        if self.kind == FIXED and rest and not forward:
            return FIXED_MPS
        return self.cap * (motion.vertical_share(self.pitch, direction) if forward else 1.)

    def slope(self, direction):
        """按着前进升降时，每往前 1 米升降多少米。"""
        return motion.slope(self.pitch, direction)

    def horizontal(self, direction):
        """按着前进升降时还剩多少水平速度。"""
        return self.vertical(direction, True) / self.slope(direction)

    def gain(self, direction, seconds, forward, rest=False):
        """平飞中按 seconds 秒，连松键后的惯性一共升降多少米，向上为正。rest：停稳了才按的。"""
        return motion.gain(self.model, self.pitch, self.cap, direction, seconds, forward, rest)

    def seconds(self, direction, metres, forward, rest=False):
        """平飞中要升降 metres 米该按多久。rest：停稳了才按的。"""
        return motion.seconds_for(self.model, self.pitch, self.cap, direction, metres, forward, rest)


STEADY_S = 15            # 平飞读数在同一档上这么多秒没变，才算加速到头。中间那几档，跑整张图的 4 趟里最多停 9 秒


class Pace:
    """这一趟骑的这只加速到头以后飞多快。一秒叫一次 feed。"""

    def __init__(self):
        self.best = 0.
        self._stretch, self._seen, self._held = None, 0, 0

    def feed(self, level, seen, starts):
        """都照抄 FlightRates 的。又有了更快的稳定速度，返回它，不然是 None。停着的时候 seen 不涨，不算在里面。
        重新骑上又从最低一档起步，几段短飞行不能加在一起，不然最低那一档就当成它的速度了。"""
        fresh, self._seen = seen != self._seen, seen
        if self._stretch != (level, starts):
            self._stretch, self._held = (level, starts), 0
        self._held += fresh
        if not level or level <= self.best or self._held < STEADY_S:
            return None
        self.best = level
        return level


FLY_LEAST_CM = 500       # 停下来往上升时，会飞的坐骑读数最慢也有 550；比这还慢就是没往上飞
GLIDE_APART_M = 15.      # 隔开这么远算另一处


class ClimbProof:
    """骑的这只会不会往上飞。会飞的也有升不动的时候（卡在枝叶里、顶着石板、到了限高），所以这一趟只要亲眼看它升过一次，就再也不疑心；
    一次都没升起来过，在两处各试过两次以上，或者边滑边试过四处，才说它不会飞。"""

    def __init__(self):
        self.rose, self.places = False, []             # places：[在哪, 在那里试了几次]

    def feed(self, hold, x, y):
        """停下来按完一次上升叫一声；x、y 是在哪里，按米算。断定它不会飞时返回 True。"""
        if self.rose or hold.forward or hold.reading is None and not hold.idle:       # 读数没看清的不算
            return False
        if not hold.idle and hold.reading >= FLY_LEAST_CM:
            self.rose = True
            return False
        place = next((one for one in self.places if math.dist(one[0], (x, y)) < GLIDE_APART_M), None)
        if place is None:
            place = [(x, y), 0]
            self.places.append(place)
        place[1] += 1
        return sum(tries >= 2 for _, tries in self.places) >= 2 or len(self.places) >= 4


@dataclass(frozen=True)
class Hold:
    metres: float            # 按算法这一按升降了多少（含惯性），向上为正；被挡住时没有意义
    blocked: bool            # 中途停住了：碰到地面、障碍或限高
    reading: int | None      # 稳定读数（厘米/秒）
    forward: bool = False    # 是不是按着前进
    still_s: float = 0.      # 碰到东西时，松键前画面已经停住多少秒
    idle: bool = False       # 这一按没起作用：从一开始读数就是 0，人没动
    last: int | None = None  # 松键前最后看到的读数：落地后掉到 0，说明游戏让人站住了
    moved: bool | None = None    # 这一按里画面明显动过没有；没看、看不出来是 None
    sky: bool | None = None      # 停着按的：看出镜头朝着天没有（sky_view.sees_sky），说不准是 None
    went: float | None = None    # 真升降了多少米：碰到东西以后还按着的那一截不算；None 就是 metres


class HoldWatch:
    """一次按住升降键：边按边认速度，看画面有没有停住。sample 返回 True 表示已经碰到东西，应该松键。"""

    def __init__(self, rates, direction, forward, roof=True, rest=True):
        """rest：停稳了才按的。飞着紧接着按的，读数一直是飞行速度，看不出是哪一类坐骑。
        roof：往上升时，数据里头顶有没有东西（含限高），说不准就当有。头顶是空的就不看画面：满眼远山的地方，升着画面也几乎不动。
        头顶真有东西，也只认画面停死：升过崖顶画面会一下子慢下来。2026-12-22 一天里判成「顶到了」的二十多次，
        真顶到的都是数据里有的石板和限高，其余全是误判，每次少算十来米。"""
        self.rates, self.direction, self.forward, self.rest = rates, direction, bool(forward), bool(rest) and not forward
        self.confirm_s, self.slowed = (UP_CONFIRM_S, 0.) if direction > 0 else (STOP_CONFIRM_S, SLOWED)
        self.looks = not self.forward and (direction < 0 or bool(roof))
        self.steady = deque(maxlen=3)
        self.reading, self.log = None, []        # log：一眼一行 (按下多久, 读数, 画面停住多久, 挪了几像素)，叫它的那边记
        self.blocked = self.idle = self._ended = False
        self.still, self._low, self._low_t, self._read_t = 0., 0, 0., 0.
        self.lost = 0.                   # 其中游戏卡住、不算数的秒数
        self.last = self._level = None   # 最后看到的读数；读数现在稳在多少
        self.moved = None
        self._going = False              # 这一按里人动起来过：读数到过 100
        self._even = EVEN_S              # 从什么时候稳住的；一直读不到数，就当按下一会儿以后才稳

    def sample(self, reading, t, still=None, moved=False, stopped=True):
        """reading 速度读数；still 画面已经停住多少秒（看不出来是 None）；moved 这一按里画面动过没有；stopped 是真停死了，不只是慢下来。"""
        if type(reading) is int and MIN_CM <= reading <= MAX_CM and t >= READ_LAG_S:
            self.steady.append(reading)
            if list(self.steady) == [reading] * 3 and reading != self.reading:
                self.reading = reading
                (self.rates.learn_hover if self.rest else self.rates.learn_slanted)(reading)
        if type(reading) is int:
            if self._level is None or abs(reading - self._level) > EVEN_SHARE * max(reading, self._level):
                self._even, self._level = 0. if self._level is None else t, reading
            self.last, self._going = reading, self._going or reading >= IDLE_CM
        if still is not None:
            self.moved = bool(moved)
        rising = self.direction < 0 or t - self._even >= EVEN_S and (self._level is None or self._level >= IDLE_CM)
        # 只是慢下来的多等一会儿；读数也掉下去了，是游戏已经让人站住，不用等
        slowing = moved and not stopped and not (self._going and self.last < IDLE_CM)
        if self.looks and rising and still is not None and still >= (NEVER_MOVED_S if not moved else SLOW_CONFIRM_S if slowing else self.confirm_s):
            self.blocked, self.still = True, still
        if type(reading) is int:
            if t - self._read_t > BLIND_S and self.moved is not False:       # 中间一段没读到数，前面那几个 0 不能和现在的接在一起算。画面看得出一直没动的，照样是按了没用
                self._low = 0
            self._read_t = t
            self._low, self._low_t = (self._low + 1, self._low_t if self._low else t) if reading < IDLE_CM else (0, 0.)
            if t >= IDLE_S and self._low >= IDLE_COUNT:
                if self._low_t < MOVED_S:
                    self.idle, self.blocked = True, False
                else:                    # 边飞边升降的，有没有顶住由导航看位置，这里只松键
                    self._ended = True
                    if not self.forward:
                        self.blocked, self.still = True, max(self.still, t - self._low_t)
        return self.blocked or self.idle or self._ended

    def finish(self, held):
        held = max(0., held - self.lost) if type(held) in (int, float) and math.isfinite(held) else 0.
        gain = 0. if self.idle else self.rates.gain(self.direction, held, self.forward, self.rest)
        went = gain
        if self.blocked:                         # 画面动过的，碰到以后镜头还要一会儿才停稳
            free = held - self.still - (SETTLE_S if self.moved else 0.)
            went = self.rates.gain(self.direction, free, self.forward, self.rest) if free > 0. else 0.
        return Hold(gain, self.blocked, self.reading, self.forward, self.still, self.idle, self.last, self.moved,
                    sees_sky(self.log, held, self.forward), went)
