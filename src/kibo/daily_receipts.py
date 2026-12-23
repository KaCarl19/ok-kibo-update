"""每日特殊寻踪的单图实扫计数。只消费本轮原生反馈，不启动定位或执行路线。"""
from dataclasses import dataclass, field
from hashlib import sha256
from math import dist
from pathlib import Path
from threading import Lock
import time

from . import susu
from .daily_search import SearchPlan, game_day, network_plan
from .habitat_patrol import Survey
from .patrol import PROJECTIONS, REGIONS, VERSION, Hold, read_file, require
from .patrol_mesh.apc_entry import Stationary, current_fix
from .patrol_mesh.apc_flight import Calibration, Fix, Flight, Terrain, finite
from .patrol_mesh.apc_network import world
from .patrol_mesh.apc_receipt import Receipt, ScanFeedback


@dataclass(frozen=True, slots=True)
class DailySummary:
    day: str
    region: str
    planned: int
    unplanned: int
    scanned: int
    executable: bool = field(default=False, init=False)

    @property
    def pending(self):
        """补线和待规划群落都在总数内，绝不以预检、经过或标记抵扣。"""
        return self.planned + self.unplanned - self.scanned


@dataclass(frozen=True, slots=True)
class _Stop:
    ids: tuple
    indices: frozenset
    xy: tuple
    height: float


def _stops(item, leg, index):
    # Receipt.sites 的高度集合会把回程高度也收进来。按 traverse 实际消耗
    # visits 的次序取第一次抵达该格的高度，换高处使用进入这一格时的高度。
    path = leg["route"]
    first = {}
    last = 0
    for start, end, y in leg["spans"]:
        require(type(start) is type(end) is int and start == last and start <= end < len(path)
                and (start < end or len(path) == len(leg["spans"]) == 1) and finite(y),
                "主线高度段不连续")
        for i in range(start, end+1):
            first.setdefault(tuple(path[i]), y)
        last = end
    require(first and last == len(path)-1, "缺少主线高度段")
    visits = {tuple(v["node"]): tuple(v["ids"]) for v in leg["visits"]}
    result = []
    for node, height in first.items():
        if node not in visits:
            continue
        number = len(result) + 1
        ids = item.at(number)
        hits = [index.sites[item.route.region, sid] for sid in ids]
        require(ids == visits[node] and all(p == world(node) and height in levels for _, p, levels in hits),
                "原始站序或站高不一致")
        result.append(_Stop(ids, frozenset(i for i, _, _ in hits), item.route.stops[number-1], height))
    require(len(result) == len(item.groups), "原始站点不完整")
    return tuple(result)


def _anchor(value):
    return type(value) is tuple and len(value) == 3 and type(value[0]) is int and finite(*value[1:])


# 原 Receipt 的更新不是并发事务。包括两个控制器共用同一回执的情形，均不排队重放。
_confirming = Lock()


