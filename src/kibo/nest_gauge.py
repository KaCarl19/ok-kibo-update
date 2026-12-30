"""从画面上的奇波蛋图标反推人现在的绝对高度。只读画面和本机数据，不产生任何键鼠输入。

附近的奇波蛋在画面上有一个小蛋图标，下面写着人到它的直线距离，比如「49m」。蛋点的准确坐标在数据包的 nests.json 里
（tools/build_nests.py 生成），水平距离从小地图定位来，两边一减就是高度。
用法：每张图一个 NestGauge(数据包)，每一拍 gauge.feed(画面, x, y, 米每像素, 时刻, 推算高度, 推算误差)，
返回 None 或 (高度, 误差)。连着几次读数合起来算，只拿账本的变化把前后的读数接起来：账本自己差了十几米也照样找得回来。
量到的数据和取舍见 docs/spec/nest-gauge.md。
"""
from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np

from src.kibo import game_data, server_digits
from src.kibo.servers import CN, NAMES

# ---- 认图标、读数字。尺寸都按 1080p 的像素写，别的分辨率按高度换算 ----
OVAL = .325              # 图标只出现在以画面中心为中心的椭圆里，半轴是宽、高的这么多倍；贴边的就停在椭圆上
SEED_MIN, SEEDS_MAX = .64, 8     # 缩到三分之一粗找：真图标在 1080p 上最低 0.83，有损小图上最低 0.67；一帧最多细看这么多处
ICON_MIN = .74           # 细看：真图标最低 0.78（刚出现、正在闪光），别的东西最高 0.73
TEXT_MIN, TEXT_GAP = .72, .02    # 数字整串比对：最像的要有这么像，还要比第二名明显
DIGIT_MIN = .62          # 每一位单独也要这么像（真实画面里最差的一位 0.68）：有一位被亮东西盖住时，整串仍可能很像别的数
TOP_M = 199              # 只认到这么远；实际见过的最远 153 米
_FINE = 4                # 画小样时每个像素再分 4 份，图标落在像素格的哪个位置都画得准
_SHELL = 9.5, 12.5       # 蛋壳里面这么大的矩形（半宽、半高）全是图标自己的花纹，不沾背景
_TEXT = -20, 30, 52, 18  # 数字和 m 所在的框：相对图标中心的左、上，宽、高
_PAD = 6

