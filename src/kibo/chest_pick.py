"""宝箱旁边哪里落得下脚、碰到宝箱怪往哪边跑得开。只看地形和碰撞体，不碰游戏、不按键。约定见 docs/spec/chests.md。

坐标：spot 的 x、y 和 bosses、near 都是底图像素，spot.height 是绝对高度；tread 收的是世界米。方向和镜头一样，0 度朝上、顺时针。
碰撞体比真石头胖，这里算出来的没有拿真画面对过。"""
import math

import cv2

from src.kibo import egg_pick
from src.kibo.exact_ground import WATER_TAG

ASIDE_M, SIDES = 1.4, 8          # 落在箱子旁边这么远。落在正上方会踩着箱子，给不给提示还没看过
FROM_M, LEVEL_M, HEAD_M = 4., .5, 1.5        # 从箱底往上这么高垂直下来；脚下和箱底差不到这么多；头顶这么高以上不能有东西
KIBO_M, AWAY_M = 12., .5         # 刷新点离箱子这么近，才挑背着它的那一侧；比箱子还远出这么多才算背着
RUN_M, WAYS = 30, 16             # 跑开这么远；试这么多个方向
STEP_M, FALL_M = 1.2, 3.         # 一步最多迈上这么高、掉下这么深
CLEAR_M = 5.                     # 跑的时候离首领圈和禁飞区至少这么远
KNEE_M, TALL_M = 1., 1.7         # 比脚高出这一截里有东西，就是撞着墙
SAME_M = 1.                      # 随包写的落脚点，和这台电脑的地形差不到这么多才用
LOOK_M, OVER_M = (30., 27., 33., 25., 35.), (8., 5., 3.)          # 停在半空看宝箱怪：离它平着几米，至少比它高几米，好的排前面。小地图上 40 米里图标认得准
OPEN_M, UNDER_M, MOST_UP_M = 6., 3., 30.     # 四周这么大一圈里的东西，都要在脚底下这么多米以下；为了躲开它们，最多比它高这么多
NO_FOOT, WRAPPED = "旁边没有落脚的地方", "像是裹在石头里，要先看过画面"
SHUT = egg_pick.ROOFED, egg_pick.CAVED, NO_FOOT, WRAPPED         # 地形挡着的几种：从旁边进得去的话不算


def tread(ground, wx, wz, cap, close=False):
    """从 cap 那么高垂直下来，先踩到多高的面：地形、水面、碰撞体一起算。底下什么都没有是 None。
    平常连周围八格一起看，碰撞体会胖出一米；close 只看脚下这一格。不能用 ground.surface：窄石头、台子不在里面，会说低几十米。"""
    base = ground.data.surface.at(wx, wz)
    tops = [hi for _, hi in (ground._solid if close else ground.data.solids.intervals)(wx, wz)] + ([] if base is None else [base])
    return max((top for top in tops if top <= cap), default=None)


def _walled(ground, wx, wz, height):
    """站在这里，身子是不是在石头里。"""
    return any(lo < height + TALL_M and hi > height + KNEE_M for lo, hi in ground.data.solids.intervals(wx, wz))


def _wet(ground, xy, height):
    return any(tag == WATER_TAG and height <= water + .3 for water, tag in ground.tagged(*xy))


def _shut(xy, shut, bosses, more=0.):
    """在不在首领圈、禁飞区里，再往外多留 more（像素）。"""
    return any(math.dist(xy, at) <= radius + more for at, radius in bosses) or any(
        cv2.pointPolygonTest(zone.contour, (float(xy[0]), float(xy[1])), True) >= -zone.radius - more for zone in shut)


def _step(ground, spot, way, metres):
    """离箱子这么远的那一点：(世界 x, 世界 z, 底图像素)。"""
    wx, wz = ground.data.world(spot.x, spot.y)
    wx, wz = wx + metres * math.sin(math.radians(way)), wz + metres * math.cos(math.radians(way))
    return wx, wz, ground.data.pixel(wx, wz)


def beside(ground, spot, shut, bosses, near=()):
    """箱子旁边能落脚的 ((x, y, 高), …)，好的在前。near 是附近的刷新点，挑背着它们的那一侧。
    随包写着落脚点的先用它：这里的表 1 米一格、连旁边一圈取最高，窄房脊、木栈道旁边的半空也当成平地。
    一处都没有的，只看脚下那一格再找一遍：旁边一米的石头也算到脚下，好好的平地会说没处落脚（100703、100903）。"""
    return _shipped(ground, spot, shut, bosses) or _beside(ground, spot, shut, bosses, near, False) or _beside(ground, spot, shut, bosses, near, True)


def _shipped(ground, spot, shut, bosses):
    """随包写着的落脚点里，这会儿还用得了的。水一定要查：真碰撞面里没有水。只看脚下那一格，和写的高度差得多就当没有：游戏更新以后不会照旧数往下跳。"""
    out, (x, z) = [], ground.data.world(spot.x, spot.y)
    for east, north, more in getattr(spot, "feet", ()):
        wx, wz, height = x + east, z + north, spot.height + more
        xy, here = ground.data.pixel(wx, wz), tread(ground, wx, wz, spot.height + FROM_M, True)
        if (here is None or abs(here - height) > SAME_M or _wet(ground, xy, height) or _shut(xy, shut, bosses)
                or any(low > height + HEAD_M for low, _ in ground.overhead(*xy))):
            continue
        out.append((*xy, height))
    return tuple(out)


