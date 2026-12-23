"""每日特殊寻踪。路线、目录、实扫反馈与大地图的特殊标记各自独立。"""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from math import atan2, degrees, dist
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeGuard
import time

from apmap.bsm.sweep import sweep_day_key
from .kibo_marks import is_confirmed
from .mesh_sketch import drafts
from .patrol import PROJECTIONS, REGIONS, Route, Hold, read_file, preflight, require
from .patrol_mesh.apc_flight import coordinate, finite
from .patrol_mesh.apc_network import pixel, world
from .records import BEIJING
from .susu import SusuPoint

if TYPE_CHECKING:
    from .habitat_patrol import Survey, Trial


def game_day(now: float | None = None) -> str:
    stamp = time.time() if now is None else now
    require(type(stamp) in (int, float) and stamp > 0, "北京时间无效")
    try:
        # 换日发生在整秒。直接转换浮点数会把最后不足半微秒的旧帧舍入到 04:00。
        return sweep_day_key(datetime.fromtimestamp(int(stamp), BEIJING))
    except (OSError, OverflowError, ValueError) as exc:
        raise Hold("北京时间无效") from exc


@dataclass(frozen=True, slots=True)
class DailyMarkSummary:
    """当前游戏日的标点数。没有扫描回执，也不能据此执行动作。"""

    day: str
    region: str | None
    confirmed: int
    suspect: int
    scanned: int = field(default=0, init=False)
    executable: bool = field(default=False, init=False)

    @property
    def total(self) -> int:
        return self.confirmed + self.suspect


def _mark_number(value: object) -> TypeGuard[int | float]:
    return type(value) in (int, float)


def daily_mark_summary(marks: Sequence[Mapping[str, object]], *, region: str | None = None,
                       now: float | None = None) -> DailyMarkSummary:
    """汇总 KiboMarks.marks(include_suspect=True) 的单次快照，不取帧、读档或写档。

    由上层在取得快照后传入同一来源的当前墙钟。仅按原标记编号去重，
    每次从头计算，以便删除、换日或复核结果变化时不会保留旧计数。
    """
    if region is not None and (type(region) is not str or region not in REGIONS):
        raise Hold("请选择有效地图")
    if type(marks) not in (tuple, list):
        raise Hold("需要完整的大地图标记快照")
    stamp = time.time() if now is None else now
    day = game_day(stamp)
    seen: dict[tuple[str, str], tuple[float, float, bool]] = {}
    for row in tuple(marks):
        if not isinstance(row, Mapping):
            raise Hold("大地图标记格式无效")
        area = row.get("region")
        if type(area) is not str or not area.strip():
            raise Hold("标记地图无效")
        if area not in REGIONS or (region is not None and area != region):
            continue
        last = row.get("last")
        if not _mark_number(last) or not 0 < last <= stamp:
            raise Hold("标记时间无效或时钟回拨")
        if game_day(last) != day:
            continue
        first = row.get("first", last)
        if not _mark_number(first) or not 0 < first <= last or game_day(first) != day:
            raise Hold("标记时间不一致或跨日")
        key, x, y = row.get("id"), row.get("x"), row.get("y")
        if type(key) is not str or not key or key.strip() != key or not key.isprintable():
            raise Hold("标记编号无效")
        if not _mark_number(x) or not _mark_number(y):
            raise Hold("标记坐标无效")
        try:
            require(coordinate((x, y)), "标记坐标无效")
        except OverflowError as exc:
            raise Hold("标记坐标无效") from exc
        hits = row.get("precise_hits", 0)
        if type(hits) is not int or hits < 0 or type(row.get("restored", False)) is not bool:
            raise Hold("标记确认依据无效")
        # 仅使用大地图原有分级。相同位置的不同编号不可再按半径合并。
        value = (x, y, is_confirmed(row))
        if seen.setdefault((area, key), value) != value:
            raise Hold("同一地图标记的坐标或确认状态冲突")
    confirmed = sum(verified for _, _, verified in seen.values())
    return DailyMarkSummary(day, region, confirmed, len(seen) - confirmed)


@dataclass(frozen=True)
class Section:
    route: Route
    # 与真实经过次序一一对应，不按文件中 visits 的排列猜站号。
    groups: tuple[tuple[str, ...], ...] = ()

    def at(self, number):
        require(type(number) is int and 1 <= number <= len(self.groups), "群落站号无效")
        return self.groups[number-1]


