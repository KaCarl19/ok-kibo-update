"""认每天刷新的宝箱：镜头压到底往下看，深蓝的箱子外面绕着一圈淡紫色光圈。约定见 docs/spec/chests.md。

2026-12-24 弗利斯一趟，骑蝴蝶、离箱底 11 到 21 米拍的。只看画面，不发按键。
翅膀、身子会把箱子整个盖住，所以「没有」只在看得见那块地的时候才说；盖着的一律「没看清」，换个方向再看。
光圈多宽是固定的，宽窄就是远近：高度推错了靠它改回来。"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math
import re

import cv2
import numpy as np

from .look_down import BEHIND_M, FOCAL, _C, _S, offset, project

TALL = 360                             # 缩到这么高再找
WIDE_M = 2.03                          # 光圈真宽几米，照片上量的
NEAREST, FARTHEST = 3., 40.            # 只认人下面这么远的
BAND = (-.45, .45), (-.02, .48)        # 只在这一块里找（u、v）：箱子差不多总在画面正下方
SECTORS, LIT, TINT, STEP = 16, 4., -8., 1.07      # 一圈分几段；一段比里外两边都紫出 LIT、自己也不发绿（TINT）才算亮
RING, FAINT = .58, .44                 # 亮的段数到这么多才是光圈；到这么多像光圈，不敢说没有
FAINT_DEEP = .35                       # 只是像的，大小也要和账上差不到这几成（另加账的误差）才拦着：石头缝、草里总能凑出一个大小不对的
NESTED = .15                           # 外面那道只差这么点，就照外面的
CORE = .42                             # 正中这么多是深蓝的
COVERED = .12                          # 那块地被盖住这么多，就不算看得见：光圈露一条边也不能当成没有
SURE_M, NEAR_M = 4., 2.                # 高度账误差不到 SURE_M 时，就在该在的地方 NEAR_M 以内找，露出一段弧也认
ARC, OPEN = .72, 5                     # 露出来的段里亮到这么多、亮的不少于这么多段，才算那一段弧
BESIDE_M, WHOLE, KERNEL, LIGHTER = 1., .85, .35, 10.       # 就在该在的地方这么近，亮到 WHOLE、正中 KERNEL 是深蓝的，不管紫不紫、像不像翅膀都认；比里外亮出 LIGHTER 也算亮
WELL_UP_M = 10.                        # 比箱底高出这么多才这样找：再低，翅膀上的眼斑、身子自己就能凑出一整圈
BODY = .15, .19                        # 从背后看，人的腿和垂下来的飘带就在正中左右、上下这么一块里：圈的正中落在这里的不算（2026-12-24、25 空地照片 100803_2、100810）
GAP, GAP_DEEP = .50, .25               # 同样近、深浅差不到这几成的，亮五成也认：树枝挡掉小半边。误认多不多见 docs/spec/chests.md
STRAY_M = 1.8                          # 位置当场认出来、高度可信、又在 WELL_UP_M 以上看的，离该在的地方比这还远就不信：真的 45 处最远 1.55 米（2026-12-24、25 实机）
APART_M, DEEP_M = 3.5, 5.              # 光圈说的位置、高度和账上最多差这么多（高度另加账的误差）
SOLID = .74                            # 一整圈亮到这么多、正中又有深蓝的箱子：高度和账上差多少都信它，账会错几十米（碰到树顶当成碰到地面，2026-12-24 实机）。压在按键上的不算：花加「G」键凑出过 0.81
OPEN_DEG, OPEN_V = 45., .12            # 从蝴蝶正面看，身子下面左右各这么多度、比 OPEN_V 低的那一块，翅膀怎么都盖不到
SAME, MOSTLY = .3, .2                  # 那一块里发白、发黑的占到 MOSTLY，才当是夜里、雾里、晒着的地；和那块地的中位亮度差不到 SAME 的才放过，一团更黑更白的还是盖着
GLOW = .3                              # 在那一块里，光圈比地亮多少也算进去一点：起雾、太阳晒着的时候它发白，不怎么紫
HUD = ((-.89, -.17, -.50, -.05), (.50, .89, -.50, -.04), (.60, .89, .03, .28), (-.89, -.62, .33, .50), (.62, .89, .33, .50),
       (-.15, .28, .40, .50), (.10, .29, .19, .30))        # 按键、头像、体力条（u 从到、v 从到）


@dataclass(frozen=True)
class Ring:
    u: float                           # 离画面正中，按画面高算，和 look_down 一样
    v: float
    wide: float
    score: float                       # 一圈里亮了几成


class Rings(tuple):
    """一眼里的光圈，好的在前。bare：哪里看得见地（没被翅膀、身子盖着）；purple：每一点有多紫，照账上的位置再去细看；plain：没动过的（多紫、多亮、是不是深蓝）。"""
    bare = purple = plain = None


def _purple(image):
    blue, green, red = (part.astype(np.float32) for part in cv2.split(image))
    return (blue + red) / 2 - green


def _covering(image, ground=None):
    """蝴蝶的翅膀和身子：发白的浅青、浅粉，和近乎黑的深蓝。ground 是翅膀盖不到的那一块（见 _open）：那里整片都发白、发黑就是地本来的样子；
    树叶、自己的奇波照样盖得到，只有一团发白、发黑的，还是盖着（2026-12-24 拿旧照片贴上去试的）。"""
    hue, much, light = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    wing = (light > 178) & (much < 105) & ((hue > 75) & (hue < 175) | (much < 30))
    ribbon = (hue > 98) & (hue < 118) & (much > 85) & (much < 170) & (light > 105)
    dark = light < min(62., .8 * float(np.median(light)))         # 夜里地也是黑的，要比四周还黑才是身子
    if ground is not None:
        same = ground & (np.abs(light / max(1., float(np.median(light[ground]))) - 1) < SAME)
        wing, ribbon, dark = (kind & ~same if kind[ground].mean() > MOSTLY else kind for kind in (wing, ribbon, dark))
    return cv2.morphologyEx((wing | ribbon | dark).astype(np.float32), cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))      # 光圈自己也发白，它细，这一下就去掉了


@lru_cache(maxsize=64)
def _disk(size, inner, outer):
    y, x = np.mgrid[-size:size + 1, -size:size + 1]
    far = np.hypot(x, y)
    kernel = ((far >= inner) & (far < outer)).astype(np.float32)
    return kernel / max(1., kernel.sum())


def _open(tall, across, body):
    """翅膀盖不到的那一块。body 是身子比镜头往右转了多少度，不知道是 None。
    人停着转镜头，蝴蝶不跟着转：镜头转到它正面（180 度），两边翅膀都往上翘，身子下面全露着。站在它背后、侧面看，翅膀正好压在正下方
    （2026-12-24 照 200 张照片量的）。夜里的草、太阳晒着的石头、雾，照颜色会当成翅膀，这一块里要另外看（见 _covering）。"""
    if body is None:
        return None
    aside = body % 360 - 180                                    # 偏离正面多少度，那一边的翅膀就压下来多少
    if abs(aside) >= OPEN_DEG:
        return None
    y, x = np.mgrid[:tall, :across]
    u, v = (x - across / 2) / tall, (y - tall / 2) / tall
    way = np.degrees(np.arctan2(u, v))
    return (v > OPEN_V) & (way < OPEN_DEG - aside) & (way > -OPEN_DEG - aside)


@lru_cache(maxsize=4)
def _sector():
    turn = np.linspace(0, 2 * math.pi, SECTORS * 4, endpoint=False)
    return np.cos(turn), np.sin(turn)


def _lit(purple, over, x, y, r, most=.5):
    """一圈里有几成的段是亮的：比里面、外面都紫。圈不很圆，每一段在宽窄上都让一点。"""
    cos, sin = _sector()
    far = np.arange(.50, 1.42, .06)
    px, py = x + np.outer(far * r, cos), y + np.outer(far * r, sin)
    read = lambda image: cv2.remap(image, px.astype(np.float32), py.astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).reshape(len(far), SECTORS, 4).mean(2)
    seen, wing = read(purple), read(over)[far > .78].mean(0)                         # 翅膀上的花纹不算
    on, inside, outside = seen[(far > .78) & (far < 1.12)].max(0), seen[far < .72].mean(0), seen[far > 1.2].mean(0)
    lit = (on - np.maximum(inside, outside) > LIT) & (on > TINT) & (wing < most)
    return float(lit.mean()), int(lit.sum()), int((wing < most).sum())


def rings(frame, body=None) -> Rings:
    """镜头压到底时，画面上像光圈的。body 是身子比镜头往右转了多少度。"""
    scale = TALL / frame.shape[0]
    image = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    tall, across = image.shape[:2]
    ground = _open(tall, across, body)
    raw, over = np.clip(_purple(image), -40, 60), _covering(image, ground)
    purple = raw
    hue, much, light = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    if ground is not None:
        purple = np.clip(purple + np.float32(GLOW) * ground * (light.astype(np.float32) - np.median(light[ground])), -60, 90).astype(np.float32)
    blue = ((hue > 100) & (hue < 128) & (much > 70) & (light > 45) & (light < 205)).astype(np.float32)
    left, right = (round(across / 2 + u * TALL) for u in BAND[0])
    top, foot = (round(tall / 2 + v * TALL) for v in BAND[1])
    found, wide = [], FOCAL * WIDE_M / (BEHIND_M + FARTHEST)
    while wide < FOCAL * WIDE_M / (BEHIND_M + NEAREST * _S) * 1.1:
        r = wide * TALL / 2
        size = int(r * 1.4) + 1
        a, b, c, d = max(0, top - size), min(tall, foot + size), max(0, left - size), min(across, right + size)
        part = purple[a:b, c:d]
        on = cv2.filter2D(part, -1, _disk(size, r * .80, r * 1.03))
        gap = np.minimum(on - cv2.filter2D(part, -1, _disk(size, r * .56, r * .74)), on - cv2.filter2D(part, -1, _disk(size, r * 1.12, r * 1.36)))
        core = cv2.filter2D(blue[a:b, c:d], -1, _disk(size, 0, max(1., r * .30)))
        for box in True, False:                                 # 箱子被树枝挡住的，光圈还露着：只当像，不当是
            field = np.where(core > CORE, gap, -99) if box else np.where(core > CORE, -99, gap)
            for _ in range(4):
                y, x = np.unravel_index(field.argmax(), field.shape)
                if field[y, x] < 3:
                    break
                cv2.circle(field, (int(x), int(y)), max(2, int(r)), -99, -1)
                if top <= y + a <= foot and left <= x + c <= right:
                    score = _lit(purple, over, x + c, y + a, r)[0]
                    found.append((score if box else min(score, RING - .01), float(x + c), float(y + a), wide))
        wide *= STEP
    kept = []
    for score, x, y, wide in sorted(found, reverse=True):
        if score < FAINT:
            break
        for n, other in enumerate(kept):
            if math.hypot(x - other[1], y - other[2]) <= max(wide, other[3]) * TALL / 2:
                if wide > other[3] and score >= max(RING, other[0] - NESTED):       # 光圈里外两三道，照最外面那道量宽窄
                    kept[n] = other[0], x, y, wide
                break
        else:
            kept.append((score, x, y, wide))
    out = Rings(Ring((x - across / 2) / TALL, (y - tall / 2) / TALL, wide, score) for score, x, y, wide in kept)
    out.bare, out.purple, out.plain = 1 - over, purple, (raw, cv2.cvtColor(image, cv2.COLOR_BGR2GRAY).astype(np.float32), blue)
    return out


def depth(ring) -> float:
    """照光圈的宽窄和它在画面上的高低，箱子在人下面几米。"""
    deep = FOCAL * WIDE_M / ring.wide
    return (deep - BEHIND_M) * _S + ring.v / FOCAL * deep * _C


def clear(u, v) -> bool:
    """这一点没被体力条、按键、头像压着。"""
    return abs(u) < .86 and abs(v) < .47 and not any(a <= u <= b and c <= v <= d for a, b, c, d in HUD)


def _bare(seen, u, v, wide) -> bool:
    """那块地看得见没有。"""
    if seen.bare is None:
        return False
    tall, across = seen.bare.shape
    x, y, r = across / 2 + u * tall, tall / 2 + v * tall, max(4., wide * tall * .75)
    part = seen.bare[max(0, int(y - r)):int(y + r) + 1, max(0, int(x - r)):int(x + r) + 1]
    return part.size > 0 and float(part.mean()) > 1 - COVERED


def _arc(seen, dx, dz, below, near=math.inf):
    """账信得过的时候，照该有的大小在该在的地方找：翅膀盖掉一半，露出来的那几段都亮就算。离得不到 near 米的先挑。没有是 None。"""
    if seen.purple is None:
        return None
    tall, across = seen.purple.shape
    solid = cv2.morphologyEx(1 - seen.bare, cv2.MORPH_CLOSE, np.ones((17, 17), np.uint8))        # 翅膀上的花纹、边上那一条都不许当成弧
    over, best = cv2.dilate(solid, np.ones((5, 5), np.uint8)), None
    for high in (below * .85, below, below * 1.15):
        reach = NEAR_M + .5
        for right in np.arange(-reach, reach + .01, .5):
            for ahead in np.arange(-reach, reach + .01, .5):
                if math.hypot(right, ahead) > reach:
                    continue
                u, v = project(dx + right, dz + ahead, high)
                wide = FOCAL * WIDE_M / (BEHIND_M + high * _S + (dz + ahead) * _C)
                share, lit, bare = _lit(seen.purple, over, across / 2 + u * tall, tall / 2 + v * tall, wide * tall / 2, .25)
                if lit >= OPEN and lit >= ARC * bare and (best is None or (math.hypot(right, ahead) <= near, lit, share) > best[0]):
                    best = (math.hypot(right, ahead) <= near, lit, share), Ring(u, v, wide, share)
    return best and best[1]


def _beside_box(seen, dx, dz, below):
    """就在该在的地方 BESIDE_M 以内，照该有的大小找一整圈：光圈晒得发白、底下的石板像翅膀，上面两样都认不出来（2026-12-25 照片 102207、102104）。
    比里外紫、比里外亮有一样就算亮，不问盖没盖着；换来的是要差不多一整圈，正中有深蓝的箱子，比圈外蓝，或者比圈外暗。自己的身子压着的那一块不找。没有是 None。"""
    if seen.plain is None or below < WELL_UP_M:
        return None
    tall, across = seen.plain[0].shape
    spots = []
    for high in below * np.array((.85, .92, 1., 1.08, 1.16)):
        for right, ahead in _near():
            u, v = project(dx + right, dz + ahead, high)
            if clear(u, v) and not (abs(u) < BODY[0] and v < BODY[1]):
                spots.append((u, v, FOCAL * WIDE_M / (BEHIND_M + high * _S + (dz + ahead) * _C)))
    if not spots:
        return None
    (cos, sin), far = _sector(), np.arange(.10, 1.42, .06)
    u, v, wide = np.array(spots).T[:, :, None, None]
    r = far[None, :, None] * wide * tall / 2
    px, py = (part.reshape(-1, len(cos)).astype(np.float32) for part in (across / 2 + u * tall + r * cos, tall / 2 + v * tall + r * sin))
    purple, light, blue = (cv2.remap(image, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).reshape(len(spots), len(far), SECTORS, 4).mean(3) for image in seen.plain)
    on, inside, outside = (far > .78) & (far < 1.12), (far > .5) & (far < .72), far > 1.2
    over = [image[:, on].max(1) - np.maximum(image[:, inside].mean(1), image[:, outside].mean(1)) for image in (purple, light)]
    share = ((over[0] > LIT) | (over[1] > LIGHTER)).mean(1)
    core, rim = blue[:, far < .32].mean((1, 2)), blue[:, outside].mean((1, 2))
    middle = light[:, far < .32].mean((1, 2))
    apart = (core > rim + .1) | (middle < light[:, outside].mean((1, 2)) - 2 * LIGHTER)        # 底下也是蓝的：箱子要比石板暗出一截
    good = np.where((share >= WHOLE) & (core >= KERNEL) & apart & (middle < light[:, on].max(1).mean(1)), share + core / 100, 0)       # 一样齐的，照正中最像箱子的那个
    best = int(good.argmax())
    return Ring(*map(float, spots[best]), float(share[best])) if good[best] else None


@lru_cache(maxsize=1)
def _near():
    steps = np.arange(-BESIDE_M, BESIDE_M + .01, .2)
    return [(right, ahead) for right in steps for ahead in steps if math.hypot(right, ahead) <= BESIDE_M + .01]


def judge(seen, dx, dz, below, sigma, fresh=False):
    """dx、dz 是它在人的右边、前面几米，below 是下面几米，sigma 是高度账可能差几米，fresh：位置是不是当场认出来的。返回（有、没有、没看清, 光圈）。
    没看清也带着光圈的，是离得太远、不信的那一个：既不算看到过，也不许因此说没有。"""
    room = DEEP_M + min(2 * sigma, FARTHEST)
    good = [ring for ring in seen if (abs((high := depth(ring)) - below) <= room or ring.score >= SOLID and clear(ring.u, ring.v)) and NEAREST - 1 <= high <= FARTHEST + DEEP_M
            and math.dist(offset(ring.u, ring.v, high), (dx, dz)) <= APART_M]
    away = lambda ring: math.dist(offset(ring.u, ring.v, depth(ring)), (dx, dz))
    most = STRAY_M if fresh and sigma < SURE_M and below >= WELL_UP_M else math.inf
    far = None
    for ring in good:
        if ring.score >= RING:
            if away(ring) <= most or ring.score >= SOLID and clear(ring.u, ring.v):
                return "有", ring
            far = far or ring
    if sigma < SURE_M:
        gap = next((ring for ring in good if ring.score >= GAP and abs(depth(ring) - below) <= GAP_DEEP * below and away(ring) <= BESIDE_M), None)
        if (ring := _beside_box(seen, dx, dz, below) or gap or _arc(seen, dx, dz, below, most)) is not None:
            if away(ring) <= most:
                return "有", ring
            far = far or ring
    if far is not None:
        return "没看清", far
    u, v = project(dx, dz, below)
    if any(abs(depth(ring) - below) <= FAINT_DEEP * below + sigma for ring in good) or not _bare(seen, u, v, FOCAL * WIDE_M / (BEHIND_M + below)):
        return "没看清", None
    return "没有", None


def named(rows) -> str:
    """右边那几行的第一行是不是每天刷新的宝箱。2026-12-24 实机：只写着「宝箱」两个字（表里叫银质宝箱）。
    整行就是它才算：「开启宝箱」是副本、首领的，可能要花东西；带木、铁、金的是摆死的那些。"""
    if not rows or not str(rows[0]).strip():
        return ""
    return "box" if "".join(filter(str.isalnum, str(rows[0]))) in ("宝箱", "银质宝箱") else "other"


PLENTY = 3                             # 采一把花草最多冒一两样，箱子一次六样以上


def loot(rows, before=()) -> bool:
    """左边冒出来的是不是开箱的东西：「尤尼 x200」「火元素微粒 x1」。before 是按之前就在那儿的，刚采的花草也会冒，不算。
    2026-12-24 实机：按下去一秒左右开始冒，一样一样往上顶，前后七秒；东西自己飞过来，不用捡。"""
    names = {re.sub(r"[x×X]?\s*\d+$", "", str(row)).strip() for row in rows or () if re.search(r"[x×X]\s*\d+$", str(row).strip())}
    names -= {re.sub(r"[x×X]?\s*\d+$", "", str(row)).strip() for row in before or ()} | {""}
    return len(names) >= PLENTY or any(word in name for name in names for word in ("尤尼", "元素微粒", "灵粹", "星结卡"))


def costs(rows, lang="") -> bool:
    """画面上写着要花东西。lang 是外服：rows 里要有没转过的原字，再查那个服自己的说法；一个字都没认出来的，也当要花东西。"""
    if any(word in str(row) for row in rows or () for word in ("消耗", "原初之流")):
        return True
    if not lang:
        return False
    from src.kibo.ai_control import COSTS
    rows = ["".join(str(row).split()) for row in rows or ()]
    return not any(rows) or any(word in row for row in rows for word in ("消耗", "原初之流", *COSTS.get(lang, ())))
