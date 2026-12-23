"""双图拾蛋的只读规划和受保护执行。只接收独占任务注入的端口，不创建控制器或默认账本。

沿用 terrain-speed 的 egg_visits 与单次提交约定。轮次由调用方显式指定，
不从日期、重启或特殊奇波的刷新时间推导。演练不得传入正式账本。
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from math import dist
from pathlib import Path
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING, Protocol, cast

from . import egg_patrol
from .egg_patrol import EggCatalog, EggFrame
from .game_launcher import PAID, RISK
from .patrol import PROJECTIONS, REGIONS, VERSION
from .patrol_mesh.apc_flight import Hold, Terrain, coordinate, finite, require
from .patrol_mesh.apc_network import ERROR, HIGH, LOW, world
from .patrol_mesh.apc_eggs import Approach, Nest, Plan, Trip, directory as nest_directory
from .susu import SusuData, SusuPoint

if TYPE_CHECKING:
    from .egg_routes import Visit

_Stop = Callable[[], bool]
_Progress = Callable[[str], None]
_Catalog = SusuData | EggCatalog
_Config = Mapping[str, object]
_Outcomes = tuple[tuple[str, str], ...]


class TripPort(Protocol):
    """仅描述独占任务的反馈接口。所有采集、核验和调用时刻使用同一单调时钟。"""

    def binding(self) -> tuple[str, int, int]:
        """匿名档案、会话编号、定位代次。"""
        ...

    def exclusive(self) -> bool: ...

    def verified(self, version: str) -> bool:
        """本趟对应版本的路线、避让、实测标定及独立触地能力均经任务端核准。"""
        ...

    def guard(self) -> bool | None:
        """检查当前独占、风险及任务状态，失败抛错。"""
        ...

    def now(self) -> float: ...
    def arrive(self, trip: Trip, index: int, stop: Approach) -> bool: ...

    def observe(self, stop: Approach) -> EggFrame:
        """仅用同帧交互区经 interaction_rows 核实的行。obtained 与 count 分别取证。"""
        ...

    def pick_once(self, stop: Approach, frame: EggFrame) -> bool | None: ...
    def rejoin(self, trip: Trip, index: int, stop: Approach) -> bool: ...
    def release(self) -> bool | None: ...


_Opener = Callable[[str, Trip], TripPort | None]
_NO_PORT = "未连接真实拾蛋端口，当前结果不可执行"
_PORT_METHODS = tuple(name for name, member in vars(TripPort).items()
                      if not name.startswith("_") and name != "release" and callable(member))


def _method(driver: object, name: str) -> Callable[..., object]:
    method = getattr(driver, name, None)
    require(callable(method) and getattr(method, "__func__", None) is not getattr(TripPort, name),
            _NO_PORT)
    return cast(Callable[..., object], method)


def _text(value: object) -> bool:
    return type(value) is str and value.isprintable() and bool(value) and value.strip() == value


def interaction_rows(boxes: tuple[object, ...] | list[object], count: int) -> tuple[str, ...]:
    """端口已定位交互区，传入同帧原始文字框及独立按钮个数。不能先过滤低分或其他交互。"""
    require(type(count) is int and count in (0, 1) and isinstance(boxes, (tuple, list))
            and len(boxes) == count, "交互按钮和文字数量不符")
    if not count:
        return ()
    name = getattr(boxes[0], "name", None)
    confidence = getattr(boxes[0], "confidence", None)
    require(_text(name) and finite(confidence) and .9 <= confidence <= 1., "交互文字不清楚")
    return (name,)


class Ledger:
    """只存匿名档案、版本、区域、编号、轮次和状态。路径必须由调用方提供。"""

    def __init__(self, path: str | Path, profile: str, round_id: str) -> None:
        require(_text(profile) and _text(round_id), "缺少本机档案或拾蛋轮次")
        self._profile, self._round = profile, round_id
        self._claim: tuple[str, str, str, str, str] | None = None
        self._practice: _PracticeTrip | None = None
        self._db = sqlite3.connect(path, timeout=1, isolation_level=None)
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("""CREATE TABLE IF NOT EXISTS egg_visits (
                profile TEXT, version TEXT, region TEXT, sid TEXT, cycle TEXT, state TEXT,
                PRIMARY KEY(profile,version,region,sid,cycle))""")
            self._db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS egg_unresolved
                ON egg_visits(profile,version,region,sid) WHERE state='pending'""")
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    @property
    def profile(self) -> str:
        return self._profile

    def _key(self, nest: Nest) -> tuple[str, str, str, str, str]:
        require(type(nest) is Nest and nest.version == VERSION and _text(nest.region)
                and nest.region in REGIONS and _text(nest.sid),
                "蛋点版本、区域或编号不符")
        return self.profile, VERSION, nest.region, nest.sid, self._round

    def status(self, nest: Nest) -> str | None:
        """查当前轮次，任何旧轮未决优先。"""
        row = self._db.execute("""SELECT state FROM egg_visits WHERE profile=? AND version=?
            AND region=? AND sid=? AND (cycle=? OR state='pending')
            ORDER BY state='pending' DESC LIMIT 1""", self._key(nest)).fetchone()
        require(row is None or row[0] in ("pending", "empty", "unknown", "picked"), "拾蛋进度异常")
        return row[0] if row else None

    def unresolved(self) -> bool:
        """任何轮次、包括已不在当前可达清单内的本档案未决提交，都须先核实。"""
        return self._db.execute(
            "SELECT 1 FROM egg_visits WHERE profile=? AND state='pending' LIMIT 1",
            (self.profile,)).fetchone() is not None

    def _settled(self, nest: Nest) -> str | None:
        # 读到未决立即停止，即使另一连接在下次查询前已经确认，也不消费这份旧值。
        state = self.status(nest)
        require(state != "pending", "上次拾蛋未核实")
        return state

    def _check_pending(self, own: Nest | None = None) -> None:
        if own is None:
            require(not self.unresolved(), "上次拾蛋未核实")
            return
        # 只有本连接刚登记的这一笔可以在等待回执期间存在，跨版本、跨轮次也要排除。
        key = self._key(own)
        rows = self._db.execute("""SELECT profile,version,region,sid,cycle FROM egg_visits
            WHERE profile=? AND state='pending' LIMIT 2""", (self.profile,)).fetchall()
        require(key == self._claim and rows == [key], "拾蛋意图不符或另有未决")

    @contextmanager
    def _write(self, *, confirming: bool = False) -> Iterator[None]:
        require(not self._db.in_transaction, "拾蛋账本已有事务")
        try:
            # 确认时先等待读锁，避免在最终时钟核验后才为提交等待其它读者。
            self._db.execute("BEGIN EXCLUSIVE" if confirming else "BEGIN IMMEDIATE")
            yield
            self._db.commit()
        except BaseException:
            if self._db.in_transaction:
                self._db.rollback()
            raise

    def _record(self, nest: Nest, state: str, *, verify: Callable[[], bool] | None = None) -> None:
        require(state in ("pending", "empty", "unknown"), "无效的拾蛋进度")
        # 与获得回执一样，先取得提交所需的锁，再核验最后一帧。
        with self._write(confirming=verify is not None):
            # 另一连接可能在抵达、读条和正式记账之间提交。拿到写锁再复核整个档案。
            self._check_pending()
            require(self.status(nest) is None, "蛋点已处理或上次提交待核")
            key = self._key(nest)
            self._db.execute("INSERT INTO egg_visits VALUES(?,?,?,?,?,?)", (*key, state))
            if verify is not None:
                require(verify() is True, "拾蛋观察复核未通过")
        self._claim = key if state == "pending" else None

    def _confirm(self, nest: Nest, verify: Callable[[], bool] | None = None) -> None:
        with self._write(confirming=True):
            self._check_pending(nest)
            cur = self._db.execute("""UPDATE egg_visits SET state='picked' WHERE profile=? AND version=?
                AND region=? AND sid=? AND cycle=? AND state='pending'""", self._key(nest))
            if cur.rowcount != 1 or not callable(verify):
                raise Hold("没有对应的拾蛋意图或回执核验")
            # UPDATE 尚未提交。最后一步复验可同时覆盖等锁和更新期间发生的中断。
            require(verify() is True, "拾蛋回执复核未通过")
        self._claim = None


