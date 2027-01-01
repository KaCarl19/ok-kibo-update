"""山洞：哪里是洞、口在哪、里面照哪条线飞。随包的表 assets/caves.json 由 tools/build_caves.py 照碰撞三角面算好，约定见 docs/spec/caves.md。

扫图、去一个地方、群落循环都用这一份。这里只算数；一步一步怎么飞在 cave_way.py，按键在 src/tasks/cave_hands.py。
位置都是底图像素，高度是人的脚，绝对高度（米）。"""
import heapq
import json
import logging
from dataclasses import dataclass
from functools import cached_property, lru_cache
from math import atan2, degrees, dist, hypot
from pathlib import Path

import cv2
import numpy as np

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import no_go, scan_range, teleport

SHIPPED = Path(__file__).resolve().parents[2] / "assets" / "caves.json"
ID = 100                 # 空气墙围着的从 1 数，不是墙围着的洞从这里往后数
STRIDE_M, CALM_S, TURN_S = 36., .7, 4.5         # 一口气最多飞多远；停下来等位置跟上；转一次弯，连拐过去先飞一小段、量准镜头朝哪再停一下
SPEED, BRAKE_S = 8.9, .45                       # 平飞每秒几米，起步加刹车多花的（spot_approach.py 里的那两个数）
BENT_DEG = 12.           # 拐得比这还小的，路上顺手就转了
REST_M = 44.             # 停着不走要离洞里的首领这么远：点它的图标传送进来就落在 48 米外，站几分钟没惹它
INSIDE_M, LONG_M = 10., 20.             # 扫图时离范围的边还有这么多、这么近的路至少有这么长，才算一定看得够一秒半
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Cave:
    region: str
    name: str
    ring: tuple              # 洞的一圈
    lid: float               # 脚不能比这高：再高就撞上洞口上面压着的空气墙，或者已经在洞顶外面了
    walled: bool             # 四面有空气墙：外面的人进不到这一圈里，不用看高度也认得出人在洞里
    open: bool               # 软件敢不敢自己飞进去。没人飞过的先关着
    port: str                # 大地图上点哪个首领能直接传送进来，没有是空的
    boss: tuple              # 洞里的首领站在哪，没有是空的
    boss_m: float            # 离它至少这么远
    nodes: tuple             # ((x, y, 脚多高), …)，走廊上的点
    mouths: tuple            # 口外面的是第几个点
    links: tuple             # ((第几个, 第几个, 四壁至少几米), …)：两点之间直着飞得过去
    data: str = ""           # 照哪一版地形算的

    scale = property(lambda self: METERS_PER_PIXEL[self.region])
    _box = cached_property(lambda self: (np.array(self.ring, np.float32), *np.min(self.ring, 0).tolist(), *np.max(self.ring, 0).tolist()))
    boss_port = property(lambda self: next((port for port in teleport.BOSS_PORTS.get(self.region, ()) if port.name == self.port), None))

    def holds(self, x, y, z=None):
        """在不在洞里。不是墙围着的，头顶上面还飞得了人，不说多高就当不在。"""
        ring, left, top, right, bottom = self._box
        return ((z < self.lid if z is not None else self.walled) and left <= x <= right and top <= y <= bottom
                and cv2.pointPolygonTest(ring, (float(x), float(y)), False) >= 0)

    def off_boss(self, x, y):
        """离洞里的首领够不够远。"""
        return not self.boss or dist((x, y), self.boss) * self.scale >= self.boss_m

    @cached_property
    def _near(self):
        rows = [[] for _ in self.nodes]
        for a, b, _ in self.links:
            rows[a].append(b)
            rows[b].append(a)
        return rows

    def nearest(self, x, y, rest=False, data=None):
        """离这里最近的是走廊上第几个点。rest：要停在那里不走的，离首领 REST_M 以外的才算。data：给了地形，就先挑升到走廊那么高以后直着飞得过去的。"""
        far = sorted((k for k, at in enumerate(self.nodes) if not rest or not self.boss or dist(at[:2], self.boss) * self.scale >= REST_M),
                     key=lambda k: dist(self.nodes[k][:2], (x, y)))
        return next((k for k in far[:6] if data is None or free(data, data.world(x, y), data.world(*self.nodes[k][:2]), self.nodes[k][2])), far[0])

    def seconds(self, path):
        """照这几个点飞一遍要多久：一口气最多飞 STRIDE_M，每停一次要刹车、等位置跟上，拐弯另算。"""
        total, way = 0., None
        for a, b in zip(path, path[1:]):
            (x, y, _), (u, v, _) = self.nodes[a], self.nodes[b]
            metres, now = hypot(u - x, v - y) * self.scale, degrees(atan2(v - y, u - x))
            stops = max(1, -(-metres // STRIDE_M))
            total += metres / SPEED + stops * (BRAKE_S + CALM_S) + TURN_S * (way is not None and abs((now - way + 180) % 360 - 180) > BENT_DEG)
            way = now
        return total

    def path(self, start, goals):
        """从第 start 个点到 goals 里最快到的那个，一路是第几个点。走不通是空的。"""
        goals, done, queue = {goals} if isinstance(goals, int) else set(goals), set(), [(0., (start,))]
        while queue:
            _, way = heapq.heappop(queue)
            if way[-1] in goals:
                return way
            if way[-1] in done:
                continue
            done.add(way[-1])
            for k in self._near[way[-1]]:
                if k not in done:
                    heapq.heappush(queue, (self.seconds((*way, k)), (*way, k)))
        return ()

    def tour(self, start, spots):
        """从第 start 个点进去，把 spots [(x, y, 脚下多高)] 都看到，再从最顺的口出来。看不全的尽量多看。返回 (一路是第几个点, 看得到的是第几处)。"""
        ways = [self._tour(self.path(start, k), spots) for k in self.mouths if k != start]
        return max(ways, key=lambda way: (len(way[1]), -self.seconds(way[0])), default=((), ()))

    def _tour(self, way, spots):
        left = None
        while way:
            seen = self.sees(way, spots)
            if len(seen) == len(spots) or left == len(seen):
                return way, seen
            left, best = len(seen), None
            for k in range(len(self.nodes)):                   # 拐去哪个点多看到的最划算
                for i in range(len(way)):
                    out = self.path(way[i], k)
                    back = self.path(k, way[min(i + 1, len(way) - 1)]) if out else ()
                    if back:
                        new = (*way[:i], *out, *back[1:], *way[i + 2:])
                        more = len(self.sees(new, spots)) - left
                        cost = more / max(1., self.seconds(new) - self.seconds(way))
                        if more > 0 and (best is None or cost > best[0]):
                            best = cost, new
            if best is None:
                return way, seen
            way = best[1]
        return (), ()

    def sees(self, path, spots):
        """照这条线飞，看得够的是第几处。"""
        at = np.array([self.nodes[k] for k in path], float) * (self.scale, self.scale, 1.)
        legs = np.hypot(*np.diff(at[:, :2], axis=0).T)
        far = np.r_[0., np.cumsum(legs)]
        here = np.stack([np.interp(np.arange(0., far[-1] + 1.), far, at[:, k]) for k in range(3)], 1)
        near = [np.linalg.norm(here - (x * self.scale, y * self.scale, z), axis=1) <= see_m() for x, y, z in spots]
        return tuple(k for k, on in enumerate(near) if _longest(on) >= min(LONG_M, len(here) - 1))


def see_m():
    """洞里离它这么近才算看得到。"""
    return scan_range.metres() - INSIDE_M


def _longest(on):
    """接连为真的最长有几个。"""
    edges = np.flatnonzero(np.diff(np.r_[0, on.astype(int), 0]))
    return int((edges[1::2] - edges[::2]).max(initial=0))


@lru_cache(maxsize=2)
def _read(path):
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        return {region: tuple(Cave(region, data=str(doc["data"]), **{key: tuple(map(tuple, value)) if key in ("ring", "nodes", "links") else tuple(value) if isinstance(value, list) else value
                                                                     for key, value in row.items()}) for row in doc[region]) for region in METERS_PER_PIXEL if region in doc}
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("山洞那张表读不出来，当一个洞都不知道", exc_info=True)
        return {}


def on(region):
    """这张图上的洞。"""
    return _read(SHIPPED).get(region, ())


def at(region, x, y, z=None):
    """这里是哪个洞里面，不是是 None。"""
    return next((cave for cave in on(region) if cave.holds(x, y, z)), None)


def way_in(region, x, y, z=None, version=None):
    """这里是哪个飞得进去的洞里面。version 是手上地形的版本，和表对不上的不敢进。"""
    cave = at(region, x, y, z)
    return cave if cave is not None and cave.open and (version is None or str(version) == cave.data) else None


def version_of(ground):
    """手上这份真实地面（ExactGround）是哪一版地形；看不出来是空的，空的哪个洞都不敢进。"""
    return str(getattr(getattr(ground, "data", None), "version", ""))


def room(region, x, y, z=None):
    """在哪一块关着的地方里：空气墙围着的、山洞，都不在是 0。扫没扫到问它：人和奇波得在同一块里才算看过（no_go.hidden）。"""
    return no_go.pocket(region, x, y) or next((ID + k for k, cave in enumerate(on(region)) if not cave.walled and cave.holds(x, y, z)), 0)


def free(data, a, b, feet, side=2.):
    """洞里从 a 直着飞到 b（世界米），脚一直 feet 那么高，两边各 side 米，碰不碰得到东西，碰不到是真。只管地面照样是洞底的洞。"""
    gap = max(dist(a, b), 1e-6)
    ux, uz = (b[0] - a[0]) / gap, (b[1] - a[1]) / gap
    for m in np.arange(0., gap + 1.):
        for s in (-side, 0., side):
            x, z = a[0] + ux * min(m, gap) - uz * s, a[1] + uz * min(m, gap) + ux * s
            ground = data.surface.at(x, z)
            if ground is None or ground > feet - 1. or any(low < feet + 4. and high > feet - 1. for low, high in data.solids.intervals(x, z)):
                return False
    return True
