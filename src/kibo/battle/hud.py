"""看一帧战斗画面，读出谁在场、血量、技能好没好、敌人的血和架势、预警。只看画面，不产生任何键鼠输入。

look(画面) 是纯函数，每一项都带把握（0 到 1），看不清就是 None，不猜。BattleHud 在外面记一点东西：同一次预警从什么
时候开始、一场里不会变的属性。控制器要的 Reading 从 BattleHud.read() 拿；要识字的单独走 words()，别放进每帧里。
位置都按 1920×1080 写，是拿真实截图量的：解包的预制体说得清结构和大小，说不清挂在画面哪里。
判据、哪些项核对过、还缺哪些画面，见 docs/spec/battle-hud.md。
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from functools import lru_cache
from threading import local
from typing import NamedTuple

import cv2
import numpy as np

from .controller import Alert, Foe, Reading

TRUST = .6                  # 把握到这个数才交给控制器
TAG_SURE = .64              # 「Lv.」像到这个数才算名牌
ITEMS = {"in_battle": "在不在战斗", "active": "主控是几号位", "hp1": "1 号位血量", "hp2": "2 号位血量", "hp3": "3 号位血量",
         "energy1": "1 号位能量", "energy2": "2 号位能量", "energy3": "3 号位能量",
         "join1": "1 号位星携技好了没有", "join2": "2 号位星携技好了没有", "join3": "3 号位星携技好了没有", "skill": "星鸣技好了没有", "skill_left": "星鸣技冷却还剩几成",
         "ultimate": "星决技亮不亮", "ultimate_energy": "主控能量", "kibo": "奇波技好了没有", "kibo_left": "奇波技冷却还剩几成",
         "bare": "技能栏是不是少了 Q 那一格", "dodge": "还能闪几次", "coop": "合击提示", "can_catch": "首领血量到没到捕捉线", "marks": "队伍印记"}
ELEMENTS = "无火风地木冰水雷光暗"         # 下标就是属性编号
WORDS = {"boss_level": "首领等级", "boss_name": "首领名字", "foe_level": "敌人等级", "skill_s": "星鸣技还剩几秒", "kibo_s": "奇波技还剩几秒",
         "prompts": "屏幕提示"}

# 要看的几块。四边都是 6 的倍数，换到 720p、1440p 和 360p 小图时正好落在整像素上
MENU, TEAM, BAR = (1248, 24, 1890, 114), (1674, 210, 1890, 456), (1404, 936, 1890, 1038)
BOSS, LOW, COOP = (636, 54, 1284, 132), (690, 948, 1290, 1002), (1014, 402, 1116, 528)
FIELD = 6, 48, 1914, 912            # 敌人的血条、锁定的白星在这里找
ALERTS = 150, 48, 1662, 912         # 预警只在这里找，避开四周的界面
PANELS = (1668, 150, 1914, 462), (1236, 48, 1914, 114), (1650, 630, 1914, 834), (6, 48, 282, 258)      # 队伍栏、右上角图标、按键提示、小地图：不会是敌人
QUESTS = 6, 258, 432, 402           # 左边的任务：一大片白字，图标也是白的。敌人的血条透得过来，只有认白字、白星时避开
SPOILS = 20, 600, 90, 900            # 左边那一列掉落的图标，一行隔 41 个像素
LEFTOVER = 1650, 556, 1914, 630     # 下了坐骑，按键提示顶上有时还留着「提升高度」「降低高度」（12-23 实机）：白键帽上的字母让红花映着，看着就是一颗星。只有认白星时避开，名牌、血条照认
ICONS = 1278, 1350, 1424, 1495, 1567, 1638, 1710, 1781, 1854        # 右上角图标；打首领时只剩最后两个
COUNTER, DODGE, KIBO, SKILL, ULTIMATE = (1450.5, 991.5), (1550.2, 991.7), (1643.8, 986.), (1742., 987.), (1839.2, 985.8)
MOVED = (1649.9, 991.7)                 # 没带奇波、正打着的时候，闪避挪到这里，反击挪到 DODGE
# 属性圆标的色相。风和地、无和水的色相挨着，再靠亮度和饱和度分
HUES = {1: 0, 3: 13, 8: 26, 4: 43, 5: 89, 6: 103, 7: 114, 9: 130}
ORBS = {1: 2, 3: 10, 2: 15, 8: 21, 4: 60, 5: 88, 6: 100, 7: 117, 9: 131}        # 印记小球的色相


@dataclass(frozen=True, slots=True)
class Seen:
    """一项读数。看不清时 value 是 None。"""
    value: object = None
    sure: float = 0.


BLIND = Seen()


@dataclass(frozen=True, slots=True)
class Enemy:
    kind: str                       # 首领、精英、小怪
    hp: Seen = BLIND
    stance: Seen = BLIND
    broken: Seen = BLIND
    elements: Seen = BLIND
    locked: bool = False
    box: tuple = ()                 # 血条在哪，1920×1080 坐标
    line: float | None = None       # 首领血条上那张小卡片在百分之几：血量低到那里才能捉。各个首领不一样，有的没有
    star: tuple | None = None       # 锁着它的那颗白星在哪


@dataclass(frozen=True, slots=True)
class Tag:
    """没招惹过的奇波头上的名牌：一行「Lv.9」加一个圆标，下面一行名字。隔得远的都差不多大，走到跟前会放大到两三倍。"""
    x: float                        # 「Lv.」左上角在哪，1920×1080 坐标
    y: float
    size: float                     # 字有多大。1 是「L」高 10 个像素
    sure: float


@dataclass(frozen=True, slots=True)
class Flash:
    colour: str | None              # 黄、红；看见十字、分不清颜色是 None
    x: float
    y: float
    sure: float


@dataclass(frozen=True, slots=True)
class Hud:
    t: float
    items: dict                     # ITEMS 里的名字 → Seen
    foes: tuple | None = None       # 看了没有敌人是 ()，看不了是 None
    flashes: tuple | None = None
    star: tuple | None = None       # 没有哪条血条认领的锁定白星在哪：没招惹过的没有血条，只看得到星。有血条的记在那条的 Enemy.star

    def __getitem__(self, name):
        return self.items[name]

    def value(self, name):
        return _trusted(self.items[name])


def _trusted(item):
    return item.value if item.sure >= TRUST else None


def _sure(v, none, full):
    """v 从 none 走到 full，把握从 0 走到 1。"""
    return min(1., max(0., (float(v) - none) / (full - none)))


# ---------------------------------------------------------------- 取画面

def _wide(w, h, slack=.01):
    return h > 0 and abs(w * 9 / (h * 16) - 1) <= slack


def frame_box(frame):
    """游戏画面在这张图里的 (左, 上, 右, 下)。窗口四周的黑边去掉；去完还不是 16:9 就返回 None，不硬套。"""
    frame = frame[..., :3]
    h, w = frame.shape[:2]
    whole = 0, 0, w, h
    dark = lambda line: line.max() <= 16
    if not (dark(frame[0]) or dark(frame[-1]) or dark(frame[:, 0]) or dark(frame[:, -1])):
        return whole if _wide(w, h) else None
    columns = np.nonzero(frame[::max(1, h // 48)].max(axis=2).max(axis=0) > 16)[0]
    rows = np.nonzero(frame[:, ::max(1, w // 48)].max(axis=2).max(axis=1) > 16)[0]
    if columns.size and rows.size:
        box = int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1
        # 夜里画面边上也会全黑，所以去掉一圈以后正好还是 16:9 才算黑边；只黑了几行的，整张反而更像 16:9
        if _wide(w, h) and box[2] - box[0] > .98 * w and box[3] - box[1] > .98 * h and abs(w * 9 - h * 16) <= abs((box[2] - box[0]) * 9 - (box[3] - box[1]) * 16):
            return whole
        if box[2] - box[0] >= .4 * w and _wide(box[2] - box[0], box[3] - box[1], .006):
            return box
        if _wide(w, h) and box[2] - box[0] > .99 * w and box[1] > .02 * h and abs(box[1] - (h - box[3])) <= 2:
            return None             # 上下黑边一样宽，中间是更宽的画面：不是 16:9，位置对不上
        if not _wide(w, h):         # 黑边挨着一块本来就黑的画面：按居中的 16:9 取，外面确实全黑才算
            cw, ch = min(w, h * 16 // 9), min(h, w * 9 // 16)
            left, top = (w - cw) // 2, (h - ch) // 2
            if box[0] >= left - 1 and box[1] >= top - 1 and box[2] <= left + cw + 1 and box[3] <= top + ch + 1:
                return left, top, left + cw, top + ch
    return whole if _wide(w, h) else None


class _View:
    """把画面对到 1920×1080 的坐标。"""

    def __init__(self, frame, box):
        self.frame, self.x, self.y, self.k = frame, box[0], box[1], (box[2] - box[0]) / 1920

    def crop(self, x0, y0, x1, y1, size=None):
        k, size = self.k, size or (x1 - x0, y1 - y0)
        part = self.frame[round(self.y + y0 * k):round(self.y + y1 * k), round(self.x + x0 * k):round(self.x + x1 * k)]
        if part.shape[1::-1] != size:
            shrink = part.shape[1] / size[0]        # 整倍缩小才用面积平均，别的倍数它慢好几倍
            part = cv2.resize(part, size, interpolation=cv2.INTER_AREA if shrink > 1 and (shrink % 1 == 0 or part.shape[1] < 700) else cv2.INTER_LINEAR)
        return part if part.shape[2] == 3 else cv2.cvtColor(part, cv2.COLOR_BGRA2BGR)

    def slanted(self, x, y, slope, wide, up, down):
        """从 (x, y) 往右取一条，跟着血条的倾斜走，取出来是平的。"""
        k = self.k
        x0, y0 = max(0, int(self.x + x * k) - 2), max(0, int(self.y + (y - up - .25 * wide) * k) - 2)
        part = self.frame[y0:int(self.y + (y + down + .25 * wide) * k) + 3, x0:int(self.x + (x + wide) * k) + 3]
        part = part if part.shape[2] == 3 else cv2.cvtColor(part, cv2.COLOR_BGRA2BGR)
        move = np.float64([[k, 0, self.x + (x + .5) * k - .5 - x0], [slope * k, k, self.y + (y - up + .5) * k - .5 - y0]])
        return cv2.warpAffine(part, move, (wide, up + down), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)


class _Half:
    """同一张画面，当作退远一倍来看。精英怪贴到脸上时血条有五六百点长、二十多点厚，照平常那样细看，样样都超出去。"""

    def __init__(self, view):
        self.view, self.k = view, view.k

    def slanted(self, x, y, slope, wide, up, down):
        return cv2.resize(self.view.slanted(2 * x, 2 * y, slope, 2 * wide, 2 * up, 2 * down), (wide, up + down), interpolation=cv2.INTER_AREA)


@lru_cache(maxsize=256)
def _spots(x, y, r, n=72):
    """圆上的取样点，从 12 点起顺时针。"""
    a = np.arange(n) * 2 * np.pi / n
    return np.rint(y - r * np.cos(a)).astype(np.intp), np.rint(x + r * np.sin(a)).astype(np.intp)


def _ring(img, at, r, n=72):
    return img[_spots(at[0], at[1], r, n)].astype(np.int16)


def _local(at, zone):
    return at[0] - zone[0], at[1] - zone[1]


def _reach(on, dense=.8):
    """从头开始亮到第几格。中间断开一小截（标记、数字盖住了）不要紧，只要到那里为止亮的占大多数。"""
    lit = np.nonzero(on)[0]
    if not lit.size:
        return 0
    good = lit[np.arange(1, lit.size + 1) / (lit + 1) >= dense]
    return int(good[-1]) + 1 if good.size else 0


def _run(on, gap):
    """从头连着亮到第几格：后面连着 gap 格都不亮，就算到头了。"""
    lit = np.flatnonzero(on)
    if not lit.size or lit[0] >= gap:
        return 0
    far = np.flatnonzero(np.diff(lit) > gap)
    return int(lit[far[0]] if far.size else lit[-1]) + 1


# ---------------------------------------------------------------- 右上角图标：在不在战斗

_ICON_X = np.array(ICONS) - MENU[0]
_LABEL_IN, _LABEL_OUT = (tuple(np.stack([_spots(x, 66, r, 24)[i] for x in _ICON_X])[:, keep] for i in (0, 1))
                         for r, keep in ((10, slice(None)), (18, slice(4, 21))))


def _menu(view):
    """右上角平时有九个图标，打首领时只剩最右边两个。返回 (是不是在打首领, 把握)。打小怪和精英时图标都在。"""
    img = view.crop(*MENU)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    white = np.cumsum(cv2.inRange(img[6:43], (201, 201, 201), (255, 255, 255)).mean(axis=0) / 255)
    above = np.cumsum(gray[1:5].mean(axis=0))
    white, back = ((c[_ICON_X + 18] - c[_ICON_X - 19]) / 37 for c in (white, above))
    # 天空太亮时白图标不显眼，改看下面的按键标签：它比两边暗
    darker = np.sort(gray[_LABEL_OUT], axis=1)[:, 8].astype(int) - np.sort(gray[_LABEL_IN], axis=1)[:, 12]
    shown = np.where(back < 185, (white >= .1) & (white <= .8), darker > 25)
    there, tail = int(shown[:7].sum()), bool(shown[7:].all())
    if there >= 5:
        return Seen(False, {5: .7, 6: .85}.get(there, .95))
    return Seen(True, .95 if there == 0 else .8) if tail and there <= 1 else BLIND


# ---------------------------------------------------------------- 右边队伍栏

_YY, _XX = np.mgrid[-14:15, -14:15]
_FAR = np.hypot(_XX, _YY)
_DIGIT, _DISC = _FAR <= 7, (_FAR >= 8) & (_FAR <= 10.5)       # 数字那一小团、周围的黑底


_ROWS = 85 * np.arange(3)
_DIGIT_Y, _DIGIT_X = np.nonzero(_DIGIT)
_DISC_Y, _DISC_X = np.nonzero(_DISC)


def _levelled(img, i):
    """第 i 位的血条是不是让升级那块天蓝色的横幅（「LV.60」）盖着：从右边滑出来，挡住血条右半截，一秒半以后收回去。
    血没掉，读出来却是 100 → 70 → 40：20261231_091637 照它算「自己还在掉血」，当成还有一只在打我们。"""
    b, g, r = cv2.split(img[46 + 85 * i:65 + 85 * i, 81:144])
    return ((cv2.subtract(b, r) > 90) & (cv2.subtract(g, r) > 50) & (b > 170)).mean() > .6


def _team(view, items):
    img = view.crop(*TEAM)
    low = _darkest(img)
    rows = lambda a, z, x0, x1: np.stack([low[a + y:z + y, x0:x1].mean(axis=0) for y in _ROWS])
    cores, arounds, befores = rows(54, 57, 11, 98), np.maximum(rows(50, 52, 11, 98), rows(59, 60, 11, 98)), rows(54, 57, 3, 8).mean(axis=1)
    here, down, veiled = [], [], []
    for i, (core, around, before) in enumerate(zip(cores, arounds, befores)):
        y = 85 * i
        level = core[:7].max()
        end = _reach(core > .66 * level) if level >= 130 else 0
        edge = float(_mid(core[:end] - around[:end])) if end else 0.       # 白条比上下都亮才是血条，一片亮的天空不是
        if end and edge > 12 and max(edge, core[:min(end, 8)].mean() - before) > 25:
            items[f"hp{i + 1}"] = Seen(min(100., round(end / .87, 1)), .65 + .3 * _sure(edge, 20, 70))
            here.append(i)
            if _levelled(img, i):           # 这一位的血、能量，这一眼都不作数
                veiled.append(i)
                items[f"hp{i + 1}"] = BLIND
                continue
            power = img[61 + y:64 + y, 48:98]
            blue = np.where(power[..., 0] > 160, cv2.subtract(power[..., 0], power[..., 2]), 0).max(axis=0)      # 空槽后面的蓝天没这么亮
            full = _reach(blue > max(45, .5 * np.sort(blue)[45]))
            items[f"energy{i + 1}"] = Seen(min(100., full * 2.), .85 if view.k >= .5 else .5)
        elif not end or level < 150:
            plate = img[16 + y:45 + y, 102:138].astype(np.int16)
            red = (plate[..., 2] - np.maximum(plate[..., 0], plate[..., 1]) > 60).mean()
            if red > .06 and np.median(plate.max(axis=2)) < 90:     # 倒下后头像上盖一块黑牌，中间一个红菱形。光是空血条不算数
                down.append(i)
    if here:                        # 至少看见一条血条，才说明队伍栏在画面上；过场的暗红画面也会像黑牌
        items.update({f"hp{i + 1}": Seen(0., .7) for i in down})
    if len(here) < 2:
        return
    # 主控的数字圈是半透明的：数字最淡，和黑底的反差也最小。小图上「1」太细，天生就淡，要先扣掉
    digit = np.sort(low[9 + _DIGIT_Y + _ROWS[:, None], 171 + _DIGIT_X], axis=1)[:, -14:].mean(axis=1)
    disc = np.sort(img[9 + _DISC_Y + _ROWS[:, None], 171 + _DISC_X].max(axis=2), axis=1)[:, len(_DISC_X) // 2]
    small = view.k < .55
    strong = 2 * digit - disc - ((0, 62, 52) if small else (0, 15, 10))
    first, second = sorted(here, key=lambda i: strong[i])[:2]
    few = 40 if any(items[f"hp{i}"].value is None for i in (1, 2, 3) if i - 1 not in veiled) else 0        # 有人的血条没读到，没读到的可能正是主控
    sure = .5 + .45 * _sure(strong[second] - strong[first], few + (4 if small else 60), few + (45 if small else 120))
    if sure <= .5:
        return
    items["active"] = Seen(first + 1, sure)
    if view.k >= .5 and sure >= TRUST:          # 星携技好了的人，编号外面有一圈蓝紫色的亮环；没好的只有一小段白弧。能不能换人看不出来
        for i in here:
            if i != first:
                at = 185.4, 23 + 85 * i
                glow = _share(np.maximum.reduce([_violet(_ring(img, at, r, 48)) for r in (10.5, 11.5, 12.5)]), .2)
                around = float(_mid(_violet(_ring(img, at, 21, 48))))          # 背后本来就是蓝紫色时不好说
                if glow < 30 or around < 40:
                    items[f"join{i + 1}"] = Seen(glow >= 38, .5 + .4 * _sure(abs(glow - 38), 2, 14))


def _violet(p):
    """蓝紫有多浓。天蓝色里绿比红多得多，要扣掉。"""
    b, g, r = p[:, 0], p[:, 1], p[:, 2]
    return b - np.maximum(g, r) - np.maximum(0, g - r - 25)


# ---------------------------------------------------------------- 右下技能栏

_RADII = np.arange(13, 35)
_ANGLES = np.radians(np.arange(72) * 5.)


@lru_cache(maxsize=8)
def _rays(x, y):
    return (np.rint(y - _RADII[None] * np.cos(_ANGLES)[:, None]).astype(np.intp),
            np.rint(x + _RADII[None] * np.sin(_ANGLES)[:, None]).astype(np.intp))


def _cooling(img, at):
    """圆按钮上的冷却遮罩：(在不在冷却, 还剩几成, 把握)。

    遮罩把没露出来的扇形压暗一半，总是停在 12 点前面。所以 12 点那条竖线左边只有右边一半亮，就是在冷却；
    整圈都不亮，是刚按下。顺着转过去，下一条「过了就暗一半」的线就是露到了哪里。
    """
    rays = img[_rays(*at)]
    peak = rays[:, 4:].max(axis=(1, 2))
    log = np.log(rays.astype(np.float32).sum(axis=2) + 12)
    glow, tail = np.partition(peak, -12)[-12], np.partition(peak[66:], -2)[-2]
    step = float(np.median((log[1] + log[2] - log[-1] - log[-2]) / 2))
    if glow < 150:
        cold, sure = True, .6 + .35 * _sure(glow, 150, 128)
    elif tail >= 185 and step < .5 or step < .31:
        cold, sure = False, .6 + .35 * max(_sure(tail, 185, 230), _sure(step, .31, .15))
    elif step > .36:
        cold, sure = True, .6 + .35 * _sure(step, .36, .55)
    else:
        return None, None, 0.
    if not cold:
        return False, 0., sure
    level = np.sort(log, axis=1)[:, [5, 11, 16]]        # 遮罩的边：这条线上暗的、中间的、亮的几档一起暗一半；图案的边只掉其中几档
    drop = ((np.roll(level, 2, 0) + np.roll(level, 1, 0) - np.roll(level, 0, 0) - np.roll(level, -1, 0)) / 2).min(axis=1)
    bright = np.nonzero(peak[1:-1] > 172)[0]
    last = int(bright[-1]) + 1 if bright.size else 0
    where = np.arange(max(1, last - 1), min(70, last + 16))
    cut = int(where[np.argmax(drop[where])])
    return True, 1 - (cut if drop[cut] > .2 else last) / 72, sure


def _shade(img, at, inner, outer):
    """这里有没有一块半透明的黑圆盘：里面比外面暗到几成。

    夜里外面本来就一片黑，加上 15 以后里外一样也像「暗」了，所以还要里面真的比外面暗：真图上有圆盘的最多 .87，没有的 .92 以上。
    """
    within, around = (sum(_ring(img, at, r).max(axis=1) for r in radii) / len(radii) for radii in (inner, outer))
    shade = float(_mid(within / (around + 15.)))
    return shade if _mid((within + 1) / (around + 1)) < .9 else max(shade, 1.)


def _long_key(view):
    """星鸣技底下写的键是不是一长串。步行时是一个 E，字的两边还是深色的底；骑着坐骑，那里是 Space 或者 Shift，两边也是白字。
    骑着的真图两边都有中间的七成亮（最暗 .78、.69），步行的一百张里有几张让亮的地面、花草映着像长的（2026-12-31）。"""
    low = view.crop(1729, 1035, 1751, 1051).min(axis=2).max(axis=0).astype(int)
    left, letter, right = low[:5].max(), low[7:19].max(), low[18:].max()
    return bool(letter >= 130 and left >= .75 * letter and right >= .66 * letter)


def _skills(view, items):
    """返回步行的技能栏在不在画面上（把握）。骑着坐骑时那里是另外三个键。"""
    img = view.crop(*BAR)
    counter, dodge, kibo, skill, ultimate, moved = (_local(at, BAR) for at in (COUNTER, DODGE, KIBO, SKILL, ULTIMATE, MOVED))
    plate = _shade(img, skill, (33, 35, 36), (43, 45))
    blue = lambda r: (lambda p: np.minimum(p[:, 0] - p[:, 2], p[:, 0] - 90))(_ring(img, skill, r))
    lit = np.maximum.reduce([blue(r) for r in (35.5, 36.5, 37.5)])
    if ((lit > 60) & (lit - blue(44) > 30)).mean() > .5:          # 星鸣技能存几次的，键边上多一圈亮蓝的环：璐璐卡一直有，寒悠悠出过手以后有（12-30 实拍 0.67 以上，别人不到 0.05）
        plate = min(plate, .55)
    def seen(counter, dodge):
        shade = max(_shade(img, counter, (27, 29, 30), (38, 40)), plate, _shade(img, dodge, (25, 26), (38, 40)))
        green = lambda r: (lambda p: p[:, 1] - p[:, 2])(_ring(img, dodge, r))
        ring, inside = np.maximum.reduce([green(r) for r in (29.5, 30.5, 31.5)]), green(25)
        rim = bool((ring - np.maximum(inside, green(37)) > 25).mean() > .28)
        return max(_sure(shade, .74, .62), .95 * (rim and shade < 1.05)), ring, inside, rim      # 场景很黑时圆盘看不出来，靠闪避环
    foot, ring, inside, _ = seen(counter, dodge)
    bare = False
    if foot < TRUST:                                    # 没带奇波的，一打起来 Q 那一格就没了，左边两个往右挪一格（2026-12-31 璐璐卡实机）
        other, ring, inside, rim = seen(dodge, moved)
        # 骑着坐骑的键正好也在这几个位置，左边再有一团黑就一模一样（12-09、12-22 真图）：闪避环没看清的，再看底下写的是什么键
        bare = other >= TRUST and (rim or not _long_key(view))
        foot = other if bare else max(foot, min(other, TRUST - .01))
    if foot < TRUST:
        return foot
    items["bare"] = Seen(bare, foot)
    cold, left, sure = _cooling(img, skill)
    if cold is not None:
        items["skill"] = Seen(not cold, min(foot, sure))
        items["skill_left"] = Seen(round(left, 2), min(foot, sure) if view.k >= .5 or not cold else .5)
    if bare:
        items["kibo"] = Seen(False, foot)
    for name, at, radius in (("kibo", kibo, 36.6), ("ultimate", ultimate, 34.5))[bare:]:
        # 整圈发白才是能用：能量满了但还在冷却时，圈是蓝的。取十分位，压暗一截也算没好
        white = _share(np.minimum(_ring(img, at, 36).min(axis=1), _ring(img, at, 37).min(axis=1)), .1)
        least = 160 if view.k >= .5 else 125        # 小图上白圈只有一个多像素宽，糊掉一些
        full = white > least
        items[name] = Seen(full, min(foot, .5 + .45 * _sure(abs(white - least), 10, 45)))
        cold, left, sure = (False, 0., 0.) if full else _cooling(img, at)
        if name == "kibo" and cold and view.k >= .5:
            items["kibo_left"] = Seen(round(left, 2), min(foot, sure))
        if name == "ultimate" and full:
            items["ultimate_energy"] = Seen(100., items[name].sure)
        elif name == "ultimate" and not cold:
            arc = np.maximum.reduce([_ring(img, at, r) for r in (radius - .5, radius + .5)])
            lit = (arc[:, 0] - arc[:, 2] > 60) & (arc[:, 0] > 140)
            tidy = lit[72 - int(lit.sum()):].mean() if lit.any() else 1.        # 能量从 12 点起逆时针长，应该连成一段
            items["ultimate_energy"] = Seen(round(100 * float(lit.mean()), 1), min(foot, tidy) if view.k >= .5 else .5)
    if view.k >= .5:                # 环只有两像素宽，再小就看不清了
        parts = [(ring - inside > 25)[1 + 24 * i:23 + 24 * i].mean() for i in range(3)]
        items["dodge"] = Seen(sum(bool(p > .5) for p in parts), min(foot, .5 + .5 * min(abs(2 * p - 1) for p in parts)))
    return foot


def _coop(view):
    """合击提示：可以按的时候外圈是一整圈白，圈里是暗的；淡出时圈变灰。"""
    img, at = view.crop(*COOP), (49, 48)
    level = lambda *radii: np.max([_ring(img, at, r).min(axis=1) for r in radii], axis=0)
    rim = level(44, 45)
    share = ((rim > 196) & (rim - level(39, 40) > 25)).mean()       # 背后是一片亮天时，圈里圈外一样白
    mark = (img[24:73, 25:74].min(axis=2) > 200).mean()
    if share >= .6 and .08 < mark < .7:
        return Seen(True, .65 + .3 * _sure(share, .6, .9))
    return Seen(False, .5 + .4 * _sure(share, .6, .35))


# ---------------------------------------------------------------- 属性圆标

_HUE_ID, _IDS = np.full(256, -1, np.int8), np.arange(10, dtype=np.int8)
for _id, _hue in HUES.items():
    for _h in range(_hue - 7, _hue + 8):
        if _HUE_ID[_h % 180] < 0 or abs(_h - _hue) < min(abs(_h - other) for i, other in HUES.items() if i != _id):
            _HUE_ID[_h % 180] = _id


_CIRCLES = np.concatenate([[(r * math.cos(a), r * math.sin(a)) for a in np.arange(n) * 2 * np.pi / n]
                           for r, n in ((.76, 24), (1.26, 24), (.12, 8), (.3, 8))]).astype(np.float32).T[:, None]      # 圆标里、圆标外、正中间


def _circles(hsv, x, y, r):
    """这几个位置像不像属性圆标：(取到的颜色, 编号, 圈上这个颜色占几成, 圈外占几成, 正中间白的占几成)。x、y、r 可以是一串。"""
    x, y, r = (np.atleast_1d(np.asarray(v, np.float32))[:, None] for v in (x, y, r))
    p = hsv[np.rint(y - r * _CIRCLES[0]).clip(0, hsv.shape[0] - 1).astype(np.intp), np.rint(x + r * _CIRCLES[1]).clip(0, hsv.shape[1] - 1).astype(np.intp)]
    ring, heart = p[:, :48], p[:, 48:]
    ids = np.where((ring[..., 1] >= 48) & (ring[..., 2] >= 135), _HUE_ID[ring[..., 0]], -1)
    votes = (ids[:, :24, None] == _IDS).sum(axis=1)
    best = votes.argmax(axis=1)
    return p, best, votes.max(axis=1) / 24, (ids[:, 24:] == best[:, None]).mean(axis=1), ((heart[..., 1] < 75) & (heart[..., 2] > 185)).mean(axis=1)


def _badge_score(hsv, x, y, r, small):
    """像不像圆标，几分，后面跟着 (取到的颜色, 编号, 圈上占几成, 正中间白的占几成)。

    圈外也是这个颜色要扣分；整圈都是这个颜色、深浅和外面不同、中间又有白色图案的除外，那是背景碰巧同色。
    """
    p, best, inside, outside, heart = _circles(hsv, x, y, r)
    cut = .6 * outside
    for i in () if small else np.flatnonzero((outside > .1) & (heart >= .25) & (inside >= .9)):
        if abs(_mid(p[i, :24, 1:].astype(np.int16)) - _mid(p[i, 24:48, 1:].astype(np.int16))).max() >= 25:
            cut[i] = 0
    return inside - cut, p, best, inside, heart


def _badge_names(p, best):
    """圆标的属性编号，风和地分不出的是 None。"""
    return [_element(int(i), m) for i, m in zip(best, _mid(p[:, :24], 1).astype(float))]


def _element(i, hsv):
    if i == 3:                      # 风和地色相一样，风更亮更艳；又小又远时夹在中间，分不出就不说
        more = hsv[2] - 214 + (hsv[1] - 128) * .5
        return 2 if more > 20 else 3 if more < -15 else None
    return 0 if i == 6 and hsv[1] < 95 else i


def _elements(names, sure):
    return BLIND if not names or None in names else Seen(tuple(names), sure)


# ---------------------------------------------------------------- 首领血条

def _boss(view, names=True, fight=None):
    """画面顶部的首领血条。返回 Enemy，没有返回 None。fight 是右上角图标说的在不在打首领：说在，血很少时就不用再找旁证；说不在，血多也要旁证。"""
    img = view.crop(*BOSS)
    b, g, r = cv2.split(img[:, 17:632])
    red, low = cv2.subtract(r, cv2.max(g, b)), cv2.min(cv2.min(b, g), r)
    core, beside = red[41:47].mean(axis=0), np.maximum(red[36], red[50:52].mean(axis=0))
    filled = (core > 70) & (core - beside > 30)         # 红叶、火焰是一大片红；血条上下那道缝不红
    card = _card(low[41:47].mean(axis=0), red[41:47].mean(axis=0))
    hidden = False
    if card is not None:                        # 捕捉线上的小卡片盖住左右各十来列：右边还是红的就接上；到这里为止的，尽头看不见
        c = int(card)
        if filled[c + 15:c + 19].any():
            filled[c - 14:c + 15] = True
        else:
            hidden = bool(filled[max(0, c - 18):c - 12].any())
    hp_at = _reach(filled)
    if hp_at < 5:
        return None
    white, near = low[62:66].mean(axis=0), np.maximum(low[58], low[70]).astype(np.float64)
    poised = (white > 198) | (white > 170) & (white - near > 30)
    held = (poised & (white - near > 30))[3:15].mean()
    # 破了架势，正中间有一块金字。秋叶、沙地也是金的，但那是一整片，字是一笔一笔断开的：一行里真的会断二十次
    gold = cv2.inRange(cv2.cvtColor(img[61:69, 200:440], cv2.COLOR_BGR2HSV), (9, 95, 105), (34, 255, 255)) > 0
    breaks = lambda part: float((part[:, 1:] != part[:, :-1]).sum()) / len(part)
    strokes = breaks(gold[:, 82:168]) - max(breaks(gold[:, :75]), breaks(gold[:, 175:]))
    if poised[265:351].mean() > .8:             # 架势的白条从字的位置穿过去了
        broken = Seen(False, .95)
    else:
        broken = Seen(True, .5 + .45 * _sure(strokes, 5, 9)) if strokes > 5 else Seen(False, .95 - .45 * _sure(strokes, 2, 5))
    # 血很少时红的只剩一小截，得有旁证
    if (hp_at < 60 or fight is False) and (filled[2:max(4, hp_at - 1)].mean() < .8 or not (fight or broken.value or held >= .5 or np.median(white - near) <= -8)):
        return None
    stance = Seen(0., .85) if _trusted(broken) else Seen(round(_reach(poised) / 6.15, 1), .6 + .35 * held) if held > .5 and broken.value is not None else BLIND
    hp = Seen(round(card / 6.15, 1), .6) if hidden else Seen(min(100., round(hp_at / 6.15, 1)), .65 + .3 * _sure((core - beside)[:hp_at].mean(), 30, 90))
    return Enemy("首领", hp, stance, broken, _boss_elements(img, view.k < .5) if names else BLIND, False, (653, 93, 1268, 103),
                 None if card is None else round(card / 6.15, 1))


def boss_bar(frame):
    """画面顶部有没有首领血条。不建 BattleHud、只想知道是不是进了首领战的用它：跑图、场景识别。红叶、火焰、野生奇波的名牌都不算。"""
    box = frame_box(frame) if getattr(frame, "ndim", 0) == 3 and min(frame.shape[:2]) >= 300 else None
    if box is None:
        return False
    view = _View(frame, box)
    return _boss(view, False, _menu(view).value) is not None


def _can_catch(boss, line):
    """血低没低过捕捉线。离得太近时说不准。"""
    return BLIND if line is None else Seen(boss.hp.value < line, min(boss.hp.sure, .5 + .45 * _sure(abs(boss.hp.value - line), 2, 5)))


def _card(low, red):
    """捕捉线上那张小卡片在第几列：中间一块白，两边是深灰。掉血后的白尾巴有一边挨着红，不算。"""
    edges = np.flatnonzero(np.diff(np.concatenate([[0], low > 170, [0]])))
    for a, z in zip(edges[::2], edges[1::2]):
        if 3 <= z - a <= 16 and 12 <= a and z <= len(low) - 12:
            if all(low[side].min() < 125 and red[side].min() < 60 for side in (slice(a - 5, a - 1), slice(z + 1, z + 5))):
                return float(a + z) / 2
    return None


def _boss_elements(img, small):
    """名字左边的属性圆标。圆标和名字整组居中，名字长了圆标就往左挪，所以沿着这一行找。"""
    hsv = cv2.cvtColor(img[:36, 110:380], cv2.COLOR_BGR2HSV)
    xs = np.arange(16, 254, 2)
    p, best, inside, outside, _ = _circles(hsv, xs, np.full(xs.size, 17.7), np.full(xs.size, 12.5))
    glyph = small | (cv2.blur(hsv[..., 1], (9, 9))[18, xs] < .8 * _mid(p[:, :24, 1], 1))         # 中间是白色图案；小图上糊掉了，不看
    score = np.convolve(np.where(glyph, inside - .6 * outside, 0), np.ones(3) / 3, "same")      # 抹平一点，顶点才落在正中
    found = []
    for i in np.argsort(-score):
        if score[i] < (.6 if small else .55) or len(found) == 3:
            break
        if all(abs(xs[i] - x) >= 24 for x, *_ in found):
            found.append((int(xs[i]), i, float(score[i])))
    found.sort()
    if not found or any(not 25 <= b[0] - a[0] <= 33 for a, b in zip(found, found[1:])):        # 几个圆标紧挨着排，隔远的是背景
        return BLIND
    ends = (abs(xs - found[0][0] + 29) <= 3) | (abs(xs - found[-1][0] - 29) <= 3)
    if len(found) < 3 and inside[ends & glyph].max(initial=0) > .75:        # 旁边还有一个，只是和背景同色看不真切：没认全就不说
        return BLIND
    at = [i for _, i, _ in found]
    return _elements(_badge_names(p[at], best[at]), .6 + .35 * _sure(min(s for *_, s in found), .55, .85))


# ---------------------------------------------------------------- 场地：头顶血条、预警

def _field(view, *, channels=True):
    """中间那块场地，缩到一半；画面本来就小的不动。返回 (图, 每个 1080p 像素合几个小像素, 蓝, 绿, 红, 比绿和蓝多红多少)。"""
    x0, y0, x1, y1 = FIELD
    s = .5 if view.k >= .5 else view.k
    small = view.crop(*FIELD, size=(round((x1 - x0) * s), round((y1 - y0) * s)))
    if not channels:        # 十字预警只用缩图，血条和锁定才需要各色和红色差
        return small, s
    b, g, r = cv2.split(small)
    return small, s, b, g, r, cv2.subtract(r, cv2.max(g, b))


def _enemies(view, field, boss=False):
    """头顶血条：上浅下深的红条，左端上方有属性圆标。先在缩小图里找红色横条，再回原图细看。返回 (敌人, 有没有像血条又认不准的)。"""
    skip = round((108 - FIELD[1]) * field[1]) if boss else 0        # 再往上是首领血条
    s, small, b, g, r, red = field[1], *(m[skip:] for m in (field[0], *field[2:]))
    mask = cv2.bitwise_and(cv2.bitwise_and(cv2.inRange(red, 62, 255), cv2.inRange(r, 165, 255)), cv2.inRange(cv2.absdiff(g, b), 0, 45))
    _cover(mask, s, skip)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((1, 5), np.uint8))
    # 精英的血条外面有一圈细红边，会和血条粘成一块：去掉细线再找一遍
    masks = mask, cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 1), np.uint8))
    boxes = [(*cv2.boundingRect(c), k) for k in (0, 1) for c in cv2.findContours(masks[k], cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]]
    boxes = [box for box in boxes if 5 <= box[2] <= 345 and box[3] <= 7 + .22 * box[2] and box[2] >= 1.5 * box[3]]
    found, left, doubt = [], [24, 10], False        # 两遍各最多细看几条，免得满屏红花时太慢
    for x, y, w, h, k in sorted(boxes, key=lambda box: -box[2] / box[3]):           # 又细又长的先看
        if not left[k]:
            doubt = True                    # 没看完，不能说没有
            continue
        blob = masks[k][y:y + h, x:x + w]
        thick, (blue, green, bright, _) = cv2.countNonZero(blob) / w, cv2.mean(small[y:y + h, x:x + w], mask=blob)
        if thick > 27 * s + 1.5 or abs(green - blue) > 27 or bright < 185 or bright - max(blue, green) < 80:      # 太厚，或者偏橙偏粉：花、叶子、火
            continue
        part, tone = blob > 0, g[y:y + h, x:x + w].astype(np.float32)
        count = np.maximum(part.sum(axis=0), 1)
        rows, across = (part * np.arange(h)[:, None]).sum(axis=0) / count, (part * tone).sum(axis=0) / count
        if (abs(across - green) < 30).mean() < .75 or thick >= 1.8 and (part * tone * (np.arange(h)[:, None] - rows)).sum() >= 0:
            continue                        # 从左到右颜色不匀，或者不是上亮下暗
        slope = float((np.arange(w) - (w - 1) / 2) @ rows) * 12 / (w ** 3 - w) if w >= 14 and h >= 3 else 0.        # 最小二乘的斜率
        if abs(slope) > .25:
            continue
        left[k] -= 1
        at = FIELD[0] + x / s, FIELD[1] + (skip + y + float(rows.mean()) - slope * (w - 1) / 2 + .5) / s
        if any(e.box[0] - 8 <= at[0] <= e.box[2] and abs(e.box[1] - at[1]) < max(14, .04 * (e.box[2] - e.box[0]))
               and (at[0] - e.box[0] < 12 or e.box[1] - 2 <= at[1] <= e.box[3] + 2) for e in found):        # 同一条又找到一遍，或者它断开的后半截。头在它中间、又高低错开的，是肩并肩的另一只
            continue
        times = 2 if thick > 16 * s or w > 215 else 1       # 太大的退远一倍再看
        enemy = _overhead(_Half(view) if times > 1 else view, at[0] / times, at[1] / times, slope, w / s / times)
        if enemy:
            cut = times * enemy.box[2] > 1920               # 有一截在画面外面：只算看得见的，一直红到边上的不知道还剩多少血
            found.append(replace(enemy, box=tuple(min(1920, times * v) for v in enemy.box), hp=BLIND if cut and enemy.hp.value > 99 else enemy.hp))
        doubt |= enemy is False
    # 一颗锁定标记只算给横着离它最近的那条血条
    badges = [(x0 - 8, y0 - .28 * (x1 - x0), x0 + .6 * (x1 - x0), y0) for x0, y0, x1, _ in (e.box for e in found)]
    near = [(*at, i) for i, e in enumerate(found) if (at := _star(field, e.box, badges)) is not None]
    if near:
        _, star, i = min(near)
        found[i] = replace(found[i], locked=True, star=star)
    return sorted(found, key=lambda e: (not e.locked, e.box[0] - e.box[2])), doubt


def _cover(mask, s, skip=0, panels=PANELS):
    """把四周界面占着的地方涂掉。mask 是场地上的一层，s 是它缩到几成，skip 是上面去掉了几行。"""
    for x0, y0, x1, y1 in panels:
        mask[max(0, round((y0 - FIELD[1]) * s) - skip):max(0, round((y1 - FIELD[1]) * s) - skip), round((x0 - FIELD[0]) * s):round((x1 - FIELD[0]) * s)] = 0


def _darkest(img):
    """每一点蓝绿红里最小的那个。"""
    b, g, r = cv2.split(img)
    return cv2.min(cv2.min(b, g), r)


def _mid(a, axis=0):
    """中位数。np.median 光是调用的开销就比这里的数据大得多。"""
    n = a.shape[axis] // 2
    return np.partition(a, n, axis=axis).take(n, axis=axis)


def _share(a, share):
    """从小到大排在这个份额处的数。"""
    n = int(share * len(a))
    return float(np.partition(a, n)[n])


def _plain(rows):
    """这几行合起来看，是不是从头到尾一个颜色。返回 (是不是, 什么颜色)。上下边缘会发虚，只看中间一半。"""
    core = rows[len(rows) // 4:len(rows) - len(rows) // 4].mean(axis=0)
    colour = _mid(core)
    off = np.abs(core - colour).max(axis=1)
    return (off <= 12).mean() >= .5 and (off < 28).mean() >= .8, colour


def _stripe(view, x, y, slope, wide):
    """像不像血条：整条一个颜色，上半边亮下半边暗。像就返回 (上沿离 y 几行, 多厚, 红到多少才算)。头发、木栏、火焰过不了这一关。"""
    bgr = view.slanted(x, y, slope, int(min(wide, 150)), 9, 10)[:, 1::max(1, int(min(wide, 150)) // 36)].astype(np.int16)       # 隔几列看一列就够
    red = bgr[..., 2] - np.maximum(bgr[..., 0], bgr[..., 1])
    head = _mid(red, 1)
    at = 5 + int(head[5:14].argmax())
    hot = head > max(25., .5 * head[at])        # 精英的血条外面还有一圈红边，只要中间这一段
    above, under = _run(hot[at::-1], 1), _run(hot[at:], 1)
    top, thick = at - above + 1, above + under - 1
    if thick < 3 or above > at or at + under > 18:
        return None
    part = max(1, thick // 3) + 1
    if bgr[top:top + part, :, 1].mean() - bgr[top + thick - part:top + thick, :, 1].mean() < 12:
        return None
    plain, (b, g, r) = _plain(bgr[top:top + thick])
    if not plain or abs(g - b) > 20 or r < 178 or r - max(g, b) < 80:
        return None
    return top - 9, thick, .5 * head[at]


def _overhead(view, x, y, slope, wide):
    """回原图细看一条红条，是头顶血条就读出来；不像血条返回 None；像血条、但圆标对不上返回 False。"""
    stripe = _stripe(view, x, y, slope, wide)
    if stripe is None:
        return None
    thick, least = stripe[1:]
    biggest = 4.4 * thick + 3                       # 圆标最大多大，决定要取多大一块来看
    up, down = min(88, int(1.85 * biggest) + 2), min(38, int(3.4 * thick) + 6)
    top = up + stripe[0]
    bottom, middle = top + thick, top + thick / 2
    strip = view.slanted(x - 6, y - 6 * slope, slope, int(min(460, max(12 * biggest, wide + 40))), up, down)
    core = strip[top:bottom].astype(np.int16)
    _, g, r = core.mean(axis=0).T
    line = (core[..., 2] - np.maximum(core[..., 0], core[..., 1])).mean(axis=0) > least
    begin = int(np.argmax(line[:16])) if line[:16].any() else 6
    # 断开一小截就是到头了，后面再有红的是精英的饰边、旁边那条血条；只有闪光那样窄窄一道亮线压着时才跨过去
    glare = ((g > 200) & (r > 235))[begin:]
    lit = np.flatnonzero(line[begin:][:_run(line[begin:] | glare & (glare.mean() < .15), max(4, thick // 2))])
    filled = int(lit[-1]) + 1 if lit.size else 0
    if filled < 5 or not _plain(core[:, begin:begin + filled])[0]:
        return None
    # 精英下面多一条白色的架势槽。白得比再往下的地方明显才算，不然亮背景也像
    low = _darkest(strip[bottom:, begin:]).astype(np.int16)
    deep = int(.8 * thick)
    deep += int(low[deep:int(1.7 * thick) + 2, 3:20].mean(axis=1).argmax())
    # 红的只剩一小截时斜率量不准，越往右容许偏得越多
    white = np.where(abs(np.arange(len(low))[:, None] - deep) <= 1.5 + min(.05, 1.2 / wide) * np.arange(low.shape[1]), low, 0).max(axis=0)
    poised = (white > 195) & (white - low[min(len(low) - 1, int(2.3 * thick) + 1)] > 20)
    held = max(poised[3:13].mean(), poised[6:20].mean()) > .7       # 槽里只剩一点时看前面，前面被挡住时看后面
    start = int(poised[:12].argmax())
    stance = start + _run(poised[start:], 6) if held else 0
    clear_end = (white[stance + 2:stance + 10] > 195).mean() < .4 if stance + 10 < len(white) else True         # 后面还是一片白，看不出槽到哪里为止
    # 左上角有一到三个属性圆标，整条血的长度是圆标直径的 7.4 倍（精英 9.8 倍）：两边对得上才算
    hsv, small = cv2.cvtColor(strip[:up], cv2.COLOR_BGR2HSV), view.k < .5
    sizes, lifts = np.arange(max(10., 1.8 * thick), biggest, max(1., .15 * thick)), (1.02, 1.1, 1.18)
    tries = np.tile(np.repeat(sizes, 3), 2)         # 第一、第二个圆标，每种大小、每种高度都试
    nth = np.repeat((.47, 1.73), tries.size // 2)
    one, two = _badge_score(hsv, begin + nth * tries, middle - np.tile(lifts, 2 * sizes.size) * tries, tries / 2, small)[0].reshape(2, -1, 3)
    # 第二个也在就更有底；第一个被挡住了，就要第二个很像
    score = two - .25 if one.max() < .5 else one + .5 * np.maximum(0, two - .4)
    best = score.max(axis=1)
    # 空槽也是上亮下暗，到尽头突然没有了。drop：左边 6 列比右边一截更像槽多少；body：总长的最后四分之一、红色没到的那一段，都得像槽
    half = (thick + 1) // 2
    shade = np.cumsum(np.concatenate([[0], core[:half, begin:, 1].mean(axis=0) - core[half:, begin:, 1].mean(axis=0)]))
    ends = np.arange(max(8, filled - 3), int((len(shade) - 6) / 1.1))
    after = ends + 5 + ends // 10
    left = (shade[ends] - shade[ends - 6]) / 6
    right = np.maximum((shade[after] - shade[ends + 1]) / (after - ends - 1), (shade[ends + 8] - shade[ends + 1]) / 7)      # 紧挨着的几列也得不像槽：红的到头了，槽不一定到头
    body = (shade[ends] - shade[ends * 3 // 4]) / (ends - ends * 3 // 4)
    if len(ends):
        body = np.where(ends > filled + 8, np.minimum(body, (shade[ends] - shade[ends[0] + 5]) / np.maximum(1, ends - ends[0] - 5)), body)
    drop = (left - right > 18) & (right < .5 * left) & (body > 18)
    full, size, sure, elite = 0., 0., 0., held
    if small and .9 * filled <= stance <= filled and np.interp(stance / 9.8, sizes, best, 0, 0) > .45:     # 小图上精英右端的红色饰边会和血条糊在一起，以架势槽为准
        full, size, sure = float(stance), stance / 9.8, 1.4
    for ratio in (7.4, 9.8) if not full and len(ends) else ():
        fit = np.interp(ends / ratio, sizes, best, 0, 0)
        both = np.where(drop & (fit > .5), np.minimum((left - right) / 50, 1) + fit + .3 * (held and ratio > 9), 0)
        if both.max() > sure:
            k = int(np.argmax(both >= both.max() - .3))         # 几处都像尽头的取最近的：槽后面正好是一丛叶子时，它也上亮下暗，看着像槽又长了一截
            full, size, sure, elite = float(ends[k]), float(ends[k] / ratio), both.max(), ratio > 9
    if not full:                    # 看不到槽的尽头，就按圆标大小推总长
        if best.max() < .8:
            return False if filled >= (16 if (drop & (ends > max(60, filled + 8))).any() else 30) else None       # 红的够长；后面看得见空槽的，短一点也算
        size = float(np.median(sizes[best >= best.max() - .05]))
        full = max(filled, (9.8 if elite else 7.4) * size)
    if small and filled < .3 * full:      # 小图上短短一截红，分不清是残血还是火苗
        return None
    lift = lifts[int(score[int(abs(sizes - size).argmin())].argmax())]
    score, p, best, inside, heart = _badge_score(hsv, begin + (.47 + 1.26 * np.arange(3)) * size, np.full(3, middle - lift * size), np.full(3, size / 2), small)
    if not small and heart[:2].max() < .2:
        return False                # 草地、木头上碰巧有一圈同色的，中间不会是白色图案
    count = int(np.argmin(np.append(score, 0) >= .5))
    elements, clear = _badge_names(p[:count], best[:count]) if count else [], float(score[:count].min(initial=1.))
    if count < 3 and inside[count] > (.75 if small else .9) and (small or heart[count] >= .25):      # 下一个位置又像又不像，多半和背景同色：没认全就不说
        elements = []
    return Enemy("精英" if elite else "小怪", Seen(round(min(100., 100 * filled / full), 1), .65 + .25 * _sure(sure, 1., 1.8) if sure else .6),
                 Seen(round(min(100., 100 * stance / full), 1), .7) if stance and elite and clear_end else BLIND, BLIND,
                 _elements(elements, .5 + .45 * _sure(clear, .55, .9)), False,
                 tuple(round(v) for v in (x - 6 + begin, y + top - up, x - 6 + begin + full, y + bottom - up)))


def _star(field, box, badges):
    """血条下面的敌人身上有没有锁定标记：一颗白星，外面一圈红晕。有就返回 (它横着离血条正中多远, 它在哪)，没有返回 None。

    badges 是各条血条上放圆标的那块：火属性的圆标也是红底白心，落在那里的不算。
    """
    small, s, *_, red = field
    middle, wide = (box[0] + box[2]) / 2, box[2] - box[0]
    x0, x1 = (int(max(0, (v - FIELD[0]) * s)) for v in (middle - .5 * wide, middle + .5 * wide))        # 再往外，就是旁边那只身上的了：没招惹过的没有血条
    y0, y1 = (int(max(0, (v - FIELD[1]) * s)) for v in (box[3] + 12, box[3] + 380))
    part = small[y0:y1, x0:x1]
    if not part.size:
        return None
    a = np.arange(8) * np.pi / 4 + np.pi / 8            # 躲开星芒，看它们之间
    for contour in cv2.findContours(cv2.inRange(part, (205, 205, 215), (255, 255, 255)), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]:
        x, y, w, h = cv2.boundingRect(contour)
        if not 5 * s <= w <= 56 * s or not .55 <= w / h <= 1.8:
            continue
        cx, cy = x0 + x + (w - 1) / 2, y0 + y + (h - 1) / 2
        if any(a <= FIELD[0] + cx / s <= c and b <= FIELD[1] + cy / s <= d for a, b, c, d in badges):
            continue
        ring = lambda r: red[np.clip(np.rint(cy - r * s * np.cos(a)), 0, red.shape[0] - 1).astype(int),
                             np.clip(np.rint(cx + r * s * np.sin(a)), 0, red.shape[1] - 1).astype(int)].astype(int)
        glow = ring(14)
        if (glow > 30).mean() >= .75 and np.median(glow) > np.median(ring(40)) + 20:
            return abs(FIELD[0] + cx / s - middle), (round(FIELD[0] + cx / s), round(FIELD[1] + cy / s))
    return None


def _lone_star(view, field, foes):
    """没有哪条血条认领的白星在哪（1080p 坐标），没有是 None。没招惹过的奇波没有血条，锁上以后身上只有这颗星。

    星的个头不随远近变：上下左右四条臂亮，臂和臂之间暗。红晕是半透明叠上去的，蓝的、绿的身子上只是没那么蓝、没那么绿，所以也和外面一圈比。
    真星那一圈本身就红 57 到 68，采集物的闪光、伤害数字、任务图标不到 20。
    外面看四圈，拿最不红的一圈比：蓝身子小，最外那一圈常落在沙地上，沙地自己就偏红，只比它就认不出（12-25，水灵仔一系按了锁定，过半认不到星）。
    量过：13 张真星拿 6 张算，差 68 到 109；不是星、四条臂又像的 216 处最多差 38。
    """
    small, s = field[:2]
    white = cv2.inRange(small, (205, 205, 205), (255, 255, 255))
    _cover(white, s, panels=(*PANELS, QUESTS, LEFTOVER))
    a, best = np.arange(16) * np.pi / 8, None
    for contour in cv2.findContours(white, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)[0]:        # 白身子会把星围在里面，里面的也要
        x, y, w, h = cv2.boundingRect(contour)
        if not 7 * s <= w <= 26 * s or not 7 * s <= h <= 26 * s or not .5 <= w / h <= 2:
            continue
        cx, cy = x + (w - 1) / 2, y + (h - 1) / 2
        at = round(FIELD[0] + (cx + .5) / s), round(FIELD[1] + (cy + .5) / s)
        if any(e.box[0] - 8 <= at[0] <= e.box[2] and e.box[1] - .28 * (e.box[2] - e.box[0]) <= at[1] <= e.box[3] for e in foes):
            continue                                # 血条上火属性的圆标也是红底白心
        r = np.array([13, 16, 20, 23, 26, 38])[:, None] * s
        p = small[np.rint(cy - r * np.cos(a)).astype(int).clip(0, small.shape[0] - 1), np.rint(cx + r * np.sin(a)).astype(int).clip(0, small.shape[1] - 1)].astype(int)
        red = p[..., 2] - np.maximum(p[..., 0], p[..., 1])
        near = np.median(np.maximum(red[0], red[1]))
        if (near >= 30 or near - np.median(red[2:], axis=1).min() >= 50) and (best is None or near > best[0]) and _starry(view, *at):
            best = near, at
    return best and best[1]


def _starry(view, x, y):
    """这里是不是四条臂都亮、臂和臂之间暗。粗找的中心会偏一两个像素，挪着试。"""
    low = _darkest(view.crop(x - 16, y - 16, x + 17, y + 17)).astype(int) if 22 <= x <= 1898 and 22 <= y <= 1058 else None
    if low is None:
        return False
    a = np.arange(4) * np.pi / 2
    shift = np.mgrid[-1:2, -1:2].reshape(2, 9, 1)
    ray = lambda off: low[np.rint(16 + shift[0] - 9 * np.cos(a + off)).astype(int), np.rint(16 + shift[1] + 9 * np.sin(a + off)).astype(int)]
    arms, gaps = ray(0.), np.concatenate([ray(np.pi / 8), ray(-np.pi / 8)], axis=1)
    return bool(((arms.min(axis=1) >= 150) & (arms.mean(axis=1) - gaps.mean(axis=1) >= 50)).any())


def _stub(view, star, foes=()):
    """只剩一丝血的：红的不到 8% 就认不出血条，可那条灰槽还在。白星上方有一条横槽，长短又和它上面那个「Lv.」配得上，就当它是一条锁着的血条，好把最后一刀补上。没有是 None。
    只在有白星、没有血条认领它的时候找，foes 是已经认出来的血条，不重复算。它就是一条普通血条：上面写没写 SPECIAL 照样一眼一眼看满。
    两张 1080p 真图：槽长 139、118，比上下亮 70 以上，两头齐齐断开；「Lv.」离左头 .37、.36 个槽长，在槽上面 21 到 24 点。真名牌底下是名字，一笔一笔断开的，连不成这么长。
    """
    x0, x1, y0, y1 = max(FIELD[0], star[0] - 240), min(FIELD[2], star[0] + 240), max(FIELD[1], star[1] - 436), star[1] - 12
    if x1 - x0 < 120 or y1 - y0 < 60:
        return None
    part = view.crop(x0, y0, x1, y1)
    small = cv2.cvtColor(part, cv2.COLOR_BGR2GRAY)
    thick, gray = cv2.dilate(small, np.ones((3, 1), np.uint8)).astype(np.int16), small.astype(np.int16)
    lit = np.zeros_like(small)
    lit[6:-6] = (thick[6:-6] - np.maximum(gray[:-12], gray[12:]) > 10) * np.uint8(1)          # 和 _slotted 一样：比上面、下面都亮
    lines = cv2.morphologyEx(cv2.morphologyEx(lit, cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8)), cv2.MORPH_OPEN, np.ones((1, 80), np.uint8))       # 断开八格以内算连着；不到八十点长的不是
    boxes = [cv2.boundingRect(c) for c in cv2.findContours(lines, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)[0]]
    boxes = sorted(boxes, key=lambda box: -int(lit[box[1]:box[1] + box[3], box[0]:box[0] + box[2]].sum(axis=1).max()))[:8]
    if (one := _stub_elite(part, small, lit, boxes, star[0] - x0, star[1] - y0)) is not None:
        a, row, wide, hp = one
        if not any(e.box[0] - 8 <= x0 + a + wide / 2 <= e.box[2] + 8 and abs(e.box[1] - y0 - row) < 14 for e in foes):
            return Enemy("精英", Seen(max(3., hp), .65), locked=True, box=(x0 + a, y0 + row, x0 + a + wide, y0 + row + max(4, round(.045 * wide))), star=star)
    for x, y, w, h in boxes:
        row = y + int(lit[y:y + h, x:x + w].sum(axis=1).argmax())
        b, g, r = cv2.split(part[row:row + 4])
        level, middle, red = np.median(thick[row, x:x + w]), x + w // 2, (cv2.subtract(r, cv2.max(g, b)) > 60).any(axis=0)
        on = ((abs(thick[row] - level) <= 28) | red) & (lit[row] > 0)          # 除了红的那一点，一条槽从头到尾一个深浅，旁边接着的草叶、树枝不是
        a, z = middle + 1 - _run(on[middle::-1], 8), middle + _run(on[middle:], 8)
        wide = z - a
        sizes = [size for size in _TAG_SIZES[:7] if .6 <= size * 125 / max(1, wide) <= 1.25]          # 小一截的也比一比：精英的槽长，上面的字按小怪算只有七成半大，让它挑中真正的大小，下面才去得掉
        off = abs(x0 + (a + z) / 2 - star[0])
        if not sizes or a <= 1 or z >= x1 - x0 - 1 or off > .5 * wide or star[1] - y0 - row > 380 or any(
                e.box[0] - 8 <= x0 + (a + z) / 2 <= e.box[2] + 8 and abs(e.box[1] - y0 - row) < 14 for e in foes):
            continue
        left, top = max(0, round(a + .08 * wide) - 2), max(0, round(row - 27 * sizes[-1]))
        marks = _levels(small[top:max(0, round(row - 14 * sizes[0])) + round(14 * sizes[-1]), left:round(a + .5 * wide + 20 * sizes[-1]) + 2], sizes)
        size = next((size for u, v, size, _ in marks if .08 * wide <= left + u - a <= .5 * wide and 14 * size <= row - top - v <= 27 * size), 0.)          # 最像的那一处
        if size * 125 / wide < .87:         # 没有；或者照精英的 165 点算更配：报成小怪就会当成要打的，精英看下面那一遍
            continue
        hp = 100 * _run(red[a:z], 4) / wide
        if hp > 20:                     # 红的这么长，平常那样就认得出：没认出来的是别的东西
            continue
        return Enemy("小怪", Seen(max(3., round(hp, 1)), .65), locked=True, box=(x0 + a, y0 + row, x0 + z, y0 + row + max(4, round(.045 * wide))), star=star)
    return None


def _stub_elite(part, small, lit, lines, x, y):
    """只剩一丝血的精英：(槽的左头, 第几行, 多长, 剩百分之几)，没有是 None。x、y 是那颗星在哪。
    12-28 实机，丝血的精英影蝠就在跟前，锁着它站了四十多秒没挥：槽常让刀光、绿球断开，量不出多长，所以照「Lv.」推：它离左头 .39 个槽长，槽长是字的 165 倍，右上角还写着红色的 ELITE。"""
    for u, v, w, h in lines:
        row = v + int(lit[v:v + h, u:u + w].sum(axis=1).argmax())
        sizes = [size for size in _TAG_SIZES if .45 <= w / (165 * size) <= 1.25]
        if not sizes or not 12 <= y - row <= 380:
            continue
        left, top = max(0, u - 20), max(0, round(row - 27 * sizes[-1]))
        found = _levels(small[top:max(0, round(row - 14 * sizes[0])) + round(14 * sizes[-1]), left:u + round(.75 * w) + 20], sizes) if row > 14 * sizes[0] else ()
        for a, b, size, _ in found:
            wide = round(165 * size)
            for wide in (wide, round(1.08 * wide)):           # 字只比九档大小，槽长有几个点的出入
                a0 = left + a - round(.39 * wide)
                if (14 * size <= row - top - b <= 27 * size and -.1 * wide <= a0 and abs(a0 + wide / 2 - x) <= .5 * wide and _crowned(part, a0, wide, row, size)
                        and lit[row - 1:row + 2, max(0, a0):a0 + wide].any(axis=0).mean() >= .5):
                    b_, g, r = cv2.split(part[row:row + 4, max(0, a0):a0 + wide])
                    hp = 100 * _run((cv2.subtract(r, cv2.max(g, b_)) > 60).any(axis=0), 4) / wide
                    if hp <= 20:
                        return max(0, a0), row, wide, round(hp, 1)
    return None


def _crowned(part, a, wide, row, size):
    """这条槽的右上角写没写红色的 ELITE：和「Lv.」一样高，从槽的七成多一点写到头，亮笔画外面一圈红晕。整片一个颜色的（花、叶子）不算。"""
    x0, x1, y0, y1 = round(a + .74 * wide), round(a + 1.01 * wide), max(0, round(row - 24 * size)), max(0, round(row - 11 * size))
    if y1 - y0 < 6 or x0 < 0 or x1 > part.shape[1]:
        return False
    b, g, r = cv2.split(part[y0:y1, x0:x1])
    on = cv2.subtract(r, cv2.max(g, b)) > 45
    return bool(on.any(axis=0).mean() >= .5 and on.mean() >= .2 and g.std() >= 22)


# 以下都在 1/4 大小的图上数：一条臂多长、离开线多远就不该再有颜色、和两侧多远处比亮
_ARM, _ASIDE, _NEAR = 25, 6, 4


def _rise(c, d):
    """每一点比上方、下方隔 d 格的地方都高出多少。"""
    out = np.zeros_like(c)
    out[d:-d] = cv2.subtract(c[d:-d], cv2.max(c[2 * d:], c[:-2 * d]))
    return out


def _arms(small):
    """每一点往左、往右各连着多长的亮线（0 到 255），再加上线本身。竖线就把图转过来再算一遍。

    闪光是发光叠上去的，线芯烧得近白，叠在草地上又会偏黄。所以这里红的黄的一起找，是什么颜色由 _light 去分。
    """
    b, g, r = cv2.split(small)
    both, between = cv2.bitwise_and, cv2.inRange
    over_g, over_b = cv2.subtract(r, g), cv2.subtract(r, b)
    golden = cv2.compare(cv2.subtract(g, b), cv2.convertScaleAbs(over_b, alpha=.48), cv2.CMP_GE)       # 绿靠近红是黄橙，靠近蓝是红
    warm = cv2.max(between(over_b, 24, 255), both(between(over_b, 12, 255), between(g, 225, 255)))
    pink = both(both(between(r, 180, 255), between(over_g, 36, 255)), cv2.bitwise_not(golden))
    brighter, redder = between(_rise(g, _NEAR), 10, 255), between(_rise(over_g, _NEAR), 16, 255)
    line = cv2.max(both(pink, cv2.max(redder, both(brighter, between(r, 245, 255)))),
                   both(both(brighter, warm), both(golden, between(r, 225, 255))))
    line, half = cv2.dilate(line, np.ones((3, 1), np.uint8)), _ARM // 2 + 1         # 加粗一格，线斜一点也接得上
    long, wide = (cv2.blur(m, (_ARM, 1)) for m in (line, cv2.morphologyEx(line, cv2.MORPH_OPEN, np.ones((9, 1), np.uint8))))
    # 粗的一大片、上下都有线的一排排，不是闪光；只有一边有另一条细线（血条、另一个十字的臂）不要紧
    run, d = np.zeros_like(line), _ASIDE
    beside = cv2.max(cv2.max(wide[2 * d:], wide[:-2 * d]), cv2.min(long[2 * d:], long[:-2 * d]))
    run[d:-d] = cv2.subtract(long[d:-d], beside)
    left, right = np.zeros_like(run), np.zeros_like(run)
    left[:, half:], right[:, :-half] = run[:, :-half], run[:, half:]
    return left, right, line


_LIGHT = ((np.arange(256) / 255) ** 2.2).astype(np.float32)         # 画面上的数值还原成光有多强
_CUT, _ALONG = np.arange(-7, 8), np.arange(5, 23, 2)[:, None]            # 横着切一刀看 15 格，每条臂切 9 刀
_ARM_ROWS = np.stack([_CUT + 0 * _ALONG, _CUT + 0 * _ALONG, -_ALONG + 0 * _CUT, _ALONG + 0 * _CUT])        # 左、右、上、下
_ARM_COLS = np.stack([-_ALONG + 0 * _CUT, _ALONG + 0 * _CUT, _CUT + 0 * _ALONG, _CUT + 0 * _ALONG])
_LAMPS = np.float32([(.3, .6, 1.), (.09, .112, 1.), (1., 1., 1.)])          # 黄、红、白三种光。红和白是特效自己的颜色，黄照真画面调过
_ADDED = (np.geomspace(.03, 3, 24, dtype=np.float32)[:, None] * _LAMPS[:, None])[None, :, None]      # (1, 三种, 1, 多强, 蓝绿红)


def _light(small, x, y):
    """这个十字的四条臂各是什么颜色的光叠出来的：每条臂离黄、红、白各差多少。

    拿线两侧当底色，往上加光，加满就停在最亮，看哪种最像。只看线自己的颜色会认错：红光叠在草地上是黄的。
    """
    rows, cols = y + _ARM_ROWS, x + _ARM_COLS
    outside = ((rows < 0) | (rows >= small.shape[0]) | (cols < 0) | (cols >= small.shape[1])).any(axis=2)
    p = small[rows.clip(0, small.shape[0] - 1), cols.clip(0, small.shape[1] - 1)].reshape(-1, 15, 3)
    n = np.arange(len(p))[:, None]
    core = p[:, 5:10].sum(axis=2, dtype=np.int32).argmax(axis=1)[:, None] + 5       # 线斜着走，每一刀找最亮的那点
    seen, sides = p[n, core + np.arange(-1, 2)], _LIGHT[p[n, np.clip(core + (-6, 6), 0, 14)]]
    guess = np.sqrt(np.minimum(1, sides[:, None, :, None] + _ADDED))                # (刀, 三种, 两侧, 多强, 蓝绿红)
    off = np.abs(guess[:, None] - np.sqrt(_LIGHT[seen])[:, :, None, None, None]).sum(axis=5).min(axis=(3, 4))
    off = np.minimum(255 * off, 90).mean(axis=1).reshape(4, -1, 3)
    off[outside] = 90
    return off.mean(axis=1)


def _colour(arms):
    """四条臂合起来是什么颜色：黄、红，分不清是 None；不像预警的光返回 False。

    两个十字的臂会叠在一起，叠着的那条两种光都有，所以一条一条看，再看哪种多。最多容许一条臂被挡住。
    """
    fit = arms[:, :2].min(axis=1)
    good = (fit <= 23) & (arms[:, 2] >= fit - 2)
    if good.sum() < 3 or np.sort(fit)[:3].mean() > 20:
        return False
    lead = (arms[:, 1] - arms[:, 0])[good]
    more = int((lead > 2.5).sum()) - int((lead < -2.5).sum())
    return "黄" if more >= 2 else "红" if more <= -2 else None


def _flashes(field):
    """头顶的十字闪光：四条细长的臂碰在一点。最多容许一条臂被挡住。"""
    x0, x1 = (round((x - FIELD[0]) * field[1]) for x in ALERTS[::2])
    small = cv2.resize(field[0][:, x0:x1], ((ALERTS[2] - ALERTS[0]) // 4, (ALERTS[3] - ALERTS[1]) // 4), interpolation=cv2.INTER_AREA)
    left, right, flat = _arms(small)
    up, down, tall = (cv2.transpose(m) for m in _arms(cv2.transpose(small)))
    third = cv2.min(cv2.max(cv2.min(left, right), cv2.min(up, down)), cv2.min(cv2.max(left, right), cv2.max(up, down)))      # 第三长的臂
    last = cv2.min(cv2.min(left, right), cv2.min(up, down))
    third[9:16, 120:285] = 0        # 首领血条是一条现成的横线（纵向 84 到 112、横向 630 到 1290），竖着的臂穿过去也像十字
    spots = []
    for _ in range(12):             # 三个敌人同时闪，臂两两相交，像十字的地方就有九处
        _, peak, _, (x, y) = cv2.minMaxLoc(third)
        if peak < .68 * 255:
            break
        cv2.rectangle(third, (x - 20, y - 20), (x + 20, y + 20), 0, -1)
        if peak < .88 * 255 and last[max(0, y - 2):y + 3, max(0, x - 2):x + 3].max() < .35 * 255:
            continue
        colour = _colour(_light(small, x, y))
        if colour is False:
            continue
        length = min(flat[max(0, y - 2):y + 3, max(0, x - 60):x + 61].any(axis=0).mean(), tall[max(0, y - 60):y + 61, max(0, x - 2):x + 3].any(axis=1).mean())
        spots.append((float(length), peak, x, y, Flash(colour, ALERTS[0] + 4 * x + 2, ALERTS[1] + 4 * y + 2, .62 + .33 * _sure(peak / 255, .6, .9))))
    line, kept, found = cv2.max(flat, tall), [], []
    for length, _, x, y, flash in sorted(spots, key=lambda spot: spot[:2], reverse=True):
        # 特效里有一圈扩开的光环，和臂相交的地方也像十字；它是弯的，臂短。两个敌人站得一样高时臂也会连成一条，但两边一样长
        if not any(length < .75 * other[0] and _joined(line, x, y, *other[1:]) for other in kept):
            kept.append((length, x, y))
            found.append(flash)
    return tuple(found)


def _joined(line, x0, y0, x1, y1):
    """两点之间是不是连着同一条直线。"""
    n = max(abs(x1 - x0), abs(y1 - y0)) + 1
    return line[np.rint(np.linspace(y0, y1, n)).astype(int), np.rint(np.linspace(x0, x1, n)).astype(int)].mean() > .7 * 255


# ---------------------------------------------------------------- 没招惹过的奇波：头上的名牌

TAGS = 60, 60, 1902, 800            # 名牌在这里找
_TAG_SIZES = .8, .9, 1., 1.12, 1.35, 1.6, 1.9, 2.3, 2.8       # 后五档是贴近的


@lru_cache(maxsize=16)
def _letters(size):
    """「Lv.」的样板，用几条线画出来，和 37 处真名牌的平均像到 0.97。"""
    img, at = np.zeros((14 * 16, 20 * 16), np.uint8), lambda x, y: (round(16 * x), round(16 * y))
    for a, b in (((3.03, 2.41), (3.03, 10.72)), ((3.03, 10.72), (7.92, 10.72)), ((9.44, 4.91), (12.1, 10.72)), ((12.1, 10.72), (14.76, 4.91))):
        cv2.line(img, at(*a), at(*b), 255, 22, cv2.LINE_AA)
    cv2.rectangle(img, at(16.42, 9.59), at(18.23, 11.4), 255, -1)
    return cv2.resize(cv2.GaussianBlur(img, (0, 0), 5.3), (round(20 * size), round(14 * size)), interpolation=cv2.INTER_AREA)


def _levels(gray, sizes):
    """这一小块灰图里哪几处写着「Lv.」：[(左, 上, 多大, 几分像)]。"""
    best, found = [], []
    for size in sizes:
        glyph = _letters(size)
        if gray.shape[0] >= glyph.shape[0] and gray.shape[1] >= glyph.shape[1]:
            best.append((cv2.matchTemplate(gray, glyph, cv2.TM_CCOEFF_NORMED), size))
    for _ in range(4 * len(best)):                      # 挨着的几块名牌会圈在一起
        top, (u, v), k = max((*cv2.minMaxLoc(m)[1::2], k) for k, (m, _) in enumerate(best))
        if top < TAG_SURE:
            break
        size = best[k][1]
        wide, tall = round(9 * max(1., size)), round(7 * max(1., size))
        for m, _ in best:
            m[max(0, v - tall):v + tall + 1, max(0, u - wide):u + wide + 1] = -1
        found.append((u, v, size, round(float(top), 2)))
    return found


_plate_workers = ThreadPoolExecutor(3, thread_name_prefix="battle-plate")
_plate_scratch = local()


def _plate_regions(band):
    """只复用本线程的三个临时通道。交出去的是新的候选位置表，绝不改截到的画面。"""
    x0, y0 = TAGS[:2]
    if band.dtype == np.uint8:
        if not hasattr(_plate_scratch, "planes"):
            _plate_scratch.planes = tuple(np.empty(band.shape[:2], np.uint8) for _ in range(3))
        b, g, r = cv2.split(band, _plate_scratch.planes)
        cv2.min(b, g, dst=b)
        cv2.min(b, r, dst=b)
        cv2.morphologyEx(b, cv2.MORPH_TOPHAT, np.ones((5, 5), np.uint8), dst=g)
        cv2.inRange(b, 140, 255, dst=r)
        cv2.inRange(g, 35, 255, dst=b)
        mark = cv2.bitwise_and(r, b, dst=g)
        dest = b
    else:
        low = _darkest(band)
        mark = cv2.bitwise_and(cv2.inRange(low, 140, 255), cv2.inRange(cv2.morphologyEx(low, cv2.MORPH_TOPHAT, np.ones((5, 5), np.uint8)), 35, 255))
        dest = None
    for a, b, c, d in (*PANELS, QUESTS):
        mark[max(0, b - y0):max(0, d - y0), max(0, a - x0):max(0, c - x0)] = 0
    share = cv2.resize(cv2.blur(mark, (19, 13), dst=dest), None, fx=.25, fy=.25, interpolation=cv2.INTER_NEAREST)
    return cv2.connectedComponentsWithStats(cv2.inRange(share, 36, 255))[2][1:]


def _plate_group(band, rows):
    x0, y0 = TAGS[:2]
    found = []
    for i, (x, y, w, h, _) in rows:
        a, b = max(0, 4 * x - 18), max(0, 4 * y - 12)
        gray = cv2.cvtColor(band[b:4 * (y + h) + 14, a:4 * (x + w) + 22], cv2.COLOR_BGR2GRAY)
        hits = [Tag(float(x0 + a + u), float(y0 + b + v), size, sure) for u, v, size, sure in _levels(gray, _TAG_SIZES)]
        if hits:
            found.append((i, hits))
    return found


def tags(frame):
    """画面上没招惹过的奇波的名牌，像的排前面。看了没有是 ()，看不了是 None。有排队攻击时也会核对。

    先圈出有细白字的地方，再在那里比「Lv.」这三个字符：NPC、采集物的名字都没有它。底色、圆标不看，透出来的背景什么样都有。
    """
    box = frame_box(frame) if getattr(frame, "ndim", 0) == 3 and min(frame.shape[:2]) >= 640 else None
    if box is None:
        return None
    band = _View(frame, box).crop(*TAGS)
    rows = list(enumerate(_plate_regions(band)))
    groups = min(4, max(1, len(rows) // 12))
    jobs = [_plate_workers.submit(_plate_group, band, rows[i::groups]) for i in range(1, groups)]
    try:
        parts = _plate_group(band, rows[::groups])
    finally:
        if jobs:
            wait(jobs)              # 有一块出错也要先把所有读图工作收完，避免继续读旧图
    for job in jobs:
        parts.extend(job.result())
    found = [tag for _, hits in sorted(parts) for tag in hits]     # 同分也保留串行次序
    found.sort(key=lambda tag: -tag.sure)
    same = lambda one, other, k: abs(one.x - other.x) < 9 * k and abs(one.y - other.y) < 7 * k
    return tuple(tag for i, tag in enumerate(found) if not any(same(tag, other, max(1., tag.size, other.size)) for other in found[:i]))


def fits_bar(tag, wide, kind):
    """这个「Lv.」的大小，像不像写在这么宽的血条上的：血条上的字跟着血条变大变小，小怪的血条宽 125 点时和一倍的名牌一样大（12 条真的量到 .95 至 1.16），精英的 165 点（照圆标比例推的，真画面上三条量到 .92 至 1.03）。
    比血条该有的小一截的，是站在后面那只的名牌；放大了的又比它大得多，是贴近那只的名牌，正好盖住了远处一条小血条。"""
    much = tag.size * (165. if kind == "精英" else 125.) / wide
    return much >= .8 and (tag.size <= 1.2 or much <= 1.6)


def _slotted(view, tag):
    """「Lv.」下面有没有一条横槽：有就是血条，不是名牌。只剩一丝血的，血条认不出来，槽还在。只看放大了的：一倍上下的照旧只靠旁边的血条分。
    2006 张小图里放大了的 259 处，一处一处看过：134 块真名牌只错丢一块（.56，后面正好一道横着的石头沿），125 条血条只漏一条让石头挡掉一半的（.45），特效盖住的最低 .51。
    槽只在那几行里找：真画面上都落在 15 到 26，再往上往下的是地上、水边的横线。有一截在画面外面的说不准，按名牌算。"""
    k = tag.size
    x0, y0, x1, y1 = (round(v) for v in (tag.x - 34 * k, tag.y + 12 * k, tag.x + 66 * k, tag.y + 34 * k))
    if k <= 1.2 or x0 < 0 or x1 > 1920 or y1 > 1080:
        return False
    gray = cv2.cvtColor(view.crop(x0, y0, x1, y1, (200, 44)), cv2.COLOR_BGR2GRAY)
    rows, thick, gray = np.arange(14, 27), cv2.dilate(gray, np.ones((3, 1), np.uint8)).astype(np.int16), gray.astype(np.int16)
    return bool((thick[rows] - np.maximum(gray[rows - 6], gray[rows + 6]) > 10).mean(axis=1).max() >= .5)          # 比上面、下面都亮的，占这一行几成


def plates(frame):
    """只要没招惹过的那些的名牌。血条上面也写着「Lv.」，会混进 tags 里：旁边有一条大小配得上的血条的（fits_bar）、下面有一条横槽的（_slotted），都去掉。
    去掉以前先看上面写没写 SPECIAL，写着的一律留下：名字长的特殊奇波（前面多「异色」两个字），那行字也会占得像一条槽，丢了就没人看它了；真是血条上的字，留下来也只是停手。
    那一行让画面的边、图标挡着，看不到的：旁边真认出了血条的照去，血条自己会看、看不到也不挥；只是像有槽的留着，算一块没看清的名牌，停手等它露出来。
    正锁着、只剩一丝血的（_stub）也算认出了血条：不然它上面那个「Lv.」成了一块叫不出名字的名牌，挡着不许挥。"""
    found = tags(frame)
    if not found:
        return found
    view = _View(frame, frame_box(frame))
    field = _field(view)
    foes = _enemies(view, field)[0]
    if not any(e.locked for e in foes) and (star := _lone_star(view, field, foes)) and (stub := _stub(view, star, foes)):
        foes = [stub, *foes]
    bars = [(e.box[0], e.box[1], e.box[2] - e.box[0], e.kind) for e in foes]
    kept = []
    for tag in found:
        barred = any(.08 * w <= tag.x - x <= .5 * w and .08 * w <= y - tag.y <= .27 * w and fits_bar(tag, w, kind) for x, y, w, kind in bars)
        if not (barred or _slotted(view, tag)) or (said := special(frame, tag)) or said is False and not barred:
            kept.append(tag)
    return tuple(kept)


def label(frame, tag, ocr):
    """名牌上写着什么：(几级, 名字)，认不出的那一半是 None、空串。ocr(一小块画面) 返回认出的字。名字就贴在背景上，常会认错一两个字。"""
    view, k = _View(frame, frame_box(frame)), tag.size
    x0, y0, x1, y1 = (round(v) for v in (tag.x - 18 * k, tag.y - 4 * k, tag.x + 62 * k, tag.y + 33 * k))
    part = view.crop(max(0, x0), max(0, y0), min(1920, x1), min(1080, y1))
    text = re.sub(r"\s+", "", ocr(cv2.resize(part, None, fx=3 / k, fy=3 / k, interpolation=cv2.INTER_CUBIC)) or "")
    return _level(text), "".join(re.findall(r"[㐀-鿿]+", text))


def _level(text):
    """「Lv.72」是几级，认不出是 None。"""
    found = re.search(r"[Ll1I|][VvYy][.,:·]?(\d{1,3})(?!\d)", text)
    return int(found[1]) if found and 1 <= int(found[1]) <= 150 else None


def _strokes(gray):
    """去掉一大片的明暗，只留笔画：一团光、翅膀上的渐变色也是横着一条，不去掉就和一行字有五成像。"""
    gray = gray.astype(np.float32)
    return gray - cv2.GaussianBlur(gray, (0, 0), 4)


@lru_cache(maxsize=32)
def _word(size, text="SPECIAL"):
    """「SPECIAL」的样板，用现成的粗体字写，头一个字母大一号。真的像到 .42 以上（多半 .55 至 .75），量过的见 docs/spec/battle-hud.md。
    text 填「ELITE」是精英怪血条右上角那行红字：一样高的斜体。两条血条叠在一起的时候，它会正好落在该写 SPECIAL 的地方。"""
    img, x, big = np.zeros((352, 1200), np.uint8), 8, text == "SPECIAL"
    for n, letter in enumerate(text):
        font = cv2.FONT_HERSHEY_TRIPLEX, 7.7 if big and n == 0 else 6.
        cv2.putText(img, letter, (x, 229 if big and n == 0 else 224), *font, 255, 30, cv2.LINE_AA)
        x += cv2.getTextSize(letter, *font, 30)[0][0] + 16
    if not big:
        img = cv2.warpAffine(img, np.float32([[1, -.25, 80], [0, 1, 0]]), (1200, 352))
    img = cv2.GaussianBlur(img, (0, 0), 7.3)
    x, y, w, h = cv2.boundingRect(img)
    img = cv2.resize(img[y:y + h, x:x + w], (round((81 if big else 51) * size), round((22 if big else 12) * size)), interpolation=cv2.INTER_AREA)
    return _strokes(cv2.copyMakeBorder(img, 2, 2, 2, 2, cv2.BORDER_CONSTANT))


@lru_cache(maxsize=1)
def _coin():
    """左边掉落那一列里「尤尼」的样板：深底上一枚斜着的亮银币，自己画的。和真的像到 0.7 到 0.8。"""
    img = np.full((34, 46), 38, np.float32)
    cv2.ellipse(img, (19, 15), (14, 11), -22, 0, 360, 205, -1, cv2.LINE_AA)
    return img


def spoils(frame):
    """左边那一列掉落里，「尤尼」都在第几行（1080p），从上往下；这张画面用不了是 None。每倒一只必出一行，数打倒几只用。
    只认停稳了的（银币正好在那一列上）：刚滑进来的、往右淡出去的都不算。主人的两段录像（一圈 35 只的那一段）数出来正好 35 行。
    别的掉落里只有「密文轮盘」也是亮的圆的，它中间是深的、发青，靠颜色分。"""
    box = frame_box(frame) if getattr(frame, "ndim", 0) == 3 and min(frame.shape[:2]) >= 640 else None
    if box is None:
        return None
    x0, y0 = SPOILS[:2]
    part = _View(frame, box).crop(*SPOILS)
    found = cv2.matchTemplate(cv2.cvtColor(part, cv2.COLOR_BGR2GRAY).astype(np.float32), _coin(), cv2.TM_CCOEFF_NORMED)[:, 6:15].copy()
    soft, rows = cv2.blur(part, (3, 3)), []
    while True:
        _, sure, _, (x, y) = cv2.minMaxLoc(found)
        if sure < .68:
            return tuple(sorted(rows))
        found[max(0, y - 16):y + 17] = -1.
        face = soft[y + 9:y + 22, x + 18:x + 33].reshape(-1, 3).astype(np.int16)          # 银币中间那一块
        low, high = face.min(axis=1), face.max(axis=1)
        if (low > 120).mean() >= .8 and np.median(high - low) < 40:
            rows.append(float(y0 + y + 15))


class Sign(NamedTuple):
    """一眼看到的「SPECIAL」。后面四样只写进记录、只用来定这一眼清不清楚。"""
    score: float                    # 几分像
    at: tuple                       # 在画面哪里
    red: int                        # 右头比左头红多少、蓝多少。真的左青右紫，两样都有 26 以上；红色的 ELITE 只红不蓝
    blue: int
    elite: float                    # 像 ELITE 几分
    clear: bool                     # 看得清楚：假的从来没有这么像过


CLEAR = .52                         # 像到这个数才算看清楚。真的二十眼里有十九眼到得了；ELITE 不看颜色，最像的也只有 .48
_ELITES = .55, .62, .71, .8, .91, 1.03, 1.17, 1.32, 1.5, 1.7         # 叠过来的是另一条血条上的字，大小和这一条没关系，所以多试几档


def special(frame, one):
    """这条血条、这块名牌（one 是 Enemy 或 Tag）上面有没有彩色的「SPECIAL」，特殊奇波才有。有就返回 Sign，没有是 None，那一行有一截在画面外面、看不到的是 False，哪怕只切掉一点点；名牌的那一行压在右上角图标这些界面底下的，也是 False。一次不到一毫秒。
    名牌多大只认成九档，差得到一成，所以多试几档字的大小；字像、颜色让背景冲淡了的，颜色对得上、字不够像的，都说看不到：
    1257 张真画面上随便摆的三万多处，前一种两处，后一种两处；真名牌的上方都没有。

    打起来以后，小地图图标、画面上的标记、名字都没了，只剩这一行。它跟着血条、名牌一起变大变小，位置是定死的；左边泛青、右边泛紫，
    白字、草叶碰巧像这几个字母的，颜色对不上。精英怪叠在一起，别人的红字 ELITE 落在这里，字有四成多像，右头又比左头红，
    以前就当成了 SPECIAL，玩家白等十八分钟（2026-12-30）。它只红不蓝：右头还要比左头蓝，也不能是一片红；再和 ELITE 的样板比一比，更像 ELITE 的不算。
    """
    if isinstance(one, Tag):
        x, y, k = one.x - 6 * one.size, one.y - 21 * one.size, 65 * one.size / 82
    else:
        size = (one.box[2] - one.box[0]) / (9.8 if one.kind == "精英" else 7.4)       # 圆标有多大
        x, y, k = (one.box[0] + one.box[2]) / 2 - 2.55 * size, one.box[1] - 3.52 * size, 5.07 * size / 82
    x0, y0, x1, y1 = max(0, round(x - 14 * k)), max(0, round(y - 14 * k)), min(1920, round(x + 96 * k)), min(1080, round(y + 36 * k))
    wide, tall = round((x1 - x0) / k), round((y1 - y0) / k)
    if wide < (95 if isinstance(one, Tag) else 92) or tall < (29 if isinstance(one, Tag) else 28):          # 装不下最大的那块样板：名牌多试到 1.12 倍，切掉得更少也算看不到。以前差两三格会出错，那一眼就白看了（2026-12-31）
        return False
    part = _View(frame, frame_box(frame)).crop(x0, y0, x1, y1, (wide, tall))
    gray, tries = _strokes(cv2.cvtColor(part, cv2.COLOR_BGR2GRAY)), []
    like = lambda glyph: cv2.minMaxLoc(cv2.matchTemplate(gray, glyph, cv2.TM_CCOEFF_NORMED))[1::2]
    for glyph in map(_word, (.88, .92, .96, 1., 1.04, 1.08, 1.12) if isinstance(one, Tag) else (.92, 1., 1.08)):
        tries.append((*like(glyph), glyph.shape))
    sure, (u, v), (h, w) = max(tries)
    b, g, r = (part[v:v + h, u:u + w, i].astype(np.int16) for i in range(3))
    third = w // 3
    red, blue = ((end[:, -third:].mean() - end[:, :third].mean()) for end in (r - g, b - g))
    ruddy = (b - r)[:, -third:].mean() < -30
    tinted = red >= 20 and (sure >= CLEAR or blue >= 15 and not ruddy)         # 真的右头比左头红 26、蓝 27 以上，右头的蓝最多比红少 16；ELITE 最多蓝 4，要是叠在绿草上，右头就红得多。字像到 CLEAR 的 ELITE 从没到过：盖了一层暖光、右头偏红的也认
    elite = max(like(_word(size, "ELITE"))[0] for size in _ELITES) if sure >= .42 else 0.
    if elite >= sure + .05 and not tinted:          # 就是 ELITE，不是看不清：老叠在一起的精英怪，不能为它一直不打
        sure = 0.
    if sure >= .42 and (elite >= sure + .05 or red >= 20 and blue >= 15 and not tinted) or isinstance(one, Tag) and (sure >= .42 and not tinted or .35 <= sure < .42 and tinted):
        return False
    if sure < .42 or not tinted:
        covered = isinstance(one, Tag) and any(x < c and x + 82 * k > a and y < d and y + 22 * k > b for a, b, c, d in PANELS)
        return None if min(x, y, 1920 - x - 82 * k) >= 2 * k and not covered else False          # 字顶着画面的边，切掉一点点就怎么都比不上样板了：是看不到，不是没有
    return Sign(round(sure, 2), (round(x0 + (u + w / 2) * k), round(y0 + (v + h / 2) * k)), round(red), round(blue), round(elite, 2), sure >= CLEAR)


# ---------------------------------------------------------------- 队伍印记

def _disc(r0, r1):
    """圆环里的取样点：离圆心多远（上下、左右）。"""
    a, r = np.arange(24) * np.pi / 12, np.arange(r0, r1 + .1)[:, None]
    return (-r * np.cos(a)).ravel(), (r * np.sin(a)).ravel()


_SMALL, _BIG = ((_disc(1, .75 * r), _disc(.85 * r, .85 * r), _disc(1.3 * r, 1.36 * r)) for r in (10., 15.5))     # 小球、大球：球里、球边、球外的缝


def _marks(view):
    """主控血条上方的一排小球，以 988 为中心居中：小球占一格是 1 枚；带 V 的大球占两格是 5 枚，排在最左边。返回 {属性: 几枚}。"""
    img = view.crop(*LOW)
    b, g, r = cv2.split(img)
    vivid = cv2.subtract(cv2.max(cv2.max(b, g), r), cv2.min(cv2.min(b, g), r))
    soft = cv2.blur(vivid, (9, 9))
    if soft[21].max() < 90:
        return Seen({}, .8)
    hsv, hues, names = cv2.cvtColor(img, cv2.COLOR_BGR2HSV), np.array(list(ORBS.values())), list(ORBS)

    @lru_cache(maxsize=None)
    def orb(x, y, big):
        """这里是不是一颗球：(属性, 像不像)。球里颜色又艳又一致，球边也是满的，球和球之间的缝不艳；花瓣和草不是这样。"""
        if soft[round(y), round(x)] < 90:
            return None, 0.
        ball = _BIG if big else _SMALL
        pick = lambda m, d: m[np.rint(y + d[0]).astype(int), np.rint(x + d[1]).astype(int)]
        turn = lambda p: (p[:, 0].astype(np.int16) + 12) % 180 - 12         # 红色在 0 两边，挪到一起
        p, rim = pick(hsv, ball[0]), pick(hsv, ball[1])
        p = p[(p[:, 1] > 95) & (p[:, 2] > 110)]
        if len(p) < .6 * ball[0][0].size:
            return None, 0.
        middle = float(np.median(turn(p)))
        k = int(np.argmin(abs(hues - middle)))
        more = np.median(pick(vivid, ball[0])) - float(np.median(pick(vivid, ball[2])))
        full = ((rim[:, 1] > 80) & (rim[:, 2] > 110) & (abs(turn(rim) - middle) < 8)).mean()
        if abs(hues[k] - middle) > 6 or np.median(abs(turn(p) - middle)) > 4 or more < 45 or full < .55:
            return None, 0.
        return names[k], .6 + .35 * _sure(more, 45, 100)

    def vee(x):
        return .15 < (img[20:39, round(x) - 8:round(x) + 9].min(axis=2) > 190).mean() < .5
    alone = lambda x: orb(x, 21.5, False)[0] is None
    best, sure = None, 0.
    for n in range(1, 19):
        x, slots, found, scores, small = 298 - 13.5 * n, n, Counter(), [], False
        while slots > 0:
            big = not small and slots > 1 and vee(x + 29.5)
            name, how = orb(x + 13.5, 17.5 if big else 21.5, big)
            if name is None:
                break
            small = not big
            found[name] += 5 if big else 1
            scores.append(how)
            x, slots = x + (54 if big else 27), slots - (2 if big else 1)
        else:
            if max(found.values()) <= 5 and alone(284.5 - 13.5 * n) and alone(311.5 + 13.5 * n):       # 两头还有球，说明没认全
                best, sure = dict(found), min(scores)
    if best is None and all(alone(298 + 13.5 * k) for k in range(-4, 5)):
        return Seen({}, .7)
    return BLIND if best is None else Seen(best, sure)


# ---------------------------------------------------------------- 一帧

def fighting_ui(frame):
    """右边队伍栏和右下步行的技能栏是不是都看得见。发按键之前拿它把关：菜单、对话、付费页、骑着坐骑，都没有这两样。"""
    box = frame_box(frame) if getattr(frame, "ndim", 0) == 3 and min(frame.shape[:2]) >= 300 else None
    if box is None:
        return False
    view, items = _View(frame, box), dict.fromkeys(ITEMS, BLIND)
    _team(view, items)
    return any(items[f"hp{i}"].value for i in (1, 2, 3)) and _skills(view, items) >= TRUST


UNREAD = {"队伍栏": TEAM, "技能栏": BAR}       # fighting_ui 看的就是这两块，认不出的时候存下来


def unread(frame):
    """fighting_ui 为什么说没有：队伍栏三个人的血各读到几成（读不到是 None），技能栏有几分把握（TRUST 以上才算）。"""
    box = frame_box(frame) if getattr(frame, "ndim", 0) == 3 and min(frame.shape[:2]) >= 300 else None
    if box is None:
        return {}
    view, items = _View(frame, box), dict.fromkeys(ITEMS, BLIND)
    _team(view, items)
    return {"hp": [items[f"hp{i}"].value for i in (1, 2, 3)], "bar": round(float(_skills(view, items)), 2)}


def look(frame, t=0., fast=True, slow=True, names=True):
    """看一帧。fast 是预警，slow 是其余的。names 是首领的属性，一场里不会变，不用每帧都看。画面不会被改动。"""
    items = dict.fromkeys(ITEMS, BLIND)
    blank = Hud(t, items)
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3 or min(frame.shape[:2]) < 300:
        return blank
    box = frame_box(frame)
    if box is None:
        return blank
    view = _View(frame, box)
    field = _field(view, channels=slow)
    if field[0][::16, ::16].std() < 4:          # 黑屏、过场的纯色
        return blank
    flashes = _flashes(field) if fast else None
    if not slow:
        return Hud(t, items, None, flashes)
    menu = _menu(view)
    _team(view, items)
    foot = _skills(view, items)
    boss = _boss(view, names, menu.value)
    shown = boss is not None or menu.value is not None or foot >= TRUST or items["hp1"].value is not None
    foes, doubt, star = None, False, None
    if shown:
        others, doubt = _enemies(view, field, boss is not None)
        star = None if view.k < .5 or any(e.locked for e in others) else _lone_star(view, field, others)
        off = lambda e: abs(star[0] - (e.box[0] + e.box[2]) / 2)
        if star and (under := [e for e in others if off(e) <= .5 * (e.box[2] - e.box[0]) and 12 <= star[1] - e.box[3] <= 380]):
            one = min(under, key=off)               # 白身子、红身子上的，_star 认不出来
            others, star = [replace(one, locked=True, star=star), *(e for e in others if e is not one)], None
        elif star and (stub := _stub(view, star, others)):
            others, star = [stub, *others], None
        foes = tuple(others if boss is None else [replace(boss, locked=not any(e.locked for e in others)), *others])
        if not foes and (view.k < .5 or menu.value or doubt):       # 小图上远处的血条不到两个像素高；图标说在打首领却没看到血条，是被挡住了
            foes = None
    if boss is not None:
        items["in_battle"] = Seen(True, max(.85, menu.sure if menu.value else 0))
        items["can_catch"] = _can_catch(boss, boss.line)
    elif foes or flashes and foot >= TRUST:     # 菜单和过场里也会有像预警的东西，所以技能栏也得在
        items["in_battle"] = Seen(True, max(.75, menu.sure if menu.value else 0))
    else:                                       # 站在地上时，敌人可能只是在镜头外面
        items["in_battle"] = Seen(False, .5 if doubt else min(.7, menu.sure)) if menu.value is False and foot >= TRUST else menu
    if foot >= TRUST:
        items["coop"], items["marks"] = _coop(view), _marks(view)
    return Hud(t, items, foes, flashes, star)


# ---------------------------------------------------------------- 识字，单独走

LEVEL, NAME, TIPS = (552, 84, 652, 112), (860, 57, 1120, 87), (540, 150, 1380, 420)
# 照游戏文字表里的原话。「可星结」只出现在「不可星结」「没有可星结的奇波」这类话里，所以没有「可以捕捉」这一条
PROMPTS = {"可反制": "进行反制", "可合击": "进行合击", "不能捕捉": "(无法|不可|没有可)星结", "升级": "升级成功|等级提升"}


def words(frame, ocr, hud):
    """要识字的几项。ocr(一小块画面) 返回认出的字。一处几十毫秒，一两秒一次就够，别放进快循环。"""
    out = dict.fromkeys(WORDS, BLIND)
    box = None if frame is None or not hud.items else frame_box(frame)
    if box is None:
        return out
    view = _View(frame, box)

    def ask(zone, scale=2):
        part = view.crop(*zone)
        text = ocr(cv2.resize(part, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC) if scale > 1 else part) or ""
        return re.sub(r"\s+", "", text)

    def level(zone):
        n = _level(ask(zone))
        return Seen(n, .8) if n else BLIND
    if hud.foes and hud.foes[0].kind != "首领":
        x0, y0, x1, y1 = hud.foes[0].box        # 等级在血条上方、圆标右边，大小跟着血条走
        size = (x1 - x0) / (9.8 if hud.foes[0].kind == "精英" else 7.4)
        zone = [round(v) for v in (x0 + size, y0 - 1.6 * size, x0 + 6.2 * size, y0 - .35 * size)]
        if zone[0] >= 0 and zone[1] >= 0 and zone[2] <= 1920:
            out["foe_level"] = level(zone)
    if hud.foes and hud.foes[0].kind == "首领":
        out["boss_level"] = level(LEVEL)
        name = "".join(re.findall(r"[㐀-鿿぀-ヿー·A-Za-z]+", ask(NAME)))
        if len(name) >= 2:
            out["boss_name"] = Seen(name, .7)
    for key, ready, at in (("skill_s", "skill", SKILL), ("kibo_s", "kibo", KIBO)):
        if hud.value(ready) is False and (key == "skill_s" or hud.value("kibo_left")):
            text = ask((round(at[0]) - 25, round(at[1]) - 19, round(at[0]) + 25, round(at[1]) + 18))
            if re.fullmatch(r"\d{1,2}(\.\d)?", text) and 0 < float(text) < 100:
                out[key] = Seen(float(text), .8)
    if hud.value("in_battle") is not None:
        text = ask(TIPS, 1)
        out["prompts"] = Seen(tuple(name for name, said in PROMPTS.items() if re.search(said, text)), .7)
    return out


# ---------------------------------------------------------------- 记住一点东西

@dataclass(slots=True)
class _Track:
    """一处正亮着的闪光。"""
    x: float
    y: float
    first: float                    # 这一次预警从什么时候开始
    last: float                     # 最近一次看见
    since: float                    # 从什么时候起一直没灭过
    colours: Counter
    odd: tuple = (None, 0.)         # 刚看到和前面不一样的颜色：(颜色, 时刻)

    def colour(self):
        """看见次数最多的颜色；一样多就当红的，躲比反制稳。"""
        known = [(n, c == "红", c) for c, n in self.colours.items() if c]
        return max(known)[2] if known else None


class BattleHud:
    """一场战斗用一个。read() 给控制器要的 Reading；hud 是最近一次慢循环看到的全部，text 是最近一次识字的结果。

    Reading 里有两项这里不填，永远是 None：swap（能不能换人，画面上看不出来）、special（特殊奇波，要拿小地图那边认出来的填进去）。
    """
    KEEP = .2               # 闪光断了这么久以内还算同一次（秒）
    LASTS, AGAIN = .7, .65  # 一次闪光亮 0.7 秒；同一个敌人接着再闪，首尾相接的多半隔 0.6 到 0.7 秒
    SCENERY = 3.            # 一直亮着没灭过这么久，是景物；预警最多连着三次
    REMEMBER = 12.          # 属性看清过以后，被特效盖住时还能用多久
    CALM = 4.               # 看见过敌人或预警以后，这么久没再看见才说打完了
    WORDS_EVERY = 1.5
    FOUR, STALE = 3, 3.     # 接连这么多眼都少了 Q 那一格才算：一片亮光会把一眼认错；技能栏这么久没认出来，以前看到的不作数
    BITE = 2.5              # 一眼之间少了百分之几以上，才算让谁咬了一口：烧着、中毒是一点一点掉的
    tags, label, special, spoils = staticmethod(plates), staticmethod(label), staticmethod(special), staticmethod(spoils)      # 没招惹过的那些的名牌；头上有没有写着是特殊奇波；左边的掉落

    def __init__(self):
        self.hud, self.text, self.text_at = None, {}, -math.inf
        self.fought_at = self.flash_at = self.looked_at = -math.inf
        self.tracks = []
        self.health = []            # 最近三秒的 (时刻, 三个人的血)
        self.hurt = False           # 有人正在掉血：看不到敌人也知道还在挨打
        self.bitten_at = -math.inf  # 最近一口是什么时候咬的。hurt 要过三秒才消，说不出是哪一刻
        self.engaged, self.barred_at = None, -math.inf          # 照技能栏的排法，游戏算不算在打：没带奇波的一打起来 Q 那一格就没了，都倒了一秒上下就回来。一直五格的（带着奇波）、没见过它变的说不准，是 None
        self.fours, self.wide, self.narrow = 0, set(), set()          # 接连几眼少一格；看到过五格的、看到过少一格的是几号位
        self.tallest = 0.           # 要打的里面名牌最高的比身子高几米（Play 填）：个子高的血条比星高出一大截
        self._forget_boss()

    def _forget_boss(self):
        self.elements, self.elements_at, self.line, self.boss_hp, self.boss_at = (), -math.inf, None, math.inf, math.inf

    def read(self, frame, t, fast=True, slow=True):
        """看一帧。快循环只要 fast，慢循环只要 slow；没看的那部分填 None。"""
        # 属性隔几秒确认一次就行
        hud = look(frame, t, fast, slow, names=not 0 <= t - self.elements_at <= 3)
        if slow:
            self.hud = hud
            self._engage(hud.value("bare"), hud.value("active"), t)
            hud = self.hud = self._claim(hud)
        value, battle, alerts = hud.value, hud.value("in_battle"), self._alerts(hud)
        if alerts:
            self.flash_at = t
        elif battle and hud.flashes and not hud.foes and hud["in_battle"].sure <= .75:      # 只有一直亮着的灯、红花作证，不算在打
            battle = None
        if slow:
            self.hurt = self._hurt(hud)
        if slow and self.hurt or battle is False and value("skill") is not None and 0 <= t - self.flash_at < .7:      # 预警是快循环看见的
            battle = True
        if battle:
            self.fought_at = t
        calm = not 0 <= t - self.fought_at < self.CALM
        return Reading(t, battle if battle or calm else None, value("active"), tuple(value(f"hp{i}") for i in (1, 2, 3)), value("skill"),
                       value("ultimate"), value("kibo"), value("coop"), None, alerts, self._foes(hud) or (() if calm and hud.foes == () else None))

    def _engage(self, bare, who, t):
        """技能栏有没有少一格，一位一位地记：同一位两种排法都见过，才说得准现在是不是在打。"""
        if bare is None or not who:
            self.engaged = self.engaged if 0 <= t - self.barred_at <= self.STALE else None
            return
        self.barred_at = t
        self.fours = self.fours + 1 if bare else 0
        if not bare:
            self.wide.add(who)
        elif self.fours >= self.FOUR:
            self.narrow.add(who)
        self.engaged = None if who not in self.wide or who not in self.narrow or bare and self.fours < self.FOUR else bare

    def _claim(self, hud):
        """个子高的走近了，血条比身上的星高出三百八十个像素以上，look 不认它们是一只：照它有多高、圆标多大放宽。
        叶冠驼 2026-12-31：离人两三米，血条好端端在画面最上边，却当成锁着的是另一只没见过名牌的，站在跟前五秒一下没挥。"""
        if hud.star is None or not hud.foes or self.tallest <= 0. or any(foe.locked for foe in hud.foes):
            return hud
        x, y = hud.star
        off = lambda foe: abs(x - (foe.box[0] + foe.box[2]) / 2)
        size = lambda foe: (foe.box[2] - foe.box[0]) / (9.8 if foe.kind == "精英" else 7.4)
        under = [foe for foe in hud.foes if foe.kind != "首领" and off(foe) <= .5 * (foe.box[2] - foe.box[0]) and 12 <= y - foe.box[3] <= 960. * self.tallest * size(foe) / 120.]          # 圆标的直径乘上离镜头几米约是 120
        if not under:
            return hud
        one = min(under, key=off)
        return replace(hud, star=None, foes=tuple(replace(foe, locked=True, star=hud.star) if foe is one else foe for foe in hud.foes))

    def _hurt(self, hud):
        """有人正在掉血：最近两次都比三秒内的高点低 4 个百分点以上。敌人在镜头外面打人时，画面上只看得出这个。"""
        self.health = [row for row in self.health if 0 <= hud.t - row[0] <= 3] + [(hud.t, *(hud.value(f"hp{i}") for i in (1, 2, 3)))]
        for i in (1, 2, 3):
            some = [(row[0], row[i]) for row in self.health if row[i] is not None][-3:]          # 连着两眼都低才作数
            if len(some) == 3 and some[0][1] - max(some[1][1], some[2][1]) >= self.BITE:
                self.bitten_at = max(self.bitten_at, some[1][0])
        seen = [[row[i] for row in self.health if row[i] is not None] for i in (1, 2, 3)]
        return any(len(hp) > 2 and max(hp[:-2]) - max(hp[-2:]) >= 4 for hp in seen)

    def _alerts(self, hud):
        """把闪光连成一次次预警。同一次的开始时刻不变；同一个敌人头上接着又闪，算新的一次。"""
        if hud.flashes is None:
            return None
        t, before, self.looked_at = hud.t, self.looked_at, hud.t
        # 上一次看的时候还亮着的，隔再久也是没去看，不是灭了
        tracks = [track for track in self.tracks if t - track.last <= (self.KEEP if track.last < before else self.LASTS)]
        pairs = sorted((math.hypot(flash.x - track.x, flash.y - track.y), i, k) for i, flash in enumerate(hud.flashes) for k, track in enumerate(tracks))
        same = {}                   # 这次的第几个 → 是哪一处。谁离得近谁先认
        for far, i, k in pairs:     # 镜头会甩，隔得越久允许挪得越远
            if i not in same and k not in same.values() and far < 200 + 1500 * (t - tracks[k].last):
                same[i] = k
        for i, flash in enumerate(hud.flashes):
            if i not in same:
                tracks.append(_Track(flash.x, flash.y, t, t, t, Counter([flash.colour])))
                continue
            track = tracks[same[i]]
            age, dark = t - track.first, track.last < before        # dark：上一次看的时候是灭的
            if dark:
                track.since = t
            if dark and age > self.LASTS >= track.last - track.first:       # 按时灭了，现在又亮
                track.first, track.colours = t, Counter()
            elif age > self.LASTS + .1:                                     # 早该灭了还亮着：下一次接上来了
                track.first, track.colours = track.first + self.AGAIN, Counter()
            elif flash.colour in (None, track.colour()):
                track.odd = None, 0.
            elif track.odd[0] == flash.colour:      # 连着两次都是另一种颜色：上一次还没灭，又来了一次不同的
                track.first, track.colours, track.odd = track.odd[1], Counter([flash.colour]), (None, 0.)
            else:
                track.odd = flash.colour, t
            track.x, track.y, track.last = flash.x, flash.y, t
            track.colours[flash.colour] += 1
        # 控制器把挨得很近的几次并成一次，颜色听最后一个的：红的排最后，宁可躲
        self.tracks = [track for track in tracks if t - track.last <= self.KEEP]
        return tuple(sorted((Alert(track.colour(), track.first) for track in self.tracks if t - track.since < self.SCENERY),
                            key=lambda alert: ("黄", None, "红").index(alert.kind)))

    def _foes(self, hud):
        if hud.foes is None:
            return None
        boss, out = next((foe for foe in hud.foes if foe.kind == "首领"), None), []
        if boss is not None:
            gone = hud.t - self.boss_at
            if boss.hp.value > self.boss_hp + (2 if gone > 1 else 10) or gone > self.REMEMBER:      # 血一下子多了，没了一阵再出现时多了，没了很久：换了一个首领
                self._forget_boss()
            self.boss_hp, self.boss_at, self.line = boss.hp.value, hud.t, boss.line or self.line
            if boss.line is None:       # 卡片这会儿被盖住了，用前面记下的
                hud.items["can_catch"] = _can_catch(boss, self.line)
        for foe in hud.foes:
            elements = _trusted(foe.elements) or ()
            if foe is boss and elements:
                self.elements, self.elements_at = elements, hud.t
            elif foe is boss and hud.t - self.elements_at <= self.REMEMBER:
                elements = self.elements
            out.append(Foe(_trusted(foe.hp), elements, _trusted(foe.stance), _trusted(foe.broken), foe.kind, foe.locked))
        return tuple(out)

    def words_due(self, t):
        return t - self.text_at >= self.WORDS_EVERY

    def words(self, frame, t, ocr):
        self.text_at = t
        self.text = words(frame, ocr, self.hud) if self.hud else dict.fromkeys(WORDS, BLIND)
        return self.text


# ---------------------------------------------------------------- 旁路

class _Shadow:
    """跟着跑图记录看小图：只在像是战斗或者有预警时写一行，好拿来和日志对。"""
    name = "战斗界面"
    wants_frame = True

    def __init__(self):
        self.reader, self.count, self.spent, self.tally = BattleHud(), 0, 0., Counter()

    def watch(self, row, frame):
        if frame is None:
            return None
        began = time.perf_counter()
        r = self.reader.read(frame, row["t"])
        self.spent += time.perf_counter() - began
        self.count += 1
        self.tally["战斗" if r.in_battle else "平时" if r.in_battle is False else "看不出"] += 1
        if r.alerts:                # 闪光自己也算「在战斗」的证据，所以不能拿在不在战斗来判断它认没认错，要看旁边有没有敌人
            self.tally["有敌人的预警" if r.foes else "没敌人的预警"] += 1
        if any(foe.kind == "首领" for foe in r.foes or ()):
            self.tally["首领"] += 1
        if not (r.in_battle or r.alerts):
            return None
        return {"in_battle": r.in_battle, "active": r.active, "hp": list(r.hp), "skill": r.skill, "ultimate": r.ultimate, "kibo": r.kibo,
                "foes": None if r.foes is None else [{"kind": f.kind, "hp": f.hp, "stance": f.stance, "broken": f.broken,
                                                      "elements": "".join(ELEMENTS[e] for e in f.elements)} for f in r.foes],
                "alerts": [a.kind or "看不清" for a in r.alerts or ()]}

    def summary(self):
        if not self.count:
            return "一张画面都没看到。"
        n = self.tally
        return (f"看了 {self.count} 张，每张 {1000 * self.spent / self.count:.1f} 毫秒。战斗 {n['战斗']} 张（其中首领血条 {n['首领']} 张），"
                f"平时 {n['平时']} 张，看不出 {n['看不出']} 张。\n预警 {n['有敌人的预警'] + n['没敌人的预警']} 张：{n['有敌人的预警']} 张同时看得到敌人，"
                f"{n['没敌人的预警']} 张看不到（敌人在画面外，或者认错了，要对着图看）。")


def shadow_watcher(view):
    """给 tools/shadow_run.py 用。它喂的是 640×360 的小图，能量、闪避次数这类细的读不出。"""
    return _Shadow()