def _node(value: object) -> bool:
    return type(value) is tuple and len(value) == 2 and all(type(i) is int for i in value)


def _stops(trip: Trip, directory: EggCatalog) -> list[tuple[int, Approach, SusuPoint]]:
    """先校验整趟与原目录的对应关系，禁止把巡查路线或混合区域交给到达端口。"""
    require(type(directory) is EggCatalog and type(trip) is Trip and _text(trip.station)
            and finite(trip.departure) and type(trip.path) is tuple and trip.path
            and type(trip.spans) is tuple and type(trip.stops) is tuple and trip.stops,
            "拾蛋行程为空或无效")
    first: dict[tuple[int, int], int] = {}
    for i, node in enumerate(trip.path):
        require(_node(node) and (not i or max(abs(a-b) for a, b in zip(node, trip.path[i-1])) == 1),
                "拾蛋路径不连续")
        first.setdefault(node, i)
    end = 0
    for span in trip.spans:
        # 单格原版没有移动段，当前规划器保留一条 0→0 起始高度。
        require(type(span) is tuple and len(span) == 3 and type(span[0]) is type(span[1]) is int
                and span[0] == end and finite(span[2])
                and (end < span[1] < len(trip.path) or
                     (len(trip.path) == len(trip.spans) == 1 and span[1] == 0 and span[2] == trip.departure)),
                "航段分界无效")
        end = span[1]
    require(end == len(trip.path)-1, "缺少航段高度")
    region, previous = None, -1
    seen: set[str] = set()
    checked: list[tuple[int, Approach, SusuPoint]] = []
    for item in trip.stops:
        require(type(item) is tuple and len(item) == 2, "停靠点格式无效")
        index, stop = item
        require(type(index) is int and previous <= index and type(stop) is Approach
                and type(stop.nest) is Nest and _node(stop.node) and first.get(stop.node) == index,
                "巡查点或非首次经过的站点不能拾取")
        nest = stop.nest
        require(nest.version == VERSION and (region is None or region == nest.region)
                and _text(nest.sid) and nest.sid not in seen, "跨区、版本不符或重复蛋点")
        point = directory.get(nest.region, nest.sid)
        if point is None:
            raise Hold("蛋点与原目录不符或存在前置条件")
        require(not point.prereq and point.name == nest.name
                and egg_patrol.renewable(point) is nest.renewable
                and type(nest.xy) is tuple and coordinate(nest.xy) and nest.xy == (point.x, point.y),
                "蛋点与原目录不符或存在前置条件")
        require(finite(stop.scale, stop.ground, stop.height) and LOW+ERROR <= stop.height-stop.ground <= HIGH-ERROR
                and stop.scale == PROJECTIONS[nest.region][2]/8192 and type(stop.landing) is tuple
                and coordinate(stop.landing) and dist(stop.landing, nest.xy)*stop.scale <= .7+1e-9,
                "蛋点接入高度、比例或落点无效")
        cx, cz, _ = PROJECTIONS[nest.region]
        landing = (cx+(stop.landing[0]-4096)*stop.scale, cz-(stop.landing[1]-4096)*stop.scale)
        require(dist(world(stop.node), landing) <= Terrain.max_segment, "近地接入距离超限")
        region, previous = nest.region, index
        seen.add(nest.sid)
        checked.append((index, stop, point))
    return checked


