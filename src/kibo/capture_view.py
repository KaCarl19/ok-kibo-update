"""看星结（捕捉）界面：在不在里面、选中的是哪种卡、准心压没压住奇波、画面写的成功率、为什么不能星结、投完怎么样了。只看画面，不产生任何键鼠输入。

look() 只看像素，几毫秒，可以每帧看；要识字的几样单独问，一处几十到一百毫秒，投之前、投之后才用。read(一小块画面) 返回认出的字。
每一样看不清都是 None，不猜：没看清就不投。位置都按 1920×1080 写。哪些照真图量过、哪些只是照界面零件推的，见 docs/spec/capture.md。
对着图片核对：
    .venv/Scripts/python.exe -X utf8 -m src.kibo.capture_view 图.png [更多图]
"""
from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from types import SimpleNamespace

import cv2
import numpy as np

from .battle.hud import _View, frame_box
from .capture_cards import KINDS, RAINBOW
from .card_menu import expected_rows

# 照真图量的
COLUMN, BADGE = (30, 240, 200, 870), 43                     # 选卡栏；编号圆圈在哪一列
PAGES = 189, 193, 490, 590                                  # 栏右边的翻页记号：现在这一页是一条亮线，31 行高
BIG, SMALL = (89., -5.2, .664, .721, .044), (79.9, -2.9, .514, .545, .032)      # 选中的、没选中的卡面怎么摆：从编号圆圈往右、往下多少，横竖缩多少，歪多少
LOWER, SHORTER = .58, .007           # 选中的每往下一格，低这么多像素、竖着再少这么多。以前的照片选中的全是第 1 格，主号选着第 4 格就认不出来
ELSEWHERE = tuple(range(333, 782, 112))         # 选中的在另一页时，五格的编号圆圈各在多高
SOFT = 1.25                         # 画面小，图样要多糊：照 720p 的 46 张真图量的，选中的那格糊到 1.35、别的格糊到 1.55 最像
SURE, APART, RAINBOWISH = .9, .025, .75                     # 认一张卡：要有多像、比第二像的高出多少；有几分像幻彩就当它是幻彩
CROSS = (1164, 985, 1196, 1017)                             # 「退出星结模式」的红叉，骑着坐骑时量的
AIM, RING = (870, 450, 1050, 630), 36.9                     # 准心和外面那圈弧；没压住东西时那个白圈的半径，压住了只有 28
RATE, BOARD = (850, 464, 1020, 522), (1000, 430, 1380, 660)                     # 成功率，数字在 481 到 518 行，再往上切会切进压着的那只的名牌，读成「Lv.2166.8%」；右边的几行加成，不能星结时那里写着为什么
HUES = {"红": ((0, 9), (173, 180)), "黄": ((13, 28),), "绿": ((78, 96),)}       # 绿的见过；红的、黄的照界面零件推的，还没见过
# 照实机照片量的（2026-12-22）
BLOOD = (826, 996, 1144, 1006)      # 底下那条血
SEARCH, NEAR = (480, 14, 1440, 870), (330, 190, 210)        # 找名牌：正中这一块刚好不用缩小就能认字，再大就漏四分之一；知道它在哪以后，只看它左右、上面、下面这么远
FULL = 999                          # 一种卡有这么多以上，画面只写「999+」，用掉一张也不变：读到它不等于真数过（2026-12-31 实机，两回）
RESULT = SEARCH, (480, 900, 1440, 1060), (60, 100, 560, 200)            # 投完看这几处：正中的 STARLINK、介绍页底下那排按钮、左上角的名字。整屏一起认会漏掉 STARLINK
MODEL = 300, 120, 1170, 650          # 介绍页上那只站的地方
RARE, CHAR = 58, (8.4, 12.2)        # 离得远时 SPECIAL 那行多宽、一个字母和一个汉字多宽。近到六米以内才跟着变大

