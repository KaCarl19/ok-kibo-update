"""按三维地形给录制路线算「至少要飞多高」。只读网格，不产生输入。

碰撞网格只有可行走的表面：陡坡处是空的，同一点还可能叠着好几层（水面、地面、头顶的浮空岛）。
所以沿路线按连续性选层，空洞用两侧已知地面里较高的一侧估计并多留余量；
整条路线都没有面时不给结论，由调用方沿用录制的升降。
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

CLEARANCE_M = 30.   # 主人 2026-12-21：有碰撞网格的地方保持 30 米
FILL_EXTRA_M = 15.  # 空洞处只是估计，再多留一截
LATERAL_M = 12.     # 航线两侧也算，防止擦到旁边的坡
STEP_M = 4.
REACH_M = 60.       # 比脚下高出不到这么多的一层算要翻越的地面，再高的算头顶的东西
PERSIST_M = 60.     # 够不着的高层沿路线连续这么长、底下一直没有地面，才认作悬崖上的台地
STEEP_EXTRA_M = 20. # 陡处多留的净空：蹭到坡面时游戏会把角色往上推，按键推算的高度就不准了
STEEP_SPAN_M = 20.  # 前后这么远之内
STEEP_RELIEF_M = 30.  # 地面高差超过这么多就算陡（新芽山谷约两成路线点，含没有面的陡坡）
UP_MPS = 4.         # 记高度时按偏慢的爬升、偏快的下降算，估计值宁低勿高
DOWN_MPS = 6.5
WATER_TAG = 1       # 网格面的类别：1 是水面
BLOCKED, OPEN = 0, 1  # 与 patrol_mesh.vol 的体素取值一致
OBSTACLE_MIN_M = 3.     # 体素实心顶比可走地面高出这么多才算立着东西（树、石柱、岩壁）；更小的是网格与体素的误差
OBSTACLE_MARGIN_M = 8.  # 从这类东西的顶上过要留的高度（体素 1 米一格，加上推算误差）
VOXEL_GAP_M = 8         # 往上连续这么多米都空才算到了顶；更高处隔着空气的浮空岛、桥面不算
CHAIN_GAP_M = 23.       # 碰撞体往上接的最小范围：贴地 15 米 + 余量 8 米（与 colliders.GAP_M 一致）
VOXEL_REACH_M = 80.     # 最多看到地面以上这么高
GROUND_SEARCH_M = (2., 4., 8.)  # 脚下没有面时由近到远补找的半径（米）
ISLAND_MATCH_M = 8. # 一串够不着的高层，若前后站上方也有差不多高的一层，就是头顶的浮空岛
KEEP_OUT_COST = 25. # 绕路时每个落在首领领地里的采样点的代价
UNCOVER_COST = 40.  # 绕路后原来扫得到的群落扫不到了，按这么多计（宁可不绕）


def _finite(*values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


class Sampler:
    """某一点网格上所有层的高度（米），从低到高。空洞或读不了返回空。
    solid(px, py, 地面)：立着的东西的顶（游戏的飞行体素），中线和两侧都查；
    centre_solid：场景碰撞体（多半是树干），只在航线中线查（两侧 12 米查的是坡，林子里处处有树，全算上中位离地 16→22 米）。"""

    def __init__(self, mesh, solid=None, centre_solid=None):
        self.mesh = mesh
        self.solid = solid
        self.centre_solid = centre_solid

    def top(self, x, y, ground, centre=False, gap=None):
        """gap：碰撞体往上接的范围，按这一站计划飞的高度给（审查 2026-12-22）；体素不用。"""
        values = []
        for f in (self.solid, self.centre_solid if centre else None):
            if f is None:
                continue
            try:
                value = f(x, y, ground, gap=gap) if f is self.centre_solid and gap is not None else f(x, y, ground)
            except (ValueError, TypeError, ArithmeticError, AttributeError, IndexError):
                continue
            if value is not None and _finite(value):
                values.append(float(value))
        return max(values) if values else None

    def tagged(self, x, y):
        """所有层的 (高度, 类别)，从低到高。"""
        try:
            hits = [(float(h), tag) for h, tag in self.mesh.hits(*self.mesh.world(x, y))]
        except (ValueError, TypeError, ArithmeticError, AttributeError, IndexError):
            return ()
        return tuple(sorted(((h, t) for h, t in hits if math.isfinite(h)), key=lambda p: p[0]))

    def layers(self, x, y):
        return tuple(h for h, _ in self.tagged(x, y))


def voxel_top(volumes, mesh, gap_m=VOXEL_GAP_M, reach_m=VOXEL_REACH_M):
    """游戏自带的飞行体素（只读本机数据）：从可走地面往上，立着的东西的顶。
    导航网格只有能走的面，树、石柱、岩壁都不在里面（2026-12-22 唤雷遗迹北崖三趟顶住）。
    往上连续 gap_m 米都空就停，所以隔着空气的浮空岛、桥面不算。
    几种精度的体素都看：有一种说是空的就算空（审查 2026-12-22：弗利斯 1 米体素把一成多能走的地方标成实心一直到顶，
    2 米体素在那里是空的）。往上多看 gap_m 确认顶上是空的；到 reach_m 还是实心的按 reach_m 封顶。"""
    volumes = tuple(volumes) if isinstance(volumes, (list, tuple)) else (volumes,)

    def blocked(x, y, z):
        values = [v.at(x, y, z) for v in volumes]
        return BLOCKED in values and OPEN not in values

    def top(px, py, ground):
        x, z = mesh.world(px, py)
        y, run, found = math.floor(ground) - 1, 0, None
        while y < ground + reach_m + gap_m:
            if blocked(x, y + .5, z):
                run, found = 0, y + 1.
            else:
                run += 1
                if run >= gap_m:
                    return found
            y += 1
        return None if found is None else min(found, ground + reach_m)
    return top


def terrain_solid(terrain):
    """飞行体素做成的「立着的东西的顶」（崖壁、岩壁、石柱），中线和两侧都查；没有体素返回 None。"""
    mesh = getattr(terrain, "mesh", None)
    volumes = tuple(getattr(terrain, "volumes", ()) or ())
    return voxel_top(volumes, mesh) if mesh is not None and volumes else None


def terrain_colliders(terrain):
    """场景碰撞体（树干、石头、遗迹，见 colliders.py）的顶，只在航线中线查；本机没做好碰撞体表返回 None。
    体素漏细树干（唤雷遗迹北崖体素顶 175 米，碰撞体树干顶 192 米）。"""
    mesh = getattr(terrain, "mesh", None)
    if mesh is None:
        return None
    from src.kibo import colliders
    try:
        table = colliders.load_table(getattr(mesh, "region", None))
    except Exception:
        return None  # 碰撞体表出问题只少这一项，不能连网格和体素的剖面一起丢（审查 2026-12-22）
    return colliders.solid(table, mesh) if table is not None else None


def pick(layers, ref, reach=REACH_M):
    """从叠着的几层里选出要翻越的那层。ref 是上一处选定的地面高度。

    够得着的范围内取最高一层（坡、台阶要翻过去）；都够不着时不下结论（返回 None）：
    只看一点分不出是悬崖还是头顶两三百米的浮空岛。路线起点没有参照，取最低一层。"""
    if not layers:
        return None
    if ref is None:
        return min(layers)
    within = [h for h in layers if h <= ref + reach]
    return max(within) if within else None


@dataclass(frozen=True)
class Profile:
    """沿路线里程（地图像素）排好的地表和所需高度。"""
    s: tuple
    ground_m: tuple   # 航线正下方：(高度或 None, 是否真实面)
    need_m: tuple     # 含两侧和净空；没有数据处为 None
    sampler: Sampler | None = None
    reach: float = REACH_M
    clearance: float = CLEARANCE_M
    scale: float = 0.  # 米/像素；落地、蹭地找脚下地面时在附近几米里补找要用

    def _index(self, s):
        i = min(len(self.s) - 1, max(0, bisect_left(self.s, s)))
        return i - 1 if i and abs(self.s[i-1] - s) <= abs(self.s[i] - s) else i

    def ground(self, s):
        return self.ground_m[self._index(s)] if self.s else (None, False)

    def ground_at(self, x, y, s):
        """角色实际位置（常偏离航线几十米）脚下的地面；那里没有面就退回航线上的估计。"""
        base, _ = self.ground(s)
        if base is not None and self.sampler is not None:
            here = pick(self.sampler.layers(x, y), base, self.reach)
            if here is not None:
                return here, True
        return base, False

    def ground_under(self, x, y):
        """站在地上或蹭到地面时脚下的地面高度；那里没有面返回 None。
        水面不算（有别的面时），剩下几层分不清站在哪层时取最低的：估低了只会多爬，估高了会往下撞。"""
        if self.sampler is None:
            return None
        found = self._lowest_dry(x, y)
        if found is not None or not (_finite(self.scale) and self.scale > 0):
            return found
        # 网格平地上常有两三米宽的小洞（实跑 2026-12-22 唤雷遗迹传送落点）：由近到远在附近找，取最近一圈里最低的地面；
        # 一圈里有地面就不取水面（审查 2026-12-22）
        for metres in GROUND_SEARCH_M:
            step = metres / self.scale
            tagged = [hit for k in range(8)
                      for hit in self.sampler.tagged(x + step * math.cos(k * math.pi / 4),
                                                     y + step * math.sin(k * math.pi / 4))]
            dry = [h for h, t in tagged if t != WATER_TAG]
            pool = dry or [h for h, _ in tagged]
            if pool:
                return min(pool)
        return None

    def _lowest_dry(self, x, y):
        tagged = self.sampler.tagged(x, y)
        dry = [h for h, t in tagged if t != WATER_TAG]
        pool = dry or [h for h, _ in tagged]
        return min(pool) if pool else None

    def need(self, start, end):
        """[start, end] 里程内最高的所需高度；整段没有数据返回 None。"""
        if not self.s or not _finite(start, end) or end < start:
            return None
        i, j = bisect_left(self.s, start), bisect_right(self.s, end)
        if i >= j:  # 区间落在两个采样点之间：取最近一点
            i = self._index((start + end) / 2)
            j = i + 1
        known = [v for v in self.need_m[i:j] if v is not None]
        return max(known) if known else None


def build_profile(points, sampler, scale, *, clearance=CLEARANCE_M, fill_extra=FILL_EXTRA_M,
                  lateral_m=LATERAL_M, step_m=STEP_M, reach=REACH_M, persist_m=PERSIST_M,
                  steep_extra=STEEP_EXTRA_M, steep_span_m=STEEP_SPAN_M, steep_relief_m=STEEP_RELIEF_M):
    """points 为地图像素折线，scale 为米/像素。路线无效返回 None。"""
    try:
        points = [(float(x), float(y)) for x, y in points]
    except (TypeError, ValueError):
        return None
    if len(points) < 2 or not _finite(scale) or scale <= 0 or not all(_finite(*p) for p in points):
        return None
    side = lateral_m / scale
    stations = []  # (里程, 中线各层的 (高度, 类别), 两侧各层)
    spots = []     # 每站中线和两侧的地图坐标，查体素用
    travelled = 0.
    for n, (a, b) in enumerate(zip(points, points[1:])):
        length = math.dist(a, b)
        if length <= 0:
            continue
        ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        steps = max(1, math.ceil(length * scale / step_m))
        for k in range(steps + (n == len(points) - 2)):
            d = length * k / steps
            x, y = a[0] + ux * d, a[1] + uy * d
            stations.append((travelled + d, sampler.tagged(x, y),
                             [sampler.layers(x - uy * o, y + ux * o) for o in (-side, side)]))
            spots.append([(x, y)] + [(x - uy * o, y + ux * o) for o in (-side, side)])
        travelled += length
    if not stations:
        return None
    centre, top, cand = [], [], []  # 中线选定的地面；连同两侧的最高地面；够不着的高层候选
    ref, high, wet = None, [], False  # high：连续一串只有够不着的高层的站；wet：其中有水面上方的
    before = last_ground = None       # 这串开始前最后一个有地面的站

    def promote(run):
        """把这串高层认作地面（悬崖上的台地、窄山头）。"""
        for j in run:
            value = min(cand[j], key=lambda h: h if ref is None else abs(h - ref))
            centre[j], top[j] = value, max(value, top[j] if top[j] is not None else value)

    def overhead(run, after):
        """前后有地面的站上方也有差不多高的一层：这串是头顶的浮空岛，不是地面。"""
        for edge, k in ((run[0], before), (run[-1], after)):
            if k is None or centre[k] is None:
                continue
            uppers = [h for h, _ in stations[k][1] if h > centre[k] + reach]
            if any(abs(u - c) <= ISLAND_MATCH_M for u in uppers for c in cand[edge]):
                return True
        return False

    for i, (at, tagged, sides) in enumerate(stations):
        layers = tuple(h for h, _ in tagged)
        chosen = pick(layers, ref, reach)
        base = ref if ref is not None else chosen
        over = []
        if chosen is not None and base is not None:
            reachable = [t for h, t in tagged if h <= base + reach]
            if reachable and all(t == WATER_TAG for t in reachable):
                # 够得着的只有水面，上方还有台地：水面不算，按台地连续多长来判断。
                over = [h for h, t in tagged if t != WATER_TAG and h > base + reach]
        beside = [h for h in (pick(s, chosen if chosen is not None else ref, reach) for s in sides)
                  if h is not None] if (chosen is not None or ref is not None) else []
        centre.append(chosen)
        cand.append(over if over else (list(layers) if chosen is None else []))
        top.append(max([h for h in (chosen, *beside) if h is not None], default=None))
        if over or (chosen is None and not beside and layers):
            if not high:
                before, wet = last_ground, False
            high.append(i)
            wet = wet or bool(over)
            if (at - stations[high[0]][0]) * scale >= persist_m:
                promote(high)
                ref, last_ground, high, wet = centre[i], i, [], False
            continue
        if chosen is None and not beside:
            continue  # 空洞不打断也不延长这一串
        if high:
            # 不够长：水面上方的照旧当头顶的东西；其余没有浮空岛迹象的算窄山头。
            if not wet and not overhead(high, i if chosen is not None else None):
                promote(high)
            high, wet = [], False
        if chosen is not None:
            ref, last_ground = chosen, i
        else:
            # 中线没有面：两侧读到的地面只能抬高参照，不能拉低（审查 2026-12-21，真实网格第 454 站）。
            ref = max(beside) if ref is None else max(ref, max(beside))
    if high and not wet and not overhead(high, None):
        promote(high)
    # 空洞：取前后最近的已知地面里较高的一侧。
    before, after, last = [None] * len(top), [None] * len(top), None
    for i, h in enumerate(top):
        last = h if h is not None else last
        before[i] = last
    last = None
    for i in range(len(top) - 1, -1, -1):
        last = top[i] if top[i] is not None else last
        after[i] = last
    # 陡处：前后一小段内地面高差大，或者网格在这里没有面（没有面的地方本身就是陡坡）。
    along = [s for s, _, _ in stations]
    span = steep_span_m / scale

    def steep(i):
        lo, hi = bisect_left(along, along[i] - span), bisect_right(along, along[i] + span)
        known = [v for v in top[lo:hi] if v is not None]
        return top[i] is None or (len(known) > 1 and max(known) - min(known) >= steep_relief_m)

    ground, need = [], []
    for i, h in enumerate(top):
        extra = steep_extra if steep_extra and steep(i) else 0.
        if h is not None:
            need.append(h + clearance + extra)
            ground.append((centre[i], True) if centre[i] is not None else (h, False))
            continue
        near = [v for v in (before[i], after[i]) if v is not None]
        estimate = max(near) if near else None
        ground.append((estimate, False))
        need.append(None if estimate is None else estimate + clearance + fill_extra + extra)
    if getattr(sampler, "solid", None) is not None or getattr(sampler, "centre_solid", None) is not None:
        # 立着的东西（实心顶比地面高出 OBSTACLE_MIN_M 以上）：从它顶上过至少留 OBSTACLE_MARGIN_M。地面本身不变。
        # 体素中线和两侧都查，碰撞体只查中线（spots[i][0]）。
        for i, (base, _) in enumerate(ground):
            if base is None or need[i] is None:
                continue
            # 碰撞体往上接到「这一站计划飞的高度 + 余量」：默认档离地 30 米时，底部在地面以上 23–30 米的东西也要算（审查 2026-12-22）
            gap = max(CHAIN_GAP_M, need[i] - base + OBSTACLE_MARGIN_M)
            tops = [t for t in (sampler.top(px, py, base, centre=(k == 0), gap=gap if k == 0 else None)
                                for k, (px, py) in enumerate(spots[i])) if t is not None]
            if tops and max(tops) - base >= OBSTACLE_MIN_M:
                need[i] = max(need[i], max(tops) + OBSTACLE_MARGIN_M)
    return Profile(tuple(s for s, _, _ in stations), tuple(ground), tuple(need), sampler, reach, clearance, scale)


class AltitudeTrack:
    """绝对高度的保守估计：画面测高时定基准，之后按按键时长加减。
    fresh 表示当前值是刚测到的，按过升降键后就只是推算。"""

    def __init__(self, up=UP_MPS, down=DOWN_MPS):
        self.up, self.down, self.value, self.fresh = up, down, None, False
        self.moves = 0  # 每次定高度或按升降键加一，用来分辨读数是在哪次变化之后测的

    def anchor(self, metres):
        if _finite(metres):
            self.value, self.fresh = float(metres), True
            self.moves += 1

    def climbed(self, seconds):
        self.fresh = False
        self.moves += 1
        if self.value is not None and _finite(seconds) and seconds > 0:
            self.value += seconds * self.up

    def descended(self, seconds, rate=None):
        """rate 不给时按垂直下降速度；按着前进轻按下降要传实际的慢速度。"""
        self.fresh = False
        rate = self.down if rate is None else rate
        self.moves += 1
        if self.value is not None and _finite(seconds, rate) and seconds > 0 and rate >= 0:
            self.value -= seconds * rate


def make_builder(get_terrain, clearance=CLEARANCE_M, **options):
    """给导航用的入口：build(region, path) -> Profile 或 None。每张图的网格只取一次。"""
    samplers = {}

    def build(region, path):
        if region not in samplers:
            terrain = get_terrain(region)
            mesh, scale = getattr(terrain, "mesh", None), getattr(terrain, "scale", None)
            samplers[region] = (None if mesh is None or not _finite(scale) or scale <= 0
                                else (Sampler(mesh, solid=terrain_solid(terrain),
                                              centre_solid=terrain_colliders(terrain)), scale))
        entry = samplers[region]
        return None if entry is None else build_profile(path, *entry, clearance=clearance, **options)
    return build


def reroute(points, sampler, scale, *, max_shift_m=45., shift_step_m=15., sample_m=8.,
            gap_cost=1., rise_cost=.1, shift_cost=.03, bend_cost=.03, ok_point=None, ok_leg=None,
            keep_out=(), far_shift_m=90., keep_out_cost=KEEP_OUT_COST,
            keep_near=(), uncover_cost=UNCOVER_COST):
    """把路线往旁边挪，尽量绕开山体（主人 2026-12-21）。返回同样个数的点，首尾不动。

    每个航点可沿航线的垂直方向挪 0、±15、±30、±45 米。一段航线的代价 = 网格没有面的
    采样点数（陡坡）+ 沿途地面起伏的总量；挪得越远、相邻两点挪得越不一致也有代价，
    所以平地不动、绕不开的山也不白挪。整条路线一起求最省的挪法。
    ok_point(p) / ok_leg(a, b) 用来排除边界外、禁区、记过的障碍；原来的位置和原来的航段总是允许。
    keep_out 是首领领地 [(x, y, 半径米)]：落在里面的采样点代价很高；离领地近的航点最多可挪 far_shift_m。
    keep_near 是要保住的群落 [(x, y, 扫描半径米)]：原线扫得到的，挪开后扫不到要付 uncover_cost（主人 2026-12-22：
    扫不到的群落改为跑完后传送补飞，所以能保住就保住）。原线本来就扫不到的不管。"""
    try:
        original = [(float(x), float(y)) for x, y in points]
    except (TypeError, ValueError):
        return list(points)
    if (len(original) < 3 or not _finite(scale) or scale <= 0
            or not all(_finite(*p) for p in original)):
        return list(points)
    count = int(max_shift_m // shift_step_m)
    offsets = [k * shift_step_m for k in range(-count, count + 1)]
    far = int(far_shift_m // shift_step_m)
    far_offsets = [k * shift_step_m for k in range(-far, far + 1)]
    circles = []
    for item in keep_out or ():
        try:
            cx, cy, radius = (float(v) for v in item)
        except (TypeError, ValueError):
            continue
        if _finite(cx, cy, radius) and radius > 0:
            circles.append((cx, cy, radius / scale))

    def inside(x, y):
        return any(math.dist((x, y), (cx, cy)) <= r for cx, cy, r in circles)

    def seg_gap(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        size = dx * dx + dy * dy
        t = 0. if not size else max(0., min(1., ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / size))
        return math.dist(p, (a[0] + t * dx, a[1] + t * dy))

    guarded = {}  # 原线第 k 段负责的群落：[(x, y, 半径像素)]
    for item in keep_near or ():
        try:
            cx, cy, radius = (float(v) for v in item)
        except (TypeError, ValueError):
            continue
        if not (_finite(cx, cy, radius) and radius > 0):
            continue
        reach = radius / scale
        gaps = [seg_gap((cx, cy), original[k], original[k + 1]) for k in range(len(original) - 1)]
        k = min(range(len(gaps)), key=gaps.__getitem__)
        if gaps[k] <= reach:
            guarded.setdefault(k, []).append((cx, cy, reach))

    def uncovered(k, a, b):
        return sum(uncover_cost for cx, cy, reach in guarded.get(k, ()) if seg_gap((cx, cy), a, b) > reach)

    def near_circle(p):
        return any(math.dist(p, (cx, cy)) <= r + far_shift_m / scale for cx, cy, r in circles)
    heights = {}

    def ground(x, y):
        key = (round(x), round(y))
        if key not in heights:
            layers = sampler.layers(x, y)
            heights[key] = min(layers) if layers else None
        return heights[key]

    def spots(i):
        last = len(original) - 1
        if i in (0, last):
            # 首尾一般不动（段首要传送过去、段尾接下一段）；落在首领领地里的例外，沿相邻航段的垂直方向挪出去。
            if not (circles and inside(*original[i])):
                return [(0., original[i])]
            (ax, ay), (bx, by) = (original[0], original[1]) if i == 0 else (original[last - 1], original[last])
        else:
            (ax, ay), (bx, by) = original[i-1], original[i+1]
        x, y = original[i]
        length = math.dist((ax, ay), (bx, by))
        if length <= 0:
            return [(0., original[i])]
        nx, ny = -(by - ay) / length, (bx - ax) / length
        found = [(o, (x + nx * o / scale, y + ny * o / scale))
                 for o in (far_offsets if near_circle((x, y)) else offsets)]
        return [(o, p) for o, p in found if not o or ok_point is None or ok_point(p)]

    def leg(a, b):
        steps = max(1, math.ceil(math.dist(a, b) * scale / sample_m))
        cost, last = 0., None
        for k in range(steps + 1):
            px, py = a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps
            if circles and inside(px, py):
                cost += keep_out_cost
            h = ground(px, py)
            if h is None:
                cost += gap_cost
            else:
                if last is not None:
                    cost += abs(h - last) * rise_cost
                last = h
        return cost

    states = [spots(i) for i in range(len(original))]
    best = [(abs(o) * shift_cost, None) for o, _ in states[0]]
    trail = [best]
    for i in range(1, len(states)):
        row = []
        for o, spot in states[i]:
            options = [(trail[-1][j][0] + leg(prev, spot) + uncovered(i - 1, prev, spot) + abs(o - po) * bend_cost, j)
                       for j, (po, prev) in enumerate(states[i-1])
                       if not (o or po) or ok_leg is None or ok_leg(prev, spot)]
            total, j = min(options, default=(math.inf, 0))  # 没有允许的来路：这个位置不可用
            row.append((total + abs(o) * shift_cost, j))
        trail.append(row)
    j = min(range(len(trail[-1])), key=lambda k: trail[-1][k][0])
    chosen = []
    for i in range(len(states) - 1, -1, -1):
        chosen.append(states[i][j][1])
        j = trail[i][j][1]
    return chosen[::-1]