class _Run:
    def __init__(self, driver: TripPort, ledger: Ledger, config: _Config, stopped: _Stop) -> None:
        require(callable(stopped) and callable(getattr(config, "get", None)), "缺少停止信号或拾蛋配置")
        self.driver, self.ledger = driver, ledger
        self.config, self.stopped = config, stopped
        self.session: int | None = None
        self.epoch: int | None = None
        self.observed_epoch = 0
        self.clock = 0.
        self.new_picks = 0

    def now(self) -> float:
        now = self.driver.now()
        require(finite(now) and now >= self.clock, "拾蛋时钟无效或倒退")
        self.clock = now
        return now

    def guard(self, pending: Nest | None = None) -> int:
        require(self.stopped() is False and self.config.get(RISK) is True
                and self.config.get(PAID, False) is False and self.driver.exclusive() is True
                and self.driver.verified(VERSION) is True, "已停止或风险、独占、标定条件不符")
        ok = self.driver.guard()
        require(ok is None or ok is True, "拾蛋任务守卫未确认")
        binding = self.driver.binding()
        require(type(binding) is tuple and len(binding) == 3 and type(binding[0]) is str
                and binding[0] == self.ledger.profile
                and all(type(v) is int and v > 0 for v in binding[1:]), "拾蛋档案或会话无效")
        _, session, epoch = binding
        # 首次抵达可以建立新代次，但不能回退到此前的定位。抵达后整趟锁定。
        require(self.session in (None, session) and epoch >= self.observed_epoch
                and self.epoch in (None, epoch),
                "拾蛋会话或定位代次变化")
        self.session, self.observed_epoch = session, epoch
        self.now()
        self.ledger._check_pending(pending)
        return epoch

    def read(self, stop: Approach, point: SusuPoint, others: tuple[SusuPoint, ...],
             previous: EggFrame | None, after: float, *,
             pending: Nest | None = None) -> tuple[EggFrame, str | None, float]:
        self.guard(pending)
        try:
            f = self.driver.observe(stop)
        except StopIteration:
            raise Hold("拾蛋观测中断") from None
        self.guard(pending)
        label = egg_patrol._label(f, point, stop.ground, previous)
        require(not any(dist(f.xy, (other.x, other.y))*stop.scale <= 1.+f.error for other in others),
                "附近还有其他蛋点")
        now = self.now()
        require((f.session, f.epoch) == (self.session, self.epoch)
                and after < f.frame and f.seen <= now <= f.frame+.25,
                "拾蛋观测跨代、缓存或过期")
        return f, label, now

    def collect(self, stop: Approach, point: SusuPoint, directory: EggCatalog, arrival: float) -> str:
        """独立实况反馈链，不接受演练 Result 或计划抵达代替获得记录。"""
        nest = stop.nest
        others = tuple(p for p in directory.in_region(point.region) if p.sid != point.sid)
        previous: EggFrame | None = None
        ready: str | None = None
        first = arrival
        for _ in range(60):
            f, label, _ = self.read(stop, point, others, previous, arrival)
            require(not f.obtained and (previous is None or f.count == previous.count),
                    "交互前已有获得提示或数量变化")
            if previous is None:
                first = f.frame
            if ready is not None:
                require(previous is not None and label == ready and f.frame <= previous.frame+.25,
                        "提交前蛋提示改变或超时")
                break
            if not label and f.frame >= first+2.5:
                state = "empty" if nest.renewable else "unknown"

                def verify_absence() -> bool:
                    # 等待写锁期间可能换图或取消。未复核的空巢不能让本轮跳过此点。
                    self.guard()
                    return f.seen <= self.now() <= f.frame+.25

                self.ledger._record(nest, state, verify=verify_absence)
                return state
            previous, ready = f, label
        else:
            raise Hold("拾蛋提示超时")

        # 写入成功后才允许交给任务端。任何失败均保留意图，绝不自动清除或重放。
        self.ledger._record(nest, "pending")
        self.guard(nest)
        sent = self.now()
        require(sent <= f.frame+.25, "提交前交互帧已过期")
        result = self.driver.pick_once(stop, f)
        completed = self.now()
        require((result is True or result is None) and completed < sent+5., "拾蛋提交未确认，保留待核")
        baseline, previous = f.count, f
        for _ in range(60):
            f, label, now = self.read(stop, point, others, previous, completed, pending=nest)
            require(now <= sent+5. and previous.count <= f.count <= baseline+1,
                    "拾蛋回执超时或背包数量异常")
            require(label in (None, ready), "交互目标已改变")
            if f.obtained and label is None and f.count == baseline+1:
                def verify_receipt() -> bool:
                    self.guard()
                    require(f.seen <= self.now() <= min(f.frame+.25, sent+5.), "确认时拾蛋回执已过期")
                    return True

                self.ledger._confirm(nest, verify_receipt)
                self.new_picks += 1
                return "picked"
            previous = f
        raise Hold("缺少独立获得与背包回执，保留待核")