# 图标（缩小一半，蓝绿红三层）和字形（每像素一格）的浓度，0–9。图标是黄花纹的白蛋；数字由本机 61 张深色背景的
# 真实画面平均得来，另外 94 张没参与的画面用来核对，全部读对。每个字从笔位左边 1 像素、图标中心下方 31 像素画起，13 格一行。
_EGG = {
    "b": "000002665300000000067888750000000688888886000006998888888500038977888888720068755688878750288755577557760488865555557764698867766548764"
         "788875555458767788865443347667678844333336675477843333336774266653333347760056666555677750005666667777500000466777764000000003565300000",
    "g": "000002665300000000067888750000000688888886000006998888888500038988888888720068877799888850288877788777760488887777878764698878888768765"
         "798887777668767788877665567767678866656667775477866666657774267765666567760057766666777750005776777777500000467777764000000003565300000",
    "r": "000003665300000000068888750000000698888886000006998888888500038988888888720068888899888860288888888888860498888888888874698889998878775"
         "798988888778777788878777778778688877777777776478877777777774267776777677870057777777788850005777777887500000467778765000000003575300000",
}
_GLYPHS = {
    "0": "00001222100000002588863000002698789830000498523796100169610049830027940002894103893000279500389301017951"
         "03883000179500289300027951027950003894001697201598200038964589500001589998720000013566410000000001100000",
    "1": "00001110000000013676100000026899710000004987971000000363497100000011049710000000004971000000000497100000"
         "00004971000000000497100000000049710000000004971000000000497100000000049710000000002431000000000000000000",
    "2": "00001222100000014788752000004998889610001785225883000035100279400000100028940000000004982000000003895000"
         "10000389610003000379610000300279610000020279731111000169966666500038889999960002444444443000000000000000",
    "3": "00222122121000057777777500006888889950000344457973001000026973000100026963000000026986420000001688997300"
         "00002434796101000000049820100210003883000473000498200169753589610003799999720000024676420000000011100000",
    "4": "00011011111000000004887200000001799820010000497883001000278588300000059638820000028832882001015960288200"
         "00388302883000169655588541028999999997112566666896511000000288300000000028820000000001331000000000000000",
    "5": "00122221221000027787778500003898888850000388433332000039820000000004972221000000597688741000059998899500"
         "00477423698210001200038931000110001794100374000389310169854579710002799999730100024676520000000001100000",
    "6": "00000022200000000047740000000027971000000005983000000002795000000001598432100000389888851000169987898501"
         "02896212697200398300039830039820002883102895001598210169854589601002799999620000014666410000000011100000",
    "7": "01222223221000487888888300048888889830001222236971000000002894000000000597200000000279500000000049720010"
         "10001795000102000498300010300169610002020038830000201016961000020003884000001000233100000100000000000000",
    "8": "00001333200000004788875100003898789950001597312697200169610049820005972126961000168767873000004899985100"
         "00488645785100279400038830038830001795003894100389400169854579720003799999740000024566420000000001000000",
    "9": "00001233200000002688875100002798779951000598312588300179500017950017950001695001696200389500048965579830"
         "00158999996100001355698300000000279500000000169720000000048940000000026961000000002332000000000000000000",
    "m": "00000000000000000000000000000000000000000000000000000000000000000000000000000000111210121000254575356630"
         "02764476447611275016610562127401661056212740166104610274016610561026401551046201220122002210000000000000",
}
_ADVANCE = (11.4, 8.0, 10.9, 10.7, 11.5, 11.2, 11.1, 10.2, 11.2, 11.7)     # 0–9 各占多宽；数字整体居中，m 跟在后面


def _grid(text, rows):
    return np.array([int(c) for c in text], np.float32).reshape(rows, -1) / 9.


_EGG = np.dstack([_grid(_EGG[c], 18) for c in "bgr"]) * 255.
_GLYPHS = {c: _grid(text, 16) for c, text in _GLYPHS.items()}
_SHIFT = 3               # 外服的数字比国服高、低这么多像素以内都找：字体不同，一行字摆的高低也会差一点，没有真画面可以量
_OURS = CN, _GLYPHS, _ADVANCE, (TEXT_MIN, TEXT_GAP), 0, 1
_SAME = *_OURS[:3], (TEXT_MIN, .03), 0, 2        # 和国服同样的字的外服：左右多找一格，还要比第二像的多得多一点。图标认偏将近一个像素的时候，照国服那样找，44 会读成 14
_set = _OURS             # 现在用哪一套：(哪个服, 字形, 各占多宽, (几分像才算, 要比第二像的多几分, 每一位几分像；没写的照 DIGIT_MIN), 上下多找几个像素, 左右找几格：大图一格半个像素，小图四分之一)。没有的是 None


def use_server(lang):
    """玩的是哪个服。没有样板的，图标照认，米数一律读不出来。None 当国服。"""
    global _set
    _set = _book(lang)


@lru_cache(maxsize=8)
def _book(lang):
    found = server_digits.load(lang, server_digits.NEST)
    return (_SAME if lang in NAMES else _OURS) if found == CN else found and (lang, dict(zip("0123456789m", found["glyphs"] / 255)), tuple(map(float, found["ratios"])), tuple(map(float, found["match"])), _SHIFT, 2)


def _draw(canvas, grid, x, y, zoom):
    """小样的左上角画在画布 (x, y) 处，每格占 zoom 个细分；重叠的地方取亮的。"""
    at = np.float32([[zoom, 0, x + (zoom - 1) / 2], [0, zoom, y + (zoom - 1) / 2]])
    np.maximum(canvas, cv2.warpAffine(grid, at, canvas.shape[1::-1], flags=cv2.INTER_CUBIC), out=canvas)


