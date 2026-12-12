"""本轮目标的三维扫描覆盖账本。"""
import json
import math
from dataclasses import dataclass


K_FORWARD = 1.0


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
    """飞行用 observe_bound；observe 保留历史 100 米球，用于估算和旧录像对照。"""
    def __init__(self, targets):
        targets = list(targets)
        self.estimate = None if getattr(self, "_child", False) else _Child(targets)
        self.targets = {p.id: (p.x, p.y) for p in targets}
        self.scanned = set()
        self.segment_scanned = set()
        self.skipped = []
        self.since = {}
        self.previous = None
        self.replay = False
        self.air_seconds = self.visual_seconds = 0.
        self.visual_interval = None

    def replay_height(self, now, airborne, recent):
        self.replay = True
        if self.visual_interval is not None:
            start, expires = self.visual_interval
            self.air_seconds += max(0., now - start)
            self.visual_seconds += max(0., min(now, expires) - start)
        expires = recent[0] + 15 if recent else now
        self.visual_interval = (now, expires) if airborne else None
        return recent[1] if airborne and recent and 0 <= now - recent[0] <= 15 else None

    def replay_report(self):
        share = f"{100*self.visual_seconds/self.air_seconds:.1f}%" if self.air_seconds else "暂无飞行时间"
        return f"全图 {len(self.targets)} 个目标，估计覆盖 {len(self.estimate.scanned | self.scanned)} 个（含上界确认），有可用视觉高度的飞行时间占比 {share}。"

    def observe(self, now, xy, scale, height, estimated=None):
        if self.estimate is not None:
            self.estimate.observe(now, xy, scale, estimated if estimated is not None else height)
        self._observe(now, xy, scale, height, 100, 0)

    def observe_bound(self, now, xy, scale, height, estimated, region, grid, labels):
        self.estimate.observe(now, xy, scale, estimated)
        self._observe(now, xy, scale, height, 96, 5,
                      lambda point: target_bound(height, region, xy, point, grid, labels))

    def interrupt(self):
        self.visual_interval = None
        self.since.clear()
        if self.estimate is not None:
            self.estimate.since.clear()

    def _observe(self, now, xy, scale, height, radius, error, bound_at=None):
        if self.previous is None or not 0 <= now-self.previous <= 1.5:
            self.since.clear()
        self.previous = now
        if (xy is None or height is None or scale is None or scale <= 0 or height < 0
                or not all(math.isfinite(v) for v in (*xy, height, scale, now))):
            self.since.clear()
            return
        confirmed = self.segment_scanned if bound_at else self.scanned
        for key, point in self.targets.items():
            if key in confirmed:
                continue
            d = math.dist(xy, point) * scale + error
            if d*d + height*height > radius*radius:
                self.since.pop(key, None)
                continue
            h = bound_at(point) if bound_at else height
            if h is None or d*d + h*h > radius*radius:
                self.since.pop(key, None)
            elif now-self.since.setdefault(key, now) >= 1.5:
                confirmed.add(key)
                self.scanned.add(key)

    def rows(self):
        est = self.estimate.scanned if self.estimate is not None else set()
        return [dict(id=k, x=p[0], y=p[1], status="SCANNED" if k in self.scanned else
                     "ESTIMATED" if k in est else "UNSCANNED")
                for k,p in self.targets.items()]


class _Child(Coverage):
    _child = True


def save(folder, ledgers):
    path = folder / "coverage.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({r:{"targets": l.rows(), "skipped_waypoints": l.skipped} for r,l in ledgers.items()}, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)
