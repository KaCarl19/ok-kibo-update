"""看家园的几屏画面：几级、有哪些建筑、谁在哪、每只的工种评分，拼成 read_home() 要的字典。只看画面，不产生任何键鼠输入。

认字由外面传进来：认字(一小块画面) 返回认出的字，和战斗界面读数同一个写法。看不清就是 None，不猜。
用法：读到的都放进同一个 Seen。plan_walk(seen) 说下一步点哪里、看到哪一屏算到了；seen.take(步骤, 画面, 认字) 把看到的记下来；
全读完以后 merge(seen, 资料) 给出字典和还缺什么；swaps(方案, 家园) 是给用户确认的换人清单。
位置都按 1920×1080 写，是在真图上量的。奇波、建筑、工种靠本机的小图逐点比对（tools/build_home_icons.py 生成 home_icons.npz）。
哪些核对过、哪些没有样本，见 docs/spec/home.md「读画面」。
"""
from __future__ import annotations

from collections import Counter, defaultdict, namedtuple
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from itertools import product
import json
from math import ceil, cos, radians, sin
from pathlib import Path
import re

import cv2
import numpy as np

from .data import ROOT, NoHomeData
from .model import score_of

ICONS, FRAMES = "home_icons.npz", 8             # 每种奇波的小动画有八帧，每帧 48×48 个美术像素
HOME, HUB, LABOR, LIST, DETAIL = "家园", "家园中枢", "劳作管理", "建筑管理", "建筑详情"
STATES = ("工作中", "待收取", "空闲中", "仓库已满", "饱腹值不足", "无奇波派驻", "矿镐等级不满足")      # 客户端文字表里的写法
MODES = ("预计自由派驻", "自由派驻", "精确派驻")
TEAMS = ("骑乘小队", "战斗小队", "解谜小队", "放牧中", "派驻中", "展示中")
ELSEWHERE = "在中枢里，没看到在哪座干活"
UNSURE = "没看清有没有挂牌子"        # 不知道在不在忙的，不能说成闲着

# 奇波：颜色差这么多以内算一样，至少对上几成，比第二像的多几成。真图上认对的都在 0.90 以上，没人的地方最高 0.30；
# 鹰嘴兽和雪绒花长得几乎一样，也差 0.10
NEAR, SURE, LEAD = 32, .62, .05
ICON_SURE, ICON_LEAD = .78, .1      # 工种图标：真的最低 0.88，别的最高 0.72（浇水和耕作的底边一样）
SHOP_SURE, SHOP_LEAD = .4, .08      # 建筑会动，和静止的图对不齐：真的最低 0.48，别的最高 0.38，同一座里至少差 0.15
MINUS = -58, -36                    # 已经在中枢里的，小屋名单上不挂牌子，左上角有个奶白的圆钮，中间一道深色短横。圆心在小图中心的哪里
# 有几个工种，最下面那个标签离这一行的底边多高：(没挂牌子, 挂着「骑乘小队」这类牌子)。主号 2026-12-23 一趟 736 格次只有这六种，差不到 1 像素；
# 鼠标停在上面的那一格会往下沉 4 像素
TINTS = "", "蓝", "紫", "金"        # 评分右边的小图标是家园天赋，颜色就是等级，一级比一级好；空的是没有
LIFT = {1: (0, 36.5), 2: (0, 46), 3: (9.5, 41)}


# ---- 本机小图 ----

class Icons:
    def __init__(self, about, labor, building, pet, grass, lock):
        self.labors = dict(zip(about["labors"], labor))
        self.names = {int(key): name for key, name in about["names"].items()}
        self.buildings = [(tuple(ids), art) for ids, art in zip(about["buildings"], building)]      # 几座矿场共用一张图
        self.pets = [(species, look) for species, look, *_ in about["pets"]]
        self.shift = [(dx / 3, dy / 3) for *_, dx, dy in about["pets"]]     # 每种奇波画得偏多少，换成美术像素
        self.art, self.grass, self.lock = pet, grass, lock
        self.solid = pet[..., 3] > 250

    @classmethod
    def from_file(cls, path):
        with np.load(path) as pack:
            about = json.loads(str(pack["about"]))
            if about["kind"] != "home_icons" or about["schema"] != 1:
                raise ValueError("格式版本不对")
            return cls(about, *(pack[key] for key in ("labor", "building", "pet", "grass", "lock")))

    @cached_property
    def groups(self):
        """画得一样偏的放在一起比：(偏多少, 哪几种, 哪些点算, 颜色, 颜色的平方和)。粗筛只用四分之一的点。"""
        found = defaultdict(list)
        for i, shift in enumerate(self.shift):
            found[shift].append(i)
        out = []
        for shift, who in found.items():
            solid = self.solid[who, :, 1::2, 1::2].reshape(len(who), FRAMES, -1).astype(np.float32)
            colour = self.art[who, :, 1::2, 1::2, :3].reshape(*solid.shape, 3) * solid[..., None]
            out.append((shift, np.array(who), solid, colour.reshape(len(who), FRAMES, -1), (colour ** 2).sum(-1)))
        return out

    @lru_cache(maxsize=8)
    def marks(self, what, scale=1):
        """一组小图里拿来比的点，配合 _alike 用。scale：画面上缩得多小，先照样糊一遍再取点。"""
        if what == "工种":
            small = [cv2.resize(art, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) for art in self.labors.values()]
            arts = np.stack([cv2.resize(art, (72, 72)) for art in small])[:, 1::4, 1::4]
        elif what == "建筑":
            arts = np.stack([art for _, art in self.buildings])[:, ::2, ::2]
        elif what == "草地":            # 只比左上角：别处会被建筑、奇波和丝带挡住
            arts = self.grass[None, 1:104:4, 1:84:4]
        else:
            arts = self.lock[None]
        solid = np.repeat((arts[..., 3] > 240).reshape(len(arts), -1), 3, 1).astype(np.float32)
        colour, count = arts[..., :3].reshape(len(arts), -1).astype(np.float32), solid.sum(1, keepdims=True)
        colour = (colour - (colour * solid).sum(1, keepdims=True) / count) * solid
        return colour / np.linalg.norm(colour, axis=1, keepdims=True), solid, count.T


@lru_cache(maxsize=2)
def load_icons(root=ROOT):
    """本机最新一版的小图。"""
    folders = sorted((p for p in Path(root).glob("[0-9]*") if p.name.isdigit()), key=lambda p: -int(p.name))
    for path in (folder / ICONS for folder in folders):
        if path.exists():
            try:
                return Icons.from_file(path)
            except (OSError, KeyError, TypeError, ValueError) as error:
                raise NoHomeData(f"家园小图读不出来（{path}），请用 tools/build_home_icons.py 重新生成。") from error
    raise NoHomeData("本机没有家园小图，认不出画面上的奇波和建筑。先用 tools/build_home_icons.py 从本机解包产物生成。")


# ---- 看一小块 ----

class _View:
    """换成 1920×1080 的一屏，和认字、小图放在一起传。"""

    def __init__(self, image, ocr, icons):
        self.image, self.ocr, self.icons = image, ocr, icons
        self.page = self.kind = None            # 哪一屏；详情页是哪座建筑

    def ask(self, x0, y0, x1, y1, scale=2):
        part = self.image[max(0, round(y0)):round(y1), max(0, round(x0)):round(x1)]
        text = self.ocr(cv2.resize(part, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)) if part.size else ""
        return re.sub(r"\s+", "", text or "")

    def number(self, *box, least=1, most=100):
        """放大两倍、三倍各认一次，两次一样才算。"""
        first, again = self.ask(*box), self.ask(*box, scale=3)
        return int(first) if first == again and re.fullmatch(r"\d{1,3}", first) and least <= int(first) <= most else None


