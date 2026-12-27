"""坐骑速度读数（Claude 2026-12-10）。

骑乘时角色右下方有一个浅绿色叶子图标，右边是坐骑当前速度（实测下降时约 935，悬停/贴地为 0）。
所有坐骑（能跑能飞、只能飞）都显示。按住下降键时速度降到个位数 = 已经停住（贴地或水面）；
按住前进时速度是个位数 = 被挡住。

speed_digits 只数叶子图标右边的数字有几位（个位数 = 基本停住）；read_speed 认出完整数字（Claude 2026-12-22）。
读数单位是厘米/秒，是角色当前的合速度：平飞 1024 时小地图实测 10.1–10.2 米/秒；松开前进、只按升降键时
就是竖直速度（蝴蝶这类吊挂坐骑 804、935，等于各自的飞行速度；龙这类固定 550），碰到地面 0.3 秒内归零。
只读画面，不做任何键鼠操作。"""
from __future__ import annotations

import cv2
import numpy as np

from src.kibo import game_version

TEXT_BGR = (159, 209, 73)   # 游戏里这个数字是不透明的纯色（无损画面 18 张、5185 个像素里 95% 正好是它）
_GLYPH_W, _GLYPH_H = 10, 14
_INK_MIN = .42              # 离纯色这么近才算笔画（1 = 纯色，边缘抗锯齿约 0.2–0.9）
_FIRST_X = (4, 14)          # 数字左对齐：1080p 下第一位左缘应在取样框内第 7 列附近
_MATCH_MIN, _MATCH_GAP = .68, .10  # 无损画面里认对的最低 0.78，第二名最高 0.59
# 0–9 的字形（宽高比，10×14 每格亮度 0–9），由本机无损画面里的真实数字平均得来；6 由 9 转半圈，用标定画面核对过。
_GLYPHS = {
    "0": (0.74, "01699995101598558940387200388249400006936840000585673000038677200003867720000386683000048658400005954950000693387200388205986689400169999510"),
    "1": (0.37, "00005599994499999999679944559944000155990000015599000001559900000155990000015599000001559900000155990000015599000001559900000145990000014588"),
    "2": (0.64, "05899998305996447982582000269601000014980000001496000000388200000268600000269700000379600000379500000389510000289510000099999999998888888888"),
    "3": (0.64, "68888888836888889993000013885000003884000004883000004886310000599998400012125894000000049800000003991310000399785111279648987789720368988520"),
    "4": (0.71, "00002899500000599950000297595000069349500029704950016920495003960049501781004950495000495089999999988999999999000000495000000049500000004840"),
    "5": (0.64, "89999999808976666660992000000099200000009920000000983477520099999998608941014983000000149800000002990000000298951000269699753589801799999610"),
    "6": (0.70, "00007960000003992000001895000000597100000289311000069978752039998789727983113796994000049899200003888930000398697211279627986689810268998610"),
    "7": (0.64, "99999999997777777999000000278300000039800000026840000004970000002684000000596000000268400000069510000017840000006851000001794000000585200000"),
    "8": (0.73, "01578876201688668962288311378439710015942882001683049744695001499995100488557851397100169468400003877940000387597100159628985579830278998730"),
    "9": (0.70, "01689986201898668972697211279689300003988830000299894000049969731138972798789993025787996000011398200000179500000059810000029930000006970000"),
}


# 日服的数字是圆体。照同一种字体画的，拿日服真画面里的 613 核过（2026-12-27）
_ROUND = {
    "0": (0.64, "00357752000487557830187200287149400005936920000395781000029678100002867810000286781000029669200003954940000593187200287104875578300035775200"),
    "1": (0.36, "00000025550000136876223458897645677889762222247976000002697600000269760000026976000002697600000269760000026976000002697600000269760000014754"),
    "2": (0.64, "00367764100487556861287200159459400002973620000287010000049600000038830000158730000368620001487410001586200000488300000069966666644777777774"),
    "3": (0.62, "01367763100586557850286100278238300006931310000692000011385100016787100000235861000000049533000001876710000287495100159516865568610146776410"),
    "4": (0.65, "00000376100000279820000157882000035278200026216820005400682003610068202620006820561112783167666689742444458963000001682000000068200000004610"),
    "5": (0.64, "02677777610686666651076100000018500000001841221000286677752039853368711520000595000000028711000001875610000396595100169416865578510146776310"),
    "6": (0.62, "00257764100277556872178300148439500001425930011000793367641079764478617961001695793000029769200002874930000396286100169403875568610025776410"),
    "7": (0.64, "57777777744666666896000000177200000058300000038400000017610000005830000002860000000593000000177100000039600000005930000000792000000066100000"),
    "8": (0.62, "01367763100586556850287100178239500005932860000682047422474001798897202784224872594000049678200001877920000287495100159416865568610146776410"),
    "9": (0.64, "01467752001686557730495100277179200004937820000395792000049659500017961686446796014676339600011004942410000682484000386117865687200146764200"),
}
_ROUND_INK, _ROUND_MIN, _ROUND_GAP = .30, .70, .08         # 笔画细、颜色淡；认得又比国服严一级，见 read_speed 里的 odd