def section(name, route, leg):
    """两种公开线路都从传送标记后开始消费真实节点，包括折返路段。"""
    require(type(route) is Route and route.key == route.name == name and type(leg) is dict
            and type(leg.get("visits")) in (tuple, list) and type(leg.get("route")) in (tuple, list)
            and route.stops, "原始路线不完整")
    mesh = SimpleNamespace(map_params=PROJECTIONS[route.region])

    def node(value):
        require(isinstance(value, (tuple, list)) and len(value) == 2
                and all(type(x) is int for x in value), "原始扫描格无效")
        return tuple(value)

    visits = {}
    seen = set()
    for visit in leg["visits"]:
        require(type(visit) is dict and type(visit.get("ids")) in (tuple, list) and visit["ids"],
                "原始扫描站无效")
        pos = node(visit.get("node"))
        ids = tuple(visit["ids"])
        require(pos not in visits and all(type(uid) is str and uid.strip() for uid in ids)
                and len(set(ids)) == len(ids) and seen.isdisjoint(ids), "原始扫描站或群落重复")
        visits[pos] = ids
        seen.update(ids)
    path = tuple(node(v) for v in leg["route"])
    require(tuple(pixel(mesh, world(p)) for p in path) == route.points[1:], "观察路线与原路网不符")
    ordered = tuple((pixel(mesh, world(p)), visits.pop(p)) for p in path if p in visits)
    require(not visits and tuple(p for p, _ in ordered) == route.stops and len(seen) == route.targets,
            "扫描站顺序、总数或原路网不符")
    return Section(route, tuple(ids for _, ids in ordered))


def _check_observation(stop: tuple[float, float], point: SusuPoint) -> None:
    # 沿用原三维复核的水平必要条件，仅否决明显错站，不代替高度和各层覆盖检查。
    xy = (point.x, point.y)
    require(coordinate(stop) and coordinate(xy)
            and dist(stop, xy) * PROJECTIONS[point.region][2] / 8192 + 5. <= 82.,
            "群落超出本站观察范围")


def assigned_route(plan, row, *, whole=False):
    from .patrol_mesh.apc_session import target_route

    require(row.line and row.line in plan.lines, "没有分配观察路线")
    item = section(row.line, *plan.lines[row.line])
    point = row.point
    require(point.region == item.route.region and point.category == "kiboHabitat"
            and point.sid in item.at(row.stop)
            and [a for a in plan.assignments
                 if (a.point.region, a.point.sid) == (point.region, point.sid)] == [row],
            "群落编号与原观察站不符")
    if whole:
        return replace(item.route, key=f"network-preview/{point.region}/{item.route.key}")
    _check_observation(item.route.stops[row.stop-1], point)
    return target_route(item.route, point, row.stop)


def _regions(regions):
    require(type(regions) is tuple and regions and all(type(r) is str and r in REGIONS for r in regions)
            and len(set(regions)) == len(regions), "请选择有效地图")


@dataclass(frozen=True)
class SearchPlan:
    day: str
    regions: tuple
    sections: tuple[Section, ...]
    unplanned: tuple = ()
    sketches: tuple = ()
    files: tuple = ()

    @property
    def custom(self):
        return bool(self.sketches)

    @property
    def covered(self):
        return sum(len(batch) for item in self.sections for batch in item.groups)

    def check_current(self, *, now=None, store=drafts, check_files=False):
        require(game_day(now) == self.day, "已过每日 04:00 刷新时间，请重新规划")
        require(all(store.snapshot(s.region) == s for s in self.sketches), "大地图画线已变化，请重新核对")
        if check_files:
            require(all(sha256(read_file(path)).hexdigest() == digest for path, digest in self.files),
                    "三维路网已变化，请重新规划")

    def summary(self):
        if self.custom:
            empty = "、".join(REGIONS[s.region] for s in self.sketches if not s.points)
            label = f"自画路线 {len(self.sections)} 条 · 合计 {sum(s.route.metres for s in self.sections):.1f} 米"
            return label + (f" · {empty}未画线" if empty else "")
        return (f"预设 {len(self.sections)} 条 · {sum(len(item.groups) for item in self.sections)} 个观察站"
                f" · 已规划 {self.covered} 处 · 待规划 {len(self.unplanned)} 处")