def _fit(frame, ocr, icons):
    """换成 1920×1080。不是 16:9 的、太小的不看。"""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[0] < 700 or abs(frame.shape[1] * 9 - frame.shape[0] * 16) > 32:
        return None
    if frame.shape[1] != 1920:
        frame = cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_AREA if frame.shape[1] > 1920 else cv2.INTER_LINEAR)
    return _View(np.ascontiguousarray(frame[..., :3]), ocr, icons or load_icons())


def _open(frame, ocr, icons, *pages):
    """换好大小，并且确认就是要看的那一屏。"""
    view = _fit(frame, ocr, icons)
    if view is None:
        return None
    title = view.ask(85, 25, 260, 72)
    view.page = next((name for name in (HUB, LABOR, LIST) if name in title), None)
    if view.page is None:
        view.kind = _named(view.ask(95, 170, 330, 212), view.icons)
        view.page = DETAIL if view.kind else HOME if _at_home(view) else None
    if view.page is None and _bubble(view):                 # 锻造铺整块往左下挪了一截，名字写在这儿。别的画面这里可能是任务栏，所以先看有没有绿气泡
        view.kind = _named(view.ask(60, 255, 250, 302), view.icons)
        view.page = DETAIL if view.kind else None
    return view if not pages or view.page in pages else None


def _bubble(view):
    """建筑详情图上的绿气泡在哪，没有是 None。派驻那边要点它，早就会在各种详情页上找；它又要用这个文件，只能用到时再拿。"""
    from .dispatch import _bubble as find
    return find(view)


def _at_home(view):
    """右边写着「离开家园」。站着不动久了那排提示会收起来，这时看左上角：家园等级的圆牌一直在，有一圈亮边。"""
    ring = view.image[[29, 73, 51, 51], [335, 335, 313, 357]]
    return "离开家园" in view.ask(1730, 700, 1835, 820) or ring.min() > 120 and view.number(312, 28, 360, 74) is not None


def _named(text, icons):
    """字里写着哪座建筑。名字要一字不差：几座矿场只差一两个字，像不算数。"""
    hits = [key for key, name in icons.names.items() if name in text]
    return hits[0] if len(hits) == 1 else None


def page(frame, ocr, icons=None):
    """现在停在哪一屏：家园、家园中枢、劳作管理、建筑管理、建筑详情；都不是就是 None。"""
    view = _open(frame, ocr, icons)
    return view and view.page


def _alike(seen, marks):
    """seen 每行是一处取到的点。返回每一处和每张小图有多像（-1 到 1）；一片平的地方当作不像。"""
    colour, solid, count = marks
    seen = seen.reshape(len(seen), -1).astype(np.float32)
    spread = seen ** 2 @ solid.T - (seen @ solid.T) ** 2 / count
    return seen @ colour.T / np.sqrt(np.maximum(spread, 25 * count))