def _shoot(canvas, k, w, h, x, y):
    """画布在 k 倍大小（k = 画面高 / 1080）的画面上是什么样：左上角在画布 (x, y) 的 w×h 像素，每个像素取平均。"""
    step = _FINE / k
    n = max(1, round(step))
    at = np.float32([[step / n, 0, x + (step / n - 1) / 2], [0, step / n, y + (step / n - 1) / 2]])
    dots = cv2.warpAffine(canvas, at, (w * n, h * n), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)
    return cv2.resize(dots, (w, h), interpolation=cv2.INTER_AREA)


@lru_cache(maxsize=1)
def _egg_canvas():
    canvas = np.zeros((36 * _FINE, 30 * _FINE, 3), np.float32)
    _draw(canvas, _EGG, 0, 0, 2 * _FINE)
    return canvas


@lru_cache(maxsize=1)
def _seed():
    """粗找用的小块：三分之一大小，蓝绿平均。花纹在蓝里最明显，红里几乎看不见。"""
    return _shoot(_egg_canvas(), 1 / 3, 7, 9, (15 - 10.5) * _FINE, (18 - 13.5) * _FINE)[:, :, :2].mean(2)


@lru_cache(maxsize=8)
def _shells(k):
    """细看用的蛋壳内部。小图一个像素顶三个，图标落在像素格的哪个位置差别很大，要多备几张。"""
    n = 1 if k > .7 else 4
    w, h = (2 * round(v * k) + 1 for v in _SHELL)
    spots = [((i + .5) / n - .5, (j + .5) / n - .5) for i in range(n) for j in range(n)]
    return [(fx, fy, _shoot(_egg_canvas(), k, w, h, (15 - (w / 2 + fx) / k) * _FINE, (18 - (h / 2 + fy) / k) * _FINE)) for fx, fy in spots]


def _words(k):
    """现在这一套的。没有是 None。"""
    return _set and _written(k, _set[0])


@lru_cache(maxsize=4)
def _written(k, lang):
    """0 到 199 各写出来是什么样：(每个像素分几档, 宽, 高, {落在哪一档: 一行一个数，已减均值、归一})。约占 3 MB。"""
    _, glyphs, advance, *_ = _book(lang)
    left, top, wide, tall = _TEXT
    n, w, h = 2 if k > .7 else 4, math.ceil(wide * k), math.ceil(tall * k)
    rows = {(i, j): [] for i in range(n) for j in range(n)}
    for metres in range(TOP_M + 1):
        canvas = np.zeros(((tall + 2 * _PAD) * _FINE, (wide + 2 * _PAD) * _FINE), np.float32)
        digits = [int(c) for c in str(metres)]
        x = -sum(advance[d] for d in digits) / 2
        for name, step in [*((str(d), advance[d]) for d in digits), ("m", 0.)]:
            _draw(canvas, glyphs[name], (x - 1 - left + _PAD) * _FINE, (31 - (len(glyphs[name]) - 16) / 2 - top + _PAD) * _FINE, _FINE)      # 外服的字形格子上下各多两行：日服的字高
            x += step
        for i, j in rows:
            rows[i, j].append(_shoot(canvas, k, w, h, (_PAD - i / n / k) * _FINE, (_PAD - j / n / k) * _FINE).ravel())
    banks = {}
    for key, bank in rows.items():
        bank = np.stack(bank)
        bank -= bank.mean(1, keepdims=True)
        banks[key] = bank / np.linalg.norm(bank, axis=1, keepdims=True)
    return n, w, h, banks


def _seeds(frame, k):
    """可能是图标的地方，像的在前：[(x, y)]。只在椭圆里找，小地图、队伍、按键提示都在椭圆外。"""
    h, w = frame.shape[:2]
    a, b, edge = OVAL * w, OVAL * h, 18 * k
    x0, y0 = int(w / 2 - a - edge), int(h / 2 - b - edge)
    part = frame[y0:math.ceil(h / 2 + b + edge), x0:math.ceil(w / 2 + a + edge), :3]
    size = round(part.shape[1] / k / 3), round(part.shape[0] / k / 3)
    tiny = part if part.shape[1::-1] == size else cv2.resize(part, size, interpolation=cv2.INTER_AREA)
    score = cv2.matchTemplate(cv2.transform(tiny, np.float32([[.5, .5, 0]])).astype(np.float32), _seed(), cv2.TM_CCOEFF_NORMED)
    rows, cols = np.nonzero((score >= SEED_MIN) & (score >= cv2.dilate(score, np.ones((5, 5), np.uint8))))
    zx, zy = part.shape[1] / size[0], part.shape[0] / size[1]
    found = [(float(score[j, i]), x0 + (i + 3.5) * zx, y0 + (j + 4.5) * zy) for j, i in zip(rows, cols)]
    inside = [(s, x, y) for s, x, y in found if math.hypot((x - w / 2) / (a + 4 * k), (y - h / 2) / (b + 4 * k)) <= 1]
    return [(x, y) for _, x, y in sorted(inside, reverse=True)[:SEEDS_MAX]]