def network_plan(survey, regions=tuple(REGIONS), *, now=None):
    _regions(regions)
    sections = tuple(section(name, route, leg) for name, (route, leg) in survey.lines.items()
                     if route.region in regions)
    expected = {}
    for item in sections:
        for i, group in enumerate(item.groups, 1):
            for sid in group:
                key = item.route.region, sid
                require(key not in expected, "群落在路网中重复")
                expected[key] = item.route.key, i
    missing = []
    seen = {}
    for row in survey.assignments:
        p = row.point
        if p.region not in regions:
            continue
        key = p.region, p.sid
        require(key not in seen and p.category == "kiboHabitat" and coordinate((p.x, p.y))
                and type(row.stop) is int and (row.line, row.stop) == expected.pop(key, ("", 0)),
                "群落与原观察站不符")
        seen[key] = p
        if not row.line:
            missing.append(key)
    directory = [p for p in survey.catalog.points if p.region in regions and p.category == "kiboHabitat"]
    require(not expected and seen and len(directory) == len(seen)
            and {(p.region, p.sid): p for p in directory} == seen,
            "群落目录与路线不完整")
    return SearchPlan(game_day(now), regions, sections, tuple(missing), files=tuple(survey.inputs.items()))


def drawn_plan(regions=tuple(REGIONS), *, store=drafts, now=None):
    _regions(regions)
    sketches = tuple(store.snapshot(region) for region in regions)
    require(len({s.version for s in sketches}) == 1, "大地图草稿正在变化")
    require(any(s.points for s in sketches), "请先在所选地图上画线")
    require(all(not s.points or len(s.points) >= 2 for s in sketches), "每张已画线的地图至少需要两个点")
    result = tuple(Section(Route(f"drawn-preview/{s.region}/{s.version}", REGIONS[s.region]+" · 自画路线",
                                 s.region, s.points)) for s in sketches if s.points)
    return SearchPlan(game_day(now), regions, result, sketches=sketches)


def check_drawn(folder, plan, stopped, progress, *, store=drafts, clock=time.time):
    """逐区走相同的网格、禁区、升降通道和落点预检，不替换成预设路线。"""
    last = clock()
    require(type(plan) is SearchPlan and plan.custom and finite(last)
            and plan == drawn_plan(plan.regions, store=store, now=last), "自画方案已变化")

    def cancelled():
        nonlocal last
        stamp = clock()
        require(finite(stamp) and stamp >= last, "预检时钟异常或回拨")
        plan.check_current(now=stamp, store=store)
        last = stamp
        return stopped() is not False

    reports = {}
    def notify(i, route, message):
        label = f"{route.name} · {message}"
        progress(label)
        reports[i] = label

    try:
        preflight(folder, tuple(s.route for s in plan.sections), cancelled, notify)
    except Hold as exc:
        if reports:
            raise Hold(f"{REGIONS[plan.sections[max(reports)-1].route.region]} · {exc}") from exc
        raise
    require(not cancelled() and len(reports) == len(plan.sections), "已取消或预检不完整")
    return tuple(reports[i] for i in range(1, len(reports)+1))


def _reviewed_short_trial(trial):
    """单站和整线共用同一份九组预检门槛。"""
    from .habitat_patrol import Trial
    from .patrol_mesh.apc_batch import SCENARIOS
    from .patrol_mesh.apc_pilots import EXTRA
    return (type(trial) is Trial and trial.near is False and trial.reason == ""
            and all(type(n) is int for n in (trial.passed, trial.attempts, trial.stops, trial.prefix))
            and trial.passed == trial.attempts == len(SCENARIOS+EXTRA) == 9
            and type(trial.alternative) is Route and type(trial.alternative.stops) is tuple
            and type(trial.groups) is tuple
            and 0 < trial.stops == trial.prefix == len(trial.alternative.stops) == len(trial.groups))


def short_section(trial, point):
    """从已复核的独立观察短线提取所选站的原折线；不拼接其它路线。"""
    from .patrol_mesh.apc_session import target_route
    require(_reviewed_short_trial(trial) and trial.alternative.region == point.region
            and point.category == "kiboHabitat" and coordinate((point.x, point.y))
            and all(type(ids) is tuple and ids and all(type(i) is str and i.strip() for i in ids)
                    for ids in trial.groups), "短线未通过完整复核")
    keys = tuple(uid for ids in trial.groups for uid in ids)
    require(keys == trial.covered and len(set(keys)) == len(keys) == trial.alternative.targets
            and point.sid in keys, "短线群落与站序冲突")
    route = trial.alternative
    n = next(i for i, batch in enumerate(trial.groups, 1) if point.sid in batch)
    _check_observation(route.stops[n-1], point)
    local = target_route(route, point, n)
    require(local.metres <= 250., "本站行程过长")
    # 保留本站完整覆盖清单，单点预览仍只计 target_route 选中的一个目标。
    return Section(local, (trial.groups[n-1],))