def _drive(run: _Run, trip: Trip, directory: EggCatalog,
           previous_epoch: int | None = None) -> _Outcomes:
    ledger, driver = run.ledger, run.driver
    results = []
    run.guard()
    stops = _stops(trip, directory)
    require(all(ledger.status(s.nest) != "pending" for _, s, _ in stops), "上次拾蛋未核实")
    for index, stop, point in stops:
        run.guard()
        state = ledger._settled(stop.nest)
        if state is None:
            ledger._check_pending()
            require(driver.arrive(trip, index, stop) is True, "尚未确认抵达蛋巢")
            # 允许首次抵达前经传送建立新定位，随后整趟绑定同一会话和代次。
            run.epoch = run.guard()
            require(previous_epoch is None or run.epoch > previous_epoch, "新行程未建立独立定位")
            state = run.collect(stop, point, directory, run.now())
            run.guard()
            require(driver.rejoin(trip, index, stop) is True, "未能安全返回主线")
            run.guard()
        results.append((stop.nest.sid, state))
    ledger._check_pending()
    return tuple(results)


_busy = Lock()


def _release(release: Callable[[], object]) -> None:
    """仅使用接手时保存的清退方法，断线后不再读取其它接口。"""
    released = release()
    require(released is None or released is True, "拾蛋端口未确认释放，已停止")


