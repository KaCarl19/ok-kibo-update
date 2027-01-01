"""按今日未覆盖点规划开放飞行路线，坐标单位为大地图像素。"""
from dataclasses import dataclass
from functools import cache
from heapq import heappop, heappush
from math import ceil, cos, dist, floor, isfinite, sin, tau

import numpy as np

from src.kibo import scan_range
from src.kibo.obstacles import grid_detour, regional
from src.kibo.no_go import zones
from src.kibo.route import Waypoint
from src.kibo.terrain import approved


@dataclass
class PlanResult:
    waypoints: list
    covered_ids: set
    skipped_ids: set
    est_seconds: float
    risky_segments: int = 0


def _samples(a, b, pieces):
    for i in range(1, pieces):
        t = i / pieces
        yield (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _terrain_penalty(terrain, a, b, m_per_px, obstacles=None):
    if obstacles is not None and obstacles.crosses(a,b):
        return float("inf")
    if terrain is None:
        return 0.
    cliffs, rocks, rise = terrain.segment(a, b)
    return (6 * cliffs + 12 * rocks + 5 * rise) / m_per_px


def _nearest(start, stops, cost):
    order = [start]
    remaining = sorted(stops)
    while remaining:
        a = order[-1]
        remaining.sort(key=lambda b: dist(a, b))
        best = remaining[0]
        price = cost(a, best)
        for b in remaining[1:]:
            if dist(a, b) >= price:
                break
            candidate = cost(a, b)
            if candidate < price:
                best, price = b, candidate
        remaining.remove(best)
        order.append(best)
    return order


def _two_opt(order, cost, passes=2, window=20, directional=False):
    # Open path: keep the start fixed, allow the final stop to change.
    order = list(order)
    for _ in range(passes):
        changed = False
        for i in range(1, len(order) - 1):
            for j in range(i + 1, min(i + window + 1, len(order))):
                a, b, c = order[i-1], order[i], order[j]
                old = cost(a, b)
                lower = dist(a, c)
                if j + 1 < len(order):
                    d = order[j+1]
                    old += cost(c, d)
                    lower += dist(b, d)
                reverse_cost = 0.
                if directional:
                    old += sum(cost(order[k],order[k+1]) for k in range(i,j))
                    reverse_cost = sum(cost(order[k+1],order[k]) for k in range(i,j))
                if lower + reverse_cost >= old:
                    continue
                new = cost(a, c) + reverse_cost
                if j + 1 < len(order):
                    new += cost(b, d)
                if new + 1e-8 < old:
                    order[i:j+1] = reversed(order[i:j+1])
                    changed = True
        if not changed:
            break
    return order


def safe_edge(a, b, inside, scale, circles, areas=()):
    if any(z.crosses(a, b) for z in areas):
        return False
    dx, dy = b[0]-a[0], b[1]-a[1]
    length2 = dx*dx + dy*dy
    for x, y, r in circles:
        t = min(1., max(0., ((x-a[0])*dx + (y-a[1])*dy) / length2)) if length2 else 0.
        if dist((x, y), (a[0]+t*dx, a[1]+t*dy)) <= r:
            return False
    return all(inside(*p) for p in (a, b)) and all(
        inside(*p) for p in _samples(a, b, ceil(dist(a, b)*scale / 2)))


def flight_edge_check(region, scale, rocks=True):
    """建立本次路线共用的硬障碍、禁飞区与红线判定。rocks=False：按真实地形飞，山石有地形数据管着，不查老的障碍图，也不理会以前手画的圈（no_go）。
    障碍图是照地图颜色认的，岩壁边上的群落、蛋巢都圈在里面（2026-12-22：有蛋的巢里五个因此去不了）。"""
    from src.kibo.boundary import inside
    grid = regional(region, scale) if rocks else None
    if rocks and grid is None:
        raise ValueError(f"{region} 缺少障碍地图")
    areas = zones(region, scale, not rocks)

    def allowed(a, b):
        return not (rocks and grid.crosses(a, b)) and safe_edge(a, b, lambda x, y: inside(region, x, y, scale), scale, (), areas)
    allowed.areas = areas          # 选传送点自己还要先筛一遍，得和这里是同一批（route.route_transfer）
    return allowed


def safe_drawing(points, scale, allowed, *, follow_line=False):
    """保留画线顺序，在不通行的边之间插入已校验的绕行点。"""
    result = []
    for index, point in enumerate(points):
        b = point.x, point.y
        if not allowed(b, b):
            if 0 < index < len(points)-1:
                continue  # 障碍内的笔画采样点由前后可达点之间的绕行代替
            raise ValueError(f"第 {index+1} 个航点位于障碍或禁飞区，无法安全抵达")
        if result:
            a = result[-1].x, result[-1].y
            if not allowed(a, b):
                bends = grid_detour(a, b, allowed, max(4, round(14/scale)), follow_line=follow_line)
                if bends is None:
                    raise ValueError(f"第 {index} 至 {index+1} 个航点之间没有安全绕行路径")
                result.extend(Waypoint(*q, scan=False, mount=point.mount) for q in bends)
        result.append(point)
    return result


def shorten_segment(points, allowed):
    """开放路径 2-opt；保留第一个航点和所有航点属性，只新增可通行边。"""
    path = list(points)
    xy = [(p.x, p.y) for p in path]
    while True:
        changed = False
        for i in range(1, len(path)-1):
            for j in range(i+1, len(path)):
                a, b, c = xy[i-1], xy[i], xy[j]
                d = xy[j+1] if j+1 < len(path) else None
                saving = dist(a,b) - dist(a,c)
                if d is not None:
                    saving += dist(c,d) - dist(b,d)
                if saving > 1e-6 and allowed(a,c) and (d is None or allowed(b,d)):
                    xy[i:j+1] = reversed(xy[i:j+1])
                    path[i:j+1] = reversed(path[i:j+1])
                    changed = True
        if not changed:
            return path


def relocate(p, required, radius, inside):
    """将点移动到满足约束的可行位置。"""
    for ring in range(1,65):
        r = radius*ring/32
        for i in range(64):
            q = (p[0]+r*cos(tau*i/64),p[1]+r*sin(tau*i/64))
            if all(dist(q,t)<=radius+1e-8 for t in required) and inside(*q):
                return q


def _cover(coords, radius, inside, priority=0):
    # Occupied grid centroids give midpoint candidates without quadratic pairs.
    buckets = {}
    for x, y in coords:
        buckets.setdefault((floor(x / radius), floor(y / radius)), []).append((x, y))
    candidates = dict.fromkeys(c for c in coords if inside(*c))  # 目标本身在禁飞区里就不能当航点
    for group in buckets.values():
        center = tuple(sum(axis) / len(group) for axis in zip(*group))
        if inside(*center):
            candidates[center] = None
    if len(coords) <= 32:
        for i, (x, y) in enumerate(coords):
            for u, v in coords[:i]:
                mid = ((x+u)/2, (y+v)/2)
                if dist((x, y), mid) <= radius and inside(*mid):
                    candidates[mid] = None
    # 禁区内的目标可从圈外侧扫到，候选位置也必须满足边界和其它禁区。
    for a, b in sorted(set(coords) - candidates.keys()):
        for i in range(12):
            angle = i * tau / 12
            p = (a + .95 * radius * cos(angle), b + .95 * radius * sin(angle))
            if inside(*p):
                candidates[p] = None
    x, y = np.asarray(coords).T
    masks = {}
    for a, b in candidates:
        near = (x-a)**2 + (y-b)**2 <= radius**2
        masks[a, b] = int.from_bytes(np.packbits(near, bitorder="little"), "little")
    remaining = (1 << len(coords)) - 1
    stops = []
    while remaining and masks:
        winner = max(masks, key=lambda p: ((masks[p] & remaining & priority).bit_count(),
                                           (masks[p] & remaining).bit_count()))
        if not masks[winner] & remaining:
            break  # 剩下的点没有任何可用航点能覆盖（例如在首领禁飞区深处）
        stops.append(winner)
        remaining &= ~masks[winner]
    return stops, masks


def plan(points, start, region, m_per_px, *, inside, scan_m=None, cover_ratio=.8,
         max_minutes=5, speed=8, spacing_m=40):
    scan_m = scan_range.metres() if scan_m is None else scan_m
    if not all(isfinite(v) and v > 0 for v in
               (m_per_px, scan_m, cover_ratio, speed, spacing_m, max_minutes)):
        raise ValueError("规划比例、半径、速度、间距和时限必须为正数")
    if zones(region, m_per_px) or regional(region, m_per_px) is not None:
        points = list(points)
        segments, _ = plan_segments(points, [start], region, m_per_px, inside=inside,
                                    scan_m=scan_m, cover_ratio=cover_ratio, speed=speed,
                                    spacing_m=spacing_m, segment_minutes=max_minutes,
                                    terrain=approved(region), single_segment=True)
        path = []
        prev = start
        seconds = 0.
        for wp in segments[0].waypoints if segments else []:
            duration = dist(prev,(wp.x,wp.y))*m_per_px/speed
            if path and seconds + duration > max_minutes*60:
                break
            path.append(wp)
            seconds += duration
            prev = (wp.x,wp.y)
        areas = zones(region,m_per_px)
        hit = {p.id for p in points if inside(p.x,p.y) and not any(z.contains((p.x,p.y)) for z in areas)
               and any(dist((p.x,p.y),(w.x,w.y))*m_per_px <= scan_m*cover_ratio for w in path)}
        return PlanResult(path,hit,{p.id for p in points}-hit,seconds)
    inside = cache(inside)
    points = list(points)
    ids = {p.id for p in points}
    valid = [p for p in points if inside(p.x, p.y)]
    if not valid:
        return PlanResult([], set(), ids, 0)
    spacing = spacing_m / m_per_px
    stops, masks = _cover([(float(p.x), float(p.y)) for p in valid],
                          cover_ratio * scan_m / m_per_px, inside)

    @cache
    def edge(a, b):
        pieces = max(1, ceil(dist(a, b) / spacing))
        unsafe = not (inside(*a) and inside(*b) and
                      all(inside(*p) for p in _samples(a, b, pieces)))
        return dist(a, b) * (5 if unsafe else 1), unsafe

    terrain = approved(region)

    @cache
    def cost(a, b):
        return edge(*sorted((a, b)))[0] + _terrain_penalty(terrain, a, b, m_per_px)

    order = _two_opt(_nearest(tuple(start), stops, cost), cost, directional=terrain is not None)
    waypoints = []
    seconds = risky = covered = 0
    for i, (a, b) in enumerate(zip(order, order[1:])):
        length = dist(a, b)
        duration = length * m_per_px / speed
        if waypoints and seconds + duration > max_minutes * 60:
            break
        unsafe = edge(*sorted((a, b)))[1]
        risky += unsafe
        if i and length > 2 * spacing and not unsafe:
            waypoints.extend(Waypoint(*p) for p in _samples(a, b, ceil(length / spacing)))
        waypoints.append(Waypoint(*b))
        seconds += duration
        covered |= masks[b]
    hit = {p.id for i, p in enumerate(valid) if covered & (1 << i)}
    waypoints = shorten_segment(waypoints, lambda a, b: safe_edge(a, b, inside, m_per_px, ()))
    chain = [tuple(start), *((p.x, p.y) for p in waypoints)]
    seconds = sum(dist(a,b) for a,b in zip(chain, chain[1:])) * m_per_px / speed
    risky = sum(edge(*sorted((a,b)))[1] for a,b in zip(chain,chain[1:]))
    return PlanResult(waypoints, hit, ids - hit, seconds, risky)


@dataclass
class Segment:
    transfer: tuple       # 本段出发的传送点（大地图像素）
    waypoints: list
    seconds: float
    covered_ids: set


# 扫描范围是以玩家为中心、半径 scan_m 的球体，不给就问 scan_range。离地 h 米时地面覆盖半径 = √(scan_m² − h²)，
# 规划按 cover_ratio·scan_m 算（100 米时是 80 米），相当于假设离奇波高度差 ≤ 60 米；飞太高会漏扫，起飞爬升不要过久。
def plan_segments(points, transfers, region, m_per_px, *, inside, scan_m=None, cover_ratio=.8,
                  speed=8, spacing_m=40, segment_minutes=5, jump_m=0, avoid=(), avoid_m=60, setup_s=10, terrain=None, groups=(), single_segment=False, blocked=frozenset(), obstacles="auto", stats=None):
    """整图全覆盖：一次求出覆盖全部点的航点和顺序，再切成若干段，每段从最近的传送点出发。

    在有序航点间优化分段；按进场距离、段时长软目标及传送代价选择切点。
    """
    scan_m = scan_range.metres() if scan_m is None else scan_m
    areas = zones(region, m_per_px)
    if obstacles == "auto":
        centers = tuple(tuple(sum(axis)/len(g) for axis in zip(*[(p.x,p.y) for p in g]))
                        for g in groups if g)
        obstacles = regional(region, m_per_px, colony_points=centers)
    crosses = cache(obstacles.crosses) if obstacles is not None else lambda a,b: False
    reachable = cache(inside)
    # avoid 每项 (x, y) 用 avoid_m；(x, y, 半径米) 用自己的半径（例如录像里常卡住的地形点）
    avoid = [(float(a[0]), float(a[1]), (float(a[2]) if len(a) > 2 else avoid_m) / m_per_px) for a in avoid]

    @cache
    def inside(x, y):
        # 航点/航线：在边界内，且离首领（会拉进战斗）/常卡点至少各自的半径
        return (obstacles is None or not obstacles.contains((x,y))) and reachable(x, y) and not any(z.contains((x,y)) for z in areas) and all(dist((x, y), (ax, ay)) > r for ax, ay, r in avoid)

    points = list(points)
    all_ids = {p.id for p in points}
    points = [p for p in points if reachable(p.x, p.y) and not any(z.contains((p.x,p.y)) for z in areas)]
    transfers = [tuple(map(float, t)) for t in transfers if inside(*t)]
    if not points or not transfers:
        return [], all_ids
    coords = [(float(p.x), float(p.y)) for p in points]
    dense = {p.id for group in groups for p in group}
    priority = sum(1 << i for i,p in enumerate(points) if p.id in dense)
    radius = cover_ratio * scan_m / m_per_px
    stops, masks = _cover(coords, radius, inside, priority)
    if obstacles is not None:
        original, responsibilities = _cover(coords, radius, lambda x,y: reachable(x,y) and
            not any(z.contains((x,y)) for z in areas) and all(dist((x,y),(ax,ay))>r for ax,ay,r in avoid), priority)
        alternatives = stops
        stops = []
        covered_mask = 0
        for q in original:
            if not obstacles.contains(q):
                stops.append(q)
                masks[q] = responsibilities[q]
                covered_mask |= masks[q]
                continue
            required = [p for i,p in enumerate(coords) if responsibilities[q] & (1<<i)]
            candidate = relocate(q, required, radius, inside)
            if candidate is not None:
                if stats is not None:
                    stats["moved"] += 1
                if candidate not in stops:
                    stops.append(candidate)
                    masks[candidate] = responsibilities[q]
                covered_mask |= masks[candidate]
        for q in alternatives:
            if masks[q] & ~covered_mask:
                stops.append(q)
                covered_mask |= masks[q]
    for group in groups:
        center = tuple(sum(axis)/len(group) for axis in zip(*[(p.x,p.y) for p in group]))
        options = [center, *((p.x,p.y) for p in group)]
        anchor = min((q for q in options if inside(*q)), key=lambda q: dist(q,center), default=None)
        if anchor and all(dist(anchor,q)*m_per_px > 35 for q in stops):
            stops.append(anchor)
            masks[anchor] = 0
    spacing = spacing_m / m_per_px

    @cache
    def edge(a, b):
        pieces = max(1, ceil(dist(a, b) / spacing))
        unsafe = not all(inside(*p) for p in _samples(a, b, pieces))
        return dist(a, b) * (5 if unsafe else 1), unsafe

    @cache
    def penalty(a, b):
        base = _terrain_penalty(terrain, a, b, m_per_px)
        pieces = max(1, ceil(dist(a,b) * m_per_px / 10))
        high = 0
        for i in range(pieces):
            t = (i + .5) / pieces
            q = (a[0]+(b[0]-a[0])*t, a[1]+(b[1]-a[1])*t)
            if obstacles is not None and obstacles.contains(q):
                high += 1
            elif terrain is not None and hasattr(terrain, "point"):
                level, rock = terrain.point(*q)
                high += rock or 4 <= level < 255
        return base + dist(a,b) * high / pieces

    @cache
    def cost(a, b):
        if (a,b) in blocked:
            return float("inf")
        return edge(*sorted((a, b)))[0] + _terrain_penalty(terrain,a,b,m_per_px,obstacles)

    def nearest_transfer(p):
        return min(transfers, key=lambda t: dist(t, p))

    if not stops:
        return [], all_ids
    # 比较四个方向的起点，降低单一贪心起点留下长折返的概率。
    ends = (min(stops), max(stops), min(stops, key=lambda p: p[1]), max(stops, key=lambda p: p[1]))
    starts = dict.fromkeys(nearest_transfer(p) for p in ends)
    orders = (_two_opt(_nearest(t, stops, cost), cost, passes=5, window=len(stops), directional=bool(blocked) or terrain is not None) for t in starts)
    order = min(orders, key=lambda path: sum(cost(a, b) for a, b in zip(path, path[1:])))
    segments, current, seconds, covered = [], [], 0.0, 0
    origin = order[0]
    prev = origin

    def flush():
        nonlocal current, seconds, covered
        if current:
            hit = {p.id for i, p in enumerate(points) if covered & (1 << i)}
            current = shorten_segment([Waypoint(*origin), *current],
                                      lambda a, b: not crosses(a,b) and safe_edge(a, b, reachable, m_per_px, avoid, areas))[1:]
            # 直接交换若会切常卡圈，可用更短的安全折线解开剩余交叉。
            path = [Waypoint(*origin), *current]
            def side(a, b, p):
                return (b.x-a.x)*(p.y-a.y) - (b.y-a.y)*(p.x-a.x)
            for i in range(1, len(path)-2):
                a, b = path[i-1:i+1]
                for j in range(i+1, len(path)-1):
                    c, d = path[j:j+2]
                    if side(a,b,c)*side(a,b,d) >= 0 or side(c,d,a)*side(c,d,b) >= 0:
                        continue
                    aa, bb, cc, dd = [(p.x,p.y) for p in (a,b,c,d)]
                    # 原两条安全边的交点可作折点，即使直接交换会撞圈也有保守绕行线。
                    fraction = side(c,d,a) / (side(c,d,a)-side(c,d,b))
                    junction = (a.x+fraction*(b.x-a.x), a.y+fraction*(b.y-a.y))
                    left = [] if safe_edge(aa,cc,reachable,m_per_px,avoid,areas) else [junction]
                    right = [] if safe_edge(bb,dd,reachable,m_per_px,avoid,areas) else [junction]
                    links = [[aa,*left,cc], [bb,*right,dd]]
                    edges = [(u,v) for line in links for u,v in zip(line,line[1:])]
                    if (sum(dist(u,v) for u,v in edges) + 1e-6 < dist(aa,bb)+dist(cc,dd)
                            and all(not crosses(u,v) and safe_edge(u,v,reachable,m_per_px,avoid,areas) for u,v in edges)):
                        path[i:j+1] = [*(Waypoint(*q) for q in left), *reversed(path[i:j+1]),
                                       *(Waypoint(*q) for q in right)]
                        break
            current = path[1:]
            chain = [origin, *((p.x, p.y) for p in current)]
            seconds = sum(dist(a,b) for a,b in zip(chain, chain[1:])) * m_per_px / speed
            segments.append(Segment(origin, current, seconds, hit))
        current, seconds, covered = [], 0.0, 0

    @cache
    def allowed(u,v):
        return (u,v) not in blocked and not crosses(u,v) and safe_edge(u,v,reachable,m_per_px,avoid,areas)

    def detours(a, b):
        if obstacles is not None:
            if allowed(a,b):
                return []
            return grid_detour(a,b,allowed,max(4,round(14/m_per_px)))

        """对穿圈的线段，在附近圆周的安全候选点间找最短绕行折线。"""
        def clearance(u, v, c):
            dx, dy = v[0]-u[0], v[1]-u[1]
            length2 = dx*dx + dy*dy
            t = max(0., min(1., ((c[0]-u[0])*dx + (c[1]-u[1])*dy) / length2)) if length2 else 0.
            return dist((u[0]+t*dx, u[1]+t*dy), c[:2])

        def crosses(u, v):
            return any(z.crosses(u,v) for z in areas) or any(clearance(u, v, c) <= c[2] for c in avoid)

        if not crosses(a, b):
            return []
        nodes = [b, *(q for z in areas if z.crosses(a,b) for q in z.candidates() if inside(*q))]
        for cx, cy, radius in avoid:
            if clearance(a, b, (cx, cy)) > 3 * radius:
                continue
            for i in range(16):
                angle = i * tau / 16
                r = radius + max(radius * .08, 10 / m_per_px)
                w = (cx + r * cos(angle), cy + r * sin(angle))
                if inside(*w):
                    nodes.append(w)
        paths = [(0., a, ())]
        best = {a: 0.}
        while paths:
            length, u, bends = heappop(paths)
            if u == b:
                return list(bends[:-1])
            if length > best[u]:
                continue
            for v in nodes:
                new = length + dist(u, v)
                if new >= best.get(v, float("inf")) or crosses(u, v):
                    continue
                if all(reachable(*w) for w in _samples(u, v, ceil(dist(u, v)/spacing))):
                    best[v] = new
                    heappush(paths, (new, v, (*bends, v)))
        return None

    # 在固定遍历顺序上选全程代价最小的切点。把传送进场和准备时间计入，
    # 允许适度超时，避免为尾部一两个航点另开一段。
    stops = order[1:]
    n = len(stops)
    best = [0.] + [float("inf")] * n
    parent = [0] * (n + 1)
    for i, start in enumerate(stops):
        duration = dist(nearest_transfer(start), start) * m_per_px / speed
        terrain_seconds = penalty(nearest_transfer(start), start) * m_per_px / speed
        for j in range(i, n):
            if j > i:
                terrain_seconds += penalty(stops[j-1], stops[j]) * m_per_px / speed
                duration += dist(stops[j-1], stops[j]) * m_per_px / speed
            over = max(0., duration - segment_minutes * 60)
            price = best[i] + max(setup_s, 3 * jump_m / speed) + duration + terrain_seconds + .6 * over
            if price < best[j+1]:
                best[j+1], parent[j+1] = price, i
            if over > segment_minutes * 30:
                break
    cuts = set()
    j = n
    while j:
        j = parent[j]
        cuts.add(j)
    for index, stop in enumerate(stops):
        fly = dist(prev, stop) * m_per_px
        t = nearest_transfer(stop)
        hop = dist(t, stop) * m_per_px
        if index in cuts and (not single_segment or index == 0):
            flush()
            origin, prev = t, t
            fly = hop
        bends = detours(prev, stop) if avoid or areas or obstacles is not None else []
        if bends is None and obstacles is not None and not single_segment:
            for alternate in sorted(transfers,key=lambda q:dist(q,stop)):
                bends = detours(alternate,stop)
                if bends is not None:
                    flush()
                    origin = prev = alternate
                    break
        if bends is None:
            continue
        if stats is not None:
            stats["bends"] += len(bends)
        if bends:
            current.extend(Waypoint(*w) for w in bends)
        elif obstacles is None and fly > 2 * spacing_m and not edge(*sorted((prev, stop)))[1] and current:
            current.extend(Waypoint(*p) for p in _samples(prev, stop, ceil(fly / spacing_m)))
        current.append(Waypoint(*stop))
        chain = [prev, *bends, stop]
        seconds += sum(dist(a, b) for a, b in zip(chain, chain[1:])) * m_per_px / speed
        covered |= masks[stop]
        prev = stop
    flush()
    hit = set().union(*(s.covered_ids for s in segments)) if segments else set()
    return segments, all_ids - hit


def clean_segments(segments, targets, stations, scale, allowed, blocked, trapped, hazards, radius=80):
    """在最终航点上清洗，保留扫描责任；所有新连接重新检查禁区。"""
    moved, unresolved, cleaned = 0, [], []
    for segment in segments:
        path = [segment.transfer, *((p.x,p.y) for p in segment.waypoints)]
        for i in range(1,len(path)):
            p = path[i]
            if p not in trapped:
                continue
            required = [q for q in targets if dist(p,q)*scale <= radius+1e-6]
            candidates = ((p[0]+r*cos(a*tau/32)/scale,p[1]+r*sin(a*tau/32)/scale)
                          for r in (50,55,60,65) for a in range(32))
            for q in candidates:
                if (all(dist(q,t)*scale <= radius for t in required)
                        and all(dist(q,h)*scale > 25 for h in hazards | trapped)
                        and allowed(path[i-1],q) and (i+1==len(path) or allowed(q,path[i+1]))):
                    path[i] = q
                    moved += 1
                    break
            else:
                unresolved.append(p)
        if any(e in blocked for e in zip(path,path[1:])):
            def cost(a,b):
                return dist(a,b) if (a,b) not in blocked and allowed(a,b) else float("inf")
            # 只接受全部内部反向边也可通行的反转，避免 inf-inf。
            for i in range(1,len(path)):
                if (path[i-1],path[i]) not in blocked:
                    continue
                for j in range(i+1,len(path)):
                    trial = [*path[:i],*reversed(path[i:j+1]),*path[j+1:]]
                    if all(isfinite(cost(a,b)) for a,b in zip(trial[i-1:j+1],trial[i:j+2])):
                        path = trial
                        break
        part = [path[0]]
        for p in path[1:]:
            if (part[-1],p) in blocked:
                if len(part)>1:
                    cleaned.append(Segment(part[0],[Waypoint(*q) for q in part[1:]],0,set()))
                origins = [t for t in stations if (t,p) not in blocked and allowed(t,p)]
                if not origins:
                    raise ValueError("禁行边拆段后没有安全进场传送点")
                part = [min(origins,key=lambda t:dist(t,p))]
            part.append(p)
        if len(part)>1:
            cleaned.append(Segment(part[0],[Waypoint(*q) for q in part[1:]],0,set()))
    return cleaned,moved,unresolved