SAID = [(re.compile(pattern), kind, why) for pattern, kind, why in (               # 画面上的话。从上往下对，先对上的算
    ("一键放生|选择小屋", "page", "抓到了！它是第一次抓到的奇波，画面停在介绍那一页。"),
    ("星结成功(?!率)|星结进度|ST[A-Z]R[A-Z1]{2,5}|S?[TP]AR[A-Z]{1,3}N?K|EXP\\+?\\d", "caught", "星结成功。"),
    ("它跑了|惹它不高兴", "fled", "没抓住，它跑了。"),
    ("小屋已满|奇波已达上限", "full", "奇波小屋满了，要先整理才能再星结。"),
    ("星结卡不足|未持有任何星结卡", "empty", "没有星结卡了。"),
    ("距离过远", "far", "离它太远了。"),
    ("等级过高", "never", "它等级太高，现在的连结力抓不了它。"),
    ("血量过高", "hp", "它血还太多，要先打低才能星结。"),
    ("狂暴", "never", "它正在狂暴，现在不能星结。"),
    ("凶兽", "never", "它是凶兽，不能星结。"),
    ("剧情", "never", "它是剧情任务里的奇波，不能星结。"),
    ("召唤物", "never", "它是被召唤出来的，不能星结。"),
    ("本周", "never", "这一周能星结的强力奇波次数用完了。"),
    ("不适配|无法使用幻彩", "never", "这种卡对它不能用。"),
    ("进入战斗", "fight", "正在战斗，现在不能星结。"),
    ("冷却", "wait", "两张卡之间要等一下。"),
    ("没有可星结|选择一个目标", "aim", "准心没有对着奇波。"),
    ("(状态|场景).{0,3}无法星结|禁止使用星结", "here", "现在这个地方或者这个状态不能星结。"),
    ("不可星结|无法.{0,12}星结", "never", "它不能星结。"))]


NO_REASON = "caught", "page", "fled", "aim"             # 画面上写着这几种，都不是「不能星结」的缘故


@dataclass(frozen=True)
class Slot:
    """选卡栏里的一格。"""
    key: str | None             # 哪种卡。空格子是 ""，有卡、认不出来是 None
    x: int = 0                  # 剩几张写在哪
    y: int = 0


@dataclass(frozen=True)
class Sight:
    inside: bool | None = None  # 在不在星结界面里
    chosen: int | None = None   # 选中的是第几格，也就是按几
    slots: tuple = ()           # 五格，从上到下
    arc: str | None = None      # 准心外面那圈弧：红、黄、绿；没压着东西是 ""
    more: bool = False          # 有翻页记号：还有别的页

    @property
    def card(self):
        return self.slots[self.chosen - 1].key if self.chosen else None

    def where(self, key):
        """这种卡在这一页的第几格。"""
        return next((n for n, slot in enumerate(self.slots, 1) if slot.key == key), None)


@dataclass(frozen=True)
class Aim:
    ready: bool | None = None   # 能不能投：False 是没压着东西，或者不许投；None 是没看清
    shown: float | None = None  # 画面写的成功率，0 到 1
    colour: str = ""
    why: str = ""               # 不许投是因为什么，直接给用户看
    kind: str = ""              # 那是哪一类，SAID 的第二列；选中的是幻彩卡时是 rainbow


@dataclass(frozen=True)
class Said:
    kind: str = ""              # SAID 的第二列；没看到有用的话是 ""
    why: str = ""


@dataclass(frozen=True)
class Plate:
    """奇波头上的名牌，从上到下：彩色的 SPECIAL（特殊的才有）、等级、名字。打起来以后没有名字，底下多一条血。"""
    x: float                    # 等级那一行的正中
    y: float
    size: float                 # 比离得远时大几倍
    level: int | None = None
    name: str = ""              # 不带「异色」「星彩」
    special: str = ""           # 异色、星彩；只看到 SPECIAL 的是「特殊」：闪光的名字上不写；普通的是空的


# ---- 认卡 ----

