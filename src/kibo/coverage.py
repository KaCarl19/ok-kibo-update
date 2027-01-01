"""本轮目标的三维扫描覆盖账本。"""
import json
import math
from dataclasses import dataclass

from src.kibo import caves, no_go, scan_range

K_FORWARD = 1.0
FIXED_HEIGHT_M = 30
GROUND_SIGMA_M = 2.  # 站在地上时高度误差这么多，和 swept.py 一样
SLACK_M, NEAR_M = 4., 5.                # 确认扫到的，范围往里收这么多，水平距离多算这么多定位误差


@dataclass
class HeightBound:
    height: float | None = None
    region: str | None = None
    xy: tuple | None = None
    stamp: float = 0.
    zone: int = 0

    def invalidate(self):
        self.height = self.xy = None

    def land(self, now, region, xy, zone):
        self.height = 0.
        self.region, self.xy, self.stamp, self.zone = region, xy, now, zone

    def integrate(self, seconds, up, down, forward=False):
        if self.height is not None:
            rate = up * (K_FORWARD if forward else 1.) if seconds >= 0 else (0. if forward else down)
            self.height = max(0., self.height + seconds * rate)

    def advance(self, now, region, xy, scale, zone):
        if (xy is None or not scale or scale <= 0 or region != self.region or zone != self.zone
                or now < self.stamp or not all(math.isfinite(v) for v in (*xy, scale, now))):
            self.invalidate()
        if self.height is not None:
            dm, dt = (.03, .1) if zone > 0 else (.15, .15)
            self.height += dm * math.dist(self.xy, xy) * scale + dt * (now - self.stamp)
            self.xy, self.stamp = xy, now
        return self.height


def target_bound(height, region, xy, point, grid, labels):
    if height is None:
        return None
    if grid is not None:
        a, b = grid.point(*xy)[0], grid.point(*point)[0]
        return None if 255 in (a, b) else height + 20 * abs(a - b)
    if region != "xysg" or labels is None:
        return None
    # 访问穿过的每一格（含角落的短区间），两端同为平原也可能隔山。
    from src.kibo.terrain import STEP
    from src.kibo.route import flight_zone
    cuts = {0., 1.}
    for start, end in zip(xy, point):
        lo, hi = sorted((start, end))
        for edge in range((math.floor(lo / STEP) + 1) * STEP, math.ceil(hi), STEP):
            cuts.add((edge - start) / (end - start))
    times = sorted(cuts)
    plain = mountain = False
    for t in (0., *((a + b) / 2 for a, b in zip(times, times[1:])), 1.):
        zone = flight_zone(labels, *(a + t * (b-a) for a, b in zip(xy, point)))
        plain |= zone > 0
        mountain |= zone < 0
        if plain and mountain:
            return None
    return height