def _slide(view, left, top, bottom, scale, high, wide, marks):
    """沿着一列从上往下比。返回 [第几行, 第几张图] 有多像；第 i 行的小图顶边在 top + i × scale。左右让一个屏幕像素。"""
    slack = round(1 / scale)
    move = np.float32([[scale, 0, left + (.5 - slack) * scale - .5], [0, scale, top + .5 * scale - .5]])
    strip = cv2.warpAffine(view.image, move, (wide + 2 * slack, int((bottom - top) / scale)), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    best = -1.
    for dx in range(0, 2 * slack + 1, 2 if slack > 1 else 1):
        spots = np.lib.stride_tricks.sliding_window_view(strip[:, dx + 1:dx + wide:4], high, axis=0)[..., 1::4]
        best = np.maximum(best, _alike(spots.transpose(0, 3, 1, 2), marks))
    return best


def _labels(view, x, top, bottom, scale):
    """一列里的工种图标，从上到下 [(工种, 图标中心的 y)]。像两种的，工种写 None。x 是图标中心。"""
    names = list(view.icons.labors)
    score = _slide(view, x - 36 * scale, top, bottom, scale, 72, 72, view.icons.marks("工种", scale))
    found, near, apart = [], round(6 / scale), round(10 / scale)
    while score.max() >= ICON_SURE:
        y, i = np.unravel_index(score.argmax(), score.shape)
        rivals = np.delete(score[max(0, y - near):y + near + 1].max(0), i)
        found.append((names[i] if score[y, i] - rivals.max(initial=-1) >= ICON_LEAD else None, top + (y + 36) * scale))
        score[max(0, y - apart):y + apart + 1] = -1
    return sorted(found, key=lambda one: one[1])


def _sample(image, x, y, p, wide=48, high=48, turn=0.):
    """以 (x, y) 为中心，每个美术像素 p 个屏幕像素，取回原来大小的小图。turn：画面上顺时针转了几度。"""
    c, s = cos(radians(turn)) * p, sin(radians(turn)) * p
    u, v = (wide - 1) / 2, (high - 1) / 2
    move = np.float32([[c, -s, x - .5 - u * c + v * s], [s, c, y - .5 - u * s - v * c]])
    return cv2.warpAffine(image, move, (wide, high), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP).astype(np.int16)


def _there(view, what, x, y, p, wide, high, slack=3):
    """(x, y) 这儿画的是这组小图里的哪一张：每张各有多像。上下左右各让几个像素。"""
    spots = [_sample(view.image, x + dx, y + dy, p, wide, high) for dx, dy in product(range(-slack, slack + 1), repeat=2)]
    return _alike(np.stack(spots), view.icons.marks(what)).max(0)


def _share(patch, art, solid):
    """该比的点里，有几成颜色对得上。露出来的太少就不比。"""
    count = int(solid.sum())
    return float(((np.abs(art.astype(np.int16) - patch).max(-1) <= NEAR) & solid).sum() / count) if count >= 60 else 0.


def _pet(view, x, y, p, below=9999, moving=False, turn=0.):
    """站在这儿的是哪种奇波：(物种编号, 是不是特殊外观) 或 None。(x, y) 是这一格的正中，below 以下被标签挡着。

    游戏把像素画原样放大，所以认对时九成以上的点颜色一样，认错的不到一半。会动的地方八帧都比。
    """
    icons, frames = view.icons, FRAMES if moving else 1
    c, s, grid = cos(radians(turn)) * p, sin(radians(turn)) * p, np.arange(48) - 23.5

    def shown(cy):                      # 每个点在画面上有多高，标签以下的不比
        return cy + grid * s + grid[:, None] * c < below
    rough = []
    for (dx, dy), who, solid, colour, square in icons.groups:
        cx, cy = x + dx * c - dy * s, y + dx * s + dy * c
        spots = [(cx + nx, cy + ny) for nx, ny in product((-1, 0, 1), repeat=2)]
        seen = np.stack([_sample(view.image, *at, p, turn=turn)[1::2, 1::2] for at in spots]).reshape(9, -1, 3).astype(np.float32)
        use = np.stack([shown(at[1])[1::2, 1::2] for at in spots]).reshape(9, -1).astype(np.float32)
        solid, colour, square = (table[:, :frames].reshape(len(who) * frames, -1).T for table in (solid, colour, square))
        count = use @ solid
        wrong = ((seen ** 2).sum(-1) * use) @ solid - 2 * (seen * use[..., None]).reshape(9, -1) @ colour + use @ square
        wrong = np.where(count >= 15, wrong / np.maximum(count, 1), np.inf)
        wrong = wrong.reshape(9, len(who), frames).transpose(1, 0, 2).reshape(len(who), -1)
        for k, i in enumerate(wrong.argmin(1)):
            rough.append((wrong[k, i], who[k], i % frames, *spots[i // frames]))
    best = {}
    for _, k, frame, cx, cy in sorted(rough)[:8]:
        art, solid = icons.art[k, frame, ..., :3], icons.solid[k, frame]
        best[k] = max(_share(_sample(view.image, cx + nx, cy + ny, p, turn=turn), art, solid & shown(cy + ny))
                      for nx, ny in product((-.5, 0, .5), repeat=2))
    first = max(best, key=best.get)
    species, look = icons.pets[first]
    if best[first] < SURE or any(icons.pets[k][0] != species and best[first] - share < LEAD for k, share in best.items()):
        return None
    return species, bool(look)


def _outlined(view, x, y, p):
    """这儿有没有东西站着：奇波都有一圈深色描边（真图上占 3% 以上），空位一点都没有。"""
    part = view.image[max(0, round(y - 16 * p)):round(y + 16 * p), max(0, round(x - 16 * p)):round(x + 16 * p)]
    return bool((part.max(-1) < 70).mean() > .015)


# ---- 家园和家园中枢 ----

@dataclass(frozen=True)
class Hub:
    counts: dict            # 工种编号 → 中枢里会这个工种的有几只（会两样的算两次）；看不清是 None
    food: tuple | None      # 奇波餐桌：(还有多少, 最多多少)


def read_level(frame, ocr, icons=None):
    """站在家园里时，左上角圆牌上的家园等级。旁边那行字是玩家自己起的名字，不去认。"""
    view = _open(frame, ocr, icons, HOME)
    return view and view.number(312, 28, 360, 74)


def read_hub(frame, ocr, icons=None):
    view = _open(frame, ocr, icons, HUB)
    if view is None:
        return None
    counts, food = {}, re.search(r"(\d+)/(\d+)", view.ask(1335, 892, 1500, 922))
    if "NUM" in view.ask(1750, 135, 1835, 175).upper():         # 上面的圆钮能转到 MAX，那时这一列写的是最高评分，不是只数
        labels = _labels(view, 1773, 270, 336, .5) + _labels(view, 1780, 334, 812, .5)      # 第一行偏左一点
        counts = {labor: view.number(1793, y - 16, 1829, y + 16, least=0, most=999) for labor, y in labels if labor}
    return Hub(counts, food and (int(food[1]), int(food[2])))


# ---- 劳作管理 ----

@dataclass(frozen=True)
class Worker:
    species: int | None     # 物种编号
    special: bool           # 外观是异色这类单独画的；闪光、星彩看不出来
    labors: dict            # 工种编号 → 评分；数字看不清是 None
    busy: str               # 挂着的牌子：骑乘小队……没有是空的
    at: tuple               # 在画面哪里，0–1
    tints: dict = field(default_factory=dict, compare=False)        # 工种编号 → 天赋的颜色（TINTS）；没看清是 None


@dataclass(frozen=True)
class Crew:
    used: int | None        # 手册右上角的「32/32」
    room: int | None
    hub: tuple              # 右边手册里露全的几行，一行三格；空位是 None
    box: str                # 左边是哪间小屋。用户能改名，只拿来看翻页了没有
    pets: tuple             # 左边小屋里露全的几行，一行四格


# 第一行工种图标的中心、格子间距、几列、上下能看到哪里、图标和小图的缩放、小图正中离图标多远、数字在图标的哪里
_Side = namedtuple("_Side", "x y dx dy columns top bottom icon art centre digits")
HAND = _Side(1338.75, 429.75, 140.8, 142.4, 3, 326, 908, .384, 1.92, (27.4, -48.65), (13, -10, 50, 14))
BOX = _Side(71.25, 262.75, 144.8, 146.4, 4, 130, 955, .48, 2.16, (34.25, -73.65), (17, -11, 61, 16))


def _stacks(labels):
    """叠在一起的标签是同一只的：[[(工种, y), ...], ...]，每一叠从上到下。"""
    found = []
    for one in labels:
        if found and one[1] - found[-1][-1][1] < 34:
            found[-1].append(one)
        else:
            found.append([one])
    return found


def _tag(view, cx, low):
    """小屋名单上，这一行的底边那儿挂着什么牌子：上面的字，没挂是空的，看不出来是 None。

    牌子是亮底，没挂的话那儿是工种标签的深色底：真图 735 格次，挂着的暗点最多 4%，没挂的最少 29%。空地也可能一样亮，要认出字才算挂着。
    """
    part = view.image[max(0, round(low - 21)):round(low + 7), max(0, round(cx - 50)):round(cx + 51)]
    if part.size and (part.max(-1) < 90).mean() > .2:
        return ""
    text = view.ask(cx - 50, low - 21, cx + 51, low + 6) if part.size and (part.min(-1) > 170).mean() > .3 else ""
    return next((name for name in TEAMS if name in text), "在别的队伍里" if re.search("[一-鿿]{2}", text) else None)


def _feet(side, stack):
    """这一叠标签是哪一行的：没挂牌子的话那一行的底边多高，挂着的话多高。"""
    return [stack[-1][1] + up * side.icon / BOX.icon for up in LIFT[min(len(stack), 3)]]


def _cells(view, side):
    columns = [_stacks(_labels(view, side.x + c * side.dx, side.top, side.bottom, side.icon)) for c in range(side.columns)]
    feet = []
    for c, stacks in enumerate(columns):
        for plain, hung in (_feet(side, stack) for stack in stacks):
            feet.append(hung if side is BOX and _tag(view, side.x + c * side.dx + side.centre[0], hung) else plain)     # 中枢手册里不挂牌子
    # 拖动以后格子可能停在任何高度，但行距不变：多数格子的底边落在哪个高度上，就按哪个算。
    # 上下两头切掉一截的不算数：标签少看到一个，或者牌子没露出来，底边就推错了
    highest, lowest = side.top + 24 * side.art - side.centre[1] - 2, side.bottom - 14
    lows = np.array([foot for foot in feet if highest - 6 < foot < lowest - LIFT[2][1]] or feet or [side.y])
    apart = (lows - lows[:, None] + side.dy / 2) % side.dy - side.dy / 2
    best = (np.abs(apart) < 4).sum(1).argmax()
    base = lows[best] + apart[best][np.abs(apart[best]) < 4].mean()
    first, last = ceil((highest - base) / side.dy), int((lowest - base) // side.dy)
    return tuple(tuple(_cell(view, side, side.x + c * side.dx, base + r * side.dy, columns[c]) for c in range(side.columns))
                 for r in range(first, last + 1))


def _minus(view, x, y):
    """这里有没有「－」圆钮。主号 44 张图 612 格次：有的圆面 0.99 以上是奶白、短横 0.67 以上是深色，没有的两样都是 0。"""
    down, across = np.mgrid[-13:14, -13:14]
    part = view.image[max(0, round(y) - 13):round(y) + 14, max(0, round(x) - 13):round(x) + 14].astype(np.int16)
    if part.shape[:2] != down.shape:
        return False
    face, bar = (down ** 2 + across ** 2 <= 169) & (abs(down) > 4), (abs(down) <= 1) & (abs(across) <= 6)
    return ((part > (200, 228, 235)).all(-1) & (part[..., 2] >= part[..., 0]))[face].mean() > .9 and (part.max(-1) < 110)[bar].mean() > .5


def _tint(view, x, y, k):
    """工种标签上，评分右边的小图标是什么颜色。(x, y) 是工种图标正中，k 是手册比小屋缩小多少。哪种天赋看不出来，要停鼠标看卡。

    先看图标那儿有没有白的（主人录像里三十多条：有的最少 0.17，没有的最多 0.01），再取图标底下那一小条的颜色。
    """
    def part(x0, x1, y0, y1):
        return view.image[max(0, round(y + y0 * k)):round(y + y1 * k), max(0, round(x + x0 * k)):round(x + x1 * k)].reshape(-1, 3).astype(np.int16)
    icon, strip = part(61, 80, -9, 10), part(58, 75, 7, 13)
    white, strip = (icon.min(-1) > 170).mean() if icon.size else 0, strip[strip.max(-1) < 190]
    if white < .06:
        return ""
    if white < .12 or len(strip) < 10:
        return None
    blue, green, red = np.median(strip, 0)
    return "金" if red - blue > 15 else "紫" if green - (red + blue) / 2 < -7 else "蓝" if red - blue < -15 else None


def _cell(view, side, x, low, stacks):
    cx, cy = x + side.centre[0], low + side.centre[1]
    stack = next((stack for stack in stacks if min(abs(foot - low) for foot in _feet(side, stack)) < 6), ())
    if not stack and not _outlined(view, cx, cy, side.art):
        return None
    left, top, right, bottom = side.digits
    labors = {labor: view.number(x + left, y + top, x + right, y + bottom) for labor, y in stack if labor}
    tints = {labor: _tint(view, x, y, side.icon / BOX.icon) for labor, y in stack if labor}
    busy = ""
    if side is BOX:                                 # 手册里不挂牌子，圆钮又人人都有，不说明什么
        plain = bool(stack) and abs(_feet(side, stack)[0] - low) < 6
        tag = "" if plain else _tag(view, cx, low)
        # 标签停在挂着牌子的高度，字却没认出来的，也不能说闲着
        busy = tag or ("派驻中" if _minus(view, cx + MINUS[0], cy + MINUS[1]) else "" if tag == "" and (plain or not stack) else UNSURE)
    species, special = _pet(view, cx, cy, side.art, stack[0][1] - 14 if stack else 9999) or (None, False)
    return Worker(species, special, labors, busy, (round(cx / 1920, 4), round(cy / 1080, 4)), tints)


def _full(view):
    """手册右上角的「32/32」：(几只, 几个名额)，看不清两样都是 None。中间那一撇常认成 1，两边都是两位数的，「32132」也认得出。"""
    found = re.search(r"(\d+)/(\d+)", text := view.ask(1655, 272, 1728, 298)) or re.search(r"(?<!\d)(\d\d)1(\d\d)$", text)
    return (int(found[1]), int(found[2])) if found and int(found[1]) <= int(found[2]) else (None, None)


def read_workers(frame, ocr, icons=None):
    view = _open(frame, ocr, icons, LABOR)
    if view is None:
        return None
    return Crew(*_full(view), _cells(view, HAND), view.ask(95, 1002, 420, 1042), _cells(view, BOX))


# ---- 建筑管理 ----

@dataclass(frozen=True)
class Tile:
    number: int | None      # 列表里第几座；画面上没写就是 None，不数
    at: tuple               # 点哪里打开，0–1
    kinds: tuple            # 可能是哪几种建筑（编号）；认不出是空的
    state: str | None
    locked: bool | None     # 有小锁：精确派驻
    someone: bool | None    # 有没有奇波在
    species: int | None
    whole: bool             # 整格露出来了；只露一截的，拖上来再看
    place: int = 0          # 这一屏的第几格，从 0 数起，一行四格


LEFT, STEP, FLOOR = 173.5, (347, 307), .905             # 草地底座左上角的 x、格子间距、缩放


def _floors(view):
    """露全了的底座：{左上角的 y: 有底座的列}。"""
    rows = {}
    for c in range(4):
        score = _slide(view, LEFT + c * STEP[0], 150, 1000, FLOOR, 104, 84, view.icons.marks("草地"))[:, 0]
        while score.max() >= .8:
            i = int(score.argmax())
            y = 150 + i * FLOOR
            rows.setdefault(next((key for key in rows if abs(key - y) < 5), y), set()).add(c)
            score[max(0, i - 120):i + 121] = -1
    return dict(sorted(rows.items()))


def _ring(view, x, y):
    """左上角有没有产物气泡：一圈橙色。有气泡时，「NO.几 名字」被它盖住。"""
    cx, cy = round(x + 77.5), round(y - 34.5)
    dots = [view.image[cy + b, cx + a] for a, b in ((0, -36), (0, 36), (-36, 0), (36, 0)) if cy + b >= 0]
    return sum(int(dot[0]) < 160 and int(dot[1]) > 150 and int(dot[2]) > 225 for dot in dots) >= 3


def _shop(view, x, y):
    """这块地上是哪座建筑。"""
    score = _there(view, "建筑", x + 130, y + 62.5, 2.09, 56, 56)
    first = score.argmax()
    sure = score[first] >= SHOP_SURE and score[first] - np.delete(score, first).max(initial=0) >= SHOP_LEAD
    return view.icons.buildings[first][0] if sure else ()


def _bare(view, x, y):
    """奇波站的那块地方是不是只有草。"""
    left, top, size = 190, 14, 46
    art = view.icons.grass[round(top / FLOOR):round((top + size) / FLOOR), round(left / FLOOR):round((left + size) / FLOOR)]
    art = cv2.resize(art, (size, size), interpolation=cv2.INTER_LINEAR).astype(np.int16)
    seen = view.image[round(y + top):round(y + top) + size, round(x + left):round(x + left) + size].astype(np.int16)
    return seen.shape[:2] == (size, size) and _share(seen, art[..., :3], art[..., 3] > 250) > .75


def read_buildings(frame, ocr, icons=None):
    """建筑管理那一屏看得到的几座，从左到右、从上到下。"""
    view = _open(frame, ocr, icons, LIST)
    if view is None:
        return None
    floors, found = _floors(view), []
    rows = [(y, columns, y <= 712) for y, columns in floors.items() if y > 180]        # 再往上，奇波的头就被切掉了
    if rows and rows[-1][0] + STEP[1] <= 866:           # 下面那行只露出牌子
        rows.append((rows[-1][0] + STEP[1], set(range(4)), False))
    for r, (y, columns, whole) in enumerate(rows):
        for c in sorted(columns):
            x = LEFT + c * STEP[0]
            ring = _ring(view, x, y)
            text = "" if ring or y < 200 else view.ask(x + 36, y - 62, x + 172, y - 8)
            mark = re.search(r"NO\.?(\d{1,2})", text.upper())
            if not whole and not ring and not mark:
                continue
            named = _named(text, view.icons)
            tile = Tile(int(mark[1]) if mark else None, (round((x + 149) / 1920, 4), round((y + (75 if whole else 15)) / 1080, 4)),
                        (named,) if named else (), None, None, None, None, whole)
            if whole:
                state, who = view.ask(x + 118, y + 119, x + 202, y + 148), _pet(view, x + 202, y + 26.5, 2.4, moving=True)
                tile = replace(tile, kinds=tile.kinds or _shop(view, x, y), state=next((s for s in STATES if s in state), None),
                               locked=bool(_there(view, "锁", x + 240.5, y - 3, .8, 30, 36)[0] > .7),
                               someone=True if who else False if _bare(view, x, y) else None, species=who and who[0])
            found.append((r, c, tile))
    # 牌子上写着「NO.10」的，能推出整屏每一格是第几座；写的和格子对不上就都不算
    starts = {tile.number - 1 - c - 4 * r for r, c, tile in found if tile.number}
    start = starts.pop() if len(starts) == 1 else -1
    return tuple(replace(tile, place=4 * r + c, number=start + 4 * r + c + 1 if start >= 0 and start % 4 == 0 else None) for r, c, tile in found)


# ---- 建筑详情 ----

@dataclass(frozen=True)
class Station:
    kind: int | None        # 建筑编号
    wild: tuple             # 增效设施：((名字, 建了几座, 一共几座), ...)
    percent: int | None     # 「采集效率提升23%」
    mode: str | None        # 自由派驻、精确派驻、预计自由派驻（还没人）
    someone: bool | None
    species: int | None
    labors: dict            # 标签上写的 工种编号 → 评分。预计自由派驻的，是游戏打算派来的那一只的
    state: str | None       # 底下那句话，比如「奇波正在工作中」
    makes: tuple            # 清单里露出来的几样：((东西, 大量产出), ...)
    exp: int | None         # 每小时经验


def read_building(frame, ocr, icons=None):
    view = _open(frame, ocr, icons, DETAIL)
    if view is None:
        return None
    wild = []
    for y in range(301, 301 + 6 * 32, 32):
        row = re.fullmatch(r"([^\d/]+)(\d{1,2})/(\d{1,2})", view.ask(74, y - 14, 266, y + 14))
        if row is None:
            break
        wild.append((row[1], int(row[2]), int(row[3])))
    makes = []
    for y, x in product((662, 817), (350, 512)):
        text = view.ask(x - 54, y - 28, x + 54, y + 28)
        much = re.search(r"[大中少小微]量产出", text)
        if much and text != much[0]:
            makes.append((text.replace(much[0], ""), much[0]))
    # 建筑、奇波、标签这一整块跟着绿气泡走，每一类详情页摆的地方不一样；找不到气泡就按采集那种看。加工这一类只有标签再偏右 7 个像素。
    # 气泡里的箭头在转，量出来会差一两个像素，所以标签上下多看几个像素
    x, y = _bubble(view) or (394, 295)
    labels = _labels(view, x + 56, y + 20, y + 110, .48) or _labels(view, x + 63, y + 20, y + 110, .48)
    labors = {labor: view.number(x + 80, low - 12, x + 120, low + 13) for labor, low in labels if labor}
    mode = view.ask(x + 26, y + 101, x + 186, y + 129)
    said, percent = view.ask(700, 828, 1160, 866), re.search(r"提升(\d{1,3})%", view.ask(296, 428, 552, 464))
    exp = re.search(r"(\d+)/时", view.ask(500, 912, 592, 945))
    # 预计的也画着奇波（半透明）、写着评分，可那只还没来：光有评分不算有人，要写着「派驻中」，或者认得出是哪一种
    empty = "未派驻" in mode or "预计" in mode or "未派驻" in said
    who = None if empty else _pet(view, x + 101, y + 45.7, 2.4, labels[0][1] - 14 if labels else 9999, moving=True, turn=6)      # 这一块整个转了 6 度
    someone = False if empty else True if who or "派驻中" in mode else None
    return Station(view.kind, tuple(wild), percent and int(percent[1]), next((m for m in MODES if m in mode), None), someone,
                   who and who[0], labors, said or None, tuple(makes), exp and int(exp[1]))


# ---- 走一遍 ----

@dataclass(frozen=True)
class Step:
    act: str                # 看、按键、点、拖
    until: str              # page() 说到了这一屏才算数
    note: str
    key: str = ""
    at: tuple = ()          # 点哪里、从哪里开始拖，0–1
    to: tuple = ()          # 拖到哪里
    read: str = ""          # 到了以后读什么：本文件里的函数名；空的表示只是路过
    number: int = 0         # 点开的是第几座
    part: str = ""          # 拖的、翻的是哪一块。看着没变化就不再拖它


@dataclass
class Seen:
    """这一趟看到的全部。"""
    page: str | None = None
    level: int | None = None
    hub: Hub | None = None
    crews: list = field(default_factory=list)           # read_workers 的结果，按看的先后
    lists: list = field(default_factory=list)           # read_buildings 的结果
    stations: dict = field(default_factory=dict)        # 第几座 → read_building 的结果；点开了没读出来的是 None
    looked: set = field(default_factory=set)            # 看过的几屏
    tried: set = field(default_factory=set)             # 拖了、翻了一次没反应的几块：也许只是那一下没收到，再试一次
    stuck: set = field(default_factory=set)             # 不用再试的：到头的几块，和点不开的那一屏
    ends: set = field(default_factory=set)              # 确实看到头的几块：拖到底了，小屋翻过一圈了
    glance: object = field(default=None, repr=False, compare=False)     # 上一眼看到的，缩小了存着，只拿来看画面停没停
    looks: int = 0                                      # 这一步看了几眼

    def take(self, step, frame, ocr, icons=None):
        """做完一步以后，隔半秒左右看一眼，直到返回 True：那一屏到了、画面停稳了，要读的也已经记下来。看了二十眼还没到就 give_up()。"""
        if frame is None:
            return False
        self.looks += 1
        patient = self.looks < LOOKS
        if patient and step.until in STILL:
            before, self.glance = self.glance, cv2.resize(frame, (480, 270), interpolation=cv2.INTER_AREA).astype(np.int16)
            if before is None or (np.abs(self.glance - before).max(-1) > 12).mean() > STILL[step.until]:
                return False
        if page(frame, ocr, icons) != step.until:
            return False
        found = READERS[step.read](frame, ocr, icons) if step.read else None
        if step.read == "read_level":
            if found is None and patient:
                return False
            self.level = found
        elif step.read and (found is None or found == () or isinstance(found, Crew) and found.used and not any(map(any, found.hub))):
            return False                        # 标题出来了，里面的东西还没出来
        elif step.read == "read_hub":
            self.hub = found
        elif step.read == "read_building":
            self.stations[step.number] = found
        elif step.read:
            screens, turned = self.crews if step.read == "read_workers" else self.lists, step.part == "翻页"
            if screens is self.crews:
                found = self._same_box(step, found)
            if step.part and screens:
                if found.box == screens[-1].box if turned else _still(screens[-1], found):
                    if step.part in self.tried:
                        self.stuck.add(step.part)
                        if not turned:                                  # 翻页点了两次没反应，不能算看完了
                            self.ends.add(step.part)
                    self.tried.add(step.part)
                else:
                    self.tried.discard(step.part)
                    if turned and found.box == screens[0].box:          # 翻回第一间，一圈看完了
                        self.stuck.add(step.part)
                        self.ends.add(step.part)
            screens.append(found)
        self.page, self.glance, self.looks = step.until, None, 0
        self.looked.add(step.until)
        return True

    def _same_box(self, step, found):
        """左边是哪间小屋。名字不一定每次认得一样，也可能认不出：没翻页就还是刚才那间，翻了页再按名字和里面的奇波找。"""
        if self.crews and step.part not in ("", "翻页"):
            return replace(found, box=self.crews[-1].box)
        known = [c.box for c in self.crews if found.box and c.box == found.box or _agree(c.pets, found.pets)]
        return replace(found, box=known[0] if known else found.box or f"没认出名字，第 {len(self.crews) + 1} 眼")

    def give_up(self, step, frame, ocr, icons=None):
        """等了很久也没到该到的那一屏：点不开的建筑、进不去的那一屏、拖不动的那一块以后不再试，按现在真正停在哪一屏接着排。

        打开家园中枢、按 Esc 退回这两种绕不过去，还会排出来；同一步连着两次没到，就该停下来告诉用户。
        点开一座建筑、画面却认不出来，多半是没有样本的那种详情页，当作已经在里面，下一步按 Esc 退回列表。
        """
        self.page, self.glance, self.looks = page(frame, ocr, icons) or (DETAIL if step.until == DETAIL else None), None, 0
        self.stuck.add(step.part or step.until)
        if step.number:
            self.stations[step.number] = None


READERS = {"read_level": read_level, "read_hub": read_hub, "read_workers": read_workers, "read_buildings": read_buildings,
           "read_building": read_building}
PATHS = {HOME: (HOME,), HUB: (HOME, HUB), LABOR: (HOME, HUB, LABOR), LIST: (HOME, HUB, LIST), DETAIL: (HOME, HUB, LIST, DETAIL)}
INTO = {HUB: dict(act="按键", key="g", note="打开家园中枢", read="read_hub"),
        LABOR: dict(act="点", at=(.933, .895), note="点右下角的奇波管理", read="read_workers"),
        LIST: dict(act="点", at=(.12, .67), note="点左边的建筑管理", read="read_buildings")}
BOX_ROWS, BOXES = 8, 20     # 一间小屋 30 格，每行 4 格；仓库一共 20 间
# 从哪拖到哪：起止都在两列中间的空隙里，免得拖起一只奇波。每次的距离不超过「能露全的高度减一行」，再留一成多的余地，
# 这样不管停在什么高度、画面比手多走一点，前后两屏都至少有一整行重合，接得上
DRAG = {"手册": dict(at=(.748, .76), to=(.748, .495)), "小屋": dict(at=(.093, .8), to=(.093, .39)), "建筑": dict(at=(.258, .75), to=(.258, .57))}
# 连着两眼，变了的地方不到这么多才算停稳。中枢和列表里的小动画自己会动（真图上最多 4% 和 2.4%），手册慢慢滑 1 像素是 1.7%，列表是 4.5%
STILL = {HUB: .1, LABOR: .01, LIST: .035, DETAIL: .1}
TOP = .2996                 # 建筑列表停在最上面时，第一行的格子在多高
LOOKS = 8                   # 看了这么多眼还在动，就是那一屏自己的动画，不再等它停


def _agree(old, new):
    """两段格子是不是同一段。有一格对不上是 False；都对得上、而且至少有一只认得出是同一种是 True；全是空位或看不清是 None。"""
    proof = None
    for a, b in ((a, b) for row, other in zip(old, new) for a, b in zip(row, other)):
        if a is None or b is None:
            if a is not b:
                return False
            continue
        if None not in (a.species, b.species) and a.species != b.species or any(
                None not in (score, b.labors[k]) and score != b.labors[k] for k, score in a.labors.items() if k in b.labors):
            return False
        if a.species is not None and a.species == b.species:
            proof = True
    return proof


def _join(screens):
    """把几屏格子接起来。后一屏要和前面读到的有重合的行；重看过的不会算两遍。返回 (所有的行, 有没有断开)。"""
    rows, broken = [], False
    for screen in filter(None, screens):
        match = [_agree(rows[i:], screen) for i in range(len(rows))]
        start = next((match.index(sure) for sure in (True, None) if sure in match), len(rows))
        broken |= 0 < start == len(rows)
        for i, row in enumerate(screen, start):
            if i < len(rows):               # 两屏都有的行，取看得清楚的那一格
                rows[i] = tuple(max(a, b, key=_clear) for a, b in zip(rows[i], row))
            else:
                rows.append(row)
    return rows, broken


def _clear(cell):
    return cell is not None and (cell.species is not None) + sum(score is not None for score in cell.labors.values())


def _still(old, new):
    """拖动前后一样，说明没拖动，或者到头了。"""
    if isinstance(old, Crew):
        sides = (old.hub, new.hub), (old.pets, new.pets)
        return old.box == new.box and all(len(a) == len(b) and (_agree(a, b) or not any(map(any, (*a, *b)))) for a, b in sides)
    return len(old) == len(new) and all(a.kinds == b.kinds and abs(a.at[1] - b.at[1]) < .002 for a, b in zip(old, new))


def _fits(pairs):
    """(以前看到的, 这一屏的) 是不是同几座：建筑没有对不上的，换了奇波的不到一半。一座都认不出就不算。"""
    same = sum(bool(a.kinds and b.kinds) for a, b in pairs)
    moved = sum(None not in (a.species, b.species) and a.species != b.species for a, b in pairs)
    return same > 2 * moved and all(not a.kinds or not b.kinds or set(a.kinds) == set(b.kinds) for a, b in pairs)


def _numbered(lists):
    """几屏建筑接起来：({第几座: Tile}, 最后一屏的 [(第几座, Tile)], 有没有断开)。

    牌子多半被气泡盖住，看不到写着第几座：第一屏要停在最上面才从 1 数起，后面靠重合的一行对上。
    对不上、或者有两处都像，最后一屏给空的，免得照错的位置去点。
    """
    known, last, broken = {}, [], False
    for screen in lists:
        if all(t.number for t in screen):
            starts = [1]
        elif known:                     # 这一屏的第一格是第几座：一行一行试
            starts = [n for n in range(1, max(known) + 1, 4) if _fits(
                [(known[n + t.place], t) for t in screen if t.whole and n + t.place in known and known[n + t.place].whole])]
        else:
            starts = [1] if abs(screen[0].at[1] - TOP) < .006 else []
        if len(starts) != 1:
            last, broken = [], True
            continue
        last = [(t.number or starts[0] + t.place, t) for t in screen]
        known.update((n, t) for n, t in last if n not in known or t.whole)
    return known, last, broken


def plan_walk(seen, boxes=20, inside=True):
    """还差哪些没看，按顺序列成一步一步；看完了、人也回到家园，就是空的。只说点哪里、按哪个键，这里不动手。

    每次只做第一步，seen.take() 说到了，再调一次：有几座建筑、要拖几次，看过才知道。boxes：小屋最多看几间，0 = 只看中枢里的。
    inside：建筑一座一座点开看；不点开的，只知道是什么、在不在做东西、有没有锁。
    """
    if seen.page is None:
        return (Step("看", HOME, "先让人站在家园里，左上角能看到家园等级", read="read_level"),)
    steps, here, looked = [], seen.page, set(seen.looked)

    def do(act, until, note, read="", **more):
        nonlocal here
        steps.append(Step(act, until, note, read=read if until not in looked or until in (LABOR, LIST, DETAIL) else "", **more))
        looked.add(until)
        here = until

    def go(to):
        while here not in PATHS[to]:
            back = PATHS[here][-2]
            again = "read_buildings" if len(seen.lists) > 1 else ""         # 拖过以后，退回来不一定还停在原处，重看一眼再点下一座
            do("按键", back, f"退回{back}", key="esc", read={HOME: "read_level", HUB: "read_hub", LIST: again}[back])
        for name in PATHS[to][PATHS[to].index(here) + 1:]:
            do(until=name, **INTO[name])

    if HOME not in seen.looked:
        if here == HOME:
            do("看", HOME, "看左上角的家园等级", read="read_level")
        go(HOME)
    if seen.hub is None and HUB not in seen.looked:
        go(HUB)

    rows, _ = _join([crew.hub for crew in seen.crews])
    used = next((crew.used for crew in seen.crews if crew.used is not None), 999)       # 一共几只没读到，就一直拖到底
    names = list(dict.fromkeys(crew.box for crew in seen.crews))
    if not seen.crews:
        if LABOR not in seen.stuck:
            go(LABOR)
    elif sum(cell is not None for row in rows for cell in row) < used and "手册" not in seen.stuck:
        go(LABOR)
        do("拖", LABOR, "右边手册往上拖两行，看后面的", "read_workers", part="手册", **DRAG["手册"])
    elif boxes:
        box = seen.crews[-1].box
        if len(_join([crew.pets for crew in seen.crews if crew.box == box])[0]) < BOX_ROWS and "小屋" + box not in seen.stuck:
            go(LABOR)
            do("拖", LABOR, "左边这间小屋往上拖三行，看后面的", "read_workers", part="小屋" + box, **DRAG["小屋"])
        elif len(names) < boxes and "翻页" not in seen.stuck:
            go(LABOR)
            do("点", LABOR, "翻到下一间小屋", "read_workers", at=(.325, .5), part="翻页")

    _, last, _ = _numbered(seen.lists)
    if not seen.lists and LIST not in seen.stuck:
        go(LIST)
    for number, tile in last:
        if inside and tile.whole and number not in seen.stations:
            go(LIST)
            do("点", DETAIL, f"点开第 {number} 座", "read_building", at=tile.at, number=number)
    if last and (last[-1][0] % 4 == 0 or not last[-1][1].whole) and "建筑" not in seen.stuck:       # 最后一行是满的，下面就可能还有
        go(LIST)
        do("拖", LIST, "往上拖大半行，看后面的建筑", "read_buildings", part="建筑", **DRAG["建筑"])
    go(HOME)
    return tuple(steps)


# ---- 拼成现状 ----

def seats(raw):
    """仓库的第几间第几格是哪一种、挂着什么牌子：{(第几间, 第几格): (物种或 None, 牌子)}。名单一行四只，次序就是仓库里格子的次序
    （主号 2026-12-23 比过，20 间 487 格，认出来的一只不差）。没挂牌子的就是闲着。以前存的、数目对不上的没有这一份，是空的。"""
    return {(box, slot): (species, busy) for box, slot, species, busy in raw.get("seats", ())}


def _same_house(b, rows, told):
    """仓库清单上这一间每一格是谁：{(第几行, 第几只): (物种, 是不是单独画的外观)}；told 是 {第几格: 同样的一对}，没看过这一间是 None。

    两边都认出来的有一格不一样，或者一边有、一边是空的，就是看过仓库以后挪过，整间都不信。对得上的还没有要补的多，也不信。
    """
    pairs = {(r, c): (one, (told or {}).get((r - 1) * BOX.columns + c)) for r, row in enumerate(rows, 1) for c, one in enumerate(row, 1)}
    both = [(one.species, box[0]) for one, box in pairs.values() if one and box]
    if any((one is None) != (box is None) for one, box in pairs.values()) or any(None not in (a, b) and a != b for a, b in both):
        return {}
    same, gaps = sum(a is not None and a == b for a, b in both), sum(a is None and b is not None for a, b in both)
    return {at: box for at, (_, box) in pairs.items() if box and box[0] is not None} if same >= max(1, gaps) else {}


def _people(rows, place, data, bad, told=None):
    """认全了的奇波，写成现状里的样子。没认全的记到 bad 里：原因 → 在哪。told 是仓库清单上这一间每一格是谁，没认出种类的照它补。"""
    found = []
    for r, row in enumerate(rows, 1):
        for c, one in enumerate(row, 1):
            if one is None or one.busy == "派驻中":         # 正在中枢里，手册那边已经有它
                continue
            where, box = place(r, c), (told or {}).get((r, c))
            lent = one.species is None and box is not None
            species, special = box if lent else (one.species, one.special)
            kind = data.species.get(species)
            if kind is None:
                bad["没认出是哪种奇波，没算进去"].append(where)
            elif not one.labors:
                bad["工种标签没看清，没算进去"].append(where)
            # 种类只有仓库清单这一份说法的，标签要一个不差才算；两边都说是它的，标签上少一样也照画面算：碎冰兔资料里会两样，有的只挂着一样
            elif set(one.labors) != set(kind.labors) and (lent or box is None or not set(one.labors) < set(kind.labors)):
                bad["标签上的工种和这种奇波会的对不上，可能认错了，没算进去"].append(where)
            elif None in one.labors.values():
                bad["评分看不清，没算进去"].append(where)
            else:
                found.append({"id": where, "species": kind.id, "labors": dict(one.labors), "special": special, "busy": one.busy} | ({"lent": True} if lent else {}))
    return found


def _suits(pet, scores, post, data):
    """这一只的评分对得上、会这个岗位要的工种、体型也收。"""
    return (all(pet["labors"].get(k) == v for k, v in scores.items()) and bool(set(pet["labors"]) & set(post.labors))
            and data.species[pet["species"]].size in post.sizes)


def _worker_of(number, spot, tile, free, post, data, say):
    """这座里干活的是中枢里的哪一只：(那一只, 可能是的几只)。对不上就说一声，那一只是 None。"""
    species = spot.species if spot and spot.species else tile.species
    scores = {k: v for k, v in (spot.labors if spot else {}).items() if v}
    if species is None and not scores:
        say(f"第 {number} 座里有奇波，没认出是哪一只。")
        return None, []
    fits = [p for p in free if species in (None, p["species"]) and _suits(p, scores, post, data)]
    if len({(p["species"], *sorted(p["labors"].items())) for p in fits}) == 1:
        return fits[0], fits                    # 同一种、评分也全一样的，换谁都一样
    say(f"第 {number} 座里的奇波，" + ("和中枢里好几只都对得上，分不清是哪一只。" if fits else "在中枢名单里没有找到。"))
    return None, fits


def merge(seen, data, known=None):
    """读到的拼成 read_home() 要的字典，和还缺什么（一条一句）。读不到的不写，也不编。

    known 是仓库清单：{第几间: {第几格: (物种或 None, 是不是单独画的外观)}}，空着的小屋给空的，没看过、看过太久的不给。名单上没认出种类的拿它补。
    """
    missing = []
    say = missing.append
    raw = {} if seen.level is None else {"level": seen.level}
    if seen.level is None:
        say("家园等级没有读到。")

    # 奇波
    bad = defaultdict(list)
    rows, broken = _join([crew.hub for crew in seen.crews])
    order = {}
    for r, row in enumerate(rows, 1):
        for c, one in enumerate(row, 1):
            if one is not None:
                order[r, c] = f"中枢第 {len(order) + 1} 只"
    hub = _people(rows, lambda r, c: order[r, c], data, bad)
    used, room = next(((c.used, c.room) for c in reversed(seen.crews) if c.room), (len(order), None))
    pets = list(hub)
    boxes, sitting = dict.fromkeys(crew.box for crew in seen.crews), []
    for b, name in enumerate(boxes, 1):
        inside, cut = _join([crew.pets for crew in seen.crews if crew.box == name])
        if not cut:                     # 接不上的，后面的格子会排错
            sitting += [[b, r * BOX.columns + c + 1, one.species, one.busy] for r, row in enumerate(inside) for c, one in enumerate(row) if one is not None]
        told = (known or {}).get(b)
        pets += _people(inside, lambda r, c, b=b: f"第 {b} 间小屋第 {r} 行第 {c} 只", data, bad, {} if cut else _same_house(b, inside, told))
        broken |= cut
        # 拖到底了行数也会少：底下几行是空的，前后两屏叠着数。真没看到的才说
        below = sum(slot > len(inside) * BOX.columns for slot in told or ())
        if below and len(inside) < BOX_ROWS:
            say(f"第 {b} 间小屋只看到前 {len(inside)} 行，仓库清单上下面还有 {below} 只。")
        elif told is None and len(inside) < BOX_ROWS and "小屋" + name not in seen.ends:
            say(f"第 {b} 间小屋只看到前 {len(inside)} 行，下面的没看。")
    if boxes and len(boxes) < BOXES and "翻页" not in seen.ends:
        say(f"小屋看了 {len(boxes)} 间，别的小屋里的奇波没算进来。")
    lent = [pet["id"] for pet in pets if "lent" in pet]
    if lent:
        say(f"{'、'.join(lent)}在家园里没认出是哪种奇波，种类是照仓库清单补的。")
    if not seen.crews:
        say("有哪些奇波没有读到。")
    elif len(order) != used:
        say(f"中枢里有 {used} 只，" + (f"只读到 {len(order)} 只。" if len(order) < used else f"却读出 {len(order)} 只，可能有重复，先核对再用。"))
    if broken:
        say("拖动前后的两屏接不上，中间可能漏了几只。")
    if sitting and used == sum(busy == "派驻中" for *_, busy in sitting):         # 中枢里有几只，小屋里就该认出几只在中枢里：对得上，没挂牌子的才敢说闲着
        raw["seats"] = sitting
    for why, places in bad.items():
        say(f"{'、'.join(places)}{why}。")
    if seen.hub and len(order) == used and not bad:
        tally = Counter(k for p in hub for k in p["labors"])
        for labor, count in seen.hub.counts.items():
            if count is not None and count != tally[labor]:
                say(f"中枢写着会{data.labors[labor]}的有 {count} 只，名单里数出来 {tally[labor]} 只，可能有一只认错了。")

    # 建筑
    tiles, _, cut = _numbered(seen.lists)
    raw["buildings"], free, lost, wild, either = [], list(hub), cut, set(), []
    half = [n for n in range(1, max(tiles, default=0)) if n not in tiles]          # 拖过头跳过去的
    for number, tile in sorted(tiles.items()):
        spot = seen.stations.get(number)
        if not tile.whole and not spot:
            half.append(number)
            continue
        key = spot.kind if spot and spot.kind else tile.kinds[0] if len(tile.kinds) == 1 else None
        kind = data.buildings.get(key)
        if kind is None:
            lost = True
            maybe = "、".join(data.buildings[k].name for k in tile.kinds if k in data.buildings)
            say(f"第 {number} 座" + (f"可能是{maybe}，要点开才知道是哪一座" if maybe else "没看清是什么建筑") + "，没算进去。")
            continue
        if spot and tile.kinds and key not in tile.kinds:
            say(f"第 {number} 座在列表里看着不像{kind.name}，点开写的是{kind.name}，按点开的算。")
        post, someone = kind.posts[0], spot.someone if spot and spot.someone is not None else tile.someone
        worker, fits = _worker_of(number, spot, tile, free, post, data, say) if someone else (None, [])
        if someone is None:
            say(f"第 {number} 座没看清有没有奇波。")
        if worker:
            free.remove(worker)
        unknown = someone is not False and worker is None
        if unknown and fits:            # 就是这几只里的一只，别的不用跟着当成在忙
            either += [one["id"] for one in fits]
        else:
            lost |= unknown
        # 正在做东西的队列不能换人；没看清在不在做，也先当成不能换
        working = post.role in ("加工", "锻造", "孵化") and tile.state in (None, "工作中")
        if working and tile.state is None:
            say(f"第 {number} 座（{kind.name}）没看清在不在干活，先当成不能换人。")
        blocked = tile.state == "矿镐等级不满足"
        if blocked:
            say(f"第 {number} 座（{kind.name}）写着矿镐等级不满足，派了也不干活，先不动。")
        raw["buildings"].append({"id": f"{kind.name}（第 {number} 座）", "name": kind.id, "pets": worker and worker["id"],
                                 "frozen": unknown or working or blocked})
        for name, have, total in spot.wild if spot else ():
            ids = {b.id for b in data.bonuses
                   if b.source == "野外" and b.name.endswith(name) and any(kind.tags.get(tag) == k for tag, k in b.on)}
            if have == total == len(ids):
                wild |= ids
            elif have:
                say(f"「{name}」建了 {have} 座、一共 {total} 座，看不出是资料里的哪几座，没算进去。")
    if not tiles:
        say("有哪些建筑没有读到。")
    if cut:
        say("建筑列表接不上：打开时不在最上面，或者拖过头了。接不上的没算进去。")
    lost |= bool(half)
    if half:
        say(f"第 {'、'.join(map(str, sorted(half)))} 座没露全，没算进去，要拖上来再看。")
    closed = [n for n in sorted(tiles) if not seen.stations.get(n) and n not in half]
    if closed:
        say(f"第 {'、'.join(map(str, closed))} 座没有点开看，里面的增效设施没算。")

    # 写着「预计自由派驻」的，画的是游戏打算派来的那一只：在别处干活的不会被挑中，它一定闲着。几只都对得上就不知道是哪一只
    idle = set()
    for spot in filter(None, seen.stations.values()):
        if spot.mode == MODES[0] and spot.kind in data.buildings and spot.labors and all(spot.labors.values()):
            fits = [pet["id"] for pet in free if _suits(pet, spot.labors, data.buildings[spot.kind].posts[0], data)]
            idle |= set(fits) if len(fits) == 1 else set()

    # 中枢里没对上建筑的：可能在没读的地方干活，不能当成闲着，也要给它们留着名额
    seen_kinds = {b["name"] for b in raw["buildings"]}
    unread = [k for k in data.buildings.values() if k.kind in ("耕作", "牧场") and k.id not in seen_kinds]
    outside = {labor for k in unread for post in k.posts for labor in post.labors}
    for pet in free:
        if not pet["busy"] and pet["id"] not in idle and (lost or pet["id"] in either or outside & set(pet["labors"])):
            pet["busy"] = ELSEWHERE
    room = data.levels[seen.level - 1][0] if room is None and seen.level and seen.level <= len(data.levels) else room
    if room is not None:
        raw["workers"] = max(0, room - (used - sum(not p["busy"] for p in hub)))
        if raw["workers"] < room:
            say(f"中枢 {room} 个名额里，有 {room - raw['workers']} 个被没对上地方的奇波占着，排的时候只用剩下的 {raw['workers']} 个。")
    if unread:
        say(f"{'、'.join(k.name for k in unread)}还不会读，在那里干活的奇波先不动。")
    making = dict.fromkeys(data.buildings[k].name for k in seen_kinds if data.buildings[k].recipes)
    if making:
        say(f"{'、'.join(making)}在做什么没有读，按不取整的用时估。")
    say("点亮了哪些心得没有读，估出来的产量会偏低。")
    hungry = [str(n) for n, tile in sorted(tiles.items()) if tile.state == "饱腹值不足"]
    say("每只的饱腹值没有读，都按吃饱算" + (f"；第 {'、'.join(hungry)} 座写着饱腹值不足，实际会少一些" if hungry else "") + "。")
    return raw | {"techs": [], "wild": sorted(wild), "pets": pets}, missing


# ---- 换人清单 ----

@dataclass(frozen=True)
class Swap:
    building: str           # 现状里的建筑编号，带着第几座
    role: str
    out: object             # 换下来的奇波，没有是 None
    into: object            # 换上去的，没有是 None
    fetch: bool             # 换上去的那只还在小屋里，要先叫进中枢
    text: str               # 给用户看的一句话


def swaps(chosen, home):
    """方案里要动的岗位，一条一句，给用户点头用。chosen：assign.plan() 结果里的一种派法。没变的不列。"""
    posts = Counter(post.building.id for post in home.posts)

    def who(pet, post):
        labor = max((k for k in post.labors if k in pet.labors), key=pet.labors.get, default=None)
        return f"{pet.name}（{pet.id}" + (f"，{home.data.labors[labor]} {score_of(post, pet)} 分）" if labor else "）")
    found = []
    for change in chosen.changes:
        post, out, into = change.post, change.before, change.after
        place = post.building.id + (f"的{post.role}" if posts[post.building.id] > 1 else "")
        what = (f"换下{who(out, post)}，换上{who(into, post)}" if out and into
                else f"现在没人，派{who(into, post)}" if into else f"撤下{who(out, post)}，先空着")
        fetch = bool(into and post.seat and not into.id.startswith("中枢"))
        found.append(Swap(post.building.id, post.role, out, into, fetch, f"{place}：{what}。{change.why.split('；原来')[0].rstrip('。')}。"))
    return tuple(found)


def leavers(chosen, home, seen):
    """中枢放不下时，要先撤下来的几只：换下来的先走，再是闲着的，评分低的在前。没对上在哪干活的不动。"""
    crew = next((crew for crew in reversed(seen.crews) if crew.room), None)
    if crew is None:
        return ()
    replaced, staying = {c.before.id for c in chosen.changes if c.before}, set(chosen.layout.values())
    spare = [p for p in home.pets.values() if p.id.startswith("中枢") and not p.busy and p.id not in staying]
    spare.sort(key=lambda p: (p.id not in replaced, max(p.labors.values(), default=0)))
    return tuple(spare[:max(0, crew.used + sum(row.fetch for row in swaps(chosen, home)) - crew.room)])