def _top(before, at, after):
    """三个相邻的分数，最高点离中间那个多远。"""
    bend = before - 2 * at + after
    return .5 * (before - after) / bend if bend < -1e-9 else 0.


def _centre(frame, x, y, k):
    """图标中心准确在哪；不是图标返回 None。"""
    best, reach = (ICON_MIN, None), max(2, round(2.5 * k))
    for fx, fy, shell in _shells(k):
        h, w = shell.shape[:2]
        x0, y0 = round(x - w / 2) - reach, round(y - h / 2) - reach
        part = frame[max(0, y0):y0 + h + 2 * reach, max(0, x0):x0 + w + 2 * reach, :3]
        if part.shape[:2] != (h + 2 * reach, w + 2 * reach):
            continue
        score = cv2.matchTemplate(part.astype(np.float32), shell, cv2.TM_CCOEFF_NORMED)
        _, high, _, (i, j) = cv2.minMaxLoc(score)
        if high > best[0]:
            if len(_shells(k)) == 1 and 0 < i < score.shape[1] - 1 and 0 < j < score.shape[0] - 1:
                fx, fy = _top(*score[j, i - 1:i + 2]), _top(*score[j - 1:j + 2, i])
            best = high, (x0 + i + w / 2 + fx, y0 + j + h / 2 + fy)
    return best[1]


def _alike(a, b):
    a, b = a - a.mean(), b - b.mean()
    size = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float((a * b).sum()) / size if size > 1e-6 else 0.


def _metres(frame, x, y, k):
    """图标下面写着多少米。数字相对图标的位置是固定的，直接拿 0 到 199 的整串去比（蛋就在脚下时写的是 0，原来没有它，会认成 8）；不够像、分不出高下都返回 None。
    取三个通道里最暗的：字是纯白的，彩色背景在这上面都会变暗。"""
    known = _set
    if known is None:
        return None
    n, w, h, banks = _written(k, known[0])
    _, _, advance, (sure, gap, *each), shift, side = known
    shift = round(shift * k * n)
    left, top = round((x + _TEXT[0] * k) * n), round((y + _TEXT[1] * k) * n)
    score, first = np.full(TOP_M + 1, -1., np.float32), None
    for gx in range(left - side, left + side + 1):
        for gy in range(top - 1 - shift, top + 2 + shift):
            x0, y0 = gx // n, gy // n
            part = frame[max(0, y0):y0 + h, max(0, x0):x0 + w, :3]
            if part.shape[:2] != (h, w):
                continue
            ink = part.min(2).astype(np.float32)
            flat = ink.ravel() - ink.mean()
            size = float(np.linalg.norm(flat))
            if size > 1.:
                bank = banks[gx - x0 * n, gy - y0 * n]
                here = bank @ (flat / size)
                if here.max() > score.max():
                    first = ink, bank, (gx - x0 * n) / n
                score = np.maximum(score, here)
    second, best = np.partition(score, -2)[-2:]
    if best < sure or best - second < gap:
        return None
    ink, bank, start = first
    metres = int(score.argmax())
    word, digits = bank[metres].reshape(h, w), [int(c) for c in str(metres)]
    at = start - (_TEXT[0] + sum(advance[d] for d in digits) / 2) * k
    for digit in digits:
        cell = slice(max(0, math.floor(at)), math.ceil(at + advance[digit] * k))
        if _alike(ink[:, cell], word[:, cell]) < (each[0] if each else DIGIT_MIN):
            return None
        at += advance[digit] * k
    return metres


