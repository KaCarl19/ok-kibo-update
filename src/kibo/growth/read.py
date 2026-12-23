"""从整屏图里读出现状：角色等级、临阶、技能、装备、灵子，背包里每种材料有多少，编队里有谁。只看画面，不产生键鼠输入。

认字(图) 由调用的人传进来，返回一串带 name、x、y、width、height 的框，软件里现成的 read_text 就是这样；这里不加载识别引擎。
看不清的填 None，原因写在 why 里，不猜：数读错了比读不出更糟。每个数至少两种放大倍数读得一样才算，能和资料对上的再对一遍。
位置都按 1920×1080 写，是拿真实截图量的。判据、核对结果、还缺哪些画面，见 docs/spec/growth.md「读画面」。
"""
from __future__ import annotations

import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from src.kibo.battle.roster import SKILLS
from src.kibo.petbox import data as petbox

from .data import GOLD, ROOT, NoData, Unknown, open_data

FILE, SCHEMA = "growth_icons.npz", 1            # 由 tools/build_item_icons.py 生成，也在随软件带的数据包里
SCALES = 2, 3, 4                                # 认字前放大几倍
ROMAN = "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"
STATS = "生命", "攻击", "防御", "破韧值", "暴击率", "超限强度"
HOST = "星临者"                                  # 主角：画面上写的是玩家起的名字；一开始没有属性，后来会有
UNLISTED = "名字不在角色名单里，要自己选是谁（主角写的是你起的名字）"

# ---- 角色页 ----
TABS, TAB_Y = {"详情": 160, "星赐": 317, "装备": 474, "定弦": 632, "资料": 789}, 1033
HEAD_X, HEAD_GAP, HEAD_TOP = 82, 97.6, 152      # 没翻过的时候，第一个头像的圆心在这个高度
NAME, JOB, LEVEL, EXP, RANK = (1420, 243, 1706, 299), (1508, 300, 1640, 326), (1430, 349, 1482, 374), (1560, 350, 1722, 374), (1364, 404, 1470, 442)
STAT_NAMES, STAT_VALUES, STAT_Y = (1396, 480, 1490, 686), (1630, 480, 1768, 686), [495 + 34.7 * i for i in range(6)]
SKILL_ROW, SKILL_X = (1350, 798, 1780, 826), [1392 + 86 * i for i in range(4)]
KIBO, ELEMENT = (146, 916, 372, 950), (1387, 367)
NOW, NUMERAL, BUTTON = (1350, 102, 1416, 130), (1310, 128, 1456, 206), (1616, 916, 1872, 966)
NODES, NODE_SIZE = ((1109, 440), (1238, 586), (1385, 399), (1520, 671), (1635, 486)), 117       # 五个星赐的圆心、切多大一块
SOUL, SOUL_TOP = (1430, 314, 1477, 354), (1462, 338, 1504, 362)
SLOTS = (1369, 636), (1463, 668), (1554, 636), (1646, 668), (1737, 636)
# ---- 背包 ----
TITLE = (80, 26, 160, 68)
KINDS, KIND_X, KIND_Y = ("道具", "料理", "装备", "灵子", "奇波蛋", "任务道具"), 185, [251 + 100 * i for i in range(6)]
BAG_TABS, BAG_TAB_Y = (525, 702, 878, 1053), 190
COLUMNS, ROW_GAP, CELL_TOP = [313 + 119.25 * i for i in range(9)], 133, 297
LIST = 231, 932                                 # 格子只在这两个高度之间露出来
BARS = (182, 172, 150), (141, 212, 42), (255, 180, 61), (255, 100, 152), (47, 187, 255)         # 品质线：白绿蓝紫金
PANEL_NAME, PANEL_COUNT = (1384, 360, 1784, 398), (1370, 216, 1490, 243)
# ---- 编队 ----
PLACES = (0, 750), (750, 1290), (1290, 1920)    # 三个站位各占哪一段

# 颜色按比例比（最亮的那一路算 1），画面整体亮一点暗一点不影响
RINGS = np.array([(58, 188, 244), (240, 106, 160)]) / ((244,), (240,))          # 头像外圈：金、紫
ELEMENTS = {"无": (228, 209, 165), "火": (123, 121, 255), "风": (84, 166, 255), "地": (107, 150, 214), "木": (99, 223, 173),
            "冰": (214, 219, 115), "水": (255, 195, 117), "雷": (255, 154, 132), "光": (82, 207, 228), "暗": (219, 128, 157)}
ELEMENTS = {name: np.array(colour) / max(colour) for name, colour in ELEMENTS.items()}

CLASH = "图标和右边写的名字对不上", "格子里的数量和右边写的对不上"       # 点开一看不对的，没点开时读到的也不能用

# 图标像不像：颜色平均差多少以内、明暗起伏多一致才算；比最像的多差不到 CLOSE 的也列成候选。
# 真样本上认对的差 1–12、一致 0.85 以上，认不得的差 30 以上、一致不到 0.5
FAR, ALIKE, CLOSE = 20., .7, 5.


@dataclass(frozen=True)
class Icons:
    items: np.ndarray       # 每张 48×48，蓝绿红透明，颜色乘过透明度
    keys: tuple             # 每张图是哪几种道具：同一张图会给好几种用
    info: dict              # 钥匙 → (名字, 品质 0–4, 背包第几个小页签 + 30)
    gears: np.ndarray       # 每张 91×52
    gear_ids: tuple
    coin: np.ndarray        # 尤尼的小图标，20×20


@dataclass(frozen=True)
class Know:
    """认名字、认图标要的资料。缺哪样，靠它的那几项就读不出来，照实说。"""
    data: object = None                 # 养成资料 GrowthData
    kibo: object = petbox.NOTHING       # 奇波名单
    icons: Icons | None = None


def _icons(root):
    folders = sorted((p for p in root.iterdir() if p.name.isdigit()), key=lambda p: -int(p.name)) if root.is_dir() else ()
    for folder in folders:
        try:
            with np.load(folder / FILE, allow_pickle=False) as box:
                note = json.loads(str(box["note"]))
                if note["schema"] == SCHEMA:
                    return Icons(box["items"], tuple(map(tuple, note["keys"])), {key: tuple(row) for key, row in note["info"].items()},
                                 box["gears"], tuple(note["gear_ids"]), box["coin"])
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
            continue        # 没有、坏了、格式不认识：看上一版
    return None


def load(root=None):
    """本机的资料。读函数不给 know 就用它，只读一次。"""
    try:
        data = open_data(root)
    except NoData:
        data = None
    return Know(data, petbox.load(root), _icons(ROOT if root is None else Path(root)))


_local = lru_cache(maxsize=1)(load)


# ---------------------------------------------------------------- 认字

def _open(frame):
    """换成 1920×1080。太小的、不是 16:9 的不看：位置全都对不上。"""
    if getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3:
        return None
    h, w = frame.shape[:2]
    if w < 1280 or abs(w * 9 - h * 16) > 160:
        return None
    frame = np.ascontiguousarray(frame[..., :3])
    return frame if (w, h) == (1920, 1080) else cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_AREA if w > 1920 else cv2.INTER_CUBIC)


def _words(img, ocr, zone, scale=2):
    """切一块放大了认字，从左到右：[(字, 中心 x, 中心 y, 半宽)]，坐标是 1920×1080 的。"""
    x0, y0, x1, y1 = zone
    rows = ocr(cv2.resize(img[y0:y1, x0:x1], None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)) or ()
    found = [(re.sub(r"\s+", "", str(row.name or "")), x0 + (row.x + row.width / 2) / scale, y0 + (row.y + row.height / 2) / scale,
              row.width / 2 / scale) for row in rows]
    return sorted((word for word in found if word[0]), key=lambda word: word[1])