@dataclass(frozen=True, slots=True)
class ShortLine:
    """一个独立起点。points 为按站序展开的群落，sections 每段可单独交给 Guide。"""
    region: str
    entry: str
    points: tuple[SusuPoint, ...]
    metres: float
    trial: "Trial"
    sections: tuple[Section, ...]

    @property
    def point(self):
        return self.points[0]

    @property
    def sid(self):
        return self.point.sid

    @property
    def covered(self):
        return self.trial.covered

    @property
    def groups(self):
        return self.trial.groups

    @property
    def count(self):
        return len(self.covered)


class _CheckedSurvey:
    """Trial 自身没有日期和路网身份。保留一次预检的原结果，不能单独换掉方案或试算。"""
    __slots__ = ("__source", "__trials")

    def __init__(self, plan, survey, directory, trials, finished):
        self.__source = plan, survey, directory, finished
        self.__trials = trials

    def source(self, plan, stamp):
        original, survey, directory, finished = self.__source
        require(plan is original, "需要同一方案的预检结果")
        require(finite(stamp) and stamp >= finished, "预检后的时钟已回拨")
        _check_network(plan, survey, directory, stamp)
        return survey, directory

    @property
    def trials(self) -> tuple["Trial", ...]:
        return self.__trials

    def __iter__(self):
        return iter(self.trials)

    def __len__(self):
        return len(self.trials)

    def __getitem__(self, index):
        return self.trials[index]


def _check_network(plan, survey, directory, now):
    require(type(plan) is SearchPlan and not plan.custom, "请先预检当日预设路网")
    plan.check_current(now=now, check_files=True)
    require(plan == network_plan(survey, plan.regions, now=now)
            and directory == tuple(survey.catalog.points), "方案、目录或路网已变化，请重新预检")


def check_survey(plan: SearchPlan, survey: "Survey", stopped, notify, *, clock=time.time) -> _CheckedSurvey:
    """在原 Survey.check 的同一次调用前后核对方案，保留原 Trial 与进度通知。"""
    from .habitat_patrol import Survey

    require(stopped() is False, "已停止")
    require(type(survey) is Survey, "缺少原始巡游路网")
    last = clock()
    directory = tuple(survey.catalog.points)
    _check_network(plan, survey, directory, last)

    def cancelled():
        nonlocal last
        stamp = clock()
        # 寻路每个节点都可能检查取消。04:00 是整秒边界，秒内无需反复格式化日期。
        require(finite(stamp) and stamp >= last and (int(stamp) == int(last) or game_day(stamp) == plan.day),
                "预检已换日或时钟回拨")
        last = stamp
        return stopped() is not False

    trials = survey.check(plan.regions, cancelled, notify)
    require(type(trials) is tuple and not cancelled(), "预检未完成或已换日")
    _check_network(plan, survey, directory, last)
    require(not cancelled(), "已停止")
    return _CheckedSurvey(plan, survey, directory, trials, last)


def _short_line(trial, sites, gates, catalog):
    from .mesh_station import station

    route = trial.alternative
    region = route.region
    require(type(route.area) is int and route.area > 0 and type(route.targets) is int
            and trial.name == route.name == route.key
            and route.name in (f"{REGIONS[region]} · 短线 {route.area}", f"{REGIONS[region]} · 绕行短线 {route.area}"),
            "不是独立观察短线")
    require(type(route.points) is tuple and type(route.stops) is tuple and route.stops
            and all(type(p) is tuple and coordinate(p) for p in route.points + route.stops)
            and route.stops[-1] == route.points[-1] and len(set(route.stops)) == len(route.stops)
            and type(trial.covered) is tuple and trial.covered
            and all(type(uid) is str and uid.strip() == uid and (region, uid) in sites for uid in trial.covered),
            "短线站序或覆盖编号无效")
    origins = gates.get((region, route.points[0]), ())
    require(len(origins) == 1 and not origins[0].prereq and type(origins[0].sid) is str
            and origins[0].sid.strip(), "短线入口不唯一或有前置条件")
    entry = station(catalog, region, origins[0].sid)
    points = tuple(sites[region, uid] for uid in trial.covered)
    # 首站合格不代表后续可用。按原经过次序逐站切片，不增补直线，也不改写 Trial。
    sections = tuple(short_section(trial, sites[region, group[0]]) for group in trial.groups)
    for stop, group in zip(route.stops, trial.groups, strict=True):
        for uid in group[1:]:
            _check_observation(stop, sites[region, uid])
    require(sections and sum(len(item.route.points)-1 for item in sections) == len(route.points)-1,
            "短线含未核对的尾段")
    return ShortLine(region, entry.name, points, route.metres, trial, sections)