@contextmanager
def _port(driver: TripPort | None, ledger: Ledger) -> Iterator[TripPort]:
    """只在取得任务互斥后接管端口，校验未通过也要清退。"""
    if driver is None or isinstance(driver, type):
        raise Hold(_NO_PORT)
    release = _method(driver, "release")
    try:
        for name in _PORT_METHODS:
            _method(driver, name)
        require(isinstance(ledger, Ledger), "缺少拾蛋账本")
        if isinstance(driver, _PracticeTrip) or ledger._practice is not None:
            require(ledger._practice is driver, "演练端口与账本不符，当前结果不可执行")
        yield driver
    finally:
        _release(release)


def prepare_preview(folder: Path, catalog: SusuData, regions: tuple[str, ...],
                    stopped: _Stop, progress: _Progress) -> tuple[tuple[Plan, ...], tuple[Visit, ...]]:
    """普通试算与单趟、整轮和演练互斥。仅返回原路线及展示结果，不接账本或端口。"""
    from . import egg_routes

    require(_busy.acquire(blocking=False), "已有拾蛋任务在处理")
    try:
        return egg_routes.prepare(folder, catalog, regions, stopped, progress)
    finally:
        _busy.release()


def run_trip(trip: Trip, ledger: Ledger, driver: TripPort | None, config: _Config, *,
             directory: EggCatalog, stopped: _Stop = lambda: False) -> _Outcomes:
    """仅处理一趟同区近地行程，返回 (完整蛋点编号, 状态) 元组，含本轮已处理点。

    directory 传完整的 egg_patrol.catalog(susu_data)，不得使用筛选后的子集。
    状态为 picked、empty 或 unknown。未决和中断直接停止，调用方可用
    ledger.status(stop.nest) 查询。端口始终由本次调用释放，不移交给下一趟。
    """
    require(_busy.acquire(blocking=False), "已有拾蛋任务在处理")
    try:
        with _port(driver, ledger) as checked:
            result = _drive(_Run(checked, ledger, config, stopped), trip, directory)
        ledger._check_pending()
        return result
    finally:
        _busy.release()


@dataclass(frozen=True, slots=True)
class Sweep:
    """依照完整目录列出各点的本轮状态。巡查和未规划不能记成空巢。"""
    states: tuple[tuple[str, str, str], ...]
    new_picks: int
    trips: int
    visits: tuple[Visit, ...] = field(default=(), repr=False, compare=False)


def prepare_sweep(folder: Path, catalog: _Catalog, regions: tuple[str, ...],
                  stopped: _Stop, progress: _Progress) -> tuple[EggCatalog, tuple[Plan, ...], tuple[Visit, ...]]:
    """不接受来自预览、上轮或外部文件的计划，先校验本批全部近地趟次。"""
    from . import egg_routes

    require(callable(stopped) and callable(progress) and stopped() is False, "拾蛋试算已停止")
    require(type(regions) is tuple and regions and all(_text(r) and r in REGIONS for r in regions)
            and len(set(regions)) == len(regions), "拾蛋地图无效或重复")
    directory = egg_patrol.catalog(catalog)
    original = tuple(catalog.points)
    plans, visits = egg_routes.prepare(folder, catalog, regions, stopped, progress)
    require(type(plans) is tuple and all(type(plan) is Plan for plan in plans)
            and tuple(plan.region for plan in plans) == regions and original == tuple(catalog.points),
            "拾蛋地图或目录已变化")
    for plan in plans:
        require(plan.nests == nest_directory(directory, plan.region)
                and type(plan.trips) is tuple and type(plan.blocked) is dict,
                "拾蛋计划与本区目录不符")
        remaining = {n.sid for n in plan.nests} - plan.blocked.keys()
        for trip in plan.trips:
            require(stopped() is False, "已停止拾蛋")
            for _, stop, _ in _stops(trip, directory):
                require(stop.nest.region == plan.region and stop.nest.sid in remaining,
                        "拾蛋行程跨区、重复或不可近地")
                remaining.remove(stop.nest.sid)
        require(not remaining, "近地拾蛋行程不完整")
    require(stopped() is False and original == tuple(catalog.points), "已停止或蛋点目录变化")
    return directory, plans, visits