_U, _V = np.meshgrid(np.arange(16, 100, 2, np.float32), np.arange(14, 122, 2, np.float32))          # 比卡面上的这些点：不要边框、写张数的地方
_U, _V = (axis[~((_U > 56) & (_V < 40))] for axis in (_U, _V))                                      # 右上角可能盖着「推荐」


class Bank:
    """认卡用的样子，照画面多大各备一套：画面比 1080p 小，卡面放大回来是糊的，图样也要糊成那样再比。
    旧约定：不管多大都用同一套。改的理由：实机 1280×720（20261230_193643）选中的那张只有 0.894 分，差一点没到 0.9，一张都没投；照这样糊过是 0.969。退回：SOFT 填 0。"""

    def __init__(self, faces):
        self.keys, self.faces, self.made = tuple(faces), tuple(faces.values()), {}

    def at(self, k):
        """k：画面是 1080p 的几倍。返回 (哪几种, 选中的那格用的, 别的格用的)。"""
        k = min(1., round(k, 2))
        if k not in self.made:
            blurs = ((blur ** 2 + SOFT * (1 / k ** 2 - 1)) ** .5 for blur in (.5, .9))
            self.made[k] = self.keys, *(np.stack([_even(cv2.GaussianBlur(face, (0, 0), blur), _U, _V) for face in self.faces]) for blur in blurs)
        return self.made[k]


def templates(faces):
    """capture_plan.faces() → 认卡用的样子。没有卡面就是 None，那时一张都认不出来，也就一张都投不了。"""
    return Bank(faces) if faces else None


def _even(image, x, y):
    """取这些点的颜色，去掉整体的明暗和偏色。"""
    points = cv2.remap(image, x[None], y[None], cv2.INTER_LINEAR)[0].astype(np.float32)
    points -= points.mean(axis=0)
    return (points / max(1e-6, float(np.linalg.norm(points)))).ravel()


def _face(column, row, bank, big, n=1):
    """这一格是哪种卡。不够像、分不清是哪张都是 None。n 是第几格。"""
    if bank is None:
        return None
    keys, large, little = bank
    right, down, wide, tall, slant = BIG if big else SMALL
    if big:
        down, tall = down + LOWER * (n - 1), tall - SHORTER * (n - 1)
    x = BADGE - COLUMN[0] + right + wide * (_U - 57.5) + slant * (_V - 81)
    y = row - COLUMN[1] + down + tall * (_V - 81)
    alike = (large if big else little) @ _even(column, x, y)
    if alike[keys.index(RAINBOW)] >= RAINBOWISH:                # 宁可把别的错当成幻彩，也不能反过来
        return RAINBOW
    second, first = np.argsort(alike)[-2:]
    return keys[first] if alike[first] >= SURE and alike[first] - alike[second] >= APART else None


def _slots(column, bank):
    """(选中的是第几格, 五格)。选中的那格大一圈，后面几格都往下让，所以一格一格假设过去，只有一种对得上。
    选中的在另一页时，这一页五张一样大，整列往下挪半格：头一格得认得出来，才算有这一页。"""
    fits = [n for n in range(1, 6) if _face(column, expected_rows(n)[n - 1], bank, True, n)]
    if len(fits) > 1 or not fits and not _face(column, ELSEWHERE[0], bank, False):
        return None, ()
    picked, slots = fits[0] if fits else None, []
    for n, row in enumerate(expected_rows(picked) if picked else ELSEWHERE, 1):
        big = n == picked
        key = _face(column, row, bank, big, n)
        if key is None:
            top, left = row - COLUMN[1], BADGE - COLUMN[0]
            number = column[top - 8:top + 9, left - 8:left + 9].min(axis=2) > 170           # 空格子的编号圈里没有数字
            key = None if np.count_nonzero(number) >= 6 else ""
        slots.append(Slot(key, *((136, row + 45) if big else (126, row + 36))))
    return picked, tuple(slots)