def shortlist(plan: SearchPlan, surveys: _CheckedSurvey, *, now=None) -> tuple[ShortLine, ...]:
    """仅接受本次 check_survey 的完整结果。重列时复核游戏日和原方案，不启动新试算。"""
    require(type(surveys) is _CheckedSurvey, "需要本方案当日的原始预检结果")
    stamp = time.time() if now is None else now
    survey, directory = surveys.source(plan, stamp)
    sites, gates = {}, {}
    for p in directory:
        if p.region not in plan.regions:
            continue
        if p.category == "kiboHabitat":
            sites[p.region, p.sid] = p
        elif p.category == "transfer":
            gates.setdefault((p.region, (p.x, p.y)), []).append(p)
    require(all(row.point == sites.get((row.point.region, row.point.sid))
                for row in survey.assignments if row.point.region in plan.regions),
            "预检与当前群落目录不一致")
    result, seen = [], set()
    for trial in surveys:
        if not _reviewed_short_trial(trial) or trial.alternative.region not in plan.regions:
            continue
        try:
            line = _short_line(trial, sites, gates, survey.catalog)
        except (Hold, KeyError, TypeError, IndexError, AttributeError):
            continue
        keys = {(line.region, uid) for uid in line.covered}
        # 重复时整条跳过，不截掉已占用编号后把残段当作独立短线。
        if seen.isdisjoint(keys):
            seen.update(keys)
            result.append(line)
    require(game_day(now) == plan.day, "已换日，请重新预检")
    return tuple(result)


def _toward(start, end, scale):
    metres = dist(start, end)*scale
    if metres <= 1.5:
        return "附近"
    angle = degrees(atan2(end[0]-start[0], start[1]-end[1])) % 360
    name = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")[int((angle+22.5)//45)%8]
    return f"{name} {metres:.1f} 米"


def nearest_entry(plan, checked, fix, generation, visible, *, now=None):
    """仅在可见群落中选本区入口。相同入口优先多覆盖，绝不把图标当落点。"""
    from .patrol_mesh.apc_entry import current_fix

    stamp = time.time() if now is None else now
    lines = shortlist(plan, checked, now=stamp)
    require(current_fix(fix, getattr(fix, "region", None), generation, stamp)
            and fix.region in plan.regions and game_day(fix.frame) == plan.day,
            "请先在大地图开启本区定位，等位置稳定后再查找")
    keys = {(p.region, p.sid): p for p in visible if type(p) is SusuPoint}
    options = []
    for number, line in enumerate(lines, 1):
        if line.region != fix.region:
            continue
        matches = tuple(p for p in line.points if keys.get((line.region, p.sid)) == p)
        if matches:
            gap = dist(fix.xy, line.trial.alternative.points[0])*fix.scale
            options.append((gap, -len(matches), line.metres, number, matches[0]))
    require(options, "当前地图和筛选范围内没有通过预检的短线")
    metres, _, _, number, point = min(options)
    if now is None:
        finished = time.time()
        require(finished >= stamp and game_day(finished) == plan.day
                and current_fix(fix, point.region, generation, finished), "查找期间定位失效或已换日")
    return number, point, metres