@dataclass(frozen=True, slots=True)
class Practice:
    visits: tuple[Visit, ...]
    simulated: tuple[tuple[str, str], ...]
    picked: int = field(default=0, init=False)
    executable: bool = field(default=False, init=False)

    def summary(self, region: str | None = None) -> str:
        from .egg_routes import NEAR, SCOUT, UNSEEN
        rows = tuple(v for v in self.visits if region is None or v.point.region == region)
        count = sum(region is None or region == r for r, _ in self.simulated)
        near = sum(v.kind == NEAR for v in rows)
        scout = sum(v.kind == SCOUT for v in rows)
        missing = sum(v.kind == UNSEEN for v in rows)
        return (f"共 {len(rows)} 处 · 近地候选 {near} · 仅巡查 {scout} · 无路线 {missing}\n"
                f"模拟拾蛋回执 {count}/{near} · 跳过 {scout+missing} 处 · 未实际拾取"
                if near else f"共 {len(rows)} 处 · 仅巡查 {scout} · 无路线 {missing} · 无近地候选，未模拟拾取")


class _PracticeTrip:
    """仅在 rehearse 内部构造，模拟时钟和提交互不接触实际设备。"""

    def __init__(self, region: str, trip: Trip, number: int, start: float) -> None:
        self.region, self.trip, self.number = region, trip, number
        self.stamp = start
        self.active: Approach | None = None
        self.submitted: Approach | None = None
        self.closed = False

    def binding(self) -> tuple[str, int, int]:
        return "practice", 1, self.number

    def exclusive(self) -> bool:
        return not self.closed

    def verified(self, version: str) -> bool:
        return version == VERSION and not self.closed

    def guard(self) -> None:
        require(not self.closed, "模拟端口已关闭")

    def now(self) -> float:
        return self.stamp

    def arrive(self, trip: Trip, index: int, stop: Approach) -> bool:
        require(trip is self.trip and stop.nest.region == self.region and self.active is None
                and (index, stop) in trip.stops, "模拟站序错误")
        self.active = stop
        self.stamp += .25
        return True

    def observe(self, stop: Approach) -> EggFrame:
        require(stop is self.active, "模拟目标变化")
        nest = stop.nest
        self.stamp += .125
        obtained = self.submitted is stop
        prompt = "神秘的蛋？？" if nest.renewable else nest.name
        return EggFrame(VERSION, self.region, nest.sid, 1, self.number, self.stamp-.01, self.stamp,
                        stop.landing, stop.ground, .1, () if obtained else (prompt,), int(obtained),
                        landed=True, same_layer=True, clear=True, obtained=obtained)

    def pick_once(self, stop: Approach, frame: EggFrame) -> bool:
        require(stop is self.active and self.submitted is None and frame.sid == stop.nest.sid,
                "模拟提交重复或错站")
        self.submitted = stop
        self.stamp += .03
        return True

    def rejoin(self, trip: Trip, index: int, stop: Approach) -> bool:
        require(trip is self.trip and self.submitted is self.active is stop and (index, stop) in trip.stops,
                "模拟返回失败")
        self.active = self.submitted = None
        return True

    def release(self) -> None:
        self.closed = True