def _more(column):
    """有没有那条亮线。两边也一样亮的是雪地、白墙。"""
    left, right, top, bottom = PAGES[0] - COLUMN[0], PAGES[1] - COLUMN[0], PAGES[2] - COLUMN[1], PAGES[3] - COLUMN[1]
    light = column[top:bottom, left - 5:right + 4].min(axis=2).astype(np.int16)
    line = light[:, 5:-4].min(axis=1)
    lit = (line > 220) & (line - np.minimum(light[:, 0], light[:, -1]) > 25)
    ends = np.flatnonzero(np.diff(np.concatenate(([0], lit.view(np.int8), [0]))))
    return bool(((ends[1::2] - ends[::2]) >= 24).any())


# ---- 准心 ----

def _polar(radii, degrees, x, y):
    turn, out = np.radians(degrees)[None, :], np.asarray(radii)[:, None]
    return (x + out * np.cos(turn)).astype(np.float32), (y + out * np.sin(turn)).astype(np.float32)


_CENTRE = 960 - AIM[0], 540 - AIM[1]
_CIRCLE = _polar((RING - 5.4, RING - 3.4, RING - .9, RING + .1, RING + 1.1, RING + 3.6, RING + 5.6), np.arange(0, 360, 5.), *_CENTRE)
# 弧从左上绕过右边到右下，左下是缺口。它不是绕着准心的正圆，所以在一段宽度里找
_TURN = np.arange(-100, 236, 5.)
_BAND, _LIT, _GAP = _polar(np.arange(42, 73.), _TURN, *_CENTRE), _TURN <= 60, _TURN >= 150


def _ring(part):
    """没压住东西时的白圈看得出几成。"""
    light = cv2.remap(part, *_CIRCLE, cv2.INTER_LINEAR).min(axis=2).astype(np.int16)
    on, beside = light[2:5].max(axis=0), np.maximum(light[:2].min(axis=0), light[5:].min(axis=0))
    return float(((on - beside > 25) & (on > 110)).mean())


def _arc(part):
    """弧的颜色；认不出是 None。"""
    hue, vivid, light = cv2.split(cv2.cvtColor(cv2.remap(part, *_BAND, cv2.INTER_LINEAR), cv2.COLOR_BGR2HSV))
    strong, found = (vivid > 110) & (light > 175), []
    for colour, spans in HUES.items():
        there = (strong & np.any([(hue >= low) & (hue <= high) for low, high in spans], axis=0)).any(axis=0)
        if there[_LIT].mean() >= .75 and there[_GAP].mean() <= .3:          # 缺口里也是这个颜色的，是背景
            found.append(colour)
    return found[0] if len(found) == 1 else None


# ---- 一眼 ----

def look(frame, bank):
    """看一帧。bank 是 templates() 给的。"""
    box = None if frame is None else frame_box(frame)
    if box is None:
        return Sight()
    view = _View(frame, box)
    column = view.crop(*COLUMN)
    chosen, slots = _slots(column, bank and bank.at(view.k))
    blue, green, red = (channel.astype(np.int16) for channel in cv2.split(view.crop(*CROSS)))
    cross = np.count_nonzero((red > 215) & (abs(green - 113) < 40) & (abs(blue - 99) < 40))
    part = view.crop(*AIM)
    faint = _ring(part)
    arc = "" if faint >= .5 else _arc(part)                     # 先看白圈：没压住的 420 张里最少也看得出七成六，压住的 280 张最多两成二。黄土地、蓝翅膀的颜色也够得上弧
    if chosen or slots or cross >= 60 and arc is not None:
        return Sight(True, chosen, slots, arc, _more(column))
    return Sight(False if faint < .4 and (cross <= 15 or world(frame)) else None)