def _text(img, ocr, zone, scale=2):
    return "".join(word[0] for word in _words(img, ocr, zone, scale))


def _twice(img, ocr, zone, pattern, scales=SCALES, fits=None):
    """几种放大倍数各认一遍，写法对、有两遍读得一样才算。识字会漏掉一位、把 1 认成 7，但很少两遍错得一样。"""
    seen = []
    for scale in scales:
        text = _text(img, ocr, zone, scale)
        found = re.fullmatch(pattern, text)
        if found and (fits is None or fits(text)):
            if found.groups() in seen:
                return found.groups()
            seen.append(found.groups())
    return None


def _several(img, ocr, zone, spots, axis, reach):
    """一块里有好几处字，按位置分开，每处也要有两遍读得一样；没读清的是空的。axis：1 按左右分，2 按上下分。"""
    votes = [Counter() for _ in spots]
    for scale in SCALES:
        if all(max(vote.values(), default=0) > 1 for vote in votes):
            break
        words = _words(img, ocr, zone, scale)
        for spot, vote in zip(spots, votes):
            if text := "".join(word[0] for word in words if abs(word[axis] - spot) < reach):
                vote[text] += 1
    return [next((text for text, count in vote.items() if count > 1), "") for vote in votes]


def _number(img, ocr, zone, low, high, scales=SCALES):
    found = _twice(img, ocr, zone, r"(\d{1,3})", scales)
    return int(found[0]) if found and low <= int(found[0]) <= high else None


def _shape(part):
    """暗底白字那一条里有几个数字、哪几个是细长的：「100」→ "100"，「745」→ "000"。"""
    grey = part.max(axis=2).astype(np.float32)
    low, high = np.percentile(grey, (50, 99.5))
    if high - low < 60:
        return ""
    _, _, boxes, _ = cv2.connectedComponentsWithStats((grey > (low + high) / 2).astype(np.uint8), connectivity=8)
    tall = sorted((box for box in boxes[1:] if box[3] >= 9), key=lambda box: box[0])
    return "".join("1" if box[2] < .52 * box[3] else "0" for box in tall)


def _amount(img, ocr, zone):
    """暗底白字的数量。除了两遍读得一样，还要和字形对得上：一共几位、哪几位是细长的 1。"""
    x0, y0, x1, y1 = zone
    shape = _shape(img[y0:y1, x0:x1])
    # 单独一个小小的 1，放大两倍时常常认不出，还认成过 7，所以从三倍起
    found = shape and _twice(img, ocr, zone, r"(\d{1,9})", (3, 4, 5), lambda text: re.sub("[^1]", "0", text) == shape)
    return int(found[0]) if found else None


def roman(text):
    """罗马数字 → 几。识字会把 III 认成「ⅢI」这样重着的，说不清是几，不算。"""
    if text in ROMAN:
        return ROMAN.index(text) + 1
    return "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ".find(text) + 1 or None if len(text) == 1 else None


# ---------------------------------------------------------------- 认图

def _circle(img, x, y, r, angles):
    """圆上的点，从 12 点起顺时针。"""
    return img[np.rint(y - r * np.cos(angles)).astype(int).clip(0, 1079), np.rint(x + r * np.sin(angles)).astype(int).clip(0, 1919)].astype(np.int16)