class Coverage:
    """飞行用 observe_bound；observe 不留余地，用于估算和旧录像对照。扫描范围在建账本的时候取一次，飞到一半改了不影响这一趟。
    targets 是 snap.places 给的那些，带 z 的用它当脚下高度；ground_at(x, y) 是地面多高，没有地形数据不给。
    region 是哪张图：给了才认得空气墙，围墙里的目标人也在里面才算看到。"""
    def __init__(self, targets, ground_at=None, region=""):
        targets, self.ground_at, self.region = list(targets), ground_at, region
        self.reach = scan_range.metres()
        self.targets = {p.id: (p.x, p.y) for p in targets}
        self.shut = {p.id: k for p in targets if (k := caves.room(region, p.x, p.y, getattr(p, "z", None)))}      # 在哪一块围墙、山洞里，不在的不记
        self.estimate = None if getattr(self, "_child", False) else self._twin()
        self.scanned = set()
        self.segment_scanned = set()
        self.skipped = []
        self.since = {}
        self.previous = None
        self.replay = False
        self.air_seconds = self.visual_seconds = 0.
        self.visual_interval = None
        self.carry_after = -math.inf
        self.carried = None
        self.fixed = None
        self.near = None  # 按真实高度飞时：最好的估计在范围里看够了的，不留误差
        self.carried_height = None
        self.bases = {p.id: p.z for p in targets if getattr(p, "z", None) is not None}   # 目标脚下多高，按真实地形飞时用；没写的取地面

    @classmethod
    def of(cls, region):
        """这张图的账。要扫哪些地方、地面多高，和大地图上「看过的地方」（swept.py）是同一份。"""
        from src.kibo import snap, swept
        try:
            cells = swept.cells_for(region)
        except Exception:                        # 地形读不出来也照样跑图，只是少了地面多高
            cells = None
        return cls(snap.places(region), cells.height if cells and cells.data is not None else None, region)

    def _twin(self):
        """同一批目标，另记一本。"""
        twin = _Child(())
        twin.targets, twin.shut, twin.region, twin.reach = self.targets, self.shut, self.region, self.reach
        return twin

    def replay_height(self, now, airborne, recent):
        self.replay = True
        if self.carried is None:
            self.carried = self._twin()
        # 直接估计仍限 15 秒。仅在后 15 秒加 10 米，低空也保留固定余量。
        self.carried_height = (recent[1] + 10 if airborne and recent and recent[1] >= 0
                               and recent[0] > self.carry_after and 15 < now - recent[0] <= 30 else None)
        if self.visual_interval is not None:
            start, expires = self.visual_interval
            self.air_seconds += max(0., now - start)
            self.visual_seconds += max(0., min(now, expires) - start)
        expires = recent[0] + 15 if recent else now
        self.visual_interval = (now, expires) if airborne else None
        return recent[1] if airborne and recent and 0 <= now - recent[0] <= 15 else None

    def observe_fixed(self, now, xy, scale):
        """回放验收专用，非飞行或定位无效传空位置。独立计时，不参与补扫。"""
        if self.fixed is None:
            self.fixed = self._twin()
        self.fixed.observe(now, xy, scale, FIXED_HEIGHT_M)

    def replay_report(self):
        share = f"{100*self.visual_seconds/self.air_seconds:.1f}%" if self.air_seconds else "暂无飞行时间"
        confirmed = self.scanned
        estimated = (self.near or self.estimate).scanned - confirmed
        carried = self.carried_only()
        total = len(confirmed) + len(estimated)
        fixed = len(self.fixed.scanned) if self.fixed is not None else 0
        return (f"全图 {len(self.targets)} 个目标，估计覆盖 {total} 个（上界确认 {len(confirmed)}，"
                f"仅估计 {len(estimated)}）。沿用读数估计 {len(carried)} 个。"
                f"假定离地 {FIXED_HEIGHT_M} 米的航迹覆盖 {fixed} 个（不代表实际扫到）。"
                f"有可用视觉高度的飞行时间占比 {share}。")

    def carried_only(self):
        return self.carried.scanned - self.scanned - (self.near or self.estimate).scanned if self.carried else set()

    def covered(self):
        """跑完不用再去补的：确认扫到的，加上按最好的估计看够了的。边上那几米确认不了，可为它专门再飞一趟不值得。
        一直不知道真实高度的，后一半按离地 30 米估。"""
        guess = self.near or self.fixed
        return self.scanned | guess.scanned if guess is not None else set(self.scanned)

    def observe(self, now, xy, scale, height, estimated=None):
        if self.estimate is not None:
            self.estimate.observe(now, xy, scale, estimated if estimated is not None else height)
        self._observe(now, xy, scale, height, self.reach, 0)

    def observe_bound(self, now, xy, scale, height, estimated, region, grid, labels):
        self.estimate.observe(now, xy, scale, estimated)
        if self.carried is not None:
            self.carried.observe(now, xy, scale, self.carried_height if estimated is None else None)
        if self.near is not None:
            self.near.since.clear()              # 这一拍不知道真实高度，或者没认出位置
        if height == 0. and xy is not None and self.ground_at is not None and (z := self.ground_at(*xy)) is not None:
            # 站在地上：脚下多高查得到，别把崖上的当成和自己一样高
            self._observe(now, xy, scale, 0., self.reach - SLACK_M, NEAR_M, lambda key: self._apart(key, z, 2 * GROUND_SIGMA_M))
            return
        self._observe(now, xy, scale, height, self.reach - SLACK_M, NEAR_M,
                      lambda key: target_bound(height, region, xy, self.targets[key], grid, labels))

    def observe_exact(self, now, xy, scale, z, sigma, estimated, ground_at):
        """按真实地形飞：角色的绝对高度 z（误差 sigma）和每个目标脚下多高都知道，直接算三维距离。
        误差按两倍放宽，仍在扫描范围里才算确认扫到；不放宽的另记在 near 里。"""
        self.estimate.observe(now, xy, scale, estimated)
        if self.carried is not None:
            self.carried.observe(now, xy, scale, self.carried_height if estimated is None else None)

        self.ground_at = self.ground_at or ground_at
        self._observe(now, xy, scale, 0., self.reach - SLACK_M, NEAR_M, lambda key: self._apart(key, z, 2 * sigma), z)
        if self.near is None:
            self.near = self._twin()
        self.near._observe(now, xy, scale, 0., self.reach, 0, lambda key: self._apart(key, z, 0.), z)

    def _apart(self, key, z, spare):
        """高度 z 和这个目标脚下差多少米，加上误差余量；不知道它脚下多高是 None。"""
        if key not in self.bases:
            self.bases[key] = self.ground_at(*self.targets[key])
        return None if self.bases[key] is None else abs(z - self.bases[key]) + spare

    def invalidate_carry(self, now):
        self.carry_after = max(self.carry_after, now)
        self.carried_height = None
        if self.carried is not None:
            self.carried.since.clear()

    def interrupt(self, now=None):
        if now is None:
            now = self.visual_interval[0] if self.visual_interval else self.previous
        self.invalidate_carry(now if now is not None else -math.inf)
        self.visual_interval = None
        self.since.clear()
        for book in (self.estimate, self.fixed, self.near):
            if book is not None:
                book.since.clear()

    def _observe(self, now, xy, scale, height, radius, error, bound_at=None, z=None):
        """z：角色的绝对高度，知道才给。山洞上面也飞得了人，不知道多高的不算在洞里。"""
        if self.previous is None or not 0 <= now-self.previous <= 1.5:
            self.since.clear()
        self.previous = now
        if (xy is None or height is None or scale is None or scale <= 0 or height < 0
                or not all(math.isfinite(v) for v in (*xy, height, scale, now))):
            self.since.clear()
            return
        confirmed, here = self.segment_scanned if bound_at else self.scanned, None
        for key, point in self.targets.items():
            if key in confirmed:
                continue
            d = math.dist(xy, point) * scale + error
            if d*d + height*height > radius*radius:
                self.since.pop(key, None)
                continue
            if key in self.shut:
                here = caves.room(self.region, *xy, z) if here is None else here
                if no_go.hidden(self.shut[key], here):
                    self.since.pop(key, None)
                    continue
            h = bound_at(key) if bound_at else height
            if h is None or d*d + h*h > radius*radius:
                self.since.pop(key, None)
            elif now-self.since.setdefault(key, now) >= 1.5:
                confirmed.add(key)
                self.scanned.add(key)

    def behind(self, key, xy):
        """站在 xy 看这一处，隔着空气墙、洞顶。"""
        return key in self.shut and bool(no_go.hidden(self.shut[key], no_go.pocket(self.region, *xy)))

    def near_left(self, xy, scale, reach):
        """reach 米以内还有没有没扫到、在 xy 这里看得到的。"""
        return any(key not in self.scanned and math.dist(xy, at) * scale <= reach and not self.behind(key, xy) for key, at in self.targets.items())

    def rows(self):
        carried = self.carried_only()
        guess = self.near or self.estimate
        est = guess.scanned if guess is not None else set()
        return [dict(id=k, x=p[0], y=p[1], status="SCANNED" if k in self.scanned else
                     "ESTIMATED" if k in est else "CARRIED" if k in carried else "UNSCANNED")
                for k,p in self.targets.items()]


class _Child(Coverage):
    _child = True


def save(folder, ledgers):
    path = folder / "coverage.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({r:{"targets": l.rows(), "skipped_waypoints": l.skipped} for r,l in ledgers.items()}, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)