class Guide:
    """只读平面位置对照，开始后断开即终止。只给出下一点，不记实扫。"""
    def __init__(self, plan, item, *, now=None, store=drafts):
        require(type(plan) is SearchPlan and type(item) is Section and type(item.route) is Route
                and item.route.region in plan.regions
                and (item in plan.sections if plan.custom else
                     item.route.preview_kind == "target-preview" and len(item.groups) == 1
                     and type(item.route.targets) is int and item.route.targets == 1
                     and item.route.stops == (item.route.points[-1],)),
                "跟随路线与预检结果不符")
        plan.check_current(now=now, store=store, check_files=True)
        self.plan, self.section, self.store = plan, item, store
        self.route = item.route
        self.files = self._versions()
        self.last = self.clocks = self._last_poll = None
        self.index = 0
        self.closed = ""
        self._dwell = None
        self.stations = ()

    @classmethod
    def whole(cls, plan, checked, route, point, *, now=None):
        """仅供本次预检清单中的一条完整短线，跨站保留原帧和时钟连续性。"""
        stamp = time.time() if now is None else now
        require(type(route) is Route and route.preview_kind == "network-preview"
                and type(point) is SusuPoint, "请先选择已核对的观察短线")
        matches = [line for line in shortlist(plan, checked, now=stamp)
                   if point in line.points and route == replace(line.trial.alternative,
                       key=f"network-preview/{line.region}/{line.trial.alternative.key}")]
        require(len(matches) == 1, "短线或群落与本次预检不符")
        line, = matches
        result = cls(plan, line.sections[0], now=stamp)
        ends = []
        cursor = 0
        for segment in line.sections:
            points = segment.route.points
            require(points == route.points[cursor:cursor+len(points)], "观察短线有未核对的间隔")
            cursor += len(points)-1
            ends.append(cursor)
        require(cursor == len(route.points)-1 and tuple(route.points[i] for i in ends) == route.stops,
                "短线站序已变化")
        result.route = route
        result.section = Section(route, line.groups)
        result.stations = tuple(ends)
        return result

    def _versions(self):
        return tuple((f.st_size, f.st_mtime_ns, f.st_ino)
                     for f in (path.stat() for path, _ in self.plan.files))

    def stop(self, reason="定位中断"):
        self.closed = self.closed or reason + " · 已结束位置提示"
        self.last = self._dwell = None
        return self.closed

    def update(self, fix, generation, now, mono):
        from .patrol_mesh.apc_entry import current_fix
        if self.closed:
            return self.closed
        try:
            self.plan.check_current(now=now, store=self.store)
            require(self._versions() == self.files, "路网已变化")
            require(current_fix(fix, self.route.region, generation, now) and finite(mono) and mono >= 0
                    and type(fix.xy) is tuple and game_day(fix.frame) == self.plan.day, "同区定位已失效")
            old = self.last
            if old:
                dt = fix.frame-old.frame
                wall, old_mono = self.clocks
                require(now >= self._last_poll[0] and mono >= self._last_poll[1]
                        and old.generation == generation and 0 <= mono-old_mono <= .65
                        and 0 <= now-wall <= .65 and abs((mono-old_mono)-(now-wall)) <= .1
                        and (old == fix or (0 < dt <= .65 and old.received < fix.received <= old.received+.65
                             and dist(old.xy, fix.xy)*fix.scale <= dt*35+.25)), "定位跳变或超时")
        except (Hold, OSError, AttributeError, OverflowError, TypeError) as error:
            return self.stop(str(error) if isinstance(error, Hold) else "路线或时钟已失效")
        # 重读同帧只更新时间回拨检查，不延长原采集帧的时限，也不推进站序。
        self._last_poll = now, mono
        points = self.route.points
        if old != fix:
            self.last, self.clocks = fix, (now, mono)
            gap = dist(fix.xy, points[self.index])
            # 两个半径 1.5 米的范围可能相交。靠近前一点时，不得在原地连过相邻两点。
            if (gap*fix.scale <= 1.5 and (self.index == 0 or gap < dist(fix.xy, points[self.index-1]))
                    and (self.index+1 == len(points) or gap < dist(fix.xy, points[self.index+1]))):
                if self._dwell is None:
                    self._dwell = fix
                elif fix.frame-self._dwell.frame >= .1:
                    self.index += 1
                    self._dwell = None
            else:
                self._dwell = None
        if self.index == len(points):
            return self.stop("已接近末站 · 未确认实扫" if self.stations else "已接近终点 · 未确认实扫")
        if self.stations:
            i = next(i for i, end in enumerate(self.stations) if self.index <= end)
            target = "起点" if not self.index else "观察位" if self.index == self.stations[i] else "途经点"
            label = f"第 {i+1}/{len(self.stations)} 站 · {len(self.section.groups[i])} 处群落"
            return f"{label} · {target} {_toward(fix.xy, points[self.index], fix.scale)} · 未确认实扫"
        if self.index == 0:
            name = "起点"
        elif self.index == len(points)-1 and self.section.groups:
            name = "观察位"
        else:
            name = f"路线点 {self.index+1}/{len(points)}"
        return f"平面位置 · {name} {_toward(fix.xy, points[self.index], fix.scale)} · 未确认实扫"
