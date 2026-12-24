"""贴地飞行时什么时候升、什么时候降。只做计算，不读画面、不发按键。

输入是前方一段路每一站「至少要飞多高」（exact_ground.Ahead）、松开升降键后会停在的绝对高度
（altitude_ledger.settled，惯性已经算进去）和这只坐骑的真实升降速度（flight_rates.FlightRates）。
优先边飞边升降，来不及才停下原地升。约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

REACT_S = .5            # 从决定到真正开始升的时间
UP_MARGIN = .75         # 提前量：按实际爬升能力的这么多来安排，留点余地
SLACK_M = 2.            # 差这点不值得按键
AIM_M = 2.              # 升到比需要再高这么多，省得马上又要升
BAND_M = 6.             # 高出这么多才降
KEEP_M = 2.             # 降完还要比需要的高这么多
HOLD_AHEAD_M = 40.      # 这么近之内又要升回来的小谷，不降下去
PULSE_S = 1.2           # 边飞边升降一次最多按这么久，按完重新看
PULSE_MIN_S = .3
HOVER_MIN_S = .15       # 停下来升，惯性会多带几米，按得比边飞边升短
HOVER_MAX_S = 6.        # 停下原地升一次最多这么久
HOVER_AIM_M = 3.        # 停下来升：升到「之后边飞边升不会太低」再多这么点，剩下的边飞边补
CEILING_M = 1.5         # 离限高面留这么多
STILL_AIM_M, STILL_MOST_M = 4., 25.     # 只许停下来升降的时候：升到比需要再高这么多，一次最多升降这么多
STILL_LEAST_M, STILL_NEAR_M = 8., 30.   # ……多出这么多才停下来降，降完这么近之内不用再升回来
SIGMA_FREE_M = 2.       # 高度误差在这以内不额外加高；再大就按多出来的八成当作自己更低
TOUCH_SIGMA_M = 6.      # 误差攒到这么大，找块平地轻点一下重新定准
TOUCH_FLAT_M = 8        # 平地：这么大半径内（滑过去停在哪里，只能估到两三米）
TOUCH_RELIEF_M = 1.5    # ……高差不超过这么多
TOUCH_HIGH_M = 45.      # 离地比这还高就不点，等飞低了再说


@dataclass(frozen=True)
class Move:
    direction: int       # 1 升，-1 降
    seconds: float
    hover: bool          # True：松开前进，原地升
    why: str


def cautious(z, sigma):
    """高度没把握时，当作比推算的低一些，宁可飞高。"""
    return z if not math.isfinite(sigma) else z - .8 * max(0., sigma - SIGMA_FREE_M)


def can_touch(ground, x, y, z, sigma):
    """这里适不适合轻点地面校准高度：误差够大、脚下是一小片平地、不是水面、上下都没东西挡。"""
    if z is None or not math.isfinite(sigma) or sigma < TOUCH_SIGMA_M:
        return False
    hit = ground.tagged(x, y)
    if not hit or hit[0][1] != 0 or not 0 < z - hit[0][0] <= TOUCH_HIGH_M or ground.obstacle(x, y) is not None:
        return False
    r = TOUCH_FLAT_M / ground.scale
    around = [ground.surface(x + r * dx, y + r * dy) for dx, dy in
              ((1, 0), (-1, 0), (0, 1), (0, -1), (.7, .7), (.7, -.7), (-.7, .7), (-.7, -.7), (.5, 0), (-.5, 0), (0, .5), (0, -.5))]
    return None not in around and max(around + [hit[0][0]]) - min(around + [hit[0][0]]) <= TOUCH_RELIEF_M


class _Outlook:
    """前方一段路对现在高度的要求。"""

    def __init__(self, ahead, rates, limit_y):
        ok = np.isfinite(ahead.need)
        self.known = bool(ok.any())
        if not self.known:
            return
        self.s, self.need, self.cap, self.floor = ahead.s[ok], ahead.need[ok], ahead.cap[ok], ahead.floor[ok]
        if limit_y is not None:
            self.need, self.floor = (np.minimum(v, limit_y - CEILING_M) for v in (self.need, self.floor))
        self.rates, self.react = rates, rates.cap * REACT_S
        self.slope, self.down_slope, self.down_h = rates.slope(1), rates.slope(-1), rates.horizontal(-1)
        self.lead = np.maximum(0., self.s - self.react)          # 反应过来之后还剩多少路可以升
        self.wanted = float((self.need - UP_MARGIN * self.slope * self.lead).max())   # 现在至少该有的高度
        # 前面有要从底下钻过去的岩架、桥：高过这条线就得降
        self.ceiling = float((self.cap + .8 * self.down_slope * self.lead).min())

    def steep(self, z):
        """一路边飞边升，途中最多会比「再低就危险」的高度低多少米；不大于 0 就不用停。"""
        return float((self.floor - self.slope * self.lead).max()) - z

    def can_drop(self, z, seconds):
        """现在再降这么久，降的过程中和降完以后，还够不够得着前方每一站。"""
        after = z + self.rates.gain(-1, seconds, True)
        end = self.react + self.down_h * seconds
        during = z - self.down_slope * np.clip(self.s - self.react * .5, 0., None)
        later = np.maximum(0., self.s - end - self.react)
        safe = np.where(self.s <= end, np.maximum(during, after), after + UP_MARGIN * self.slope * later) - self.need
        return float(safe.min()) >= KEEP_M * .5


def keep_going(ahead, z, rates, direction, limit_y=None, beat=.4):
    """边飞边升降正按着：要不要接着按。z 是现在松键会停在的高度，beat 是多久之后才会再问一次。"""
    look = _Outlook(ahead, rates, limit_y)
    if z is None or not math.isfinite(z) or not look.known:
        return False
    if direction > 0:
        if look.steep(z) > 0:
            return False                         # 前面太陡，这样升不过去：松开，换成停下来升
        return z < min(look.wanted + AIM_M, look.ceiling) and (limit_y is None or z < limit_y - CEILING_M)
    if z > look.ceiling:
        return True
    return z - look.wanted > KEEP_M and look.can_drop(z, beat)


def plan(ahead, z, rates, limit_y=None, still=False):
    """返回下一次按键；不用动返回 None。still：镜头朝哪没看准，不许边飞边升降，那样升降多少和镜头仰多少有关；停下来升降的没有关系。"""
    look = _Outlook(ahead, rates, limit_y)
    if z is None or not math.isfinite(z) or not look.known:
        return None
    s, need, short, over = look.s, look.need, look.wanted - z, z - look.ceiling
    if over > 0 and short < 0:
        if still:
            return Move(-1, rates.seconds(-1, over, False, rest=rates.pauses), True, f"前方要从岩架或桥下面过，停下降 {over:.0f} 米")
        seconds = min(PULSE_S, max(PULSE_MIN_S, rates.seconds(-1, over, True)))
        return Move(-1, seconds, False, f"前方要从岩架或桥下面过，降 {over:.0f} 米")
    if short > SLACK_M:
        steep = look.steep(z)
        if steep > 0 or still:
            # 边飞边升来不及：停下升到「之后边飞边升够得着」为止，不超过限高，也不顶到头上的东西
            room = float(look.cap[s <= look.react * 2].min(initial=np.inf)) - z
            if limit_y is not None:
                room = min(room, limit_y - CEILING_M - z)
            rise = min(short + STILL_AIM_M, STILL_MOST_M) if still else min(steep + HOVER_AIM_M, short + AIM_M)
            seconds = min(HOVER_MAX_S, rates.seconds(1, min(rise, room), False, rest=rates.pauses))
            if seconds < HOVER_MIN_S:
                return None
            return Move(1, seconds, True, f"前方地面太近太高，还差 {short:.0f} 米，停下原地升")
        seconds = min(PULSE_S, max(PULSE_MIN_S, rates.seconds(1, short + AIM_M, True)))
        return Move(1, seconds, False, f"前方地面更高，还差 {short:.0f} 米，边飞边升")
    spare = z - look.wanted
    soon = need[s <= HOLD_AHEAD_M]
    if spare < BAND_M or len(soon) and z - float(soon.max()) < BAND_M / 2:
        return None
    seconds = min(PULSE_S, rates.seconds(-1, spare - KEEP_M, True))
    while seconds >= PULSE_MIN_S:
        if look.can_drop(z, seconds):
            if still:
                near = float(need[s <= STILL_NEAR_M].max(initial=-np.inf))
                drop = min(spare - KEEP_M, z - near - KEEP_M, STILL_MOST_M)
                return None if drop < STILL_LEAST_M else Move(
                    -1, rates.seconds(-1, drop, False, rest=rates.pauses), True, f"比前方需要的高 {spare:.0f} 米，停下降")
            return Move(-1, seconds, False, f"比前方需要的高 {spare:.0f} 米，边飞边降")
        seconds -= .2
    return None
