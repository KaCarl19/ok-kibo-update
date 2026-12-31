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

from . import server_digits
from .look_down import RIM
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
    return [seen for n, seen in enumerate(found) if all(hypot(seen.x - other.x, seen.y - other.y) > 24 for other in found[:n])]


def look(frame, minimap_circle=None):
    """find() 的每一处，加上米数。没把握的不猜，是 None。"""
    found = find(frame, minimap_circle)
    whole = _reference(frame) if found else None
    return [seen._replace(metres=_metres(whole, seen)) for seen in found]


def away(seen):
    """这一处标记有几米。读不出来、可是画得小的，是 inf：三十多米以内的都画得大（存下的六十四处，小的最近 37 米）。别的读不出来的是 None。"""
    return seen.metres if seen.metres is not None or seen.text != SIZES[1][3] else inf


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
    """十位、个位各在图标底下固定的一格里，一格一格比。底色亮的时候，照笔画切开来认会丢掉一位：15 读成 1，17 读成 10。
    十米以内游戏不画这个标记，所以只有两位数。"""
    number, known = 0, _set
    if known is None:
        return None
    lang, shift, sure, ahead = known
    for n in range(2) if lang != CN or DIGITS.exists() else ():
        x, y = seen.x + seen.text[0] + n * NEXT, seen.y + seen.text[1]
        cell = frame[max(0, y - 2 - shift):y + 20 + shift, max(0, x - 2):x + 15].min(axis=2)
        if cell.shape != (22 + 2 * shift, 17) or cell.std() < 4:
            return None
        # 只许左右挪四个像素：「1」窄，挪远了会套在「4」的那一竖上
        rows = sorted(((float(cv2.matchTemplate(cell[:, :digit.shape[1] + 4], digit, cv2.TM_CCOEFF_NORMED).max()), d) for d, digit in enumerate(_digits(lang))), reverse=True)
        if rows[0][0] < sure or rows[0][0] - rows[1][0] < ahead:
            return None
        number = 10 * number + rows[0][1]
    # 扫到以后飞远了，标记照样跟着，写 103、109，这样读出来是 13、19（2026-12-31 实机）。真的十几米画的是大图标，远处的小图标不会
    return number if number >= (20 if seen.text == SIZES[1][3] else 10) else None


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
    """原来的二元组，另记这一处是否在游戏画浮标的椭圆内。"""

    def __new__(cls, horizontal, metres, inside):
        spot = super().__new__(cls, (horizontal, metres))
        spot.inside = inside
        return spot


def markers(frame, template=None, recognize=None, minimap_circle=None):
    """每一处标记的 (横向比例, 米数)，最像的在前。读不出米数的也给，是 None：知道那里有一只，别的图标就不会把它的位置占了。"""
    wide = frame.shape[1] / frame.shape[0] * REFERENCE_H if frame is not None and frame.ndim == 3 and frame.size else 1
    out = []
    for seen in look(frame, minimap_circle):
        u, v = (seen.x - wide/2) / REFERENCE_H, seen.y / REFERENCE_H - .5
        out.append(Spot(seen.x / wide, seen.metres, hypot(u/RIM[0], v/RIM[1]) <= OVAL))
    return out


class WorkerScreen:
    """仅替换内置 worker 的画面标记入口，不修改独立地图或 bsm 全局函数。"""
    marker, markers = staticmethod(marker), staticmethod(markers)
    quiet = "log"                # 小地图图标没亮时看浮标："" 关，"log" 只记日志，"on" 提醒
    held = 0
    facing = None                # 镜头朝哪边，由跑图说（MapService.face）。没说的，当镜头和人朝一个方向

    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    def estimate(self, fix, mini, heading, *rest, **more):
        """heading 是小地图箭头指的方向：人站着只转镜头时它不动，画面上的浮标就和小地图上的方向对不上，读到的米数全被扔掉。"""
        return self.original.estimate(fix, mini, heading if self.facing is None else self.facing, *rest, **more)

    def pair(self, fix, minis, heading, *rest, **more):
        return self.original.pair(fix, minis, heading if self.facing is None else self.facing, *rest, **more)