def _disc(img, x, y, r):
    """这里是不是一个属性圆标 → (颜色差多少, 哪种属性)，不是就是 (1, "")。外圈是纯色，中间有白花纹。"""
    ring = _circle(img, x, y, r, np.linspace(0, 2 * np.pi, 36, endpoint=False))
    middle = np.median(ring, axis=0)
    top, least = middle.max(), middle.min()
    far, name = min((float(np.abs(middle / max(top, 1) - colour).max()), name) for name, colour in ELEMENTS.items())
    close, bright = (.04, 200) if name == "无" else (.075, 150)         # 「无」是灰白的，和天空、职业标签的灰底像，卡得紧些
    white = (img[y - r // 2:y + r // 2 + 1, x - r // 2:x + r // 2 + 1].min(axis=2) > least + .45 * (255 - least)).mean()
    good = far < close and top > bright and .08 < white < .9 and (np.abs(ring - middle).max(axis=1) < 34).mean() >= .8
    return (far, name) if good else (1., "")


def _discs(img, x0, x1, y):
    """这一行里的属性圆标，从左到右。"""
    found = []
    for x in range(x0, x1):
        far, name = min(_disc(img, x, y + dy, 9) for dy in (0, -1, 1))
        if name and found and x - found[-1][0] <= 14:       # 还是刚才那个，留最像的一次：蹭到边的时候颜色会混
            found[-1][1:] = min(found[-1][1:], [far, name])
        elif name:
            found.append([x, far, name])
    names = "".join(name for _, _, name in found)
    return names.replace("无", "") or names[:1]         # 「无」不会和别的一起有，多出来的是职业标签


def _only(values, least, gap=45):
    """一排里亮着的是第几个（从 0 数）：要够亮，还要比第二亮的亮出一截。说不准是 None。"""
    order = np.argsort(values)[::-1]
    sure = len(order) and values[order[0]] >= least and (len(order) == 1 or values[order[0]] - values[order[1]] >= gap)
    return int(order[0]) if sure else None


def _fit(tile, patch):
    """图标和一块画面：(颜色平均差多少, 明暗起伏多一致, 画面的反差是图标的几成)。只看图标盖住的地方，后面的底色不管。"""
    solid = tile[..., 3] > 200
    if solid.sum() < 20:
        return 255., 0., 0.
    want = tile[..., :3][solid] * (255. / tile[..., 3:][solid])
    got = patch[solid].astype(np.float32)
    far = np.sort(np.abs(want - got).mean(axis=1))
    far = far[:max(1, int(len(far) * .85))].mean()      # 差得最多的一成半不看：角上可能盖着限时的钟、新到的红点
    want, got = (side.mean(axis=1) - side.mean() for side in (want, got))
    level, both = float(want @ want) or 1., float(want @ got)
    return float(far), both / (level * (float(got @ got) or 1.)) ** .5, both / level


def _nearest(tiles, img, x, y, wide, tall, size):
    """最像的几张图，从像到不像：[(颜色差, 第几张)]。一张都不像是空的。"""
    patch = _block(img, x, y, wide, tall, size)
    order = sorted((_fit(tile, patch)[0], i) for i, tile in enumerate(tiles))[:6]
    near = [_block(img, x + dx, y + dy, wide, tall, size) for dx, dy in NEAR]       # 位置可能差一个像素
    found = sorted((min((_fit(tiles[i], patch) for patch in near), key=lambda fit: fit[0]), i) for _, i in order)
    return [(fit[0], i) for fit, i in found if fit[0] < FAR and fit[1] > ALIKE and fit[0] < found[0][0][0] + CLOSE]


def _block(img, x, y, wide, tall, size):
    """以 (x, y) 为中心切一块，缩成 size。"""
    x0, y0 = round(x - wide / 2), round(y - tall / 2)
    return cv2.resize(img[y0:y0 + tall, x0:x0 + wide], size, interpolation=cv2.INTER_AREA)


NEAR = [(dx, dy) for dy in (0, -1, 1) for dx in (0, -1, 1)]


# ---------------------------------------------------------------- 角色页

_LOWER_LEFT = np.radians(np.arange(152, 290, 3))        # 头像外圈只看左下这一段：别处有等级、红点、属性盖着


def _heads(img):
    """左边那列头像的圆心高度（0–1），和亮着的是第几个。外圈金色或紫色；选中的那个外面多一圈白。

    头像一个挨一个，间隔不变，所以整列一起找：背景里偶尔有一处颜色像，凑不成一列。
    列是从最上面排起的，第一个都没认出来，数出来的第几个就靠不住，当没看清。
    """
    rows = np.arange(112, 972)[:, None]
    rings = np.stack([_circle(img, HEAD_X, rows, r, _LOWER_LEFT) for r in (34, 34.5, 35, 35.5, 36)])
    top = rings.max(axis=3, keepdims=True)
    like = np.min([np.abs(rings / np.maximum(top, 1) - colour).max(axis=3) for colour in RINGS], axis=0) < .12
    edge = (like & (top[..., 0] > 150)).any(axis=0).mean(axis=1)
    white = (_circle(img, HEAD_X, rows, 42.5, _LOWER_LEFT).min(axis=2) > 205).mean(axis=1)
    score = np.where(white > .75, white, edge)
    lines = [np.rint(np.arange(start, len(rows) - 1, HEAD_GAP)).astype(int) for start in range(98)]
    total = np.array([(score[line] * (score[line] > .45)).sum() for line in lines])
    best = np.nonzero(total > total.max() - .3)[0]
    line = lines[int(np.median(best[np.abs(best - total.argmax()) < 5]))]
    peak = lambda values: [float(values[max(0, i - 2):i + 3].max()) for i in line]
    seen, count = [value > .45 for value in peak(score)], 0
    while count < len(seen) and (seen[count] or count and any(seen[count + 1:count + 2])):      # 中间漏认一个不要紧
        count += 1
    lit = _only(peak(white)[:count], .75, .15)
    return [round(float(rows[i, 0]) / 1080, 4) for i in line[:count]], None if lit is None else lit + 1


def _tab(img, ocr):
    """底下亮着哪个页签。亮着的是一整块白；弹窗盖住时会变暗，就当不是这一页。"""
    lit = _only([np.median(img[TAB_Y - 11:TAB_Y + 12, np.r_[x - 78:x - 56, x + 54:x + 76]].min(axis=2)) for x in TABS.values()], 200)
    if lit is None:
        return None
    name, x = list(TABS.items())[lit]
    return name if name in _text(img, ocr, (x - 70, 1016, x + 76, 1050)) else None


def _hero_page(frame, ocr, tab, *keys):
    """角色页几个页签共用的开头 → (画面, 结果)。不是这一页时画面是 None，tab 是角色页现在停在哪个页签。"""
    img = _open(frame)
    out = {"page": None, "tab": None if img is None else _tab(img, ocr), "heads": [], "slot": None, **dict.fromkeys(keys), "why": {}}
    if out["tab"] != tab:
        out["why"]["page"] = f"画面不是角色页的「{tab}」"
        return None, out
    out["page"], (out["heads"], out["slot"]) = tab, _heads(img)
    if out["slot"] is None:
        out["why"]["heads"] = "左边亮着的是哪个头像没看清"
    return img, out


def _hero(know, name):
    """角色名 → 编号。只认一模一样的；重名、名单里没有，都是 None。"""
    try:
        return None if know.data is None or name.isdigit() else know.data.find("hero", name)
    except Unknown:
        return None


def _kibo(know, name, level):
    """奇波名 → {"id", "name", "prefix", "level"}，prefix 是名字前面的「异色」「星彩」。改过名、重名的认不出，是 None。"""
    same = know.kibo.named(name)
    kind = len(same) == 1 and know.kibo.species(same[0]).name
    return {"id": same[0], "name": kind, "prefix": name.removesuffix(kind) if name.endswith(kind) else "", "level": level} if kind else None


def _skill_levels(ranks, rank, lit):
    """到了第 rank 阶、这一阶亮着这几个位置（从 0 数）时，四个技能各几级。技能等级只由星赐加。"""
    levels = [1] * len(SKILLS)
    for number, step in enumerate(ranks[:rank], 1):
        for i, rune in enumerate(step["runes"]):
            if number < rank or i in lit:
                for skill, plus in rune["skill"]:
                    levels[skill] += plus
    return levels


def read_hero(frame, ocr, know=None):
    """角色页「详情」：是谁、几级、第几阶、六项数值、四个技能几级、带着哪只奇波。"""
    know = know or _local()
    img, out = _hero_page(frame, ocr, "详情", "hero", "name", "job", "level", "exp", "rank", "stats", "skills", "kibo")
    if img is None:
        return out
    why = out["why"]
    ranks = None
    if name := _twice(img, ocr, NAME, r"(.+)"):
        out["hero"], host = _hero(know, name[0]), _hero(know, HOST)
        if _disc(img, *ELEMENT, 16)[1] == "无":         # 名字像别人、属性却是主角的，说不准
            out["hero"] = host if out["hero"] in (None, host) else None
    if out["hero"]:
        out["name"], ranks = know.data.row("hero", out["hero"])["name"], know.data.row("hero", out["hero"])["ranks"]
    elif know.data is None:
        why["name"] = "本机没有养成资料，认不出是谁"
    else:
        why["name"] = UNLISTED if name else "名字没读清"
    if job := _twice(img, ocr, JOB, r"(爆发|猛攻|破坏|增幅|赋予)"):
        out["job"] = job[0]

    table = know.data.part("levels").get("hero", {}).get("exp", ()) if know.data else ()
    level, exp = _number(img, ocr, LEVEL, 1, len(table) or 100), _twice(img, ocr, EXP, r"(\d+)/(\d+)")
    if exp and table:       # 每一级的经验上限都不一样，正好拿来核对等级
        fits = [n for n, top in enumerate(table, 1) if top == int(exp[1])]
        level = level or (fits[0] if len(fits) == 1 else None)
        if level not in fits or int(exp[0]) >= int(exp[1]):
            why["level"], level, exp = "等级和经验上限对不上，两样都没采用", None, None
    out["level"], out["exp"] = level, int(exp[0]) if exp else 0 if level and level == len(table) else None
    if level is None:
        why.setdefault("level", "等级没读清")
    elif out["exp"] is None:
        why["exp"] = "经验没读清"

    if rank := _twice(img, ocr, RANK, r"([IVXⅠ-Ⅻ]+)临阶度"):
        out["rank"] = roman(rank[0])
    if out["rank"] in (None, 2, 3):
        out["rank"], why["rank"] = None, "临阶度没读清（II 和 III 识字分不清），第几阶以「星赐」那页为准"
    names, values = (_several(img, ocr, zone, STAT_Y, 2, 12) for zone in (STAT_NAMES, STAT_VALUES))
    out["stats"] = {name: float(value[:-1]) if value.endswith("%") else int(value) for name, value in zip(names, values)
                    if name in STATS and re.fullmatch(r"\d+|\d+(\.\d+)?%", value)}
    if lost := [name for name in STATS if name not in out["stats"]]:
        why["stats"] = f"{'、'.join(lost)}没读清"
    out["skills"] = {}
    for i, (name, text) in enumerate(zip(SKILLS, _several(img, ocr, SKILL_ROW, SKILL_X, 1, 30))):
        if found := re.fullmatch(r"[Ll][Vv]\.?(\d{1,2})", text):
            out["skills"][name] = int(found[1])
        elif text.lower() == "max" and ranks:       # 写 Max 就是到顶了，顶是几级看资料
            out["skills"][name] = _skill_levels(ranks, len(ranks), range(9))[i]
    if lost := [name for name in SKILLS if name not in out["skills"]]:
        why["skills"] = f"{'、'.join(lost)}的等级没读清"
    if kibo := _twice(img, ocr, KIBO, r"(\d{1,3})[/／\\|]?(\D.*)"):
        out["kibo"] = _kibo(know, kibo[1], int(kibo[0])) if 1 <= int(kibo[0]) <= 100 else None
    if out["kibo"] is None:
        why["kibo"] = "没看到带着的奇波，或者它改过名、重名，认不准"
    return out


def _runes(know, step):
    return [know.data.name(rune["item"]) for rune in step["runes"]]


def _lit(img, icons, spot, key):
    """这个位置的星赐是不是原色亮着。认不准是 None。"""
    tile = next((icons.items[i] for i, keys in enumerate(icons.keys) if key in keys), None) if icons else None
    if tile is None:
        return None
    far, alike, strong = min(_fit(tile, _block(img, spot[0] + dx, spot[1] + dy, NODE_SIZE, NODE_SIZE, (48, 48))) for dx, dy in NEAR)
    return True if far < FAR and alike > ALIKE and strong > .8 else None        # 淡下去的反差小


def read_hero_rank(frame, ocr, know=None):
    """角色页「星赐」：现在第几阶，五个位置亮了没有（True 亮、False 没亮、None 看不出）。"""
    know = know or _local()
    img, out = _hero_page(frame, ocr, "星赐", "rank", "lit")
    if img is None:
        return out
    why = out["why"]
    if "当前" not in _text(img, ocr, NOW):
        why["rank"] = "现在看的是别的阶，点回写着「当前」的那一阶再读"
        return out
    if know.data is None:
        why["rank"] = "本机没有养成资料，定不出是第几阶"
        return out
    # 五个星赐的名字合起来就能定出是第几阶，比认罗马数字可靠：识字分不清 II 和 III
    known = {name for hero in know.data.part("heroes").values() for step in hero["ranks"] for name in _runes(know, step)}
    names = [_text(img, ocr, (x - 98, y + 74, x + 99, y + 108)) for x, y in NODES]
    names = [name if name in known else None for name in names]
    fits = {number: step for hero in know.data.part("heroes").values() for number, step in enumerate(hero["ranks"], 1)
            if any(names) and all(name in (None, want) for name, want in zip(names, _runes(know, step), strict=False))}
    said = _twice(img, ocr, NUMERAL, r"([IVXⅠ-Ⅻ]+)", (1, 2, 3))
    said = said and roman(said[0])
    if len(fits) != 1:
        why["rank"] = "星赐的名字没读全，定不出是第几阶"
        return out
    (rank, step), = fits.items()
    if said and said != rank:
        why["rank"] = "上面写的阶数和下面的星赐对不上，没采用"
        return out
    out["rank"], lit = rank, []
    for spot, rune in zip(NODES, step["runes"]):
        x, y = spot
        sign = _text(img, ocr, (x + 8, y - 68, x + 108, y - 28))
        lit.append("已赐予" in sign if "赐予" in sign else _lit(img, know.icons, spot, rune["item"]))
    button = _text(img, ocr, BUTTON)
    if "临阶" in button and False in lit or "赐予" in button and all(lit):
        lit = [None] * len(lit)
        why["lit"] = "按钮上写的和看到的对不上，亮了几个没采用"
    elif None in lit:
        why["lit"] = f"第 {'、'.join(str(i) for i, on in enumerate(lit, 1) if on is None)} 个位置亮没亮看不出来"
    out["lit"] = lit
    return out


def read_hero_gear(frame, ocr, know=None):
    """角色页「装备」：灵子几级，五件装备是哪件、强化到几。"""
    know = know or _local()
    img, out = _hero_page(frame, ocr, "装备", "soul", "gears")
    if img is None:
        return out
    why, icons = out["why"], know.icons
    level, top = _number(img, ocr, SOUL, 1, 100), _number(img, ocr, SOUL_TOP, 1, 100)
    good = level is not None and top is not None and top % 10 == 0 and level <= top
    out["soul"] = {"level": level if good else None}
    why["soul"] = "这一页没写灵子的名字和突破，要点放大镜看" if good else "灵子的等级没读清，或者没带灵子"
    rows, out["gears"], lost = know.data.part("gears") if know.data else {}, [], []
    for n, (x, y) in enumerate(SLOTS, 1):
        piece = dict.fromkeys(("id", "name", "level"))
        like = _nearest(icons.gears, img, x, y, 104, 182, (52, 91)) if icons else ()
        if len(like) == 1:
            piece["id"] = icons.gear_ids[like[0][1]]
            piece["name"] = rows.get(piece["id"], {}).get("name")
        found = _twice(img, ocr, (x - 14, y + 36, x + 33, y + 64), r"[+十](\d{1,2})")
        if found and int(found[0]) <= (len(rows[piece["id"]]["levels"]) if piece["id"] in rows else 15):
            piece["level"] = int(found[0])
        if None in piece.values():
            lost.append(str(n))
        out["gears"].append(piece)
    if lost:
        why["gears"] = f"第 {'、'.join(lost)} 件装备没认全（没装，或者图标、数字看不清）"
    return out


# ---------------------------------------------------------------- 背包

def _cards(img):
    """露全了的格子：[(第几行, 第几列, 中心 x, 中心 y)]，和下面还有没有东西。

    每张卡片左右两条边上没有图案：上面是浅底，接一条品质线，再下面是写数量的暗条。拿暗条的上沿定位，翻到哪都能找到。
    """
    top, low = LIST
    found, sides = [], []
    for col, middle in enumerate(COLUMNS, 1):
        x = round(middle)
        side = np.median(img[top:low, np.r_[x - 50:x - 44, x + 45:x + 51]].mean(axis=2), axis=1)
        sides.append(side)
        for i in range(20, len(side) - 14):
            if side[i] < 95 <= side[i - 1] and side[i - 20:i - 6].mean() > 180 and side[i + 2:i + 14].mean() < 95:
                y = top + i - 37
                if y - 60 >= top - 1 and y + 60 <= low + 1:
                    found.append((col, x, y))
    if not found:
        return [], False
    rows = []
    for y in sorted(y for _, _, y in found):
        if not rows or y - rows[-1] > ROW_GAP / 2:
            rows.append(y)
    cells = sorted((min(range(len(rows)), key=lambda i: abs(rows[i] - y)) + 1, col, x, y) for col, x, y in found)
    under = rows[-1] + ROW_GAP - top            # 再下一行该在的地方：露出一点浅底就是还有
    peek = any(len(side[under - 54:under - 46]) == 8 and side[under - 54:under - 46].min() > 180 for side in sides)
    full = sum(cell[0] == len(rows) for cell in cells) == len(COLUMNS) and under + 60 > low - top
    return cells, peek or full


def _colour(img, x, y):
    """品质 0–4，看卡片下沿那条线的颜色。"""
    line = np.median(img[y + 34:y + 36, x - 45:x + 46].reshape(-1, 3), axis=0)
    far = [np.abs(line - bar).max() for bar in BARS]
    return int(np.argmin(far)) if min(far) < 45 else None


def _like(img, x, y, rarity, icons):
    """这一格的图标像哪几种道具。同一张图、同一种品质的分不开，都给出来；一张都不像是空的。"""
    rows = [i for i, keys in enumerate(icons.keys) if any(icons.info[key][1] == rarity for key in keys)]
    like = _nearest(icons.items[rows], img, x, y - 13, 96, 96, (48, 48))        # 图标比格子的中心高一点
    return [key for _, i in like for key in icons.keys[rows[i]] if icons.info[key][1] == rarity]


def _picked(img, cells):
    """选中的是第几个格子：卡片外面多一圈发亮的细框。左右两边都要有，取暗的那边。"""
    return _only([min(np.median(img[y - 45:y + 30, a:a + 4].min(axis=2), axis=0).max() for a in (x - 57, x + 54)) for _, _, x, y in cells], 190)


def _plain(name):
    return name.partition("（")[0]          # 养成资料给同名的加了括号，画面上没有


def _alike(a, b):
    """同一个名字：一模一样，或者一样长、只有一个字认得不同（少见字常被认成别的写法）。"""
    return a == b or len(a) == len(b) > 2 and sum(p != q for p, q in zip(a, b)) == 1


def _called(know, name, rarity=None):
    """叫这个名字的道具。知道品质就只要这种品质的。"""
    info = know.icons.info if know.icons else {}
    names = {key: row[0] for key, row in info.items() if rarity is None or row[1] == rarity}
    if know.data:
        names |= {key: _plain(row["name"]) for key, row in know.data.part("items").items() if key.startswith("3:") and key not in info}
    return [key for key, other in names.items() if other == name]


def _item_name(know, key):
    if know.data and key in know.data.part("items"):
        return know.data.name(key)
    return know.icons.info[key][0] if know.icons and key in know.icons.info else None


def _settle(img, ocr, know, cell):
    """选中的那一格，用右边写的名字和总数核对。右边可能还没换过来、写的是上一件，所以数量也对上了才信名字。"""
    name, total = _twice(img, ocr, PANEL_NAME, r"(.{2,})"), _amount(img, ocr, PANEL_COUNT)
    if not name or total is None:
        return
    if cell["count"] not in (None, total):
        cell["count"], cell["why"] = None, CLASH[1]
        return
    same = _called(know, name[0], cell["rarity"])
    if not same and not _called(know, name[0]):         # 没有叫这个名字的道具，才当是认错了一个字
        same = [key for key in cell["maybe"] if _alike(know.icons.info[key][0], name[0])]
    if cell["maybe"]:
        same = [key for key in same if key in cell["maybe"]]
    if cell["maybe"] and not same:
        cell["key"], cell["why"] = None, CLASH[0]
    elif len(same) == 1 and (cell["count"] is not None or same == [cell["key"]]):       # 格子里的数没读清时，光看图标也定得下来才行
        cell.update(key=same[0], count=total, why="")


def _coins(img, ocr, icons):
    """尤尼有多少。右上角还有付费的货币，先找到尤尼的图标才读它右边的数，别的不读。"""
    if icons is None:
        return None
    solid = (icons.coin[..., 3] > 242).astype(np.float32)
    area = cv2.resize(img[16:72, 1590:1750], (80, 28), interpolation=cv2.INTER_AREA).astype(np.float32)
    far = cv2.matchTemplate(area, icons.coin[..., :3].astype(np.float32), cv2.TM_SQDIFF, mask=np.dstack([solid] * 3))
    least, _, (left, _), _ = cv2.minMaxLoc(far)
    if not np.isfinite(least) or (max(least, 0) / solid.sum() / 3) ** .5 > 26:
        return None
    return _amount(img, ocr, (1590 + 2 * left + 44, 28, 1800, 62))


def _bag_tab(img):
    """亮着哪一类、第几个小页签：图标发白的那个。看不出是 None。"""
    bright = lambda x, y, wide, tall: np.percentile(img[y - tall:y + tall, x - wide:x + wide].min(axis=2), 90)
    kind, tab = _only([bright(KIND_X, y, 14, 14) for y in KIND_Y], 190), _only([bright(x - 3, BAG_TAB_Y, 9, 10) for x in BAG_TABS], 160)
    return None if None in (kind, tab) else [KINDS[kind], tab + 1]


def read_bag(frame, ocr, know=None, opened=False):
    """背包「道具」的一屏：每格是什么、有多少。

    cells 一格一条：row、col 从 1 数起，at 是点它的位置（0–1），maybe 是图标像的几种，key 是定下来的那种（None 就要点开看右边的名字）。
    点开以后再读一次，选中的那格会用右边的名字和总数核对。more 是下面还有没有。opened=True 就只读点开的那一格。
    """
    know = know or _local()
    img, out = _open(frame), {"page": None, "tab": None, "cells": [], "picked": None, "coins": None, "more": False, "why": {}}
    if img is None or "背包" not in _text(img, ocr, TITLE):
        out["why"]["page"] = "画面不是背包"
        return out
    out["page"], out["tab"] = "背包", _bag_tab(img)
    places, out["more"] = _cards(img)
    picked = _picked(img, places)
    for n, (row, col, x, y) in enumerate(places):
        if opened and n != picked:
            continue
        rarity = _colour(img, x, y)
        maybe = _like(img, x, y, rarity, know.icons) if know.icons and rarity is not None else []
        cell = {"row": row, "col": col, "at": [round(x / 1920, 4), round(y / 1080, 4)], "rarity": rarity, "maybe": maybe,
                "key": maybe[0] if len(maybe) == 1 else None, "name": None, "count": _amount(img, ocr, (x - 46, y + 39, x + 47, y + 58)),
                "why": "好几种道具用这张图，点开看右边的名字" if len(maybe) > 1 else ""}
        if n == picked:
            _settle(img, ocr, know, cell)
            out["picked"] = {key: cell[key] for key in ("row", "col", "key", "count")}
        cell["name"] = cell["key"] and _item_name(know, cell["key"])
        if cell["count"] is None:
            cell["why"] = cell["why"] or "数量没读清"
        out["cells"].append(cell)
    if know.icons is None:
        out["why"]["icons"] = "本机没有图标资料，只有点开的那格认得出"
    if not opened:
        out["coins"] = _coins(img, ocr, know.icons)
        if out["coins"] is None:
            out["why"]["coins"] = "右上角没认出尤尼，或者数没读清"
    return out


def read_picked(frame, ocr, know=None):
    """背包里点开的那一格。别的格子不看，比整屏再读一遍快得多；结果的样子和 read_bag 一样，一起交给 merge。"""
    return read_bag(frame, ocr, know, opened=True)


# ---------------------------------------------------------------- 编队

def read_team(frame, ocr, know=None):
    """编队页「战斗编队」：三个站位各是谁、带哪只奇波，名字、等级、属性。"""
    know = know or _local()
    img, out = _open(frame), {"page": None, "members": [], "why": {}}
    if img is None or "编队" not in _text(img, ocr, TITLE) or np.median(img[36:60, 735:770].min(axis=2)) < 190:
        out["why"]["page"] = "画面不是编队页的「战斗编队」"
        return out
    out["page"], lost = "编队", []
    for place, (left, right) in enumerate(PLACES, 1):
        member = {"hero": None, "kibo": None}
        for text, x, y, half in _words(img, ocr, (left, 150, right, 520), 2):
            name = re.sub(r"^[Ll][Vv]\.?\d{1,3}", "", text)
            if name != text:                # 等级和名字连成一条时，名字在右边那一头
                x += half - 9.6 * len(name)
            hero, x, y = _hero(know, name), round(x), round(y)
            kind = "hero" if hero else "kibo" if _kibo(know, name, 0) else None
            if kind is None or member[kind]:
                continue
            level = _twice(img, ocr, (max(0, x - 146), y - 14, x - 62, y + 18), r".*?[Vv]\D{0,2}(\d{1,3})\D?")
            level = int(level[0]) if level and 1 <= int(level[0]) <= 100 else None
            who = {"id": hero, "name": know.data.row("hero", hero)["name"], "level": level} if hero else _kibo(know, name, level)
            member[kind] = {**who, "elements": _discs(img, max(12, x - 100), x - 4, y + 33)}
        out["members"].append(member)
        lost += [f"第 {place} 位的{word}{'' if member[kind] is None else '等级'}" for kind, word in (("hero", "角色"), ("kibo", "奇波"))
                 if member[kind] is None or member[kind]["level"] is None]
    if lost:
        out["why"]["members"] = f"{'、'.join(lost)}没认出来（没放、改过名，或者是主角）"
    return out


# ---------------------------------------------------------------- 拼起来

def _same_cell(a, b):
    """同一格读了两次：图标像的有重合，读到的没有一处说法不同。"""
    return (all(None in (a[k], b[k]) or a[k] == b[k] for k in ("col", "rarity", "key", "count"))
            and bool(not a["maybe"] or not b["maybe"] or set(a["maybe"]) & set(b["maybe"])))


def _same_screen(a, b):
    """b 是不是又读了一遍 a 那一屏。只读了点开那一格的也算。"""
    spots = {(cell["row"], cell["col"]): cell for cell in a["cells"]}
    return a["tab"] == b["tab"] and all((old := spots.get((cell["row"], cell["col"]))) is not None and abs(old["at"][1] - cell["at"][1]) < .004
                                        and _same_cell(old, cell) for cell in b["cells"])


def _joint(before, page):
    """往下翻了一屏：before 的最后一行现在是 page 的第几行。看不到是 0，就是翻过了头，中间漏了。"""
    rows = [[cell for cell in side["cells"] if cell["row"] == n] for side in (before, page) for n in sorted({cell["row"] for cell in side["cells"]})]
    split = len({cell["row"] for cell in before["cells"]})
    if not split or before["tab"] != page["tab"]:
        return 0
    last = rows[split - 1]
    return next((row[0]["row"] for row in rows[split:] if len(row) >= len(last) and all(map(_same_cell, last, row))), 0)


def _fill(cell, other):
    """同一格的另一次读数，补进 cell。点开一看对不上的，没点开时读到的也不能用。"""
    if other["why"] in CLASH:
        cell.update({name: other[name] for name in ("key", "name", "count", "why")})
    elif cell["why"] not in CLASH and (cell["key"] is None and other["key"] or cell["count"] is None and other["count"] is not None):
        cell.update({name: other[name] for name in ("key", "name", "count") if cell[name] is None}, why=other["why"])


def _screens(pages):
    """一屏读了几遍的（点开不同的格子）合成一屏；翻页以后，上面几行是前一屏看过的，点开过的不用再点。

    每屏多记两样：above 是它上面还有几行，known 是头几行前一屏看过。
    """
    out = []
    for page in pages:
        if out and _same_screen(out[-1], page):
            screen, new, down = out[-1], page["cells"], 0
        else:
            joint = _joint(out[-1], page) if out else 0
            new, down = (out[-1]["cells"], joint - out[-1]["cells"][-1]["row"]) if joint else ((), 0)
            screen = {**page, "cells": [dict(cell) for cell in page["cells"]], "above": out[-1]["above"] - down if joint else 0, "known": joint}
            out.append(screen)
        spots = {(cell["row"], cell["col"]): cell for cell in screen["cells"]}
        for cell in new:
            if (cell["row"] + down, cell["col"]) in spots:
                _fill(spots[cell["row"] + down, cell["col"]], cell)
    return out


def _stock(pages, know, missing):
    """几屏背包 → {钥匙: 数量}。只要养成用得到的；说不准的写进 missing，不往里放。"""
    wanted = know.data.part("items") if know.data else {}
    stock, doubt, odd = {}, {}, 0
    for page in _screens(pages):
        here = Counter(cell["key"] for cell in page["cells"] if cell["key"])
        tab = f"第 {page['tab'][1]} 个页签" if page["tab"] else ""
        for cell in page["cells"]:
            key, count = cell["key"], cell["count"]
            if key is None and cell["row"] > page["known"]:         # 前一屏看过的行，前面已经说过了
                many = "几个没读清" if count is None else f"{count} 个"
                if names := [_item_name(know, k) for k in cell["maybe"] if k in wanted]:
                    todo = f"{cell['why']}，没算进去" if cell["why"] in CLASH else "点开那一格再读一次"
                    missing.append(f"背包{tab}第 {page['above'] + cell['row']} 行第 {cell['col']} 格（{many}）可能是{'、'.join(names[:4])}"
                                   f"{'等' if len(names) > 4 else ''}，{todo}")
                odd += not cell["maybe"]
            elif key in wanted:
                if count is None:
                    doubt[key] = cell["why"] or "数量没读清"
                elif here[key] > 1:
                    doubt[key] = "同一屏里出现了两格"
                elif stock.setdefault(key, count) != count:
                    doubt[key] = "前后两屏读到的数量不一样"
    missing += [f"{know.data.name(key)}：{why}，没算进去" for key, why in doubt.items()]
    if odd:
        missing.append(f"背包里有 {odd} 格图标不认识，没算进去")
    return {key: count for key, count in stock.items() if key not in doubt}


def _bag(pages, know, missing):
    if not pages:
        missing.append("背包没读，材料有多少不知道")
        return {}
    stock = _stock(pages, know, missing)
    coins = [page["coins"] for page in pages if page["coins"] is not None]
    if coins:
        stock[GOLD] = coins[-1]
    else:
        missing.append(pages[-1]["why"].get("coins", "尤尼没读到"))
    last = {tuple(page["tab"]): page for page in pages if page["tab"]}
    wanted = know.data.part("items") if know.data else {}
    info = know.icons.info if know.icons else {}
    for n in sorted({info[key][2] - 30 for key in wanted if key in info} or {1, 2}):
        page = last.get((KINDS[0], n))
        if page is None:
            missing.append(f"背包「{KINDS[0]}」的第 {n} 个页签没读")
        elif page["more"]:
            missing.append(f"背包「{KINDS[0]}」的第 {n} 个页签没翻到底")
    if hidden := [row["name"] for key, row in wanted.items() if key.startswith("10:") and key != GOLD]:
        missing.append(f"背包里不显示、要自己填的：{'、'.join(hidden)}")
    return stock


def _rank(main, gift, ranks, say):
    """临阶和亮着的位置，拿技能等级核对过才用：技能等级只由星赐加。返回 {"rank", "filled"} 里能信的。"""
    first, second = main.get("rank"), gift.get("rank")
    if first and second and first != second:
        say("两页写的临阶度不一样，没采用")
        return {}
    rank, skills = second or first, main.get("skills") or {}
    if not rank or rank > len(ranks):
        return {}
    told = [(skills.get(name), i) for i, name in enumerate(SKILLS) if skills.get(name) is not None]
    low, high = _skill_levels(ranks, rank, ()), _skill_levels(ranks, rank, range(9))
    if any(not low[i] <= level <= high[i] for level, i in told):
        say("技能等级和临阶度对不上，临阶这几项没采用")
        return {}
    lit = gift.get("lit") or [None]
    if None in lit:
        return {"rank": rank}
    want = _skill_levels(ranks, rank, {i for i, on in enumerate(lit) if on})
    if any(level != want[i] for level, i in told):
        say("技能等级和亮着的位置对不上，这一阶亮了几个没采用")
        return {"rank": rank}
    return {"rank": rank, "filled": [i for i, on in enumerate(lit, 1) if on]}


def _person(key, pages, know, about):
    """一个角色的几页 → (养成要的几条, 名册里的一行, 带着的奇波)。缺的写进 about：{缺什么: [谁, …]}。"""
    row, main, gear = know.data.row("hero", key), pages.get("详情") or {}, pages.get("装备") or {}
    label = row["name"] if _hero(know, row["name"]) == key else key         # 重名的只能用编号
    say = lambda text: about.setdefault(text, []).append(row["name"])
    for page in pages.values():
        for what, text in page.get("why", {}).items():
            if not (page is main and what == "rank" and (pages.get("星赐") or {}).get("rank")):         # 另一页读到了，就不算缺
                say(text)
    for tab in ("详情", "星赐", "装备"):
        if tab not in pages:
            say(f"「{tab}」这一页没读")
    levels = {page["level"] for page in (main, pages.get("编队") or {}) if page.get("level")}
    if len(levels) > 1:
        say("角色页和编队页写的等级不一样，没采用")
    now = {"level": levels.pop()} if len(levels) == 1 else {}
    if now and main.get("exp") is not None:
        now["exp"] = main["exp"]
    now |= _rank(main, pages.get("星赐") or {}, row["ranks"], say)
    goals = [{"kind": "角色", "name": label, "now": now}]
    pieces = gear.get("gears") or []
    goals += [{"kind": "装备", "name": piece["name"], "now": {"level": piece["level"]}} for piece in pieces if piece["name"] and piece["level"] is not None]
    if pieces:
        say("装备的星级这几页看不到，不填就按 0 星算")
    kibo = main.get("kibo")
    if kibo and str(kibo["id"]) in know.data.part("kibos"):
        goals.append({"kind": "奇波", "name": know.data.row("kibo", str(kibo["id"]))["name"], "now": {"level": kibo["level"]}})
    known = {"id": int(key), "name": row["name"], "level": now.get("level"), "skills": main.get("skills"), "spirit": (gear.get("soul") or {}).get("level"),
             "gear": round(np.mean([piece["level"] for piece in pieces])) if pieces and all(piece["level"] is not None for piece in pieces) else None}
    return label, goals, {name: value for name, value in known.items() if value not in (None, {})}, kibo


def _name_the_host(seen, know):
    """名字清楚、可是不在名单里的只有一个，主角又没认出来：那就是主角。每个号都有主角，别人的名字都在名单里。有头像漏读了就不猜。"""
    main = [page for page in seen if page and page.get("page") == "详情"]
    odd, host = [page for page in main if page["why"].get("name") == UNLISTED], _hero(know, HOST)
    if (not host or any(page["hero"] == host for page in main) or not all(page["stats"] for page in odd) or len({str(page["stats"]) for page in odd}) != 1
            or any(page and page.get("of") == HEADS for page in seen)):
        return seen
    return [{**page, "hero": host, "why": {what: text for what, text in page["why"].items() if what != "name"}} if any(page is one for one in odd) else page
            for page in seen]


def _who(names):
    return "、".join(names) if len(names) < 6 else f"{'、'.join(names[:3])}等 {len(names)} 个角色"


def merge(seen, know=None, whole=True):
    """几页读数（按读的先后）拼在一起：

    goals    {角色名: [{"kind", "name", "now"}, …]}，角色自己、装备、奇波各一条；要练谁就取谁的，补上 goal 交给 plan_growth
    stock    {材料: 数量}，直接给 plan_growth
    roster   配队要的名册，给 battle.roster.from_dict。奇波填 None：只看到带在身上的，当成全部会盖掉手填的
    kibo     看到的奇波
    missing  缺什么、哪些没采用，一条一句话；好几个角色缺同一样的合成一条
    whole 是假：半路停下的，还有角色没看到，认不出名字的不猜是谁。
    """
    know = know or _local()
    out = {"goals": {}, "stock": {}, "roster": {"characters": [], "kibo": None}, "kibo": [], "missing": []}
    missing = out["missing"]
    if know.data is None:
        missing.append("本机没有养成资料，拼不出来")
        return out
    people, last, bags, about = {}, None, [], {}
    for page in _name_the_host(seen, know) if whole else seen:
        kind = page and page.get("page")
        if kind == "详情":
            last = page
            if page["hero"]:
                people.setdefault(page["hero"], {})[kind] = page
            else:
                missing.append(f"有个{' %s ' % page['level'] if page['level'] else '看不清几'}级的角色没算进去：{page['why'].get('name', '名字没读清')}")
        elif kind in ("星赐", "装备"):      # 这两页上没有名字，靠左边亮着的是不是同一个头像来认；列表挪过就不算
            if last is None or page["slot"] is None or page["slot"] != last["slot"] or abs(page["heads"][0] - last["heads"][0]) > .004:
                missing.append(f"有一页「{kind}」对不上是谁的，没算进去")
            elif last["hero"]:
                people[last["hero"]][kind] = page
        elif kind == "背包":
            bags.append(page)
        elif kind == LOST:
            missing += page["why"].values()
        elif kind == "编队":
            for member in page["members"]:
                if member["hero"]:
                    people.setdefault(member["hero"]["id"], {})[kind] = member["hero"]
                if member["kibo"]:
                    out["kibo"].append({name: member["kibo"][name] for name in ("id", "name", "prefix", "level")})
    if not people:
        missing.append("一个角色都没读到")
    for key, pages in people.items():
        label, goals, row, kibo = _person(key, pages, know, about)
        out["goals"][label] = goals
        out["roster"]["characters"].append(row)
        out["kibo"] += [kibo] if kibo else []
    missing += [f"{_who(list(dict.fromkeys(names)))}：{text}" for text, names in about.items()]
    out["kibo"] = [kibo for i, kibo in enumerate(out["kibo"]) if kibo not in out["kibo"][:i]]
    if out["kibo"]:
        missing.append("奇波只看到带在身上的；源脉、潜能、因子要到奇波小屋看")
    out["stock"] = _bag(bags, know, missing)
    return out


# ---------------------------------------------------------------- 怎么走

LOST, HEADS = "没走到", "头像"         # 走的时候没读成的，也当一页交给 merge，由它说缺什么；of 是 HEADS：有角色没读到


def _step(do, why, read="", **more):
    return {"do": do, "why": why, "read": read, **more}


def _at(x, y):
    return [round(x / 1920, 4), round(y / 1080, 4)]


def plan_walk(heroes=True, bag=True, know=None, seen=None):
    """读完全部角色和背包，一步步要点哪里、按哪个键。只给出来，自己不发。

        walk = plan_walk()
        step = next(walk)
        while step["do"] != "done":
            照 step 做，等画面换完
            step = walk.send(用 step["read"] 说的那个函数读一次；写着 "" 就 send(None))
        merge(step["seen"])

    从大世界开始，走完回到大世界。step["do"] 是 key（key 是 channel.scenes.KEYS 里的动作名）、click（点 at）、drag（从 at 拖到 to，
    松手前停一下）、wait（什么都不做，等一下再读）。坐标 0–1。页面没打开就不点；只点头像、页签、背包分类和格子，
    不碰「临阶」「一键装备」「打开」这些按钮。
    """
    know, seen = know or _local(), [] if seen is None else seen         # 外面给个列表，半路停下也拿得到已经读完的
    wanted = know.data.part("items") if know.data else None

    def lost(text):
        seen.append({"page": LOST, "of": HEADS if "头像" in text or "角色" in text else "", "why": {"walk": text}})

    def look(step, good=lambda page: page["page"]):
        """做一步、读一次。没读成先等一下再读（画面可能还在动）；点的还不行就再点一次，按键和拖动不能重来。"""
        again = _step("wait", "等一下再看", step["read"])
        for one in {"click": (step, again, step), "drag": (step, again), "key": (step, again, again)}[step["do"]]:
            page = yield one
            if page and good(page):
                return page
        return None

    def tab(name, reader):
        return look(_step("click", f"点下面的「{name}」", reader, at=_at(TABS[name], TAB_Y)))

    def pull(why, reader, x, start, end):
        return look(_step("drag", why, reader, at=_at(x, start), to=_at(x, end)))

    def who(page):
        """这一页是谁。认不出名字的（主角）拿数值当记号。"""
        return page and (page["hero"] or str(page["stats"]))

    def head(y):
        """点一个头像 → 它的「详情」。"""
        yield _step("click", "点左边的头像", at=[_at(HEAD_X, 0)[0], y])
        return (yield from tab("详情", "read_hero"))

    def first_column():
        """回到最上面那一列头像。打开时不一定停在那：拖一下，亮着的还在原处，才是到顶了。"""
        page = yield from tab("详情", "read_hero")
        for _ in range(9):
            if page and page["heads"] and not page["slot"]:     # 亮着的不在眼前，点一个当记号
                page = yield from head(page["heads"][0])
            before, page = page, page and page["slot"] and (yield from pull("头像往下拖回最上面", "read_hero", HEAD_X, 884 - 6 * HEAD_GAP, 884))
            if not page or page["slot"] == before["slot"]:
                break
        if not page or abs(page["heads"][0] * 1080 - HEAD_TOP) > 3:
            lost("左边那列头像没回到最上面，上面的角色可能没读")
        return page

    def next_column(alone):
        """头像往上拖六个 → (新的一列, 从第几个接着点)。没有新的了是 None。alone：到现在只见过一屏。"""
        before = yield from tab("详情", "read_hero")
        page = before and before["slot"] and (yield from pull("头像往上拖六个", "read_hero", HEAD_X, 884, 884 - 6 * HEAD_GAP))
        for _ in range(3):
            if not page or page["slot"]:
                break
            page = yield from pull("拖过头了，往回拖三个", "read_hero", HEAD_X, 884 - 6 * HEAD_GAP, 884 - 3 * HEAD_GAP)
        if not page or not page["slot"]:
            lost("左边那列头像没翻成，下面的角色没读")
            return None
        n = page["slot"] + len(before["heads"]) - before["slot"]        # 亮着的那个还在，从它往下数
        if n < len(page["heads"]):
            return page["heads"], n
        if alone:
            lost(f"左边看到 {len(before['heads'])} 个头像，往上拖没有动；角色要是不止这些，就是没翻成")
        return None

    def people():
        """一个头像一个头像往下读。下一个总是刚读到的画面里亮着的那个的下面，列表自己会滚也不会漏。"""
        page = yield from first_column()
        column, n, done = page["heads"] if page else [], 0, set()
        for _ in range(99):         # 认错了也不会没完没了
            if n >= len(column):
                alone = len(done) <= len(column)
                more = None if alone and len(column) < 9 else (yield from next_column(alone))
                if not more:
                    return
                column, n = more
            for _ in range(2):      # 偶尔会没点上：还是原来那个人，亮着的又不是点的这个
                last, page = who(page), (yield from head(column[n]))
                if page and who(page) not in done and (who(page) != last or page["slot"] == n + 1):
                    break
            else:
                lost("有个头像点了没读成，漏了一个角色")
                n += 1
                continue
            done.add(who(page))
            if not page["slot"]:                     # 背景太亮，看不出亮着哪个头像：点的就是这一个
                page = {**page, "slot": n + 1, "heads": column}
            column, n = page["heads"], page["slot"]
            seen.append(page)
            for more in ((yield from tab("星赐", "read_hero_rank")), (yield from tab("装备", "read_hero_gear"))):
                if more:                             # 只点了页签，没换过人：看不出亮着哪个，也还是他
                    seen.append(more if more["slot"] else {**more, "slot": page["slot"], "heads": page["heads"]})
        lost("头像点了太多次还没读完，先停下了")

    def things(n):
        """背包的一个小页签，从上翻到底。"""
        x, y, known = COLUMNS[0] + 59.6, 895, 0         # 从格子之间的缝里拖，免得点到东西
        page = yield from look(_step("click", f"点上面第 {n} 个小页签", "read_bag", at=_at(BAG_TABS[n - 1], BAG_TAB_Y)), lambda page: page["tab"] == [KINDS[0], n])
        for _ in range(9):          # 打开时不一定停在最上面，拖到不动为止
            before, page = page, page and (yield from pull("往下拖回最上面", "read_bag", x, y - 4 * ROW_GAP, y))
            if not page or _same_screen(before, page):
                break
        if page and page["cells"] and abs(page["cells"][0]["at"][1] * 1080 - CELL_TOP) > 3:
            lost(f"背包第 {n} 个小页签没回到最上面，上面几行可能漏了")
        for _ in range(99):
            if not page:
                return              # 没读到、没翻到底，拼的时候会说
            seen.append(page)
            for cell in page["cells"]:
                if cell["row"] > known and cell["key"] is None and len(cell["maybe"]) > 1 and (wanted is None or any(key in wanted for key in cell["maybe"])):
                    spot = {"row": cell["row"], "col": cell["col"]}
                    one = yield from look(_step("click", f"点开第 {cell['row']} 行第 {cell['col']} 格看名字", "read_picked", at=cell["at"]),
                                          lambda page, spot=spot: page["picked"] and page["picked"]["key"] and spot.items() <= page["picked"].items())
                    seen.extend(filter(None, (one,)))
            if not page["more"]:
                return
            before, page = page, (yield from pull("往上拖三行", "read_bag", x, y, y - 3 * ROW_GAP))
            for _ in range(3):
                if not page or _joint(before, page):
                    break
                page = yield from pull("拖过头了，往回拖一行", "read_bag", x, y - ROW_GAP, y)
            known = _joint(before, page) if page else 0
            if page and not known:
                lost(f"背包第 {n} 个小页签翻过了头，中间可能漏了几行")
            elif page and known == page["cells"][-1]["row"]:
                return              # 没有新的一行：拖不动了

    back = _step("key", "回到大世界", key="back")
    if heroes:
        # 只看打开了没有，用最快的那个读：停在别的页签时它也说得出是哪个
        if (yield from look(_step("key", "打开角色页", "read_hero_rank", key="hero"), lambda page: page["tab"])):
            yield from people()
            yield back
        else:
            lost("按了键，角色页没打开")
    if bag:
        if (yield from look(_step("key", "打开背包", "read_picked", key="bag"))):
            if (yield from look(_step("click", f"点左边的「{KINDS[0]}」", "read_picked", at=_at(KIND_X, KIND_Y[0])))):
                for n in 1, 2:      # 养成材料只在前两个小页签里
                    yield from things(n)
            yield back
        else:
            lost("按了键，背包没打开")
    yield _step("done", "走完了", seen=seen)
