"""城区几何；地图像素坐标，边界及其米制缓冲带均不可通行。

以前撞过一次墙就画一个圈。现在飞的时候照真实地形绕，那批圈多半用不着了：by_land=True 问的，这台电脑有那一块的真实地形就不理会它们，
城区换成游戏自己画的城界。约定见 docs/spec/exact-terrain-flight.md「以前手画的圈」。"""
import json
import os
from functools import lru_cache
from math import cos, dist, sin, tau
from pathlib import Path

import cv2
import numpy as np

# Claude 2026-12-09：按城区建筑轮廓描边（地图坐标；旧值误用了预览图坐标，差 (236, 220)）
DEFAULT = {"fls": [{"name": "弗利斯城邦城区", "polygon": [
    [2976,2910],[3256,2940],[3356,3040],[3446,3200],[3466,3640],[3356,3820],[3136,3920],
    [3076,4120],[2796,4100],[2556,4060],[2536,3800],[2716,3640],[2716,3440],[2816,3180],
    [2936,3040]], "margin_m": 40}]}
CONFIG = Path(__file__).resolve().parents[2] / "user_data/no_go.json"
# 随安装包发布的实测禁飞区（建筑、陡崖）；玩家本地没有 user_data/no_go.json 时用它（Claude 2026-12-10）
BUNDLED = Path(__file__).resolve().parents[2] / "assets/no_go.json"
# 空气墙围住、飞不进去的地方，由 tools/build_air_walls.py 从游戏数据算出；玩家自己的 no_go.json 不影响它
AIR_WALLS = Path(__file__).resolve().parents[2] / "assets/air_walls.json"
CITY_IN = "fls"                  # 那座会变成多人的城在哪张图上
CITY_OPEN = True                 # 软件自己换成单人模式、飞进城里。退回：改成 False，和以前一样不进
_solo = False                    # 这一趟在城里看过，确实是单人模式了


def solo(yes=None):
    """城里现在是不是单人模式（city_hands 看过才算）。给了 yes 就记下来：开跑、换号、重开游戏、在城里召不出坐骑，都要重新看。"""
    global _solo
    if yes is not None:
        _solo = bool(yes)
    return _solo


@lru_cache(maxsize=2)
def _overrides(path, stamp):
    return json.loads(path.read_text(encoding="utf-8")) if stamp is not None else {}