def _templates(glyphs):
    names, rows, ratios = [], [], []
    for name, (ratio, text) in glyphs.items():
        v = np.array([int(c) for c in text], np.float32)
        v -= v.mean()
        names.append(name); rows.append(v / np.linalg.norm(v)); ratios.append(ratio)
    return names, np.stack(rows), np.array(ratios, np.float32)


_HOME, _JAPAN = (*_templates(_GLYPHS), _MATCH_MIN, _MATCH_GAP), (*_templates(_ROUND), _ROUND_MIN, _ROUND_GAP)

# 以画面高度为单位、相对画面水平中心的取样框（1920×1080 实测：图标约在 x=1095、数字 1120–1170、y≈795）
BOX_X = (.085, .29)
BOX_Y = (.70, .775)


def _mask(crop):
    b, g, r = (c.astype(np.int16) for c in cv2.split(crop[:, :, :3]))
    return ((g >= 130) & (g - r >= 12) & (g >= b - 35)).astype(np.uint8)


def speed_digits(frame):
    """返回速度读数的位数（0 表示图标在但没有数字）；找不到叶子图标（界面被挡/没骑乘）返回 None。"""
    if frame is None or frame.size == 0:
        return None
    h, w = frame.shape[:2]
    if h < 300:
        return None
    x0, x1 = int(w / 2 + BOX_X[0] * h), int(w / 2 + BOX_X[1] * h)
    y0, y1 = int(BOX_Y[0] * h), int(BOX_Y[1] * h)
    crop = frame[y0:y1, x0:x1]
    if crop.size == 0:
        return None
    n, _, stats, _ = cv2.connectedComponentsWithStats(_mask(crop), connectivity=8)
    blobs = sorted((x, y, bw, bh, area) for x, y, bw, bh, area in stats[1:] if area >= max(4, (.002 * h) ** 2))
    icon = None
    for x, y, bw, bh, area in blobs:
        # 叶子图标：近似正方形，高约 0.02–0.03 屏高，实心较多
        if .015 * h <= bh <= .034 * h and .015 * h <= bw <= .034 * h and area >= .25 * bw * bh:
            icon = (x, y, bw, bh)
            break
    if icon is None:
        return None
    ix, iy, iw, ih = icon
    center = iy + ih / 2
    digits = []
    right = ix + iw
    for x, y, bw, bh, area in blobs:
        if x < ix + iw:
            continue
        if not (.011 * h <= bh <= .026 * h and bw <= .02 * h and abs(y + bh / 2 - center) <= .012 * h):
            continue
        gap = x - right
        if gap > (.04 * h if not digits else .012 * h):
            break  # 数字紧跟图标，中间不会隔太远
        digits.append((x, bw))
        right = x + bw
    return len(digits)


def _digit(ink, known=_HOME):
    """单个数字的笔画（0–1）→ (字符, 相似度)。认不准返回 None。"""
    names, templates, ratios, sure, gap = known
    h, w = ink.shape
    v = cv2.resize(ink, (_GLYPH_W, _GLYPH_H), interpolation=cv2.INTER_AREA if h >= _GLYPH_H else cv2.INTER_LINEAR)
    v = v.astype(np.float32).ravel()
    v = v - v.mean()
    norm = float(np.linalg.norm(v))
    if norm < 1e-3:
        return None
    # 宽高比差得多的先扣分：把很窄的 1 拉宽后容易和别的字像
    scores = templates @ (v / norm) - np.clip(np.abs(ratios - w / h) - .12, 0, None) * 1.5
    order = np.argsort(-scores)
    best, second = float(scores[order[0]]), float(scores[order[1]])
    if best < sure or best - second < gap:
        return None
    return names[order[0]], best