class DailyReceiptController:
    """开站后才收集 Stationary。每站一次，失败即停止，已确认数仅在本轮有效。"""

    def __init__(self, plan, route_key, stop, flight, generation, *, now=None):
        wall = time.time() if now is None else now
        require(type(plan) is SearchPlan and not plan.custom and type(plan.files) is tuple and plan.files
                and type(plan.files[0]) is tuple and len(plan.files[0]) == 2
                and isinstance(plan.files[0][0], Path) and plan.files[0][0].name == "apc-network.json"
                and plan.day == game_day(wall), "需要当天的原始预设路网")
        self._source, self._digest = plan.files[0]
        self._requested = plan
        try:
            # 不信任预览对象的名字或散列声明。沿用创建计划时的同一目录及站序校验。
            survey = Survey(self._source.parent, susu.load())
            self._plan = network_plan(survey, plan.regions, now=wall)
            require(self._plan == plan and all(type(s.route.area) is type(s.route.targets) is int
                                                for s in plan.sections), "每日方案与原路网不一致")
            self._index = Receipt(survey.folder, self._digest, survey.documents["主线"])
            main = {s.route.key: s for s in self._plan.sections
                    if s.route.key == f"{REGIONS[s.route.region]} · 主线 {s.route.area}"}
            require(type(route_key) is str and route_key in main, "只有原始主线有扫描回执")
            self._region = main[route_key].route.region
            self._lines = {key: _stops(s, survey.lines[key][1], self._index)
                           for key, s in main.items() if s.route.region == self._region}
        except (OSError, TypeError, KeyError, IndexError, ValueError, OverflowError) as exc:
            if isinstance(exc, Hold):
                raise
            raise Hold("原始路网或回执索引无效") from exc
        self._planned = sum(len(ids) for s in plan.sections if s.route.region == self._region for ids in s.groups)
        self._unplanned = sum(region == self._region for region, _ in plan.unplanned)
        self._credited = frozenset()
        self._last_frame = 0.
        self._wall = wall
        self._closed = False
        self._state = "new"
        self._transition = Lock()
        self._key = None
        self.open_stop(route_key, stop, flight, generation, now=now)

    def _current(self, now=None):
        require(not self._closed, "本轮实扫已失效")
        try:
            require(self._plan == self._requested, "本轮预设已变化")
            self._plan.check_current(now=time.time() if now is None else now, check_files=True)
            require((self._source.parent / "apc-supplement.json").exists() == (len(self._plan.files) == 2),
                    "补线路网已变化")
            for path in self._copies:
                require(sha256(read_file(path)).hexdigest() == self._digest, "原始回执路网已变化")
            wall = time.time() if now is None else now
            require(finite(wall) and self._wall <= wall and game_day(wall) == self._plan.day,
                    "已换日或时钟回拨，请重新规划")
            self._wall = wall
            return wall
        except (ValueError, OSError, OverflowError) as exc:
            self._closed = True
            raise Hold("游戏日、时钟或路网已变化，本轮终止") from exc

    def open_stop(self, route_key, stop, flight, generation, *, now=None):
        """首站由调用者明确指定，不追认之前各站。同一趟只按相邻站序推进。"""
        require(self._transition.acquire(blocking=False), "正在切换站点或接收回执")
        try:
            self._bind_stop(route_key, stop, flight, generation, now=now)
        finally:
            self._transition.release()

    def _bind_stop(self, route_key, stop, flight, generation, *, now):
        require(self._state in ("new", "accepted") and not self._closed
                and type(route_key) is str and route_key in self._lines
                and type(stop) is int and 1 <= stop <= len(self._lines[route_key])
                and type(generation) is int and generation > 0, "地图、站号或定位代次无效")
        require(type(flight) is Flight and type(flight.cal) is Calibration and flight.cal.verified is True
                and flight.simulation is False and type(flight.terrain) is Terrain
                and type(flight.receipt) is Receipt and type(flight.last) is Fix
                and type(flight.last.xy) is tuple and finite(flight.last.time), "没有已标定的原生飞行回执")
        receipt = flight.receipt
        site = self._lines[route_key][stop-1]
        require(self._credited.isdisjoint(site.indices), "本站已有实扫回执")
        if route_key == self._key:
            require(stop == self._number + 1 and generation == self._generation
                    and flight is self._flight and receipt is self._receipt and receipt.token == self._token
                    and flight.terrain is self._terrain and flight.cal is self._cal
                    and flight.last.time > self._confirmed_at, "站序、回执或定位代次变化")
        elif self._key is not None:
            require(stop == 1 and self._number == len(self._lines[self._key])
                    and flight is not self._flight and receipt is not self._receipt
                    and generation != self._generation and flight.last.time > self._confirmed_at,
                    "新主线必须从首站绑定新一趟回执")
        terrain = flight.terrain
        folders = (getattr(terrain, "verified_folder", None), receipt.folder)
        require(all(isinstance(p, Path) and p.name == VERSION for p in folders)
                and terrain.mesh.version == VERSION and terrain.mesh.region == terrain.region == self._region
                and tuple(terrain.mesh.map_params) == PROJECTIONS[self._region], "地形来源不符")
        self._state = "opening"
        self._folders = folders
        self._copies = {p / self._source.name for p in folders} - {self._source}
        self._opened = self._current(now)
        self._mono = time.monotonic()
        if self._key != route_key:
            self._trip = frozenset()
            self._last_frame = 0.
        self._key, self._number, self._generation = route_key, stop, generation
        self._stop = site
        self._flight, self._receipt, self._token = flight, receipt, receipt.token
        self._terrain, self._cal, self._fix = terrain, flight.cal, flight.last
        self._anchor = (generation, getattr(flight, "origin", None), self._fix.time)
        self._height, self._error = flight.y, flight.error
        self._check_binding(self._mono, self._trip, self._last_frame)
        require(0 <= self._mono - self._fix.time <= .65
                and game_day(self._opened - (self._mono-flight.origin)) == self._plan.day,
                "回执锚点已过期或跨日")
        self._state = "waiting"

    def _check_binding(self, mono, scanned, last_frame):
        flight, receipt, fix = self._flight, self._receipt, self._fix
        require(flight.receipt is receipt and flight.receipt_error is False and receipt.started is True
                and receipt.digest == self._digest and receipt.token == self._token
                and (self._terrain.verified_folder, receipt.folder) == self._folders
                and self._terrain.mesh.version == VERSION and self._terrain.region == self._terrain.mesh.region == self._region
                and tuple(self._terrain.mesh.map_params) == PROJECTIONS[self._region]
                and receipt.sites == self._index.sites and receipt.sections == self._index.sections
                and receipt.unplanned == self._index.unplanned and type(receipt.scanned) is set
                and all(type(i) is int for i in receipt.scanned) and receipt.scanned == scanned
                and finite(receipt.last_feedback) and receipt.last_feedback == last_frame,
                "回执来源、进度或群落索引不符")
        require(flight.cal is self._cal and flight.cal.verified is True and flight.simulation is False
                and flight.terrain is self._terrain and flight.pending is None and flight.last is fix
                and _anchor(receipt.anchor) and receipt.anchor == self._anchor == (fix.epoch, flight.origin, fix.time)
                and finite(mono, flight.origin, flight.y, flight.error) and 0 < flight.origin < fix.time <= mono
                and mono >= self._mono and abs((mono-self._mono)-(self._wall-self._opened)) <= .1
                and mono-flight.origin <= 60 and flight.y == self._height and flight.error == self._error
                and fix.region == self._region and fix.scale == PROJECTIONS[self._region][2]/8192,
                "本次飞行锚点或标定已失效")
        flight.validate(fix)
        error = flight.error + flight.drift * (mono-fix.time)
        h = flight.agl()
        require(0 <= flight.error and abs(flight.y-self._stop.height)+error <= flight.max_error
                and flight.clearance <= h-error and h+error <= flight.limit
                and dist(fix.xy, self._stop.xy)*fix.scale <= 2., "偏离原站位或本站进入高度")

    def _check_frames(self, observer, feedback, wall, mono):
        require(type(feedback) is ScanFeedback and feedback.confirmed is True and feedback.lit_before is False
                and type(feedback.generation) is int and feedback.generation == self._generation
                and feedback.region == self._region and type(feedback.ids) is tuple
                and all(type(s) is str for s in feedback.ids) and len(feedback.ids) == len(self._stop.ids)
                and set(feedback.ids) == set(self._stop.ids) and finite(feedback.before, feedback.triggered, feedback.frame)
                and max(self._opened, self._last_frame) < feedback.before < feedback.triggered < feedback.frame
                and feedback.frame-feedback.before <= .65 and 0 <= wall-feedback.frame <= .65,
                "缺少本轮整站的独立扫描反馈")
        require(type(observer) is Stationary and observer.closed is False
                and observer.terrains.get(self._region) is self._terrain and len(observer.samples) >= 12
                and 0 <= observer.samples[0][2]-self._fix.time <= .65
                and 0 <= mono-observer.samples[-1][2] <= .65,
                "缺少本轮连续观察")
        # 原 finish 会清空样本。先逐拍重核中间帧、采集日及双时钟，不用查询时刻代替采集时刻。
        check = Stationary({self._region: self._terrain}, lambda: False)
        stamps = set()
        for sample, stamp, when in observer.samples:
            require(current_fix(sample, self._region, self._generation, stamp) and sample.mounted is True
                    and type(sample.xy) is tuple
                    and self._opened < sample.frame <= stamp <= wall and self._mono <= when <= mono
                    and abs((stamp-self._opened)-(when-self._mono)) <= .1
                    and dist(sample.xy, self._stop.xy)*sample.scale <= 2., "站点观察帧已过期或位置不符")
            ready = check.add(sample, stamp, when)
            stamps.add(sample.frame)
        require(ready and len(stamps) == len(observer.samples) and {feedback.before, feedback.frame} <= stamps,
                "观察序列不完整")

    def _confirm(self, observer, feedback):
        # Receipt.scan 在 finish 清空样本后、写入前还会询问取消。调用者的回调
        # 可能耗时或使绑定失效，必须在它返回后再验一次，不能等写完才发现跨日。
        cancelled = observer.cancelled
        checked = False

        def stop():
            nonlocal checked
            if cancelled() is not False:
                return True
            if observer.closed:
                wall = self._current()
                self._check_binding(time.monotonic(), self._trip, self._last_frame)
                checked = (not observer.samples and observer.terrains.get(self._region) is self._terrain
                           and 0 <= wall-feedback.frame <= .65)
                return not checked
            return False

        observer.cancelled = stop
        try:
            return self._flight.confirm_scan(observer, feedback) is True and checked
        finally:
            observer.cancelled = cancelled

    def accept(self, anchor, observer, feedback):
        """单次消费原 Receipt.anchor，确认失败不补发、不导入之前的扫描。"""
        if not self._transition.acquire(blocking=False):
            return False
        try:
            if self._state != "waiting" or not _confirming.acquire(blocking=False):
                return False
            try:
                return self._consume(anchor, observer, feedback)
            finally:
                _confirming.release()
        finally:
            self._transition.release()

    def _consume(self, anchor, observer, feedback):
        try:
            self._state = "consumed"
            wall = self._current()
            mono = time.monotonic()
            require(_anchor(anchor) and anchor == self._anchor and self._credited.isdisjoint(self._stop.indices),
                    "过期或重复的扫描锚点")
            self._check_binding(mono, self._trip, self._last_frame)
            self._check_frames(observer, feedback, wall, mono)
            updated = self._trip | self._stop.indices
            require(self._confirm(observer, feedback), "原生回执未确认")
            self._current()
            self._confirmed_at = time.monotonic()
            self._check_binding(self._confirmed_at, updated, feedback.frame)
            self._trip, self._last_frame = updated, feedback.frame
            self._credited |= self._stop.indices
            self._state = "accepted"
            return True
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, OSError, OverflowError):
            return False

    def summary(self):
        require(self._transition.acquire(blocking=False), "站点或回执正在更新，请稍后查看")
        try:
            self._current()
            return DailySummary(self._plan.day, self._region, self._planned, self._unplanned, len(self._credited))
        finally:
            self._transition.release()