def _beside(ground, spot, shut, bosses, near, close):
    out, found = ways(ground, spot, shut, bosses), []
    here = spot.x, spot.y
    near = [one for one in near if math.dist(one, here) * ground.scale <= KIBO_M]
    for k in range(SIDES):
        way = k * 360 / SIDES
        wx, wz, xy = _step(ground, spot, way, ASIDE_M)
        height = tread(ground, wx, wz, spot.height + FROM_M, close)
        if (height is None or abs(height - spot.height) > LEVEL_M or _wet(ground, xy, height) or _shut(xy, shut, bosses)
                or any(low > height + HEAD_M for low, _ in ground.overhead(*xy))):
            continue
        facing = any(math.dist(xy, one) < math.dist(here, one) + AWAY_M / ground.scale for one in near)
        turn = min((abs((way - one + 180) % 360 - 180) for one in out), default=0)
        found.append(((_walled(ground, wx, wz, height), facing, turn, k), (*xy, height)))        # 撞着的只排后面：真石头没有碰撞体那么胖
    return tuple(place for _, place in sorted(found))


def ways(ground, spot, shut, bosses):
    """能往外跑开 30 米的方向（度），好的在前：不过水的、两边也有路的。往后退隔几秒会横着挪一下。"""
    found, wx, wz = {}, *ground.data.world(spot.x, spot.y)
    start = tread(ground, wx, wz, spot.height + 1)
    for k in range(WAYS):
        way, last, wet = k * 360 / WAYS, spot.height if start is None else start, False
        for metres in range(2, RUN_M + 1):                              # 头两米里有箱子自己
            wx, wz, xy = _step(ground, spot, way, metres)
            height = tread(ground, wx, wz, last + STEP_M)
            if (height is None or last - height > FALL_M or _shut(xy, shut, bosses, CLEAR_M / ground.scale)
                    or metres > 2 and _walled(ground, wx, wz, height)):
                break
            last, wet = height, wet or _wet(ground, xy, height)
        else:
            found[k] = way, wet
    room = lambda k: sum((k + side) % WAYS in found for side in (-2, -1, 1, 2))
    return tuple(found[k][0] for k in sorted(found, key=lambda k: (found[k][1], -room(k), k)))


def sees(ground, spot, xy, high):
    """停在这一点、人在这么高，直着看不看得见箱子。"""
    from src.kibo import hunt_plan
    world = ground.data.world
    return hunt_plan._sees(ground.data, (*world(*xy), high), (*world(spot.x, spot.y), spot.height + hunt_plan.CHEST_M))


def lookouts(ground, spot, shut, bosses, allowed=lambda a, b: True):
    """旁边没有路跑的，传送走再飞回来，停在哪几处半空看宝箱怪：[(x, y, 人在多高)]，好的在前，一个方向最多一处。离它 25 到 35 米、比它高；四周一圈空得开，头上一直到天都没有盖的，停偏几米也碰不着东西。
    中间没有东西挡着的排前面。从旁边进去的（spot.side）只要这样的：一处都没有，就是它在洞里头，外面看不到。allowed：那一点让不让飞过去（flight_edge_check）。"""
    data, found = ground.data, []
    for k in range(WAYS):
        best = None
        for n, metres in enumerate(LOOK_M):
            wx, wz, xy = _step(ground, spot, k * 360 / WAYS, metres)
            around = [(wx + r * math.sin(a), wz + r * math.cos(a)) for r in (0., OPEN_M / 2, OPEN_M) for a in (i * math.pi / 4 for i in range(8 if r else 1))]
            if not allowed(xy, xy) or _shut(xy, shut, bosses, CLEAR_M / ground.scale) or None in (floors := [data.surface.at(*at) for at in around]):
                continue
            top = max(*floors, *(hi for at in around for _, hi in data.solids.intervals(*at)))          # 盖在头上的也算：要从它上面降下来
            for more in OVER_M:
                high = max(spot.height + more, top + UNDER_M)
                seen = sees(ground, spot, xy, high)
                if high - spot.height <= MOST_UP_M and (seen or not getattr(spot, "side", None)):
                    best = min(filter(None, (best, ((not seen, n, high - spot.height), (*xy, high)))))
                if seen:
                    break
        if best:
            found.append((best[0], k, best[1]))
    return [post for *_, post in sorted(found)]


def wrapped(ground, spot):
    """照碰撞体，箱子是不是在一块高出它两米以上的石头里。"""
    wx, wz = ground.data.world(spot.x, spot.y)
    return any(lo < spot.height + 1.5 and hi > spot.height + 2 for lo, hi in ground._solid(wx, wz))


def closed(ground, spot, shut, bosses):
    """这一处为什么不去，能去是空串。真去以前照本机地形再问一遍；「裹在石头里」照随包那份写的，看过画面才放开。"""
    if getattr(spot, "side", None):                          # 从旁边进：只看首领圈、禁飞区
        return egg_pick.closed(ground, spot, shut, bosses)
    return (egg_pick.closed(ground, spot, shut, bosses) or ("" if beside(ground, spot, shut, bosses) else NO_FOOT)
            or (WRAPPED if spot.closed == WRAPPED else ""))