def world(frame):
    """在大世界里，走着、骑着都算：这时候 G 才是进星结界面。只看小地图：菜单、商城、大地图、星结界面、介绍页上都没有它；
    步行的技能栏刚捡完东西、刚关掉「获得！」时会认不出来（2026-12-23 实机 34 张里漏了 7 张）。
    退出星结界面以后，游戏有时忘了把红叉换回卡的图标，一直留在那儿（同一天实机）：也照小地图说已经出来了。"""
    from apmap.bsm.calibrate import detect_minimap
    return detect_minimap(frame) is not None


def _zoom(part, times):
    return cv2.resize(part, None, fx=times, fy=times, interpolation=cv2.INTER_CUBIC)


def _view(frame):
    box = None if frame is None else frame_box(frame)
    return None if box is None else _View(frame, box)


def count(frame, sight, n, read):
    """第 n 格还剩几张。"""
    view = _view(frame)
    if view is None or not 1 <= n <= len(sight.slots):
        return None
    slot = sight.slots[n - 1]
    digits, many = _digits(view.crop(slot.x - 34, slot.y - 14, slot.x + 34, slot.y + 14), view.k)
    if not many:
        return None
    gap = np.zeros((digits.shape[0], 9), np.uint8)              # 孤零零一位数常常认不到，并排写三遍就稳了，三遍还能互相核对
    line = cv2.copyMakeBorder(np.hstack([gap, digits] * 3 + [gap]), 5, 5, 0, 0, cv2.BORDER_CONSTANT)
    for times in (3, 4):
        text = re.sub(r"\s", "", read(cv2.cvtColor(_zoom(line, times), cv2.COLOR_GRAY2BGR)) or "")
        once = text[:many]
        if text == once * 3 and re.fullmatch("[1-9][0-9]*", once):
            return int(once)
    return None


def _digits(part, k=1.):
    """(只剩数字的灰度图, 几位)。卡的白边、花纹也是亮的，靠高矮和站的位置把数字挑出来。k：画面是 1080p 的几倍，小的放大回来笔画发暗，门槛跟着低：
    720p 照 190 切，笔画断成几截，184 读成 1、348 读成 4（20261230_193643）；低到 130 到 160，46 张真图五格全读对。
    「3」和后面那位常粘成一块（134 的「34」宽 17），不能当花纹丢掉，不然 134 稳稳地读成 1：照宽度算它是几位。"""
    light = part.min(axis=2)
    bright = (light > 190 - 135 * (1 - min(1., k))).astype(np.uint8)
    bright[:6] = bright[23:] = 0                                # 花纹偶尔也和数字连着，从数字上下切开
    total, labels, boxes, _ = cv2.connectedComponentsWithStats(bright, connectivity=8)
    strokes = [n for n in range(1, total) if boxes[n, 3] >= 9 and 6 <= boxes[n, 1] <= 11
               and 18 <= boxes[n, 1] + boxes[n, 3] <= 23 and 12 <= boxes[n, 0] <= 57 - boxes[n, 2]]
    if not strokes:
        return None, 0
    near = cv2.dilate(np.isin(labels, strokes).astype(np.uint8), np.ones((3, 3), np.uint8))
    left, right = min(boxes[n, 0] for n in strokes) - 2, max(boxes[n, 0] + boxes[n, 2] for n in strokes) + 2
    return (np.clip((light.astype(np.float32) - 60) * 255 / 180, 0, 255) * near)[5:24, left:right].astype(np.uint8), sum(max(1, round(boxes[n, 2] / 9)) for n in strokes)


def rate(frame, read):
    """准心上方写的成功率，0 到 1。原样认一遍，只留白字再认一遍，两遍一样才信：单认一遍会丢小数点。"""
    view = _view(frame)
    if view is None:
        return None
    part = view.crop(*RATE)
    white = np.clip((part.min(axis=2).astype(np.float32) - 165) * 255 / 60, 0, 255).astype(np.uint8)
    first, second = (_percent(read(_zoom(image, 3)) or "") for image in (part, cv2.cvtColor(white, cv2.COLOR_GRAY2BGR)))
    return first if first == second else None