def read_speed(frame):
    """坐骑速度读数（厘米/秒）。没有读数、被挡住、有一位认不准都返回 None，不猜。"""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[0] < 600 or frame.shape[2] < 3:
        return None
    h, w = frame.shape[:2]
    k = h / 1080.
    x0, x1 = round(w / 2 + 162 * k), round(w / 2 + 254 * k)
    y0, y1 = round(780 * k), round(811 * k)
    crop = frame[y0:y1, max(0, x0):x1, :3]
    if crop.size == 0 or crop.shape[1] < 20:
        return None
    if abs(k - 1) > .02:  # 统一到 1080p 的大小再认，各种分辨率用同一套尺寸
        crop = cv2.resize(crop, (92, 31), interpolation=cv2.INTER_AREA if k > 1 else cv2.INTER_CUBIC)
    far = np.abs(crop.astype(np.int16) - np.array(TEXT_BGR, np.int16)).max(axis=2)
    ink = np.clip(1 - far / 90., 0, 1).astype(np.float32)
    odd = game_version.odd_digits()         # 日服
    faint, reach, rest = (_ROUND_INK, 11, ink.copy()) if odd else (_INK_MIN, 8, None)         # 每个数字占的一样宽，「1」两边空得多：照国服那样隔 8 就算完，1171 会只读出 1
    n, _, stats, _ = cv2.connectedComponentsWithStats((ink >= faint).astype(np.uint8), connectivity=8)
    spots = sorted((int(x), int(y), int(bw), int(bh)) for x, y, bw, bh, area in stats[1:n] if bh >= 10 and area >= 10)
    text, right = "", None
    for x, y, bw, bh in spots:
        if right is not None and x - right > reach:
            break  # 数字之间挨得很近；隔得远的是背景
        if bh > 18 or bw > 15 or abs(y + bh / 2 - 15) > 4:
            return None  # 和背景连成一片、偏行：不猜
        if right is None and not _FIRST_X[0] <= x <= _FIRST_X[1]:
            return None  # 第一位不在固定位置：前面的数字被挡住了
        found = _digit(ink[y:y + bh, x:x + bw], _JAPAN if odd else _HOME)
        if found is None or odd and found[0] == "1" and bw > 6:            # 淡得只剩一点左半边的「4」，会当成一个很宽的「1」，42 读成 12
            return None
        text += found[0]
        right = x + bw
        if odd:
            rest[max(0, y - 1):y + bh + 1, x - 1:right + 1] = 0
    if not text or len(text) > 4:
        return None
    # 日服：字断了一截、丢了一位，都会留下几个有颜色的像素。只认出「1」的也不算：字太淡时 1189 只剩头一竖看得见
    if odd and (set(text) == {"1"} or float((rest[5:26, max(0, spots[0][0] - 4):right + reach + 4] >= .15).sum()) > 1):
        return None
    # 后面紧跟着还有像笔画的东西：有一位没认出来，整个数字不可信（宁可不读，不能把 933 读成 93）
    if float((ink[6:24, right:right + reach + 2] >= faint * .6).sum()) > 6:
        return None
    return int(text)


def stopped(frame):
    """速度读数只有一位（< 10）= 基本停住。认不出返回 None。"""
    count = speed_digits(frame)
    if count is None or count == 0:
        return None
    return count == 1


class SpeedStop:
    """按住下降键时的贴地判断：先看到过两位以上的速度（确实在下降），之后连续两次读到个位数且相隔 ≥0.3 秒 = 停住。
    static_ok：标定起点专用——坐骑本来就贴在地面，按住下降键 1.5 秒内速度一直是个位数也算贴地。"""

    def __init__(self, need=2, static_ok=False):
        self.need, self.static_ok = need, static_ok
        self.start = None
        self.seen_motion = False
        self.still = 0
        self.still_since = None
        self.trace: list[tuple[float, int | None]] = []

    def update(self, frame, now) -> bool:
        if self.start is None:
            self.start = now
        count = speed_digits(frame)
        self.trace.append((round(now - self.start, 2), count))
        if not count:  # 认不出（被挡、界面切换）：不改变已有判断
            return False
        if count >= 2:
            self.seen_motion = True
            self.still, self.still_since = 0, None
            return False
        self.still += 1
        if self.still_since is None:
            self.still_since = now
        if self.seen_motion:
            return self.still >= self.need and now - self.still_since >= .3
        return self.static_ok and self.still >= self.need + 2 and now - self.start >= 1.5