def marks(frame):
    """画面上所有认得出的蛋图标：[(x, y, 米)]，x、y 是图标中心的像素。米数读不准的写 None，不猜。"""
    if frame is None or getattr(frame, "ndim", 0) != 3 or frame.shape[0] < 300 or frame.shape[1] < 400 or frame.shape[2] < 3:
        return []
    k = frame.shape[0] / 1080
    found = []
    for seed in _seeds(frame, k):
        spot = _centre(frame, *seed, k)
        if spot is not None and all(math.dist(spot, other[:2]) > 8 * k for other in found):
            found.append((*spot, _metres(frame, *spot, k)))
    return found


def read(frame):
    """读得准米数的蛋图标：[(x, y, 米)]。"""
    return [mark for mark in marks(frame) if mark[2] is not None]


# ---- 反推高度 ----
LAG_S = .17              # 小地图上的位置比画面慢这么多（两张图分别拟合：0.18、0.16 秒）
STALE_S = .35            # 位置这么久没变过：定位卡住了，或者刚停下，说不准人在哪，这一拍不用
FAST_MPS = 14.           # 位置走得比这还快：传送、认错位置
CUT_M = .5               # 画面上的数字是去尾的，真实距离平均多半米
SIDE_M = .6              # 补上慢的那一段以后，水平位置还差这么多
SEEN_M = 180.            # 最近的蛋点都比这远：不用看画面
KEEP_S = 12.             # 合起来算的读数最多隔这么久
LOOK_S = .15             # 位置每秒更新七八次，看得比这勤也没有新东西
NEED, SPAN_S = 3, 1.5    # 至少这么多个读数说得通、前后隔了这么久才给（挤在一起的读数几乎是同一个），而且说不通的不超过三成
DRIFT = .15              # 斜着升降时账本每走 1 米约差这么多：隔着升降的旧读数按这个放宽
OFF_M, STEP_M = 150., .25        # 在推算上下这么大的范围里找。原来 45 米：镜头没放平那一趟差了 45 到 70 米，一直找不着
FAR_M, SAME_M = 25., 10.         # 一下子要改这么多：再等一眼不同的读数，两次说的差不到 10 米才给
LOWER_M = 45.                    # ……说人比推算的低、差不到这么多的不等：正往山上撞，顶住了读数又不变，等不来第二眼
HOME_MOST, LEAN_MOST = 8., 16.   # 往推算那边靠，最多靠这么多分：差得再远，读数说得清时照样信读数
CAP = 9.                 # 一个读数最多扣这么多分：离谱的读数不会把结果带偏
FIT = 4.                 # 扣分在这以内（差不到两倍误差）算说得通
RIVAL = 8.               # 另一个高度也说得通、总分差不到这么多：说不清是哪个，不给
USUAL_M = 6.             # 账本通常差在这以内：几个高度都说得通时先挑离它近的
UNDER_M = 3.             # 人不会比脚下的地面还低这么多
BASE_M, LEAN_M = .7, .5  # 误差的底数：图标比蛋点高一截、距离也不是从脚底量起，两样抵掉后净差 0，但只量到这么准。
                         # 位置若一直偏半米，离得越远、越差不多高，算出来的高度偏得越多
WORST_M = 6.             # 误差比这大就不给
CLIMB_MPS, SLACK_M = 12., 2.     # 推算变得比这还快：中途被重新定准过
_OFFS = np.arange(-OFF_M, OFF_M + STEP_M / 2, STEP_M)
_HOME = np.minimum(2 * np.log1p((_OFFS / USUAL_M) ** 2), HOME_MOST)     # 人和蛋点差不多高时，一大段高度都说得通：往账本那边靠一点。读数说得清时几乎不起作用


def load_spots(data):
    """这张图所有蛋点的世界坐标 [(x, 高度, z)]，从同一版本的数据包里读；没有就是空的。"""
    for _, folder, manifest in game_data.packages():
        if str(manifest["version"]) == data.version:
            try:
                rows = json.loads((folder / "nests.json").read_text(encoding="utf-8"))[data.region]
                return [(float(r["x"]), float(r["y"]), float(r["z"])) for r in rows]
            except (OSError, ValueError, KeyError, TypeError):
                return []
    return []