def _percent(text):
    """低于百分之一的，游戏写两位小数：0.75%（20261225_091817，56 级的用白卡）。"""
    found = re.fullmatch(r"[^\d.]*(0|[1-9]\d{0,2})(\.\d{1,2})?(?:[^\d.].*)?", re.sub(r"\s", "", text))
    value = float(found[1] + (found[2] or "")) / 100 if found else 2.
    return value if value <= 1 else None


def aim(frame, sight, read):
    """现在按下去行不行。要选中的卡认得出、弧有颜色、数字读得清、右边有那几行加成：准心移开以后数字会停一会儿，那几行不会。"""
    view = _view(frame)
    if view is None or not sight.inside or sight.card is None:
        return Aim()
    if sight.card == RAINBOW:
        return Aim(False, why="选中的是幻彩卡，不许投。", kind="rainbow")
    board = re.sub(r"\s", "", read(_zoom(view.crop(*BOARD), 2)) or "")
    if (told := said(board)).kind:
        return Aim(False, colour=sight.arc or "", why=told.why, kind=told.kind)
    if sight.arc == "":
        return Aim(False)
    shown = rate(frame, read) if sight.arc else None
    odd = shown is None or sight.arc == "绿" and shown < .3 or sight.arc == "红" and shown > .7
    return Aim(None if odd or not re.search("加成|影响", board) else True, shown, sight.arc or "")


def health(frame):
    """底下那条血还剩几成，0 到 1。没看清是 None。"""
    view = _view(frame)
    lit = () if view is None else np.nonzero((view.crop(*BLOOD).min(axis=2) > 200).mean(axis=0) > .35)[0]
    return None if len(lit) < 20 or lit[0] > 5 else min(1., (int(lit[-1]) - 2) / 311)


# ---- 名牌 ----

_WORD = re.compile(r"(?P<rare>[$A-Z]{0,3}(?i:SPEC|PECI|ECIA|CIAL)[A-Za-z]{0,3})|(?:L[vVyYwW]|(?<![A-Za-z])[vV])\W?(?P<level>\d{1,3})"
                   r"|(?P<name>(?:异色|星彩|闪光)?(?:(?!异色|星彩|闪光)[㐀-鿿·])*)")
_CHROME = re.compile("加成|影响|星结")


def words(frame, boxes, around=None):
    """认名牌要的字：[(字, 左, 上, 右, 下)]。around 是它刚才在哪（像素），给了就只看那周围，快一半。boxes(一小块画面) 返回认出的每一处。"""
    view = _view(frame)
    if view is None:
        return []
    x0, y0, x1, y1 = SEARCH
    if around:
        x0, y0 = (round(max(0, min(limit - span, at - before))) for at, before, span, limit in ((around[0], NEAR[0], 2 * NEAR[0], 1920), (around[1], NEAR[1], NEAR[1] + NEAR[2], 1080)))
        x1, y1 = x0 + 2 * NEAR[0], y0 + NEAR[1] + NEAR[2]
    return [(re.sub(r"\s", "", box.name), x0 + box.x, y0 + box.y, x0 + box.x + box.width, y0 + box.y + box.height) for box in boxes(view.crop(x0, y0, x1, y1))]