@lru_cache(maxsize=2)
def _air_walls(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return {region: [r for r in rows if r["polygon"] and r["margin_m"] >= 0]
                for region, rows in data.items() if isinstance(rows, list)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


@lru_cache(maxsize=1)
def _by_hand(path):
    """以前手画的那批圈：{(哪张图, 线, 余量): 有真实地形时换成什么，None 是不要了}。没写 with_land 的留着。
    认线不认名字：玩家自己那份多半是以前拷的同一批，名字改没改都算；线挪过的就是他自己画的。"""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        rows = [(region, row) for region, areas in rows.items() for row in areas]
    except (OSError, ValueError, AttributeError):
        rows = []
    rows += [(region, row) for region in ("xysg", "fls") for row in outer_buildings(region)]
    return {_key(region, row): row["with_land"] for region, row in rows if "with_land" in row}


def _key(region, row):
    return region, tuple(tuple(p) for p in row["polygon"]), row["margin_m"]


_land = {}               # {(数据放在哪, 是哪一份, 图): {哪个圈: 那一块的地形全不全}}


def forget():
    """数据刚装上、重装过（data_pack._fresh）：以前看过的都不算了。"""
    _land.clear()
    _by_hand.cache_clear()


def _which(root):
    """现在是哪一份数据：各版的地形文件叫什么、多大、什么时候写的。换了版本、缺了、重装过，这里就不一样。"""
    try:
        return tuple((one.path, one.stat().st_size, one.stat().st_mtime_ns) for folder in os.scandir(root) if folder.is_dir()
                     for one in os.scandir(folder.path) if one.name.endswith(".npy") or one.name == "manifest.json")
    except OSError:
        return ()


def _known(region, key, which=None):
    """真实地形里这个圈连同余量是不是整块都有。同一份数据看过一次就记着：飞的时候一拍要问好多回。
    只问已经展开好的数据，不在这里展开，也不留着它：开着的文件换不了。"""
    from src.kibo import game_data
    seen = _land.setdefault((str(game_data.ROOT), _which(game_data.ROOT) if which is None else which, region), {})
    if key not in seen:
        data = game_data.light(region, game_data.ROOT)
        if data is None:
            return False                         # 说不定一会儿就装好了，不记
        for one in filter(lambda one: one[0] == region, (*_by_hand(BUNDLED), key)):
            seen[one] = _whole(data, one[1], one[2])
    return seen[key]


def _whole(data, polygon, margin_m):
    ring = np.array([data.world(*p) for p in polygon], np.float32)
    (left, low), (right, high) = ring.min(0) - margin_m, ring.max(0) + margin_m
    spots = [(x, z) for x in np.arange(left, right + 2., 2.) for z in np.arange(low, high + 2., 2.)
             if cv2.pointPolygonTest(ring, (float(x), float(z)), True) >= -margin_m]
    return bool(np.isfinite(data.surface.sample(*zip(*spots))).all())


def _plain(row):
    return {name: value for name, value in row.items() if name != "with_land"}


def _eased(region, rows, enter=False):
    """有真实地形的，去掉手画的圈，或者换成 with_land 写的那一份：只有弗利斯城是这样。它现在是单人模式的，也去掉。
    外服的地图没和我们的地形核对过，不算有。"""
    from src.kibo import game_data, game_version
    old = {} if game_version.server() in ("ja", "zh-TW") else _by_hand(BUNDLED)
    which = _which(game_data.ROOT) if old else ()
    for row in rows:
        key = _key(region, row)
        if key not in old or not _known(region, key, which):
            yield row
        elif old[key] and not (CITY_OPEN and (enter or _solo)):
            yield row | old[key]


def _rows(region):
    """手画的圈，没有空气墙。这台电脑自己有一份就用它那一份。"""
    try:
        stamp = CONFIG.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = None
    path = CONFIG
    if stamp is None:
        try:
            stamp, path = BUNDLED.stat().st_mtime_ns, BUNDLED
        except FileNotFoundError:
            pass
    config = _overrides(path, stamp)
    areas = config.get(region, DEFAULT.get(region, []))
    return [_plain(row) for row in (*areas, *outer_buildings(region))]


def definitions(region, by_land=False, enter=False):
    """这张图上哪里不能进。by_land：问的人照真实地形飞（或者是给照真实地形飞的人看的）。
    enter：问的是「去不去得了」，不是「这就飞过去行不行」：弗利斯城要先换成单人模式，软件自己会换（city_hands），算去得了。"""
    rows = _rows(region)
    return [*(_eased(region, rows, enter) if by_land else rows), *_air_walls(AIR_WALLS).get(region, ())]


def drawn(region):
    """地图上画的红圈（主人 2026-12-30：禁飞区可以去掉了）。照真实地形飞的，只画空气墙围着的、用户自己画的；以前手画的还留着两个，
    软件照旧绕着走，里面没有蛋和宝箱，不画。弗利斯城会自己换成单人模式进去，也不画。没有真实地形的，手画的圈都还管用，照旧画。"""
    from src.kibo import game_data
    ours, which = _ours(BUNDLED), _which(game_data.ROOT)
    return [row for row in definitions(region, True, True) if (key := _key(region, row)) not in ours or not _known(region, key, which)]


@lru_cache(maxsize=1)
def _ours(path):
    """随软件带的那一批手画的圈，没写 with_land 的也算。空气墙不是。"""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = {}
    return {_key(region, row) for region in ("xysg", "fls") for row in (*rows.get(region, ()), *outer_buildings(region))}


def enters():
    """软件会不会把弗利斯城换成单人模式飞进去。退回关掉了的、玩外服的不会：那几处蛋和宝箱就别算在「还没捡」里。"""
    from src.kibo import game_version
    return CITY_OPEN and game_version.server() not in ("ja", "zh-TW")


def in_city(region, x, y):
    """是不是在弗利斯城里（多人模式下不让骑坐骑的那一片，连同外面 15 米）。只有照真实地形飞的才问得着。"""
    return region == CITY_IN and any(town.contains((x, y)) for town in _towns(BUNDLED))


@lru_cache(maxsize=1)
def _towns(path):
    from apmap.bsm.render import METERS_PER_PIXEL
    return [Zone(town, METERS_PER_PIXEL[CITY_IN]) for town in filter(None, _by_hand(path).values())]


def left_out(region):
    """照真实地形飞的不理会、画的线（line_route）还绕着走的那些圈，换小了的也算。大地图画线的时候拿它们淡淡地画上。"""
    rows = _rows(region)
    kept = list(_eased(region, rows))
    return [row for row in rows if row not in kept]


@lru_cache(maxsize=2)
def _pockets(path):
    """{图: [(一圈围墙, 左, 上, 右, 下)]}：跑图每一拍都要问，先换算好。"""
    rings = {region: [np.array(area["polygon"], np.float32) for area in areas] for region, areas in _air_walls(path).items()}
    return {region: [(ring, *ring.min(0).tolist(), *ring.max(0).tolist()) for ring in found] for region, found in rings.items()}


def pocket(region, x, y):
    """这一点在哪一块空气墙围住的地方里：从 1 数，哪一块都不在是 0。"""
    for k, (ring, left, top, right, bottom) in enumerate(_pockets(AIR_WALLS).get(region, ()), 1):
        if left <= x <= right and top <= y <= bottom and cv2.pointPolygonTest(ring, (float(x), float(y)), False) >= 0:
            return k
    return 0


def pockets(region, wanted, xs, ys):
    """一格一格问：xs 列、ys 行的每一点在 wanted 里的哪一块，都不在是 0。"""
    out = np.zeros((len(ys), len(xs)), np.uint8)
    for k in wanted:
        _, left, top, right, bottom = _pockets(AIR_WALLS)[region][k - 1]
        for j in np.flatnonzero((ys >= top) & (ys <= bottom)):
            for i in np.flatnonzero((xs >= left) & (xs <= right)):
                if pocket(region, xs[i], ys[j]) == k:
                    out[j, i] = k
    return out


def hidden(there, here):
    """围墙里的地方，人不在同一块里就不算看过：隔着石头，小地图画不画图标没核实过。there、here 是 pocket 给的，there 可以是一整个数组。
    扫没扫到（swept.py、coverage.py）、是不是看错了（kibo_marks.judge）、从哪看得到（teleport.lookout）都照这一条。"""
    return (there != 0) & (there != here)


def within(region, start, goal):
    """从 start 往 goal 走，最远到哪还在 start 那一块围墙里。"""
    here = pocket(region, *start)
    for share in np.linspace(1., 0., 41).tolist():
        at = start[0] + (goal[0] - start[0]) * share, start[1] + (goal[1] - start[1]) * share
        if pocket(region, *at) == here:
            return at
    return start


def walled_off(region, x, y):
    """这一点是不是在空气墙围住、飞不进去的地方里。"""
    return pocket(region, x, y) > 0


def outer_buildings(region):
    if region == "xysg":
        return [{"name": "白石神殿进场区", "polygon": [(2840,2634),(2848,2634),(2848,2642),(2840,2642)],
                 "margin_m": 60, "observed_building": True, "with_land": None}]
    if region != "fls":
        return []
    # 实跑点局部保护；北部两端之间按连续塔区处理。
    footprints = [[(x-4,y-4),(x+4,y-4),(x+4,y+4),(x-4,y+4)]
                  for x,y in ((3591,3428),(2627,3148),(1908,2506))]
    for (x,y),(u,v) in [((3535,2927),(3490,2800)),((2756,1886),(2969,1436))]:
        footprints.append([(x-4,y),(u-4,v),(u+4,v),(x+4,y)])
    # 有真实地形的还留着一处，（1908，2506）：照真实地形模拟，往东北横穿还会撞、会困住（（3512，2864）12-30 重飞过，放开了），见 docs/spec/exact-terrain-flight.md
    return [{"name": "外围建筑", "polygon": ring, "margin_m": 60, "observed_building": True} | ({} if k == 2 else {"with_land": None})
            for k, ring in enumerate(footprints)]


def projection(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    t = max(0., min(1., ((p[0]-a[0])*dx+(p[1]-a[1])*dy)/(dx*dx+dy*dy))) if dx or dy else 0.
    return a[0]+t*dx, a[1]+t*dy


class Zone:
    def __init__(self, spec, scale):
        self.field_obstacle = spec.get("field_obstacle", False)
        self.observed_building = spec.get("observed_building", False)
        self.town = spec.get("name", "").endswith("城区")            # 整片城区，边上留得宽（40 米）。别的都是卡死过的岩壁、村落、单独的房子
        self.vertices = [tuple(p) for p in spec["polygon"]]
        self.edges = list(zip(self.vertices, self.vertices[1:]+self.vertices[:1]))
        self.contour = np.array(self.vertices, np.float32)
        self.radius = spec["margin_m"]/scale
        self.pad = 12/scale
        self.low = [min(axis)-self.radius for axis in zip(*self.vertices)]
        self.high = [max(axis)+self.radius for axis in zip(*self.vertices)]

    def contains(self, p):
        return cv2.pointPolygonTest(self.contour, (float(p[0]),float(p[1])), True) >= -self.radius

    def crosses(self, a, b):
        if any(max(a[i],b[i]) < self.low[i] or min(a[i],b[i]) > self.high[i] for i in (0,1)):
            return False
        if self.contains(a) or self.contains(b):
            return True
        def side(u,v,w):
            return (v[0]-u[0])*(w[1]-u[1])-(v[1]-u[1])*(w[0]-u[0])
        for c,d in self.edges:
            if side(a,b,c)*side(a,b,d)<0 and side(c,d,a)*side(c,d,b)<0:
                return True
            if min(dist(p,projection(p,u,v)) for p,u,v in
                   ((a,c,d),(b,c,d),(c,a,b),(d,a,b))) <= self.radius:
                return True
        return False

    def candidates(self, p=None):
        for a,b in self.edges:
            if p is not None:
                foot = projection(p,a,b)
                length = dist(a,b)
                if length:
                    for sign in (-1,1):
                        r = sign*(self.radius+self.pad)/length
                        yield foot[0]+(a[1]-b[1])*r, foot[1]+(b[0]-a[0])*r
            for i in range(12):
                angle = tau*i/12
                r = self.radius*1.05+self.pad
                yield a[0]+r*cos(angle), a[1]+r*sin(angle)


def zones(region, scale, by_land=False, enter=False):
    return [Zone(s,scale) for s in definitions(region, by_land, enter)]


def exit_target(areas, p):
    blocked = [z for z in areas if z.contains(p)]
    if blocked:
        return min((q for z in blocked for q in z.candidates(p)
                    if not any(other.contains(q) for other in areas)), key=lambda q: dist(p,q))
