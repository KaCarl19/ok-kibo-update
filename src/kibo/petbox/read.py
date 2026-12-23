"""看奇波小屋的画面：哪一格是谁、评级多少、锁没锁，右边点开的那只写了什么。只看画面，不产生任何键鼠输入。

read_grid(画面, 认字) 读左边 30 格，筛完的单子也是它读；read_detail(画面, 认字) 读右边，都是纯函数；认字(一小块画面) 返回认出的字。
单子比一屏长的往下翻着读：moved() 量翻了多少，joined() 把前后两屏接起来，at_bottom() 说到没到底。
每一项带把握（0 到 1），看不清就是 None，不猜。说到 0.9 的，要么两样互不相干的证据对得上，要么整张小图逐点对上、
第二像的差得远。sights() 和 Detail.cells() 换成清单要的样子；plan_walk() 只说点哪里、按哪个键，自己不发。
小图来自本机解包产物（tools/build_petbox_icons.py 整理），没有就什么都不认。
位置都按 1920×1080 写，是拿真实截图量的。判据、核对结果和还缺哪些画面，见 docs/spec/petbox.md。
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
from pathlib import Path
from zipfile import BadZipFile

import cv2
import numpy as np

from src.kibo.game_locale import canonical
from src.kibo.petbox import data
from src.kibo.petbox.store import SPECIALS, SURE, Sight

ROOT, FILE, SCHEMA = data.ROOT, "petbox_icons.npz", 1
HOUSE, RELEASE, FILTER, SIFTED = "平时", "放生", "筛选", "筛过"      # 小屋的样子：平时、放生模式、筛选面板开着、筛完的单子（面板收了，筛选还生效）
COLS, ROWS, BOXES, FRAMES = 6, 5, 20, 8
LEFT, WIDE, TOP, TALL = 167.8, 161.12, 139.3, 163.05        # 左上角那只小图的中心；隔一列、隔一行差多少
UNIT, DOT, SLAB = .72, 2.16, 2.304      # 画布上一个单位、小图的一点、台子的一点，各占几个像素
FLAT = 12.5                             # 小图平常摆多高（画布单位），资料里个别的会挪开一点
PILL, LIFT = 76.5, 36.1                 # 评级条在小图中心下面多远；放生模式里有标记的，评级条往上挪这么多
LOCK = 49.8, 33.8                       # 锁在小图中心的右下方
CROWN = 1.1, (-36.4, -27.4)             # 王冠只有这两种高度
NEAR, DUEL = 26, 12                     # 一点颜色差在这以内算一样；两张相像的小图，至少要有这么多点明白地站在一边
MATCH, SLAB_MIN = .8, .6                # 真样本里认对的最低 0.91、0.76，认错的最高 0.68、0.54
LETTER, LETTER_GAP = 24., 1.5           # 字母平均差在这以内，第二像的至少差到 1.5 倍（真样本最差 19、1.96）
TILE, EDGE = .35, .2                    # 空台子的花纹：真样本最低 0.54，有主的最高 0.10；有主的台子有一圈黑边，露出来的最少四分之一，空的一点没有
DUTY = {"出战中": "team", "队伍中": "team", "骑乘中": "ride", "骑乘小队": "wheel", "解谜小队": "puzzle", "展示中": "show",
        "劳作中": "home", "家园中": "home", "旅行中": "tour"}
IDLE = .8                               # 放生模式里没有标记：解谜编队、展示台上的标不标没有样本，不敢说一定闲着
# 六维字母的左边和中线，按潜能编号 1–6 排：攻击、生命、防御、暴击率、破韧值、超限强度。字母靠左摆，数字跟在后面
STATS, STAT = ((1435.4, 386.8), (1324.4, 299.8), (1410.4, 513.8), (1157.4, 478.8), (1280.4, 561.8), (1193.4, 364.8)), .64
FACTORS = [(x, round(796 + 41.4 * row)) for row in range(4) for x in (1258, 1538)]       # 因子条的左端和中线
JOBS = 1, 2, 3, 4, 5, 6, 7, 9, 11       # 图标包里工种图标的顺序
# 按钮在哪（像素）。喂食、确认放生、快速选择、整理故意不写：读仓库用不着，写了就有人会点。
# 「放生」点在靠上边的地方：进了放生模式，它下半截的位置就是「快速选择」，慢半拍多点一下会选中一批
SPOTS = {"battle": (1386, 637), "basic": (1675, 637), "release": (842, 993), "leave_release": (1851, 1025), "back": (1878, 43)}
# 筛选用得到的几处。有两处一收起来就换成别的按钮：红叉那里变成小屋的锁，「确认」那里变成「喂食」，所以没看准是哪一屏绝不许再点一下
SIFT = {"open": (530, 1005), "所有小屋": (1655, 187), "异色": (1294, 920), "星彩": (1455, 920), "闪光": (1657, 920), "sure": (1649, 978), "clear": (84, 1005)}
# 筛选面板头一屏的每个选项，中心在哪。战斗定位、锁定状态要往下拖才看得到，不拖：下面有个花纹会被认成人民币符号，付费把关一拦就把小屋关了
THIRDS = 1350, 1523, 1697
OPTIONS = [("当前小屋", 1389, 187), ("所有小屋", 1655, 187), *(("资质", x, 294) for x in THIRDS), *(("资质", x, 357) for x in THIRDS[:2]),
           *(("评分", x, y) for y in (464, 527, 590) for x in THIRDS), *(("属性", x, y) for y in (697, 760, 823) for x in THIRDS),
           ("异色", 1325, 912), ("星彩", 1456, 912), ("闪光", 1657, 912)]
# 单子比一屏长时，按住第三、四列中间的空当往上带（从哪到哪），一次翻两行多一点，两屏总有两三行重着。主号实机这么拖过，一只都没拖走
LANE = (568, 700), (568, 376)
SHOWN = 90, 867                         # 单子上，小图的中心在这一段里的，整只连评级条都露在外面
BOTTOM = 843.9                          # 翻到底时，最后一行小图的中心总停在这么高（主号两张真单子，68 只和 48 只，差不到 0.2）


@dataclass(frozen=True)
class Layout:
    """格子怎么摆：左上角那只小图的中心，隔一列、隔一行差多少，别的都从小图中心算起。"""
    left: float
    top: float
    wide: float
    tall: float
    size: float                 # 小图和台子是平时的几倍大
    stand: float                # 台子在下面多远
    pill: float                 # 评级条在下面多远，是平时的几倍大
    bar: float
    lock: tuple
    crown: tuple
    bare: float                 # 空位上的花纹在下面多远
    match: float                # 小图有几成一样才算认出来
    stamps: tuple               # 字母、锁、空位的花纹，各是 Icons 里的哪一份


HOME = Layout(LEFT, TOP, WIDE, TALL, 1., 41.4, PILL, 1., LOCK, CROWN, 33.5, MATCH, ("badges", "small_lock", "tile"))
# 筛完的单子是另一套摆法：小图小一圈、糊一点（真样本里认对的最低 0.80），评级条反而大，空位是一块暗一点的椭圆。
# 门槛放低不要紧：单子只拿来和格子对，认错了就对不上，变成「没认回来」
LIST = Layout(167.35, 132.3, 160.64, 162., .962, 39.85, 75.8, 1.12, (43.3, 30.3), (1.2, (-31.55, -24.05)), 43.7, .7, ("wide_badges", "list_lock", "oval"))


@dataclass(frozen=True, slots=True)
class Seen:
    """一项读数。看不清时 value 是 None。"""
    value: object = None
    sure: float = 0.


BLIND = Seen()


@dataclass(frozen=True)
class Slot:
    slot: int                   # 第几格，1–30，从左到右、从上到下
    taken: Seen = BLIND         # 有没有奇波
    species: Seen = BLIND       # 物种编号
    kinds: tuple = ()           # 像哪几种：((物种编号, 像几成), …)，像的在前
    dyed: Seen = BLIND          # 是不是异色的样子
    grade: Seen = BLIND         # 评级，1–9 对应 F 到 SSS
    score: Seen = BLIND         # 总评分数
    aptitude: Seen = BLIND
    locked: Seen = BLIND
    tag: Seen = BLIND           # 放生模式里的标记，没有是 ""；平时画面上不显示，是 None
    picked: bool = False        # 现在点开的是不是它

    def cells(self):
        """清单要的几项。特殊类型不写：单看一帧，闪光和星彩的亮点可能正好没亮。"""
        out = {name: _pair(getattr(self, name)) for name in ("species", "grade", "aptitude", "locked")}
        if self.tag.value is not None:
            out["duty"] = ("idle", min(IDLE, self.tag.sure)) if self.tag.value == "" else (DUTY.get(self.tag.value), self.tag.sure)
            if out["duty"][0] is None:
                out["duty"] = None, 0
        return out


@dataclass(frozen=True)
class Grid:
    page: str | None = None     # HOUSE、RELEASE、FILTER、SIFTED；不是小屋是 None
    box: Seen = BLIND           # 第几间
    slots: tuple = ()
    off: float = 0.             # 筛完的单子往下翻了多少像素

    @property
    def whole(self):
        """整整一间都看清了有没有主，才能交给清单。开着筛选时有的被藏起来了，不算。"""
        return (self.page in (HOUSE, RELEASE) and self.box.sure >= SURE and len(self.slots) == COLS * ROWS
                and all(s.taken.sure >= SURE for s in self.slots))

    @property
    def picked(self):
        return next((s for s in self.slots if s.picked), None)

    @property
    def listed(self):
        """筛完的单子这一屏上有哪几只，一只挨一只。不是单子、有一格没看清有没有主，是 None。
        每一格都有主的，下面多半还有，不能当成就这些。"""
        rows = [s for s in self.slots if s.taken.value]
        clear = self.page == SIFTED and all(s.taken.sure >= SURE for s in self.slots)
        return rows if clear and rows == list(self.slots[:len(rows)]) else None


@dataclass(frozen=True)
class Detail:
    slot: int | None = None     # 点开的是第几格。右边和那一格的评级、总评对不上时是 None：还没换过来，等一下再看
    tab: str | None = None      # "battle" 战斗信息，"basic" 基础信息
    items: dict = field(default_factory=dict)       # 名字 → Seen，有哪些见 read_detail

    def __getitem__(self, name):
        return self.items.get(name, BLIND)

    def cells(self):
        """清单要的几项，给 store.detail(小屋, 格子, …)。没看的不写；还没换过来时一项都不给。"""
        names = "species", "special", "nickname", "level", "grade", "aptitude", "potentials", "factors", "locked", "trained"
        return {name: _pair(self.items[name]) for name in names if name in self.items} if self.slot else {}


def _pair(seen):
    return (None, 0) if seen.value is None else (seen.value, seen.sure)


# ---------------------------------------------------------------- 小图

def _paint(rgba, k, fx=0., fy=0., size=None):
    """把一张小图放大 k 倍：(颜色, 透明度)，图的中心落在正中再偏 (fx, fy)。先画到四倍大再平均，边上才准。"""
    h0, w0 = rgba.shape[:2]
    h, w = size or (math.ceil(h0 * k) | 1, math.ceil(w0 * k) | 1)
    step = 1 / (4 * k)
    ink = rgba.astype(np.float32)
    ink[..., :3] *= ink[..., 3:] / 255
    at = np.float32([[step, 0, (w0 - 1) / 2 - ((4 * w - 1) / 2 + 4 * fx) * step], [0, step, (h0 - 1) / 2 - ((4 * h - 1) / 2 + 4 * fy) * step]])
    ink = cv2.resize(cv2.warpAffine(ink, at, (4 * w, 4 * h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP), (w, h), interpolation=cv2.INTER_AREA)
    solid = ink[..., 3] / 255
    return ink[..., :3] / np.maximum(solid, 1e-3)[..., None], solid


def _stamps(sheet, k, solid=.9, shifts=((0, 0),)):
    """一摞小图 → [(第几张, 颜色, 哪些点不透明)]，每张在几个小数位置上各画一份，头一份是摆正的。"""
    out = []
    for i, rgba in enumerate(sheet):
        for fx, fy in shifts:
            colour, alpha = _paint(rgba, k, fx, fy)
            out.append((i, colour, alpha > solid * alpha.max()))        # 有的字母整个都是半透明的
    return out


class Icons:
    """一份读进内存的小图。"""

    def __init__(self, pack):
        self.version = str(pack["version"])
        self.sheets = {name: pack[name] for name in pack.files} if hasattr(pack, "files") else dict(pack)
        self.art, looks = self.sheets["art"], self.sheets["looks"]
        self.looks = [(int(sid), int(kind), float(px), float(py), int(first)) for sid, kind, px, py, first in looks]
        self.places = {}                        # 摆的位置 → 哪几种样子，它们的第一帧
        for n, look in enumerate(self.looks):
            self.places.setdefault(look[2:4], []).append(n)
        self.fronts = {at: self.art[[self.looks[n][4] for n in ns]].astype(np.int16) for at, ns in self.places.items()}
        self.slabs = self.sheets["base"][:, ::2, ::2].astype(np.int16)
        self.edges = (self.slabs[..., 3] > 127) & (self.slabs[..., :3].max(-1) < 70)
        inside = (self.slabs[0, ..., 3] > 127).astype(np.uint8)
        self.rim = (cv2.dilate(inside, np.ones((3, 3), np.uint8)) > inside) & (np.arange(32)[:, None] >= 18)      # 台子下半截外面那一圈
        names, rows = map(str, self.sheets["factor_names"]), self.sheets["factors"].tolist()
        self.factors = {}                       # 名字 → [(编号, 稀有度, 是不是先天), …]，有两个因子同名
        for name, (key, rarity, born) in zip(names, rows):
            self.factors.setdefault(name, []).append((key, rarity, bool(born)))

    crowns = cached_property(lambda self: _stamps(self.sheets["crown"], .8, .8))
    hats = cached_property(lambda self: [cv2.dilate((_paint(crown, .8)[1] > .05).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0 for crown in self.sheets["crown"]])
    badges = cached_property(lambda self: _stamps(self.sheets["badge"], .46, .95, [(fx, -.6) for fx in (0, -.33, .33)]))
    wide_badges = cached_property(lambda self: _stamps(self.sheets["badge"], .46 * LIST.bar, .95, [(fx, fy) for fx in (0, -.33, .33) for fy in (0, -.33, .33)]))     # 翻过的单子停在半个像素上
    raised = cached_property(lambda self: _stamps(self.sheets["badge"], .46, .95, [(fx, -.15) for fx in (0, -.33, .33)]))
    strips = cached_property(lambda self: _stamps(self.sheets["strip"], .79, .8, [(fx, 0) for fx in (0, -.33, .33)]))
    stats = cached_property(lambda self: _stamps(self.sheets["stat"], STAT, .9, [(fx, fy) for fx in (0, -.33, .33) for fy in (0, -.33, .33)]))
    marks = cached_property(lambda self: _stamps(self.sheets["mark"], .8))
    widths = cached_property(lambda self: [int(np.nonzero((letter[..., 3] > 127).any(0))[0].max()) + 1 for letter in self.sheets["stat"]])
    jobs = cached_property(lambda self: _stamps(self.sheets["job"], .48, .9, [(fx, fy) for fx in (0, -.33, .33) for fy in (0, -.33, .33)]))
    elements = cached_property(lambda self: [np.median(e[e[..., 3] > 250][:, :3], 0) for e in self.sheets["elem"]])

    tile = cached_property(lambda self: self._outline("tile", .792))     # 空台子
    pen = cached_property(lambda self: self._outline("pen", .7))         # 名字后面改名用的那支笔

    def _outline(self, name, k):
        """半透明的图没法比颜色，只比花纹。"""
        return _sharpen(np.pad(_paint(self.sheets[name][0], k)[1], 12).astype(np.float32))[6:-6, 6:-6]

    oval = cached_property(lambda self: _sharpen(-cv2.ellipse(np.zeros((60, 84), np.float32), (42, 30), (30, 18), 0, 0, 360, 1, -1))[6:-6, 6:-6])
    small_lock = cached_property(lambda self: self._lock(.54))       # 格子上的
    list_lock = cached_property(lambda self: self._lock(.5))         # 筛完的单子上的
    big_lock = cached_property(lambda self: self._lock(.82))         # 右边名字后面的

    def _lock(self, k):
        """白圆底上一把黄锁，按预制体里的摆法拼起来。k 是画布上一个单位占几个像素。"""
        under, solid = _paint(self.sheets["bolt"][0], 64 / 60 * k)
        bolt = self.sheets["bolt"][1].copy()
        bolt[..., :3] = (bolt[..., :3] * np.array([.208, .749, 1.])).round()
        over, alpha = _paint(bolt, .75 * k, -1.2 * k, -k, solid.shape)
        return 0, over * alpha[..., None] + under * (1 - alpha[..., None]), solid > .95


def load_icons(root=None):
    """本机最新的一份小图；没有、写坏了、格式不认识，都返回 None。只记着读到的：头一次开软件，数据包可能还在后台展开。"""
    return _icons(root) or _icons.cache_clear()


@lru_cache(maxsize=2)
def _icons(root):
    try:
        folders = [p for p in Path(ROOT if root is None else root).iterdir() if p.name.isdigit()]
    except OSError:
        return None
    for folder in sorted(folders, key=lambda p: -int(p.name)):
        try:
            with np.load(folder / FILE, allow_pickle=False) as pack:
                if int(pack["schema"]) == SCHEMA:
                    return Icons(pack)
        except (OSError, EOFError, ValueError, KeyError, BadZipFile):
            continue
    return None


# ---------------------------------------------------------------- 看图的几样基本功

def _view(frame):
    """换成 1920×1080；不是 16:9、太小的不看。"""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[2] < 3 or frame.dtype != np.uint8:
        return None
    h, w = frame.shape[:2]
    if h < 700 or abs(w * 9 - h * 16) > 32:
        return None
    frame = np.ascontiguousarray(frame[..., :3])
    return frame if h == 1080 else cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_AREA if h > 1080 else cv2.INTER_CUBIC)


def _sharpen(gray):
    """去掉大片的明暗，只留边。背景是虚化的风景，去掉以后就平了。"""
    return gray - cv2.GaussianBlur(gray, (0, 0), 6)


def _spots(x, y, step, w, h):
    """以 (x, y) 为中心、每隔 step 像素一个点，h 行 w 列，各在画面哪里。"""
    return np.meshgrid(x + step * (np.arange(w) - (w - 1) / 2), y + step * (np.arange(h) - (h - 1) / 2))


def _grab(view, gx, gy):
    return cv2.remap(view, gx.astype(np.float32), gy.astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).astype(np.int16)


def _share(patch, art, free):
    """每张小图没被盖住的点里，颜色和画面一样的占几成。看得见的点太少就是 0。"""
    mine = (art[..., 3] > 127) & free
    same = (np.abs(art[..., :3] - patch) <= NEAR).all(-1) & mine
    count = mine.sum((1, 2))
    return np.where(count < 60, 0., same.sum((1, 2)) / np.maximum(count, 1))


def _beats(patch, a, b, free):
    """只看 a、b 两张小图不一样的点：画面明明白白像 a 的够多、像 b 的没几个，才算赢。
    被亮点、王冠盖住的点两边都不像，不能算给谁。"""
    ina, inb = a[..., 3] > 127, b[..., 3] > 127
    apart = np.abs(a[..., :3] - b[..., :3]).max(-1) > 2 * NEAR
    like_a, like_b = (free & (art[..., 3] > 127) & (np.abs(patch - art[..., :3]).max(-1) <= NEAR) for art in (a, b))
    mine, theirs = (like_a & (~inb | apart)).sum(), (like_b & (~ina | apart)).sum()
    return bool(mine >= DUEL and mine >= 6 * theirs)


def _part(view, x, y, h, w, rx, ry):
    """中心在 (x, y)、四边各多留 rx、ry 的一块；出了画面返回 None。"""
    x0, y0 = round(x) - w // 2 - rx, round(y) - h // 2 - ry
    return view[y0:y0 + h + 2 * ry, x0:x0 + w + 2 * rx].astype(np.float32) if x0 >= 0 and y0 >= 0 and x0 + w + 2 * rx <= view.shape[1] else None


def _nearest(view, stamps, x, y, rx, ry):
    """哪张小图最像：[(平均差多少, 第几张, 在哪一列)]，像的在前。只比不透明的点。"""
    best = {}
    for key, colour, solid in stamps:
        part = _part(view, x, y, *solid.shape, rx, ry)
        if part is None:
            continue
        gap = cv2.matchTemplate(part, colour, cv2.TM_SQDIFF, mask=cv2.merge([solid.astype(np.float32)] * 3))
        low, _, (i, _), _ = cv2.minMaxLoc(gap)
        best[key] = min(best.get(key, (math.inf,)), (math.sqrt(max(0., low) / (3 * solid.sum())), key, round(x) - rx + i))
    return sorted(best.values())


def _letter(view, stamps, x, y, rx, ry):
    """评级字母：1–9 对应 F 到 SSS。先拿摆正的粗比一遍，最像的三个再按小数位置细看。"""
    rough = _nearest(view, [stamp for n, stamp in enumerate(stamps) if n == 0 or stamps[n - 1][0] != stamp[0]], x, y, rx, ry)
    found = _nearest(view, [stamp for stamp in stamps if stamp[0] in [key for _, key, _ in rough[:3]]], x, y, rx, ry)
    if len(found) < 2 or found[0][0] > LETTER or found[1][0] < LETTER_GAP * found[0][0]:
        return BLIND
    return Seen(found[0][1] + 1, .95)


def _like(view, stamp, x, y, reach=1):
    """画面这里像不像这张小图：(花纹像几成, 颜色一样的占几成)。半透明的图用这个比平均差稳。"""
    _, colour, solid = stamp
    h, w = solid.shape
    best = -1., 0.
    for y0 in range(round(y) - h // 2 - reach, round(y) - h // 2 + reach + 1):
        top = max(0, -y0)               # 第一行的王冠会贴着画面顶边
        for x0 in range(round(x) - w // 2 - reach, round(x) - w // 2 + reach + 1):
            mask = solid[top:]
            here, there = view[max(0, y0):y0 + h, x0:x0 + w].astype(np.float32)[mask], colour[top:][mask]
            a, b = here - here.mean(0), there - there.mean(0)
            size = math.sqrt(float((a * a).sum() * (b * b).sum()))
            if size > 1e3:
                best = max(best, (float((a * b).sum()) / size, float((np.abs(here - there).max(-1) < 45).mean())))
    return best


def _crown(view, icons, x, y, heights, reach=1):
    """王冠是第几档（2–5），没有是 0，说不准是 None；戴在哪个高度。1 档不戴王冠。"""
    corr, same, tier, high = max((*_like(view, stamp, x, y + dy, reach), stamp[0] + 1, dy) for stamp in icons.crowns[1:] for dy in heights)
    return tier if corr >= .45 and same >= .7 else 0 if corr <= .36 else None, high


def _shut(view, stamp, x, y, reach):
    """锁着、没锁、说不准。"""
    corr, same = _like(view, stamp, x, y, reach)
    return Seen(True, .98) if corr >= .55 and same >= .5 else Seen(False, .97) if corr <= .4 and same < .5 else BLIND


def _text(view, ocr, zone, scale=2):
    x0, y0, x1, y1 = zone
    part = cv2.resize(view[y0:y1, x0:x1], None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return re.sub(r"\s+", "", ocr(part) or "").replace("：", ":").replace("，", ",")


def _hue(view, x0, y0, x1, y1):
    """一小块的颜色：色相、饱和度、亮度各取中间值。"""
    return np.median(cv2.cvtColor(view[y0:y1, x0:x1], cv2.COLOR_BGR2HSV).reshape(-1, 3), 0)


# ---------------------------------------------------------------- 左边 30 格

def _who(view, icons, x, y, lifted, crown=0, high=0, lay=HOME):
    """这一格的小图是谁：(物种, 像哪几种, 是不是异色, 小图盖住台子的哪些地方)。被王冠压住的地方不拿来比。"""
    ranked, patches = [], {}
    for whole in (False, True):                     # 平常都停在第一帧；点开的那只会动，才去比全部 8 帧
        for at, looks in icons.places.items():
            gx, gy = _dots(x, y, at, lay)
            if at not in patches:
                free = _free(gx - x, gy - y, lifted, lay)
                patches[at] = _grab(view, gx, gy), free & ~_under(icons.hats[crown - 1], gx - x - lay.crown[0], gy - y - high) if crown else free
            patch, free = patches[at]
            steps = range(1, FRAMES) if whole else range(1)
            for step in steps:
                art = icons.art[[icons.looks[n][4] + step for n in looks]].astype(np.int16) if whole else icons.fronts[at]
                ranked += [(float(v), n, step) for n, v in zip(looks, _share(patch, art, free))]
        ranked.sort(key=lambda r: (-r[0], r[1]))
        if ranked[0][0] >= lay.match:
            break
    share, best, step = ranked[0]
    if share < lay.match:
        return BLIND, (), BLIND, None
    sid, kind, *at, first = icons.looks[best]
    patch, free = patches[tuple(at)]
    mine, sure, dyed, kinds, tied = icons.art[first + step].astype(np.int16), .97, .97, {sid: share}, []
    for value, n, other_step in ranked[1:]:
        if value < share - .45:
            break
        other, other_kind, *place, other_first = icons.looks[n]
        kinds.setdefault(other, value)
        if (other, other_kind) == (sid, kind):
            continue
        if place == at and other_first == first:
            tied.append(other)                      # 两种共用同一张小图，看格子分不出来
            continue
        won = _beats(patch, mine, icons.art[other_first + other_step].astype(np.int16), free) if place == at else value < share - .15
        if not won:
            sure, dyed = (.5, dyed) if other != sid else (sure, .5)
    if tied:
        sure = .5
    gx, gy = _dots(x, y, at, lay)
    solid = np.zeros(view.shape[:2], np.uint8)
    for a, b in zip(gx[mine[..., 3] > 127], gy[mine[..., 3] > 127]):
        solid[max(0, round(b) - 2):round(b) + 3, max(0, round(a) - 2):round(a) + 3] = 1
    return Seen(sid, sure), tuple(sorted(((k, round(v, 2)) for k, v in kinds.items() if v >= .6), key=lambda r: -r[1])), Seen(kind > 0, dyed), solid


def _dots(x, y, at, lay=HOME):
    """摆在 at 的小图，每一点落在画面哪里。"""
    return _spots(x + at[0] * UNIT * lay.size, y - (at[1] - FLAT) * UNIT * lay.size, DOT * lay.size, 48, 48)


def _free(gx, gy, lifted, lay=HOME):
    """哪些点没被锁、评级条和标记盖住。gx、gy 从小图中心算起。"""
    free = ((gx - lay.lock[0]) ** 2 + (gy - lay.lock[1]) ** 2 > 15 ** 2) & (gy < lay.pill - 14 * lay.bar)
    return free & ((abs(gy - PILL + LIFT) > 15) | (abs(gx) > 56)) if lifted else free


def _under(mask, gx, gy):
    """哪些点落在这个形状里面。gx、gy 从形状的中心算起。"""
    (h, w), i, j = mask.shape, np.rint(gy).astype(int) + mask.shape[0] // 2, np.rint(gx).astype(int) + mask.shape[1] // 2
    return (i >= 0) & (i < h) & (j >= 0) & (j < w) & mask[i.clip(0, h - 1), j.clip(0, w - 1)]


def _outlined(view, icons, x, y, lay=HOME):
    """台子那一圈黑边露出来几成。有没有奇波先看它：空台子是半透明的，没有黑边。"""
    gx, gy = _spots(x, y + lay.stand, SLAB * lay.size, 48, 32)
    patch, free = _grab(view, gx, gy), _free(gx - x, gy - y, False, lay) & (gy > y + 8)
    if patch[icons.rim & free].mean() < 90:                 # 外面一圈也是黑的：是张暗的画面，不是黑边
        return 0.
    near = np.abs(icons.slabs[..., :3] - patch).max(-1) <= 40
    edge = icons.edges & free
    return float(((near & edge).sum((1, 2)) / edge.sum((1, 2))).max())


def _stand(view, icons, x, y, lifted, solid, lay=HOME):
    """脚下是哪种台子（1–6），不像任何一种是 0。"""
    gx, gy = _spots(x, y + lay.stand, SLAB * lay.size, 48, 32)
    free = _free(gx - x, gy - y, lifted, lay)
    if solid is not None:
        free &= solid[np.rint(gy).astype(int).clip(0, 1079), np.rint(gx).astype(int)] == 0
    share = _share(_grab(view, gx, gy), icons.slabs, free)
    second, first = np.partition(share, -2)[-2:]
    return int(share.argmax()) + 1 if first >= SLAB_MIN and first - second >= .2 else 0


def _opened(view, icons, lay=HOME, places=range(COLS * ROWS)):
    """点开的是第几格：台子外面有一圈白边的那个。没有、分不清是 0。"""
    white = [(_grab(view, *_spots(x, y + lay.stand, SLAB * lay.size, 48, 32)).min(-1) > 225)[icons.rim].mean()
             for x, y in (_centre(n, lay) for n in places)]
    second, first = np.partition(white, -2)[-2:]
    return places[int(np.argmax(white))] + 1 if first >= .35 and first - second >= .15 else 0


def _taken(view, edges, icons, n, lay=HOME):
    """这一格有主、空着、都不像（None）。只看台子，很快。"""
    x, y = _centre(n, lay)
    if _outlined(view, icons, x, y, lay) >= EDGE:
        return True
    bare = getattr(icons, lay.stamps[2])
    part = _part(edges[..., None], x, y + lay.bare, *bare.shape, 2, 2)
    return False if cv2.matchTemplate(part, bare, cv2.TM_CCOEFF_NORMED).max() >= TILE else None


def _centre(n, lay=HOME):
    row, col = divmod(n, COLS)
    return lay.left + lay.wide * col, lay.top + lay.tall * row


def _slot(view, icons, n, page, ocr, facts, lay=HOME):
    """看清有主的一格。"""
    x, y = _centre(n, lay)
    letters, bolt = (getattr(icons, name) for name in lay.stamps[:2])
    grade, lifted = _letter(view, letters, x - 33 * lay.bar, y + lay.pill, 8, 1), False
    if grade.value is None and page == RELEASE:
        grade = _letter(view, icons.raised, x - 33, y + PILL - LIFT, 14, 2)
        lifted = grade.value is not None
    crown, high = _crown(view, icons, x + lay.crown[0], y, lay.crown[1])
    who, kinds, dyed, solid = _who(view, icons, x, y, lifted, crown, high, lay)
    if not grade.value and solid is None:           # 有黑边，小图和字母却都认不出：多半正在换间
        return Slot(n + 1)
    middle, wide, tall = round(y + lay.pill - LIFT * lifted), lay.bar, round(13 * lay.bar)
    score, grade = _score(_text(view, ocr, (round(x) - round(19 * wide), middle - tall, round(x) + round(50 * wide), middle + tall + 1)), grade, kinds, facts)
    aptitude = _tier(_stand(view, icons, x, y, lifted, solid, lay), crown)
    tag = BLIND
    if page == RELEASE:
        word = _text(view, ocr, (round(x) - 60, round(y + PILL) - 13, round(x) + 60, round(y + PILL) + 14)) if lifted else ""
        word = next((w for w in ("特殊", *DUTY) if w in word), None if lifted else "")
        tag = BLIND if word is None else Seen(word, .97)
    locked = _shut(view, bolt, x + lay.lock[0], y + lay.lock[1], 1)
    return Slot(n + 1, Seen(True, .99), who, kinds, dyed, grade, score, aptitude, locked, tag)


def _tier(slab, crown):
    """资质：台子和王冠各说一遍，对得上才算看清。最低的两种台子是同一档，不戴王冠。"""
    tier = max(1, slab - 1)
    if not slab or crown is None:
        return Seen(tier, .8) if slab else Seen(crown, .8) if crown else BLIND
    return Seen(tier, .99) if crown == (tier if tier > 1 else 0) else BLIND


def _score(text, grade, kinds, facts):
    """总评和字母互相核对：每一档从多少分起，资料里有。对得上两样都有把握，对不上两样都没有。"""
    if not re.fullmatch(r"\d{3,5}", text):
        return BLIND, grade if grade.value is None else Seen(grade.value, .85)
    score, fits = int(text), []
    for sid, _ in kinds:
        kind = facts.species(sid)
        if kind and grade.value and facts.floor(kind, 9):
            fits.append(facts.floor(kind, grade.value) <= score < (facts.floor(kind, grade.value + 1) or math.inf))
    sure = .85 if not fits else .99 if fits[0] else .5
    return Seen(score, sure), Seen(grade.value, sure) if grade.value else BLIND


def _house(view, ocr):
    """左上角写着「奇波小屋」才是。别的页面也有一格一格的东西。"""
    return "奇波小屋" in _text(view, ocr, (84, 28, 210, 68))


def _page(view, ocr):
    """现在是哪种样子。放生模式右下角有一条黄的「确认放生」；筛选键变成金色，要么面板开着，要么筛完了。
    筛完了要看见左下角的红叉和「奇波筛选中」才算：平时那里是小屋的锁，认错了会去点它。都没看到是 None，面板正在开、正在收。"""
    hue, vivid, light = _hue(view, 1440, 1012, 1455, 1034)
    x, y, page = (495, 1023, RELEASE) if 18 <= hue <= 30 and vivid > 90 and light > 200 else (530, 1004, HOUSE)
    hue, vivid, _ = _hue(view, x - 6, y - 6, x + 6, y + 6)
    if not (12 <= hue <= 34 and vivid >= 20):
        return page
    if "筛选范围" in _text(view, ocr, (1262, 124, 1400, 158)):
        return FILTER
    blue, _, red = np.median(view[1003:1009, 82:88].reshape(-1, 3), 0)
    return SIFTED if red - blue > 40 and view[991:995, 78:92].mean() < 90 and "奇波筛选中" in _text(view, ocr, (106, 984, 300, 1024)) else None


def page_of(frame, ocr):
    """现在是小屋的哪种样子，不是小屋是 None。只认两三处字，点完一下等它换过来用。"""
    view = _view(frame)
    return _page(view, ocr) if view is not None and _house(view, ocr) else None


def chosen(frame):
    """筛选面板里选上了哪几样：{"所有小屋", "异色"}。资质、评分、属性那几组只说选没选，不说是哪一个。
    选上的是深色（真样本 73–103），没选的接近白色（235 以上）；有一个说不准就是 None：正在换颜色，或者不是这个面板。"""
    view, out = _view(frame), set()
    if view is None:
        return None
    for name, x, y in OPTIONS:              # 中间有字、有图案，量两头；特殊类型的三个只露出上半截，量字上面那一条
        lights = [np.median(view[y - 3:y + 4, x + a:x + b].mean(-1)) for a, b in (((-25, 26),) if y == 912 else ((-62, -48), (48, 62)))]
        if max(lights) < 150:
            out.add(name)
        elif min(lights) < 225:
            return None
    return out


def _box(view, ocr, page, boxes):
    """第几间：左下角的编号，和上面那根短横的位置（整条线分成几间，短横就停在第几份）互相核对。"""
    y, left, right, zone = (941, 116, 966, (124, 1004, 300, 1044)) if page == RELEASE else (962, 72, 1097, (106, 984, 300, 1024))
    found = re.match(r"\d{2}", _text(view, ocr, zone))      # 后面紧跟着小屋的名字，名字可能也是数字开头
    gray = view.mean(2)
    dark = (gray[y - 6] + gray[y + 6]) / 2 - gray[y - 1:y + 2].min(0)
    lines = np.array([dark[round(left + (n + .5) * (right - left) / boxes) + np.arange(-14, 15)].mean() for n in range(boxes)])
    at = int(lines.argmax()) + 1
    clear = lines.max() > 12 and np.partition(lines, -2)[-2] < .7 * lines.max()
    number = int(found[0]) if found else None
    if number and clear and number == at:
        return Seen(number, .99)
    return Seen(number or at, .5) if number or clear else BLIND


def box_of(frame, ocr, boxes=BOXES):
    """平时的样子，现在在第几间；不是平时的样子、没看准是 None。只认两三处字，换完间等它换过来用。"""
    if page_of(frame, ocr) != HOUSE:
        return None
    box = _box(_view(frame), ocr, HOUSE, boxes)
    return box.value if box.sure >= SURE else None


def _rolled(view, icons, off):
    """单子往下翻了大约 off 像素：(格子这时怎么摆, 整只露出来的是哪几格)。
    每次量的都差一点点，翻几十次攒起来小图就对不上了，所以拿中间两行台子的黑边再对准一回。"""
    lay = replace(LIST, top=LIST.top - off)
    first, last = math.ceil((SHOWN[0] - lay.top) / lay.tall), math.floor((SHOWN[1] - lay.top) / lay.tall)
    nudges = np.arange(-1.5, 1.6, .25)
    rims = [np.mean([_outlined(view, icons, x, y + nudge, lay) for x, y in (_centre(n, lay) for n in range((first + 1) * COLS, (first + 3) * COLS))]) for nudge in nudges]
    weight = np.maximum(0, np.array(rims) - .35)            # 对准的前后半个像素都有六成，偏出去一个像素就剩两三成
    nudge = float((weight * nudges).sum() / weight.sum()) + .13 if weight.any() else 0.        # 没翻过的头一屏量出来就是 -0.13
    return replace(lay, top=lay.top + nudge), range(first * COLS, (last + 1) * COLS)


def read_grid(frame, ocr, facts=None, icons=None, boxes=BOXES, off=0.) -> Grid:
    """读左边 30 格和第几间。facts 是奇波资料，icons 是小图，不给就用本机的；boxes 是一共几间。
    筛完的单子不说第几间：上面的奇波来自好几间，看不出各在哪里。off 是它往下翻了大约多少像素（moved 量出来的加在一起）：
    只读整只露出来的那几行，编号接着头一屏往下数；对准以后的写在 Grid.off 里，下一屏从它加起。"""
    view, icons = _view(frame), load_icons() if icons is None else icons
    if view is None or icons is None:
        return Grid()
    facts = data.load() if facts is None else facts
    edges = _sharpen(view.astype(np.float32).mean(2))
    for lay, places in [_rolled(view, icons, off)] if off else [(lay, range(COLS * ROWS)) for lay in (HOME, LIST)]:
        taken = [_taken(view, edges, icons, n, lay) for n in places]
        if taken.count(None) <= len(taken) // 2:            # 先看格子像不像，省得每张画面都去认字
            break
    else:
        return Grid()
    page = _page(view, ocr) if _house(view, ocr) else None
    if page is None or (page == SIFTED) == (lay is HOME):         # 格子和底下那一条说的不是同一屏：正在换
        return Grid()
    slots = [_slot(view, icons, n, page, ocr, facts, lay) if there else Slot(n + 1, BLIND if there is None else Seen(False, .99)) for n, there in zip(places, taken)]
    if page != RELEASE and (opened := _opened(view, icons, lay, places)):         # 放生模式里亮着的是选中要放的，不是点开的
        slots = [replace(slot, picked=slot.slot == opened) for slot in slots]
    return Grid(page, BLIND if page == SIFTED else _box(view, ocr, page, boxes), tuple(slots), LIST.top - lay.top if off else 0.)


# ---------------------------------------------------------------- 单子比一屏长，往下翻着看

def clear_lane(frame):
    """往下翻要按住、要拖过的那一条（LANE）是不是空的。它比一行还长，一路都平，就一定在两列中间，碰不到哪一只。"""
    view, ((x, low), (_, high)) = _view(frame), LANE
    if view is None:
        return False
    strip = _sharpen(view[high - 60:low + 60, x - 60:x + 60].astype(np.float32).mean(2))[44:-44, 44:-44]
    return float(np.abs(strip).max()) < 20                  # 真样本最花的 6，格子上一百多


def moved(before, after):
    """同一张单子先后两张画面，往上走了多少像素；没动是 0。说不准是 None：换了一张、翻过了头，前一屏的已经找不到了。"""
    old, new = (_view(frame) for frame in (before, after))
    if old is None or new is None:
        return None
    old, new = (_sharpen(view[60:950, 110:1030].astype(np.float32).mean(2)) for view in (old, new))
    like = cv2.matchTemplate(new, old[500:800], cv2.TM_CCOEFF_NORMED)[:, 0]        # 拿前一屏靠下的两行，到后一屏里找
    at = int(like.argmax())
    if like[at] < .8 or like[np.abs(np.arange(len(like)) - at) > 20].max() > like[at] - .2:        # 真样本：对的 0.91 以上，第二像的最高 0.43
        return None
    a, b, c = like[at - 1:at + 2] if 0 < at < len(like) - 1 else (0, 1, 0)
    return float(500 - at - (a - c) / (2 * (a - 2 * b + c)))


def at_bottom(frame, grid):
    """拖了没动的时候问：真到底了，还是那一下没拖上。翻过的，到底时最后一行总停在同一个高度；一屏正好放下的本来就翻不动，看底下有没有露头的。"""
    if grid.off > 2:
        return abs(LIST.top - grid.off + LIST.tall * ((grid.slots[-1].slot - 1) // COLS) - BOTTOM) < 3
    view = _view(frame)
    return view is not None and float(np.abs(_sharpen(view.astype(np.float32).mean(2)))[880:950, 110:1030].max()) < 40      # 真样本：露着头的 123 以上，没有的 3


def joined(rows, more):
    """把翻过去以后看到的几只接到前面看到的后面。重着的几只，小图和总评都要一样，还要够一整行；对不上是 None：中间差了几行，后面的就全排错了。
    只在一屏上没看清的不算对不上，用看清的那个。"""
    rows, again = list(rows), [(rows[one.slot - 1], one) for one in more if one.slot <= len(rows)]
    clash = any(len({getattr(one, name).value for one in pair} - {None}) > 1 for pair in again for name in ("species", "score"))
    if clash or sum(a.score.value == b.score.value is not None for a, b in again) < COLS:
        return None
    for one in more:
        if one.slot > len(rows):
            rows.append(one)
        elif _face(rows[one.slot - 1]) is None:
            rows[one.slot - 1] = one
    return rows


# ---------------------------------------------------------------- 右边那一只

def _tab(view):
    """右边现在是哪一页：选中的那半白，另一半灰。没有点开的是 None。"""
    left, right = (view[622:652, x:x + 40].mean() for x in (1262, 1760))
    return "battle" if left > 235 and 100 < right < 180 else "basic" if right > 235 and 100 < left < 180 else None


def _special(view, icons):
    """总评条右边的小图标：金星是闪光，兔头是异色，调色盘是星彩。认出来的以外，那一块要是平的才敢说没有别的：
    正在淡入的、没见过的标记都会留下起伏（真样本里平的地方最多 6，有标记的最少 48）。"""
    rest, seen = np.abs(_sharpen(view[95:151, 1440:1640].astype(np.float32).mean(2)))[14:42], set()
    for key in range(3):
        found = _nearest(view, [icons.marks[key]], 1500, 123, 80, 3)
        if found and found[0][0] <= 22:
            seen.add(key)
            rest[:, max(0, found[0][2] - 1461):found[0][2] - 1418] = 0
    value = {(): 0, (1,): 1, (0,): 2, (0, 1): 3, (2,): 4, (0, 2): 5}.get(tuple(sorted(seen)))
    return BLIND if value is None or rest[:, 50:180].max() > 14 else Seen(value, .97)


def _elements(view, icons):
    """属性圆标的底色。两种属性的是一块左右两色的牌子。"""
    out = []
    for x in (1264, 1309):
        colour = np.median(view[206:209, x - 1:x + 2].reshape(-1, 3), 0)
        gaps = sorted((float(np.abs(colour - want).max()), n) for n, want in enumerate(icons.elements, 1))
        if gaps[0][0] <= 24 and gaps[1][0] > 1.3 * gaps[0][0]:
            out.append(gaps[0][1])
        elif x == 1264:
            return BLIND
    return Seen(tuple(out), .9)


def _names(kind):
    return (kind.name,) if kind else ()


def _name(view, ocr, icons, facts, slot):
    """名字那一栏：写的是种名就能认出物种，不是种名就是用户起的。返回（物种, 昵称, 和格子上那只说不说得通）。"""
    bar = _sharpen(view[140:190, 1290:1480].astype(np.float32).mean(2))
    _, pen, _, (at, _) = cv2.minMaxLoc(cv2.matchTemplate(bar, icons.pen, cv2.TM_CCOEFF_NORMED))
    edge = 1290 + at + icons.pen.shape[1] // 2 - 10         # 名字后面跟着一支笔，别把它也认成字
    text = _text(view, ocr, (1300, 148, edge, 183)) if pen >= .6 and edge > 1320 else ""
    looks = tuple(sid for sid, _ in slot.kinds) if slot else ()
    clear = slot is not None and slot.species.sure >= SURE
    if not text:
        return slot.species if slot else BLIND, BLIND, True
    plain = canonical(text)                         # 识字偶尔把「绒」这样的字认成繁体
    named = facts.named(text) or facts.named(plain)
    if named:
        both = [sid for sid in named if sid in ((slot.species.value,) if clear else looks)] if looks else list(named)
        if len(both) == 1:
            strange = slot is not None and not looks and any(look[0] == both[0] for look in icons.looks)     # 有它的小图，格子上却不是那个样子
            return Seen(both[0], .99 if looks else .8 if strange else .93), Seen("", .97), True
        if both:                                    # 同名、小图也一样：先记一个，不算看清
            return Seen(both[0], .5), Seen("", .97), True
        return BLIND, BLIND, False                  # 写着别的种名：多半是右边还没换过来
    known = [name for sid in looks for name in (*_names(facts.species(sid)), *(f"{w}{n}" for w in ("异色", "星彩") for n in _names(facts.species(sid))))]
    if not known or any(SequenceMatcher(None, plain, name).ratio() >= .5 for name in known):
        return slot.species if slot else BLIND, BLIND, True      # 和种名差一两个字，多半是认错了字
    return slot.species, Seen(text[:40], .95), True


def _ranks(view, x, y):
    """因子条的底色说的是哪档稀有度：灰的 1 和 2，蓝 3，紫 4，金 5，彩 6。"""
    hue, vivid, light = _hue(view, x + 74, y - 8, x + 96, y + 8)
    if vivid < 45:
        return (6,) if light > 240 else (1, 2)
    return (3,) if 95 <= hue <= 118 else (4,) if 122 <= hue <= 150 else (5,) if 10 <= hue <= 32 else ()


def _factors(view, ocr, icons):
    """因子条从左到右、从上到下排，没有空位。返回（[(名字, 编号, 是不是先天)], 是不是每一条都认出来了）。
    名字要在因子表里，底色要和它的稀有度对得上，才算认出来。
    资料里有分数线的每一种都带先天因子，排在第一条：一条都没有的，多半是还没画出来，不能当成没有因子。"""
    rows, gone, clear = [], False, True
    for x, y in FACTORS:
        inside, outside = (np.median(view[a:b, x + 74:x + 96].reshape(-1, 3), 0) for a, b in ((y - 8, y + 9), (y + 19, y + 22)))
        if np.abs(inside - outside).max() < 18:             # 和两行之间的底色一样：这里没有因子（真样本有的最少差 42，没有的最多差 3）
            gone = True
            continue
        text = _text(view, ocr, (x + 90, y - 13, x + 262, y + 14)).replace("・", "·").replace("•", "·").replace(".", "·")
        name = max((name for name in icons.factors if text.endswith(name) and len(text) - len(name) <= 2), key=len, default=None)       # 前面的小图标有时会被认成一个字
        ranks = _ranks(view, x, y)
        fits = [(key, born) for key, rarity, born in icons.factors.get(name, ()) if rarity in ranks]
        key, born = fits[0] if len(fits) == 1 else (None, None)
        clear = clear and key is not None and not gone
        rows.append((name, key, born))
    return rows, clear and bool(rows and rows[0][2])


def _both(here, there, alone=.8):
    """同一样东西右边和格子上各看到一次：一样就更有把握，不一样就是有一边看错了。"""
    if here.value is None or there.value is None:
        only = here if there.value is None else there
        return replace(only, sure=min(only.sure, alone)) if there.value is None else only
    return Seen(here.value, round(min(.99, 1 - (1 - here.sure) * (1 - there.sure)), 3)) if here.value == there.value else BLIND


def _agrees(species, facts, elements, role):
    """认出来的物种，属性和定位要和画面上的一致；不一致就不敢说看清了。"""
    kind = facts.species(species.value)
    clash = kind and (elements.value and kind.element and kind.element not in elements.value or role.value and kind.role and kind.role != role.value)
    return replace(species, sure=min(species.sure, .5)) if clash else species


def _fight(view, ocr, icons, brief):
    """战斗信息那一页：因子和技能。"""
    rows, clear = _factors(view, ocr, icons)
    levels = [int(n) for n in re.findall(r"[Ll][Vv][.·,]?(\d{1,2})", _text(view, ocr, (1340, 724, 1400, 748)) + _text(view, ocr, (1600, 732, 1790, 756)))]
    items = {"factors": Seen(list(dict.fromkeys(key for _, key, _ in rows)), .95) if clear else BLIND,
             "factor_rows": Seen(tuple(rows), .95 if clear else .5), "skill_levels": Seen(tuple(levels), .95 if len(levels) == 4 else .5)}
    if not brief:
        items["skill"] = _word(_text(view, ocr, (1340, 694, 1580, 724)))
    return items


def _about(view, ocr, icons, kind):
    """基础信息那一页：体型、身高、种类、成长期、现在的工种评分。知道是哪一种的，只找它会干的活。"""
    size = re.search(r"体型:?(.{1,3}型)身高:?([\d.]+c?m)", _text(view, ocr, (1280, 745, 1800, 777)))
    race = re.match(r"(.+?族)(.{2,4})$", _text(view, ocr, (1280, 784, 1800, 814)))
    jobs, does = [], {job for job, *_ in kind.labour} if kind else set()
    for key, job in enumerate(JOBS):
        if does and job not in does:
            continue
        stamps = [stamp for stamp in icons.jobs if stamp[0] == key]
        found = _nearest(view, stamps[:1], 1600, 706, 180, 4)           # 先用摆正的那张找到在哪，再按小数位置细看
        found = found and found[0][0] <= 2 * LETTER and _nearest(view, stamps, found[0][2], 706, 2, 3)
        if found and found[0][0] <= LETTER:
            number = _text(view, ocr, (found[0][2] + 14, 692, found[0][2] + 56, 720))
            jobs.append((job, int(number) if number.isdigit() else None))
    return {"body": _word(size and size[1]), "height": _word(size and size[2]), "race": _word(race and race[1]), "stage": _word(race and race[2]),
            "labour": Seen(tuple(jobs), .95) if jobs and all(n is not None for _, n in jobs) and len(jobs) == (len(does) or len(jobs)) else BLIND}


def _word(text):
    return Seen(text, .9) if text else BLIND


def _stats(view, icons):
    """六维字母，按潜能编号排。"""
    middle = icons.sheets["stat"].shape[2] / 2 * STAT
    return [_letter(view, icons.stats, x + middle, y, 4, 2).value for x, y in STATS]


def _numbers(view, ocr, icons, letters):
    """六维现在的数值，按潜能编号排。字母有宽有窄，数字从它右边开始。"""
    out = []
    for (x, y), letter in zip(STATS, letters):
        left = round(x + icons.widths[(letter or 5) - 1] * STAT + 3.5)
        found = re.fullmatch(r"([\d,]+(?:\.\d+)?)%?", _text(view, ocr, (left, round(y) - 10, left + 64, round(y) + 19)))
        out.append(float(found[1].replace(",", "")) if found else None)
    return Seen(tuple(out), .9 if None not in out else .5)


def read_detail(frame, ocr, facts=None, icons=None, brief=False) -> Detail:
    """读右边点开的那一只，并和左边它那一格互相核对。items 里有：

    清单要的 species、special、nickname、level、grade、aptitude、potentials（按潜能编号 1–6）、locked、trained，战斗信息页还有 factors；
    另外 score、cap 等级上限、elements 属性、role 定位、trait 特性、friend 好感等级、stats 六维数值（按潜能编号）。
    战斗信息页多 factor_rows [(名字, 编号, 是不是先天)]、skill 主技能名、skill_levels 四个技能的等级；
    基础信息页多 body 体型、height 身高、race 种类、stage 成长期、labour [(工种, 现在的评分)]。
    工种评分的上限、爱好、家园天赋，这两页都没写，不给。brief：只读清单用得上的，少认七八处字。"""
    view, icons = _view(frame), load_icons() if icons is None else icons
    tab = None if view is None or icons is None else _tab(view)
    if tab is None or not _house(view, ocr):
        return Detail()
    facts = data.load() if facts is None else facts
    opened, cell = _opened(view, icons), None
    if opened:
        cell = _slot(view, icons, opened - 1, HOUSE, ocr, facts)
    species, nickname, fits = _name(view, ocr, icons, facts, cell)
    letter = _letter(view, icons.strips, 1292.3, 124.3, 3, 3)
    score, grade = _score(_text(view, ocr, (1312, 111, 1400, 139)), letter, ((species.value, 1.),) if species.value else (), facts)
    settled = (cell is not None and fits and score.value is not None and score.value == cell.score.value
               and (None in (grade.value, cell.grade.value) or grade.value == cell.grade.value))
    if cell is not None and not settled:                    # 左边已经点了别的，右边还是上一只：两边不能互相作证
        return Detail(tab=tab, items={"score": score, "grade": grade})
    cell = cell or Slot(0)                                  # 点开的那只在别的小屋：没有格子可以对照，下面都只能信一半
    crown, _ = _crown(view, icons, 1283, 165, (0,), 2)
    words = _text(view, ocr, (1240, 190, 1620, 226))
    roles = {facts.label("role", kind.role): kind.role for kind in facts.everyone() if kind.role}
    role = next((name for name in roles if name and name in words), None)
    twice = [re.match(r"(\d{1,3})/(\d{2,3})", _text(view, ocr, (1470, 148, 1536, 183), scale)) for scale in (2, 3)]
    level = next((m for m in twice if m and 1 <= int(m[1]) <= int(m[2])), None)
    letters = _stats(view, icons)
    friend = _text(view, ocr, (1810, 524, 1848, 554))
    items = {"score": score, "grade": _both(grade, cell.grade), "nickname": nickname, "special": _special(view, icons), "elements": _elements(view, icons),
             "role": Seen(roles[role], .95) if role else BLIND, "trait": _word(words.partition(role)[2] if role else ""),
             "level": Seen(int(level[1]), .97 if all(m and m[0] == level[0] for m in twice) else .8) if level else BLIND,
             "cap": Seen(int(level[2]), .9) if level else BLIND,
             "aptitude": _both(Seen(crown, .9) if crown else BLIND, cell.aptitude), "locked": _both(_shut(view, icons.big_lock, 1565, 167, 2), cell.locked),
             "potentials": Seen(letters, .95) if all(letters) else BLIND,
             "friend": Seen(int(friend), .95) if friend.isdigit() and 1 <= int(friend) <= 10 else BLIND}
    items["species"] = _agrees(species, facts, items["elements"], items["role"])
    if items["special"].value is not None and cell.dyed.sure >= SURE and (items["special"].value in (1, 3)) != cell.dyed.value:
        items["special"] = BLIND                            # 右边说是异色，格子上却是平常的颜色（或者反过来）
    items |= _fight(view, ocr, icons, brief) if tab == "battle" else _about(view, ocr, icons, facts.species(species.value))
    if not brief:
        items["stats"] = _numbers(view, ocr, icons, letters)
    grown = (items["friend"].value or 1) > 1 or max(items.get("skill_levels", BLIND).value or (1,)) > 1
    items["trained"] = Seen(True, .95) if grown else BLIND  # 没看出养过，不等于没养过
    return Detail(opened if settled else None, tab, items)


# ---------------------------------------------------------------- 筛出来的单子认回哪一格

KINDS = "异色", "星彩", "闪光"                # 筛选里的三种，一种一张单子。一只可以同时在两张上
ON = {code: {kind for kind in KINDS if kind in name} for code, name in enumerate(SPECIALS)}       # 特殊类型 → 该在哪几张单子上


def _face(slot):
    """拿来认的几样，有一样没读出来是 None。小图、总评这些都一样，几乎不会是两只。"""
    face = tuple(item.value for item in (slot.species, slot.dyed, slot.score, slot.grade, slot.aptitude, slot.locked))
    return None if None in face else face


def _akin(slot, one):
    """像不像同一种。没认出是哪种的，算像。"""
    a, b = ({seen.species.value, *(sid for sid, _ in seen.kinds)} - {None} for seen in (slot, one))
    return not a or not b or bool(a & b)


def _could_be(slot, one):
    """有没读出来的，会不会就是这一只：读出来的几样都不打架。"""
    pairs = [(getattr(slot, name).value, getattr(one, name).value) for name in ("score", "grade", "aptitude", "locked")]
    return _akin(slot, one) and all(a == b or None in (a, b) for a, b in pairs)


def _on(slots, homes, rows):
    """一张单子上有谁：({位置: True 在、False 不在、None 说不准}, 没对上的几只)。"""
    listed, there, left = defaultdict(list), dict.fromkeys(slots, False), []
    for one in rows:
        listed[_face(one)].append(one)
    for place, slot in slots.items():
        if _face(slot) is None and any(_could_be(slot, one) for one in rows):
            there[place] = None
    for face, ones in listed.items():
        mine = homes.get(face, ()) if face else ()
        there.update(dict.fromkeys(mine, len(ones) >= len(mine) or None))       # 长得一样的比单子上的多：分不清是哪几只
        left += ones[len(mine):]
    for one in left:            # 多半是哪一格读错了：可能是它的，都不敢说不在
        rest = [(place, slot) for place, slot in slots.items() if not there[place]]
        there.update(dict.fromkeys([place for place, slot in rest if _could_be(slot, one)] or [
            place for place, slot in rest if _akin(slot, one) or slot.score.value == one.score.value]))
    return there, left


def _in_order(homes, rows):
    """单子是照小屋、格子的先后排的：从头念下来，认回去的位置只会越来越靠后。一模一样的几只，挑说得通的那只算。"""
    last = 0, 0
    for one in rows:
        if places := homes.get(_face(one)):
            last = min((place for place in places if place > last), default=None)
            if last is None:
                return False
    return True


def specials(slots, sheets):
    """单子上的各是仓库里的哪一格：({位置: (特殊类型, 把握)}, 单子和格子对不上的有几只, [哪几张单子的先后和格子对不上])。

    slots：{(小屋, 格子): 读到的那一格}；sheets：{"异色": (单子上的几只, 是不是全在这儿了), …}，没读成的不放。
    特殊的写成普通的，就可能被放生。所以三张都看全了、哪张上都没有、也不会是没对上的那几只，才写普通；说不准的写 (None, 0)。
    先后对不上的当没看全。没看到的不写，留着以前认过的。"""
    homes, there, strays, whole = defaultdict(list), {}, Counter(), {kind for kind, (_, all_here) in sheets.items() if all_here}
    crooked = []
    for place, slot in slots.items():
        if _face(slot):
            homes[_face(slot)].append(place)
    for kind, (rows, _) in sheets.items():
        there[kind], left = _on(slots, homes, rows)
        if not _in_order(homes, [one for one in rows if not any(one is other for other in left)]):
            crooked.append(kind)
            whole.discard(kind)
        strays |= Counter((*(getattr(one, name).value for name in ("species", "score", "grade", "aptitude", "locked")),) for one in left)
    if "异色" in whole and (odd := [place for place, slot in slots.items() if slot.dyed.value and slot.dyed.sure >= SURE and there["异色"][place] is False]):
        there["异色"].update(dict.fromkeys(odd))           # 颜色明摆着是异色，单子上却没有：单子不全，比如还选着别的条件。三张都是这么筛的，都不能信
        strays.update(odd)
        whole = set()
    found = {}
    for place in slots:
        known = {kind: said[place] for kind, said in there.items() if said[place] or said[place] is False and kind in whole}
        ways = [code for code, kinds in ON.items() if all((kind in kinds) == said for kind, said in known.items())]
        if len(ways) == 1:
            found[place] = ways[0], .97
        elif ways and ways[0]:
            found[place] = ways[0], .5                      # 是特殊的，哪一种还说不准
        elif not ways or any(said[place] is None for said in there.values()):
            found[place] = None, 0
    return found, strays.total(), crooked


# ---------------------------------------------------------------- 交给清单

def sights(grid, details=None, special=None):
    """换成 store.take 要的一整屋：[Sight, …]。有一格没看清有没有主就返回 None，重看一遍再交。

    details：{格子: Detail}，有的话一起并进去；store.detail 说那格换了一只、要重读时用得上。special：specials() 认出来的。"""
    if not grid.whole:
        return None
    details, special, box = details or {}, special or {}, grid.box.value
    return [Sight(box, s.slot, s.cells() | ({"special": special[box, s.slot]} if (box, s.slot) in special else {})
                  | (details[s.slot].cells() if s.slot in details else {})) for s in grid.slots if s.taken.value]


# ---------------------------------------------------------------- 按什么顺序看

@dataclass(frozen=True)
class Step:
    """一步。do：key 按一下键，point 点一下，grid 读左边 30 格，detail 读右边。

    box 是这一步做完应该在第几间。每一步做完都要对一下，不是就停下，拿新画面重新定计划。"""
    do: str
    box: int
    why: str
    key: str = ""
    at: tuple = ()              # 点哪里，0–1
    slot: int = 0
    tab: str = ""               # 读右边时要在哪一页


def spot(slot):
    """第几格该点哪里（0–1）：奇波脚边，避开锁和评级条。"""
    x, y = _centre(slot - 1)
    return round(x / 1920, 4), round((y + 18) / 1080, 4)


def _press(box, name, why, **more):
    x, y = SPOTS[name]
    return Step("point", box, why, at=(round(x / 1920, 4), round(y / 1080, 4)), **more)


def _path(at, wanted):
    """要去的几间在一条线上，先走近的那头。从第 1 间往左会不会绕到最后一间没验证过，不绕。"""
    if not wanted:
        return [at]
    low, high, path = min(wanted), max(wanted), [at]
    for end in (low, high) if at - low <= high - at else (high, low):
        path += range(path[-1] + 1, end + 1) if end > path[-1] else range(path[-1] - 1, end - 1, -1)
    return path


def plan_walk(grid, done=(), look=(), boxes=BOXES, tags=False, tabs=("battle",)) -> list:
    """读完整个仓库按什么顺序走：先逐间只读格子，再点开要细看的。只出计划，不发按键。

    grid 是现在的画面（read_grid 的结果）。没看清在第几间、筛选还生效着，都返回空的：前者重看一次，后者先清掉筛选。
    done：已经读过格子的小屋。
    look：要点开的 [(小屋, 格子), …]，就是 Verdict.look 不为空的那些。tabs：点开以后读哪几页。
    tags：进放生模式里读格子，才看得到「骑乘中」这类标记。进去以后只换间，不点任何一只，读完就退出来。"""
    if grid.page in (None, SIFTED) or grid.box.sure < SURE:
        return []
    at, steps, release = grid.box.value, [], grid.page == RELEASE
    todo, wanted = set(range(1, boxes + 1)) - set(done), {}
    for box, slot in sorted(set(look)):
        wanted.setdefault(box, []).append(slot)

    def mode(want):
        nonlocal release
        if want != release:
            steps.append(_press(at, "release" if want else "leave_release", "进放生模式看标记，只看不点" if want else "退出放生模式"))
            release = want

    def walk(boxes):
        nonlocal at
        fresh = set(boxes)
        for box in _path(at, boxes):
            if box != at:
                steps.append(Step("key", box, f"换到第 {box} 间", key="d" if box > at else "a"))
                at = box
            if box in fresh:
                fresh.discard(box)
                yield box
    if grid.page == FILTER:         # 这时按 Esc 会把整个小屋关掉，只能点右上角的返回箭头
        steps.append(_press(at, "back", "收起筛选"))
    if todo:
        mode(tags)
        for box in walk(todo):
            steps.append(Step("grid", box, f"读第 {box} 间的格子"))
    if wanted:
        mode(False)
    tab = ""
    for box in walk(wanted):
        for slot in wanted[box]:
            steps.append(Step("point", box, f"点开第 {slot} 格", at=spot(slot), slot=slot))
            for page in tabs if tab in ("", tabs[0]) else tabs[::-1]:       # 上一只停在哪一页就从哪一页看起，少点一下
                if page != tab:
                    steps.append(_press(box, page, "换到" + {"battle": "战斗信息", "basic": "基础信息"}[page], slot=slot))
                    tab = page
                steps.append(Step("detail", box, f"读第 {slot} 格的细节", slot=slot, tab=page))
    mode(False)
    return steps
