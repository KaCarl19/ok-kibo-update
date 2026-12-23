"""以本机单层地面和 PC 升降记录复核离地高度。仅用于预览与记录。"""
from dataclasses import dataclass
from math import ceil, dist

from .apc_flight import coordinate, finite

_MAX_METRES = 288.


def _numbers(*values):
    try:
        return finite(*values)
    except OverflowError:
        return False


def _point(xy):
    try:
        return coordinate(xy)
    except OverflowError:
        return False


def _ground(terrain, xy):
    try:
        level = terrain.ground(xy)
    except (ValueError, TypeError, LookupError, ArithmeticError, AttributeError, OSError):
        return None
    return float(level) if _numbers(level) else None


def _interior(a, b, intervals):
    # 等长分段，保留正反采样相同的检查点。两端由调用方给出。
    for i in range(1, intervals):
        yield tuple((x * (intervals - i) + y * i) / intervals for x, y in zip(a, b))


def _intervals(metres):
    # 每四米以内检查一次中点。单段上限 144 个区间。
    return 2 * max(1, ceil(metres / 4)) if metres else 0


@dataclass(frozen=True)
class Profile:
    start: float
    end: float
    peak: float
    samples: int

    @property
    def rise(self):
        return self.peak - self.start


@dataclass(frozen=True)
class GroundInspection:
    length_m: float = 0.
    measured_m: float = 0.
    complete: Profile | None = None


def inspect_ground(terrain, a, b):
    """仅相邻两个有效采样点之间计入覆盖。缺口两侧不相连，不判定可通行。"""
    scale = getattr(terrain, "scale", None)
    if not (_point(a) and _point(b) and _numbers(scale) and scale > 0):
        return GroundInspection()
    length = dist(a, b) * scale
    if not _numbers(length) or length <= 0:
        return GroundInspection()
    if length > _MAX_METRES:
        return GroundInspection(length)
    count = _intervals(length)
    levels = [_ground(terrain, a)]
    levels.extend(_ground(terrain, p) for p in _interior(a, b, count))
    levels.append(_ground(terrain, b))
    if None in levels:
        measured = sum(x is not None and y is not None for x, y in zip(levels, levels[1:]))
        return GroundInspection(length, length * measured / count)
    full = Profile(levels[0], levels[-1], max(levels), len(levels))
    if not _numbers(full.rise):
        return GroundInspection(length)
    return GroundInspection(length, length, full)


def profile(terrain, a, b):
    """保持原接口，只有整段采样完整才返回剖面。"""
    return inspect_ground(terrain, a, b).complete


@dataclass(frozen=True)
class _Observation:
    terrain: object
    region: str | None
    scale: float
    xy: tuple
    integral: float
    ground: float

    def follows(self, old, dt):
        if (self.terrain is not old.terrain or self.region != old.region
                or self.scale != old.scale or not 0 < dt <= 2
                or abs(self.integral - old.integral) > 3 + 20 * dt):
            return False
        moved = dist(self.xy, old.xy) * self.scale
        if moved > 5 + 35 * dt:
            return False
        return all(_ground(self.terrain, p) is not None
                   for p in _interior(old.xy, self.xy, _intervals(moved)))


@dataclass(frozen=True)
class _Reference:
    stamp: float
    clearance: float
    origin: _Observation

    def project(self, current, now):
        elapsed = now - self.stamp
        climb = current.integral - self.origin.integral
        rise = current.ground - self.origin.ground
        estimate = self.clearance + climb - rise
        if 0 <= elapsed <= 10 and 0 <= estimate <= 180:
            return estimate, elapsed
        return None


class HeightReview:
    """同一地图连续观测内，用起点离地值加净升降、减地表起伏。"""

    def __init__(self):
        self.anchor = self.last = self.visual_stamp = None
        self._clock = -float("inf")
        self._missing_time = False

    def _discard(self):
        self.anchor = self.last = None

    def update(self, terrain, xy, now, integral, recent=None, *, grounded=False):
        # 无论本帧是否有效，已观察到的时间都不能用于下一帧重新建锚。
        previous_time = self._clock
        if not _numbers(now):
            self._missing_time = True
            self._discard()
            return None
        if now <= previous_time:
            self._discard()
            return None
        # 时间戳中断时，先收一帧重新确定界限，期间的旧视觉读数全部作废。
        after = now if self._missing_time else previous_time
        self._missing_time = False
        self._clock = now
        scale = getattr(terrain, "scale", None)
        if not (_point(xy) and _numbers(scale, integral) and scale > 0):
            self._discard()
            return None
        ground = _ground(terrain, xy)
        if ground is None:
            self._discard()
            return None
        current = _Observation(terrain, getattr(terrain, "region", None),
                               scale, tuple(xy), integral, ground)
        if self.last is not None and not current.follows(self.last, now - previous_time):
            self._discard()
            return None
        self.last = current
        if grounded is True:
            self.anchor = _Reference(now, 0., current)
        elif isinstance(recent, (tuple, list)) and len(recent) == 2 and _numbers(*recent):
            stamp, metres = recent
            if after < stamp <= now and now - stamp <= 1 and 0 <= metres <= 60:
                self.anchor = _Reference(stamp, metres, current)
        if self.anchor is None:
            return None
        self.visual_stamp = self.anchor.stamp
        result = self.anchor.project(current, now)
        if result is None:
            self.anchor = None
        return result