def plates(rows):
    """字归成一块块名牌。挨得近的两块，字会粘成一条，所以先照字数拆开。行距是定死的：等级在 SPECIAL 底下三成宽，名字再往下一行。"""
    rare, levels, names = [], [], []
    for text, x0, y0, x1, y1 in rows:
        if _CHROME.search(text):
            continue
        wide = [CHAR[1] if "㐀" <= letter <= "鿿" else CHAR[0] for letter in text]
        scale, y = (x1 - x0) / max(1., sum(wide)), (y0 + y1) / 2
        for found in _WORD.finditer(text):
            if found.group():
                x, size = x0 + scale * (sum(wide[:found.start()]) + sum(wide[found.start():found.end()]) / 2), scale
                {"rare": rare, "level": levels, "name": names}[found.lastgroup].append((x, y, size, found[found.lastgroup]))
    made = []
    for x, y, size, _ in sorted(rare, key=lambda row: row[1]):
        w = RARE * size
        level = _take(levels, x, y + .3 * w, .45 * w, .12 * w)
        name = _take(names, x, y + .54 * w, .45 * w, .13 * w)
        fights = level and not name and level[1] - y > .325 * w             # 打起来以后 SPECIAL 那行字大一号
        made.append(_plate(level or (x, y + .28 * w), size / (1.19 if fights else 1), level, name, "特殊"))
    for x, y, size, text in list(levels):
        levels.remove(level := (x, y, size, text))
        made.append(_plate(level, size, level, _take(names, x, y + 14 * size, 36 * size, 9 * size), ""))
    return *made, *(_plate((x, y - 14 * size), size, None, (x, y, size, text), "") for x, y, size, text in names if len(text) > 1)


def _take(rows, x, y, far, off):
    """拿走离 (x, y) 最近的那一行：横着差不到 far，竖着差不到 off。"""
    near = min((row for row in rows if abs(row[0] - x) <= far and abs(row[1] - y) <= off), key=lambda row: abs(row[0] - x) + 3 * abs(row[1] - y), default=None)
    if near:
        rows.remove(near)
    return near


def _plate(at, size, level, name, special):
    kind, name = re.fullmatch("(异色|星彩|闪光)?(.*)", name[3] if name else "").groups()
    level = int(level[3]) if level else None
    return Plate(at[0], at[1], size, level if level and level <= 150 else None, name, kind or special)


# ---- 画面上的话 ----

def text(frame, read):
    """投完以后要看的字。"""
    view = _view(frame)
    return "" if view is None else " ".join(read(view.crop(*part)) or "" for part in RESULT)


def page(frame, read):
    """这一眼是不是停在头一次抓到的介绍页上。只认底下那一条，几十毫秒：点它的空白之前最后看的就是这一眼。"""
    view = _view(frame)
    text = "" if view is None else read(view.crop(*RESULT[1])) or ""
    return "空白" in text and said(text).kind == "page"


