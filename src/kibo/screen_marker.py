"""画面上特殊奇波头顶的标记：一个小图标，下面写着几米。都在统一的 1080p 坐标里处理。

图标只比它自己那一块，不管背后是什么。以前拿小地图的图标当样子，连它背后的绿草地一起比：2026-12-23 实机，标记后面是一片白芦苇，
十几张一张都没认出来；字幕、树叶、立绘倒认成过「4 米」「93 米」。换了以后四百多张里，真的最少 0.80 分，像的最多 0.70。
"""
from functools import cache
from math import hypot, inf
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np

from . import scan_range, server_digits
from .look_down import RIM, pinned
from .servers import CN, NAMES

OVAL = 1.04
REFERENCE_H = 1080
ICON = Path(__file__).resolve().parents[2] / "assets/images/special_kibo_screen.png"         # 四十多张实拍取的中间值，只留图标，别的地方是透明的
CORE = 14, 28, 22, 46               # 图标正中从肚子到脚下的一条，紫、青、白、黄、橙一层层的：先拿它在整张画面上找，再拿整个图标细比
DIGITS = ICON.with_name("special_kibo_digits.png")         # 米数的十个数字，实拍取的平均，一格 13 宽、18 高，「1」只有 8 宽
SIZES = (1., .68, (23, 30), (-24, 17)), (.8, .76, (20, 24), (-17, 26))        # 画多大；几分像才算；中心离左上角多远；十位数那一格离中心多远。近处原大，远处小两成。原大的假的最多 0.58，小的最多 0.70
SHIFT = 1                               # 外服的米数上下多找一个像素：字体不同，一行字摆的高低会差一点
NEXT, CLEAR, AHEAD = 11, .6, .08         # 个位在十位右边多远；一格几分像才算这个数字，要比第二像的高出多少
SURE = .75                              # 和国服同样的字的外服要这么像：照国服那样认，11 有时读成 41，那种最多 0.7 分像


class Seen(NamedTuple):
    """一处标记。位置是图标正中，1080p 的像素。"""
    x: int
    y: int
    score: float
    text: tuple                     # 十位数那一格离中心多远
    metres: int | None = None       # 被准心、特效盖住的时候读不出来
    far: int | None = None          # 写着的是一百米以上的三位数：只拿来说明它很远（far_sight.py），要用米数的地方照旧看 metres