@dataclass(eq=False)
class _Reading:
    t: float
    metres: int
    away: np.ndarray     # 可能是它的蛋点，各离人多远（水平，米）
    tops: np.ndarray     # 它们各有多高
    guess: float         # 当时账本推算的高度
    travel: float        # 当时一共升降过多少米
    loose: float         # 当时的水平位置另外还差多少


class NestGauge:
    """一张图一个。feed 每一拍喂一次，返回 None 或 (现在的高度, 误差)。
    x、y 传定位给的原样，不要先往前推；时刻、推算高度和误差传账本现在的。账本被重新定准以后误差会变小，
    这里看到就把之前的读数作废重攒，所以每个读数只会用一次。
    note 是最近一拍的经过，写进跑图记录里方便事后核对。"""

    def __init__(self, data, spots=None, look=None):
        """look：换掉认图标的那一步（模拟里没有画面，直接给米数）。"""
        self.data, self.note, self._look = data, {}, look
        rows = load_spots(data) if spots is None else spots
        self._spots = np.array([(*data.pixel(x, z), y) for x, y, z in rows], np.float64).reshape(-1, 3)
        self._trail = deque()        # 位置每次变化的 (时刻, x, y)
        self._reads = deque()
        self._last = None            # 上一拍的 (时刻, 推算高度, 误差)
        self._travel, self._looked = 0., -math.inf
        self._far = None             # 上一眼说差得很远：(读到的米数, 差多少)
        if len(rows):
            _words(1.)               # 先备好，免得飞着的时候卡 0.3 秒

    def feed(self, frame, x, y, scale, t, guess, sigma):
        self.note = {}
        try:
            x, y, scale, t, guess, sigma = map(float, (x, y, scale, t, guess, sigma))
        except (TypeError, ValueError):
            x = math.nan                                  # 没定位上、账本不知道高度
        if not len(self._spots) or not all(map(math.isfinite, (x, y, scale, t, guess, sigma))):
            self._last = None
            return None
        self._check_ledger(t, guess, sigma)
        where = self._where(x, y, scale, t)
        if where is None or 0 <= t - self._looked < LOOK_S:
            return None
        px, py, loose = where
        away = np.hypot(self._spots[:, 0] - px, self._spots[:, 1] - py) * scale
        if away.min() > SEEN_M:
            return None
        self._looked = t
        found = [metres for _, _, metres in (self._look or read)(frame)]
        for metres in found:
            near = away <= metres + 4.
            self._reads.append(_Reading(t, metres, away[near], self._spots[near, 2], guess, self._travel, loose))
        if not found:
            return None
        self.note = {"eggs": found}
        got = self._solve(x, y, guess, sigma)
        return got and self._sure(found, got, got[0] - guess)

    def _sure(self, found, got, off):
        """差得很远的，要两眼不同的读数都这么说：找的范围大，偶尔会凑巧对上。"""
        if -LOWER_M <= off < FAR_M:
            self._far = None
            return got
        before = self._far
        if before is None or abs(off - before[1]) > SAME_M:
            self._far = found, off
        elif sorted(before[0]) != sorted(found):
            self._far = None
            return got
        return self._no("差得太远，再看一眼")

    def _check_ledger(self, t, guess, sigma):
        before, self._last = self._last, (t, guess, sigma)
        if before is None or sigma < before[2] - .05 or abs(guess - before[1]) > CLIMB_MPS * (t - before[0]) + SLACK_M:
            self._reads.clear()
            self._far = None
        else:
            self._travel += abs(guess - before[1])
        while self._reads and t - self._reads[0].t > KEEP_S:
            self._reads.popleft()

    def _where(self, x, y, scale, t):
        """拍下画面时人在哪（位置慢半拍，按刚才的速度补上），和另外还差多少米；说不准时返回 None。"""
        trail = self._trail
        if trail and t < trail[-1][0]:
            trail.clear()
        if not trail or trail[-1][1:] != (x, y):
            trail.append((t, x, y))
        seen = trail[-1][0]
        while seen - trail[0][0] > 1.8:
            trail.popleft()
        then, x0, y0 = trail[0]
        if t - seen > STALE_S:
            return None
        if seen - then < .3:
            return x, y, 1.5                              # 刚开始，还不知道往哪边飞
        vx, vy = (x - x0) / (seen - then), (y - y0) / (seen - then)
        speed = math.hypot(vx, vy) * scale
        late = LAG_S + t - seen
        return (x + vx * late, y + vy * late, .3 * speed * (t - seen)) if speed <= FAST_MPS else None

    def _misfit(self, r):
        """推算要是差 _OFFS 那么多，这个读数各扣几分；是对着哪个蛋点算的。"""
        if not len(r.away):
            return np.full(len(_OFFS), CAP), np.zeros(len(_OFFS), int)
        rise = r.guess + _OFFS - r.tops[:, None]
        far = np.maximum(np.hypot(r.away[:, None], rise), 1.)
        spread = .29 ** 2 + ((SIDE_M + r.loose) * r.away[:, None] / far) ** 2 + (DRIFT * (self._travel - r.travel) * rise / far) ** 2
        loss = (r.metres + CUT_M - far) ** 2 / spread
        which = loss.argmin(0)
        return np.minimum(loss[which, np.arange(len(_OFFS))], CAP), which

    def _solve(self, x, y, guess, sigma):
        """推算差多少，才能把最近所有读数一起解释通。巢是哪个、人在它上面还是下面，都在这一步一起定出来。"""
        fits = [self._misfit(r) for r in self._reads]
        total = _HOME + np.sum([loss for loss, _ in fits], 0)
        floor = self.data.ground.at(*self.data.world(x, y))
        if floor is not None:
            total[guess + _OFFS < floor - UNDER_M] = math.inf
        ranked = total + np.minimum((_OFFS / max(USUAL_M, sigma)) ** 2, LEAN_MOST)
        low = np.zeros(len(total), bool)
        low[1:-1] = (total[1:-1] <= total[:-2]) & (total[1:-1] <= total[2:]) & np.isfinite(total[1:-1])
        if not low.any():
            return self._no("没有说得通的高度")
        i = int(np.where(low, ranked, math.inf).argmin())
        best = total[i]
        ridge = np.concatenate([np.maximum.accumulate(total[i::-1])[::-1], np.maximum.accumulate(total[i:])[1:]])   # 从 i 走过去要翻多高的坎
        close, wide = np.nonzero(ridge <= best + 1)[0], np.nonzero(ridge <= best + 4)[0]
        weight = np.exp(-.5 * (total[wide] - best))
        off = float(_OFFS[wide] @ weight / weight.sum())
        at = round((off + OFF_M) / STEP_M)
        good = [(r, which[at]) for r, (loss, which) in zip(self._reads, fits) if loss[at] <= FIT]
        self.note.update(used=len(good), off=round(off, 1))
        if len(good) < max(NEED, .7 * len(fits)) or good[-1][0].t - good[0][0].t < SPAN_S:
            return self._no("说得通的读数还不够")
        apart = ridge >= np.maximum(best, total) + 1
        if apart.any() and ranked[apart].min() < ranked[i] + RIVAL:
            return self._no("两个高度都说得通")
        rise = np.array([abs(r.guess + off - r.tops[k]) for r, k in good])
        lean = np.sqrt(rise ** 2 + 2 * LEAN_M * np.array([r.away[k] for r, k in good])) - rise     # 位置偏半米，各自让高度差多少
        weight = 1 / np.maximum(lean, .1) ** 2
        spread = max(STEP_M / 2, (_OFFS[close[-1]] - _OFFS[close[0]]) / 2, (_OFFS[wide[-1]] - off) / 2, (off - _OFFS[wide[0]]) / 2)
        error = math.hypot(spread, (weight @ lean) / weight.sum(), BASE_M)
        self.note["error"] = round(error, 1)
        return (guess + off, error) if error <= WORST_M else self._no("误差太大")       # 都是纯 float：账本只收这个

    def _no(self, why):
        self.note["why"] = why
        return None
