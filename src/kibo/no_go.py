"""城区几何；地图像素坐标，边界及其米制缓冲带均不可通行。"""
import json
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


def definitions(region):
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
    return [*areas, *outer_buildings(region), *_air_walls(AIR_WALLS).get(region, ())]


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
                 "margin_m": 60, "observed_building": True}]
    if region != "fls":
        return []
    # 实跑点局部保护；北部两端之间按连续塔区处理。
    footprints = [[(x-4,y-4),(x+4,y-4),(x+4,y+4),(x-4,y+4)]
                  for x,y in ((3591,3428),(2627,3148),(1908,2506))]
    for (x,y),(u,v) in [((3535,2927),(3490,2800)),((2756,1886),(2969,1436))]:
        footprints.append([(x-4,y),(u-4,v),(u+4,v),(x+4,y)])
    return [{"name": "外围建筑", "polygon": ring, "margin_m": 60, "observed_building": True}
            for ring in footprints]


def projection(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    t = max(0., min(1., ((p[0]-a[0])*dx+(p[1]-a[1])*dy)/(dx*dx+dy*dy))) if dx or dy else 0.
    return a[0]+t*dx, a[1]+t*dy


class Zone:
    def __init__(self, spec, scale):
        self.field_obstacle = spec.get("field_obstacle", False)
        self.observed_building = spec.get("observed_building", False)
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


def zones(region, scale):
    return [Zone(s,scale) for s in definitions(region)]


def exit_target(areas, p):
    blocked = [z for z in areas if z.contains(p)]
    if blocked:
        return min((q for z in blocked for q in z.candidates(p)
                    if not any(other.contains(q) for other in areas)), key=lambda q: dist(p,q))