@cache
def _icons():
    """[(图标, 只比哪些地方, 正中那一条缩一半, 那一条在哪, 几分像才算, 中心在哪, 米数在哪)]。文件没带上是空的。"""
    drawn, out = cv2.imdecode(np.fromfile(ICON, np.uint8), cv2.IMREAD_UNCHANGED) if ICON.exists() else None, []
    for size, sure, middle, text in SIZES if drawn is not None else ():
        image = cv2.resize(drawn[:, :, :3], None, fx=size, fy=size, interpolation=cv2.INTER_AREA)
        inside = cv2.resize(drawn[:, :, 3], image.shape[1::-1], interpolation=cv2.INTER_AREA) > 127
        left, right, top, bottom = (round(v * size / 2) * 2 for v in CORE)
        core = cv2.resize(image[top:bottom, left:right], ((right - left) // 2, (bottom - top) // 2), interpolation=cv2.INTER_AREA)
        out.append((image.astype(np.float32), np.repeat(inside.astype(np.float32)[:, :, None], 3, 2), core, (left, top), sure, middle, text))
    return out


def _reference(frame):
    """换成 1080p。"""
    h, w = frame.shape[:2]
    frame = frame[:, :, :3]
    return frame if h == REFERENCE_H else cv2.resize(frame, (round(w * REFERENCE_H / h), REFERENCE_H), interpolation=cv2.INTER_LANCZOS4)


def find(frame, minimap_circle=None):
    """画面上所有的标记，最像的在前，不读米数。小地图里的不算：那是另一回事。minimap_circle 是原图上的圆。"""
    return _find(frame, minimap_circle, read=False)


def look(frame, minimap_circle=None):
    """find() 的每一处，加上米数。没把握的不猜，是 None。"""
    return _find(frame, minimap_circle, read=True)


def _find(frame, minimap_circle, *, read):
    if frame is None or frame.ndim != 3 or frame.shape[2] < 3 or not frame.size:
        return []
    scale, found = frame.shape[0] / REFERENCE_H, []
    if frame.shape[1] < 40 * scale:
        return []
    frame = _reference(frame)
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
    if minimap_circle is None:
        small[:125, :140] = 0
    else:
        x, y, r = (v / (2 * scale) for v in minimap_circle[:3])
        cv2.circle(small, (round(x), round(y)), round(r) + 10, (0, 0, 0), -1)
    for image, inside, core, (left, top), sure, (mx, my), text in _icons():
        high, wide = image.shape[:2]
        if small.shape[0] < core.shape[0] or small.shape[1] < core.shape[1]:
            continue
        rough = cv2.matchTemplate(small, core, cv2.TM_CCOEFF_NORMED)
        for _ in range(4):
            _, near, _, (x, y) = cv2.minMaxLoc(rough)
            if near < .6:
                break
            rough[max(0, y - 5):y + 6, max(0, x - 5):x + 6] = -1
            x, y = max(0, 2 * x - left - 3), max(0, 2 * y - top - 3)
            part = frame[y:y + high + 7, x:x + wide + 7]
            if part.shape[0] < high or part.shape[1] < wide:
                continue
            fine = cv2.matchTemplate(part.astype(np.float32), image, cv2.TM_CCOEFF_NORMED, mask=inside)
            fine[~np.isfinite(fine) | (fine > 1.001)] = -1          # 一片纯色算出来是无穷大
            _, score, _, (dx, dy) = cv2.minMaxLoc(fine)
            cx, cy = x + dx + mx, y + dy + my
            if score >= sure and min(cx, w - cx) >= .012 * w and min(cy, h - cy) >= .012 * h:
                found.append(Seen(cx, cy, float(score), text))
    found.sort(key=lambda seen: -seen.score)
    kept = [seen for n, seen in enumerate(found) if all(hypot(seen.x - other.x, seen.y - other.y) > 24 for other in found[:n])]
    # 读米数也用这一张 1080p 画面，非 1080p 的窗口不用把整张图再缩放一次。
    return [seen._replace(metres=_metres(frame, seen), far=_hundreds(frame, seen)) for seen in kept] if read else kept


def away(seen):
    """这一处标记有几米。读不出来、可是画得小的，是 inf：三十多米以内的都画得大（存下的六十四处，小的最近 37 米）。别的读不出来的是 None。"""
    return seen.metres if seen.metres is not None or seen.text != SIZES[1][3] else inf


def where(frame, found):
    """每一处标记：(离画面正中往右多远，按画面高算；一百米以上的写着几米，没有是 None；是不是钉在画面边上，那样的位置不说明方向)。"""
    middle = frame.shape[1] / frame.shape[0] * REFERENCE_H / 2
    return tuple(((u := (one.x - middle) / REFERENCE_H), one.far, pinned(u, one.y / REFERENCE_H - .5)) for one in found)


_set = CN, 0, CLEAR, AHEAD               # 现在用哪一套数字：(哪个服, 上下多找几个像素, 几分像才算, 比第二像的多几分)。没有的是 None


def use_server(lang):
    """玩的是哪个服。没有样板的，标记照认，米数一律读不出来。None 当国服。"""
    global _set
    found = server_digits.load(lang, server_digits.MARK)
    _set = (CN, 0, SURE if lang in NAMES else CLEAR, AHEAD) if found == CN else found and (lang, SHIFT, *map(float, found["match"]))


@cache
def _digits(lang=CN):
    if lang != CN:
        found = server_digits.load(lang, server_digits.MARK)
        return [glyph[:, :round(wide)].astype(np.uint8) for glyph, wide in zip(found["glyphs"], found["ratios"])]
    sheet = cv2.imdecode(np.fromfile(DIGITS, np.uint8), cv2.IMREAD_GRAYSCALE)
    return [sheet[:, 13 * n:13 * n + (8 if n == 1 else 13)] for n in range(10)]


def _metres(frame, seen):
    """几米。十米以内游戏不画这个标记。"""
    two = _number(frame, seen, 2)
    if scan_range.metres() <= 100:
        # 扫到以后飞远了，标记照样跟着，写 106、111（2026-12-30 实机，三位数居中）。只认前两位成了 10 米、11 米：真的十几米画的是大图标，远处的小图标不会
        if two and seen.text == SIZES[1][3] and (two[0] < 20 or (three := _number(frame, seen, 3, -NEXT // 2)) and three[1] > two[1]):
            return None
        return two and two[0]
    # 三位数的还没有真图。奇波蛋的标记是数字整体居中，多一位往左挪半格（nest_gauge.py）；也许是左边对齐的，两种都试
    middle, left = _number(frame, seen, 3, -NEXT // 2), _number(frame, seen, 3)
    if two and left:                            # 前两位一样、后面还跟着一位：丢一位最糟
        two = None
    found = sorted(filter(None, (two, middle, left)), key=lambda one: -one[1])
    if not found or len(found) > 1 and found[0][0] != found[1][0] and found[0][1] - found[1][1] < AHEAD:          # 两种都像：说不准
        return None
    return found[0][0]


def _hundreds(frame, seen):
    """写着的是不是三位数，是几。只有远处的小图标才会写到一百米以上；三位数居中（2026-12-30 实机）。和两位数一样像的、更像两位数的都不算。不看扫描范围是多少。"""
    if seen.text != SIZES[1][3]:
        return None
    three = _number(frame, seen, 3, -NEXT // 2)
    two = three and _number(frame, seen, 2)
    return three[0] if three and (not two or three[1] > two[1]) else None


def _number(frame, seen, places, aside=0):
    """照这么多位数读：(几, 最不像的那一位有几分像)，没把握是 None。每一位各在图标底下固定的一格里，一格一格比；aside 是整串往右挪几个像素。
    底色亮的时候，照笔画切开来认会丢掉一位：15 读成 1，17 读成 10。"""
    number, known, least = 0, _set, 1.
    if known is None:
        return None
    lang, shift, sure, ahead = known
    for n in range(places) if lang != CN or DIGITS.exists() else ():
        x, y = seen.x + seen.text[0] + n * NEXT + aside, seen.y + seen.text[1]
        cell = frame[max(0, y - 2 - shift):y + 20 + shift, max(0, x - 2):x + 15].min(axis=2)
        if cell.shape != (22 + 2 * shift, 17) or cell.std() < 4:
            return None
        # 只许左右挪四个像素：「1」窄，挪远了会套在「4」的那一竖上
        rows = sorted(((float(cv2.matchTemplate(cell[:, :digit.shape[1] + 4], digit, cv2.TM_CCOEFF_NORMED).max()), d) for d, digit in enumerate(_digits(lang))), reverse=True)
        if rows[0][0] < sure or rows[0][0] - rows[1][0] < ahead:
            return None
        number, least = 10 * number + rows[0][1], min(least, rows[0][0])
    return (number, least) if number >= 10 ** (places - 1) else None


def locate(frame, template=None, recognize=None, minimap_circle=None):
    """最像的那处读得出米数的标记：(横向比例、米数)，和它在原图上的矩形。template、recognize 是以前比图标、认字用的，现在不用了，留着位置给老的叫法。"""
    seen = next((seen for seen in look(frame, minimap_circle) if seen.metres is not None), None)
    if seen is None:
        return None, None
    h, w = frame.shape[:2]
    scale = h / REFERENCE_H
    return (seen.x * scale / w, seen.metres), tuple(scale * v for v in (seen.x - 20, seen.y - 20, seen.x + 20, seen.y + 20))


def marker(frame, template=None, recognize=None, minimap_circle=None):
    return locate(frame, template, recognize, minimap_circle)[0]


class Spot(tuple):
    """原来的二元组，另记这一处是否在游戏画浮标的椭圆内、是不是钉在椭圆边上（东西在镜头外面，它在画面上哪儿不说明方向），离画面正中多远（按画面高算，往右、往下）。"""

    def __new__(cls, horizontal, metres, inside, pinned=False, at=None):
        spot = super().__new__(cls, (horizontal, metres))
        spot.inside, spot.pinned, spot.at = inside, pinned, at
        return spot


def markers(frame, template=None, recognize=None, minimap_circle=None):
    """每一处标记的 (横向比例, 米数)，最像的在前。读不出米数的也给，是 None：知道那里有一只，别的图标就不会把它的位置占了。"""
    wide = frame.shape[1] / frame.shape[0] * REFERENCE_H if frame is not None and frame.ndim == 3 and frame.size else 1
    out = []
    for seen in look(frame, minimap_circle):
        u, v = (seen.x - wide/2) / REFERENCE_H, seen.y / REFERENCE_H - .5
        out.append(Spot(seen.x / wide, seen.metres, hypot(u/RIM[0], v/RIM[1]) <= OVAL, pinned(u, v), (u, v)))
    return out


class WorkerScreen:
    """仅替换内置 worker 的画面标记入口，不修改独立地图或 bsm 全局函数。"""
    marker, markers = staticmethod(marker), staticmethod(markers)
    quiet = "hint"               # 小地图图标没亮时看浮标："" 关，"log" 只记日志，"hint" 画个「可能还有一只」，"on" 当场算看到了、提醒
    held = keen = 0              # held：正打着、正去抓的有几处；keen：专门去看的有几处（MapService.icons_only、looking）
    floating = None              # 刚读到的浮标：(哪一刻, 图, 最近的几米, 推出来在哪)，由定位线程写
    facing = None                # 镜头朝哪边，由跑图说（MapService.face）。没说的，当镜头和人朝一个方向

    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    @property
    def mode(self):
        """这会儿看到浮标怎么办，和 quiet 一样的几种。打着、去抓的时候不为它停，只写日志；本来就是冲着「那里像有一只」去的，当场算数。"""
        if self.held:
            return "log" if self.quiet in ("log", "hint") else ""
        return "on" if self.keen and self.quiet == "hint" else self.quiet

    def estimate(self, fix, mini, heading, *rest, **more):
        """heading 是小地图箭头指的方向：人站着只转镜头时它不动，画面上的浮标就和小地图上的方向对不上，读到的米数全被扔掉。"""
        return self.original.estimate(fix, mini, heading if self.facing is None else self.facing, *rest, reach=scan_range.metres(), **more)

    def pair(self, fix, minis, heading, *rest, **more):
        return self.original.pair(fix, minis, heading if self.facing is None else self.facing, *rest, **more)