def rehearse(folder: Path, catalog: SusuData, regions: tuple[str, ...],
             stopped: _Stop, progress: _Progress) -> Practice:
    """共用正式整轮逻辑。固定模拟端口和独立内存库，不接受外部端口或配置。"""
    def practice(region: str, trip: Trip) -> _PracticeTrip:
        last = ledger._practice
        require(last is None or last.closed, "上趟演练未结束")
        ledger._practice = _PracticeTrip(region, trip, last.number+1 if last else 1, last.now() if last else 1.)
        return ledger._practice

    with Ledger(":memory:", "practice", "one") as ledger:
        batch = run_sweep(folder, catalog, ledger, practice, {RISK: True, PAID: False},
                          regions=regions, stopped=stopped, progress=progress)
        simulated = tuple((r, sid) for r, sid, state in batch.states if state == "picked")
        require(not ledger.unresolved() and len(simulated) == batch.new_picks and stopped() is False,
                "演练停止或未取得模拟回执")
        return Practice(batch.visits, simulated)


def run_sweep(folder: Path, catalog: _Catalog, ledger: Ledger, open_trip: _Opener | None,
              config: _Config, *, regions: tuple[str, ...] = tuple(REGIONS),
              stopped: _Stop = lambda: False, progress: _Progress = lambda text: None) -> Sweep:
    """任务端每趟独立提供已核准端口。接口本身不连接游戏，不从预览恢复。

    open_trip(region, trip) 只能绑定该趟控制器，不能发输入。首个 arrive 必须
    独立证明同图入口和到达。各趟共用同一档案、会话和单调时钟。
    """
    require(_busy.acquire(blocking=False), "已有拾蛋任务在处理")
    try:
        if not callable(open_trip):
            raise Hold(_NO_PORT)
        require(isinstance(ledger, Ledger) and callable(stopped) and callable(progress)
                and callable(getattr(config, "get", None))
                and isinstance(getattr(catalog, "points", None), (tuple, list)),
                "缺少拾蛋配置、账本或目录")
        points = tuple(catalog.points)

        def cancelled() -> bool:
            return (stopped() is not False or config.get(RISK) is not True
                    or config.get(PAID, False) is not False or tuple(catalog.points) != points)

        def guard() -> None:
            require(not cancelled(), "已停止、目录变化或风险条件不符")
            ledger._check_pending()

        guard()
        directory, plans, visits = prepare_sweep(folder, catalog, regions, cancelled, progress)
        guard()
        session: int | None = None
        epoch: int | None = None
        observed_epoch = 0
        clock = 0.
        prior = {(n.region, n.sid): ledger._settled(n) for plan in plans for n in plan.nests}
        states: dict[tuple[str, str], str] = {}
        trips = added = 0
        for plan in plans:
            for nest in plan.nests:
                key = plan.region, nest.sid
                if (prior_state := prior[key]) is not None:
                    states[key] = prior_state
                elif nest.sid in plan.blocked:
                    states[key] = "unseen" if nest.sid in plan.unseen else "scout"
            for number, trip in enumerate(plan.trips, 1):
                guard()
                if all((plan.region, s.nest.sid) in states for _, s in trip.stops):
                    continue
                progress(f"{REGIONS[plan.region]} · 第 {number}/{len(plan.trips)} 趟，正在核实入口")
                guard()
                # 预检或进度回调期间其它连接可能已经完成部分或全部站点。
                for _, stop in trip.stops:
                    key = plan.region, stop.nest.sid
                    if key not in states and (state := ledger._settled(stop.nest)) is not None:
                        states[key] = state
                if all((plan.region, s.nest.sid) in states for _, s in trip.stops):
                    continue
                guard()
                with _port(open_trip(plan.region, trip), ledger) as driver:
                    run = _Run(driver, ledger, config, cancelled)
                    run.clock, run.session = clock, session
                    run.observed_epoch = observed_epoch
                    guard()
                    outcomes = _drive(run, trip, directory, epoch)
                    clock, session = run.clock, run.session
                    observed_epoch = run.observed_epoch
                    # 开端口之后也可能整趟均已处理。只有实际到达才能更新代次和趟数。
                    if run.epoch is not None:
                        epoch = run.epoch
                        trips += 1
                guard()
                added += run.new_picks
                for sid, state in outcomes:
                    states[plan.region, sid] = state
        guard()
        require(states.keys() == prior.keys(), "本轮拾蛋清单不完整")
        return Sweep(tuple((*k, states[k]) for k in prior), added, trips, visits)
    finally:
        _busy.release()