def rimmed(frame):
    """介绍页上那只身上有没有一圈亮黄的描边。实拍五张：闪光的两只（12-23、12-27）有，异色、星彩的三只没有；普通的长什么样还没有照片，所以只拿来做旁证。
    黄不黄和它四周比：岩属性的底色本来就是黄的。身上有块黄的不算，要细细一圈、中间是空的。"""
    view = _view(frame)
    if view is None:
        return False
    part = cv2.resize(view.crop(*MODEL), None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA).astype(np.float32)
    blue, green, red = cv2.split(part)
    yellow = np.minimum(green, red) - blue
    lit = ((yellow > 55) & (yellow - cv2.blur(yellow, (21, 21)) > 18) & (green > 165) & (red > 190)).astype(np.uint8)
    count, labels, boxes, _ = cv2.connectedComponentsWithStats(cv2.morphologyEx(lit, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8)))
    for n in range(1, count):
        x, y, w, h, _ = boxes[n].tolist()
        if min(w, h) < 50:
            continue
        rows, columns = np.nonzero(labels == n)
        sides = {int(one) for one in np.degrees(np.arctan2(rows - y - h / 2, columns - x - w / 2)) // 30}
        middle = slice(y + h // 3, y + h - h // 3), slice(x + w // 3, x + w - w // 3)
        if lit[labels == n].sum() > 1.6 * 2 * (w + h) and len(sides) >= 8 and lit[middle].mean() < .06 and (yellow[middle] > 55).mean() < .3:
            return True
    return False


def refusal(frame, read):
    """进不去星结界面，正中弹出来的那句为什么。左边的任务栏不看：那里写着「剧情任务」。没有就是空的。"""
    view = _view(frame)
    told = said("" if view is None else read(view.crop(*SEARCH)) or "")
    return Said() if told.kind in NO_REASON else told


def said(text):
    """提示、结果、牌子上的一段话 → 是哪一种、怎么跟用户说。"""
    text = re.sub(r"\s", "", text)
    return next((Said(kind, why) for pattern, kind, why in SAID if pattern.search(text)), Said())


# ---- 对着图片核对 ----

def show(frame, bank, read):
    seen = look(frame, bank)
    print("  " + {True: "在星结界面里", False: "不在星结界面里", None: "说不准在不在星结界面里"}[seen.inside])
    if not seen.inside:
        return
    name = lambda key: "空的" if key == "" else "有卡，没认出来" if key is None else "幻彩卡，不许投" if key == RAINBOW else f"「{KINDS[key].name}」"
    print("  没认出选中的是哪张卡" if seen.chosen is None else f"  选中第 {seen.chosen} 格：{name(seen.card)}")
    for n, slot in enumerate(seen.slots, 1):
        print(f"    第 {n} 格：{name(slot.key)}" + (f"，剩 {count(frame, seen, n, read) or '（没看清）'} 张" if slot.key else ""))
    got, view = aim(frame, seen, read), _view(frame)
    print("  准心：" + {"": "没压着东西", None: "没看清"}.get(seen.arc, f"{seen.arc}色的弧") + f"，成功率 {'没读' if got.shown is None else f'{got.shown:.1%}'}，"
          + {True: "可以投", False: "不能投", None: "没看清，不投"}[got.ready] + got.why)
    print(f"  成功率那一块认到：{read(_zoom(view.crop(*RATE), 3))!r}；右边那一块认到：{read(_zoom(view.crop(*BOARD), 2))!r}")


def _tools():
    """(认卡用的样子, 识字)。识字的模型载入要一两秒。"""
    import logging
    from onnxocr.onnx_paddleocr import ONNXPaddleOcr
    from . import capture_plan
    logger = logging.getLogger("capture_view")
    logger.setLevel(logging.ERROR)
    engine = ONNXPaddleOcr(use_angle_cls=False, use_npu=False, use_openvino=True, logger=logger)
    return templates(capture_plan.faces()), lambda image: engine.ocr(image, cls=False)[0] or ()


def _box(corners, said):
    xs, ys = zip(*corners)
    return SimpleNamespace(name=said[0], x=min(xs), y=min(ys), width=max(xs) - min(xs), height=max(ys) - min(ys))


def main(argv=None, tools=_tools):
    parser = argparse.ArgumentParser(description="给星结界面的截图，打印认到了什么。只读图片，不碰游戏和软件。")
    parser.add_argument("pictures", nargs="+")
    args = parser.parse_args(argv)
    bank, rows = tools()
    read = lambda image: "".join(text for _, (text, _) in sorted(rows(image), key=lambda row: row[0][0][0]))
    if bank is None:
        print("本机没有卡面图样，认不出卡。先照 capture_plan.py 开头那句生成。")
    for path in args.pictures:
        print(path)
        try:
            frame = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        except (OSError, cv2.error):
            frame = None
        if frame is None:
            print("  这张图打不开")
            continue
        show(frame, bank, read)
        for plate in plates(words(frame, lambda part: [_box(*row) for row in rows(part)])):
            print(f"  名牌：{plate.special}{plate.name or '（名字没认出来）'} {plate.level or '几级没认出来'}，在 ({plate.x:.0f}, {plate.y:.0f})，{plate.size:.1f} 倍大")
        seen = [(corners, text) for corners, (text, _) in rows(frame) if not re.search(r"\d{7}", text)]           # 左下角的号码不打印
        got = said("".join(text for _, text in seen))
        print(f"  画面上的话：{got.kind or '没有认得的'} {got.why}")
        print("  整屏的字：" + "  ".join(f"{text}({corners[0][0]:.0f},{corners[0][1]:.0f})" for corners, text in seen))


if __name__ == "__main__":
    main()
