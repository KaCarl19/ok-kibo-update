"""指定群落的内存循环。仅由调用方推进，既有 EncounterPort 只记录模拟事件。"""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Literal
import time

from apmap.bsm.kibo_catch import CatchFrame
from . import habitat_round, susu
from .camera import EncounterPort
from .capture_cards import CARD_NOTICE, Card, CardWheel, InventoryPage
from .encounter import NORMAL, SPECIAL, Sight, valid_identity, valid_time
from .habitat_patrol import Targets
from .patrol import Hold, REGIONS, require
from .patrol_mesh.apc_flight import finite

INTERVAL = 600.
_owner = Lock()
Identity = tuple[int, int, str, str, str, str, str, str]
Action = Literal["attack", "capture"]
Pending = tuple[Action, Identity, float]
Visible = dict[Identity, Sight]


@contextmanager
def _exclusive() -> Iterator[None]:
    require(_owner.acquire(blocking=False), "已有群落循环在处理，禁止并发")
    try:
        yield
    finally:
        _owner.release()


def _unchanged(before: Visible, after: Visible) -> bool:
    return (before.keys() == after.keys()
            and all(replace(s, frame=before[key].frame) == before[key] for key, s in after.items()))


@dataclass(frozen=True, slots=True)
class CyclePlan:
    """本次选择的不可变快照。物种范围仅由 Targets 的双向同源关系决定。"""
    point: susu.SusuPoint
    targets: Targets
    allowed: tuple[str, ...] = field(init=False)
    interval: float = field(default=INTERVAL, init=False)
    executable: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        require(type(self.point) is susu.SusuPoint and type(self.targets) is Targets
                and self.targets.species, "请选择群落和普通目标物种")
        point, targets = replace(self.point), replace(self.targets)
        # 先检查用户原有的区域和编号，不能通过重新绑定覆盖冲突。
        habitat_round._check_selection((point,), targets, (point,))
        bound = replace(targets, site=(point.region, point.sid))
        object.__setattr__(self, "point", point)
        object.__setattr__(self, "targets", bound)
        object.__setattr__(self, "allowed", bound.allowed)

    @property
    def card_notice(self) -> str:
        return CARD_NOTICE


@dataclass(frozen=True, slots=True)
class Scene:
    """同帧全场清单。完整性与新刷新均需独立确认，不由等待时间推导。"""
    sights: tuple[Sight, ...]
    complete: bool = False
    refreshed: bool = False


@dataclass(frozen=True, slots=True)
class Feedback:
    """必须来自独立反馈，捕捉只接受原 CatchFrame，不接受文字成功标志。"""
    identity: Identity
    frame: float
    outcome: str | CatchFrame


@dataclass(frozen=True, slots=True)
class Round:
    started: float
    actions: tuple[Action, ...]
    protected: bool
    executable: bool = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class CycleReport:
    point: susu.SusuPoint
    rounds: tuple[Round, Round]
    executable: bool = field(default=False, init=False)
    defeated: int = field(default=0, init=False)
    caught: int = field(default=0, init=False)

    def summary(self) -> str:
        gap = self.rounds[1].started - self.rounds[0].started
        return (f"{REGIONS[self.point.region]} · {self.point.name} · 两轮演练间隔 {gap:g} 秒。"
                "首轮模拟普通目标单体击杀，次轮特殊优先捕捉、整轮停攻。未操作游戏，未消耗星结卡。")


class HabitatCycle:
    """调用 run_round() 只尝试当前一轮，未到期返回 None，异常后此实例不再接收新轮。

    read_scene() 在到达后及每一拍返回 Scene。feedback(action, identity) 只读回执。
    active() 须同时核对原有风险确认、独占、禁付费、标定、同区触地到达和连续定位。
    release() 释放本轮持有的控制。所有时间均为注入的同一单调时钟。没有输入后端。
    """

    def __init__(self, point: susu.SusuPoint, targets: Targets, session: int, epoch: int, *,
                 clock: Callable[[], float], read_scene: Callable[[], Scene],
                 feedback: Callable[[Action, Identity], Feedback], active: Callable[[], bool],
                 release: Callable[[], bool | None], stopped: Callable[[], bool] = lambda: False) -> None:
        require(all(type(n) is int and n > 0 for n in (session, epoch)), "请选择有效会话和定位代次")
        require(all(callable(fn) for fn in (clock, read_scene, feedback, active, release, stopped)),
                "循环缺少时钟、复核、反馈或释放端口")
        self._source, self._targets = point, targets
        self._plan = CyclePlan(point, targets)
        self._original = replace(targets)
        self._scope = (session, epoch, point.region, point.sid)
        self._clock, self._read, self._feedback = clock, read_scene, feedback
        self._active, self._release, self._stopped = active, release, stopped
        self._now = self._last_frame = self._next = 0.
        self._spawns: set[str] = set()
        self._card_batches: set[int] = set()
        self._pending: Pending | None = None
        self._closed = False

    @property
    def plan(self) -> CyclePlan:
        return self._plan

    @property
    def pending(self) -> Pending | None:
        return self._pending

    @property
    def next_at(self) -> float:
        return self._next

    @property
    def closed(self) -> bool:
        return self._closed

    def stop(self) -> None:
        """请求永久停下。正在处理的轮次由原守卫收尾，保留未决反馈。"""
        self._closed = True

    def _time(self) -> float:
        now = self._clock()
        # 时钟回调也可能阻塞。返回时已经取消就不能再读场景、确认或提交本轮。
        require(self._stopped() is False and not self._closed, "群落循环已取消")
        require(finite(now) and now >= self._now, "循环时钟倒退或无效")
        self._now = now
        return now

    def _check(self) -> None:
        require(self._stopped() is False and not self._closed, "群落循环已取消")
        plan = self._plan
        require(self._source == plan.point and self._targets == self._original
                and self._targets.family is self._original.family
                and plan.interval == INTERVAL and plan.executable is False
                and plan.targets.site == self._scope[2:] and plan.targets.species == self._original.species
                and plan.targets.family is self._original.family
                and plan.targets.allowed == plan.allowed and plan.targets.matches(plan.point),
                "群落或目标范围已变化")

    def _guard(self) -> bool:
        require(self._active() is True, "未确认独占、位置或安全条件")
        self._check()
        self._time()
        return True

    def _scene(self, *, first: bool = False) -> Visible:
        self._guard()
        try:
            batch = self._read()
        except StopIteration:
            raise Hold("群落观察中断") from None
        self._guard()
        require(type(batch) is Scene and batch.complete is True and type(batch.sights) is tuple
                and batch.sights and type(batch.refreshed) is bool and (not first or batch.refreshed),
                "全场清单或本轮刷新未确认")
        frame: float | None = None
        visible: Visible = {}
        entities: dict[tuple[str, str], Identity] = {}
        inventory = None
        for s in batch.sights:
            require(type(s) is Sight and valid_identity(s.identity) and s.identity[:4] == self._scope
                    and all(x.isprintable() and x == x.strip() for x in (s.spawn, s.target))
                    and s.world is True and s.at_site is True and s.passive_team is True
                    and s.no_pending_damage is True, "存在未知、疑似或跨群落实体")
            # 先逐项核实类型，避免去重时把 1 当成 True、0 当成 False。
            require(all(type(v) is bool for v in (s.locked, s.isolated_normal, s.known_clear,
                        s.single_target, s.non_damaging, s.aimed, s.bag_space, s.skill_ready))
                    and type(s.free_cards) is int and s.free_cards >= 0
                    and (s.wheel is None or type(s.wheel) is CardWheel), "实体状态字段不明")
            if s.kind in SPECIAL:
                require(s.bag_space and s.free_cards > 0 and s.wheel is not None
                        and s.wheel.ready_for_capture(s.free_cards)
                        and (inventory is None or inventory == s.wheel), "同帧星结卡或背包状态不明")
                inventory = s.wheel
            require(valid_time(s.frame) and self._last_frame < s.frame <= self._now <= s.frame+.25
                    and (frame is None or s.frame == frame), "群落观察过期、重复或非同帧")
            frame = s.frame
            require(entities.setdefault((s.spawn, s.target), s.identity) == s.identity
                    and visible.setdefault(s.identity, s) == s, "同一实体存在冲突证据")
        if frame is None:
            raise Hold("缺少本轮群落画面")
        self._last_frame = frame
        if inventory is None:
            require(all(s.known_clear is True for s in visible.values()), "全场特殊状态不明")
        else:
            # 同一画面的装备和余量属于玩家。普通个体可以没有卡页，但不能提供相反证据。
            require(all(s.wheel is None or (s.wheel == inventory and s.wheel.ready_for_capture(s.free_cards))
                        for s in visible.values() if s.kind == NORMAL), "同帧星结卡证据冲突")
        return visible

    def _resolve(self, identity: Identity, visible: Visible, action: Action, *, first: bool) -> None:
        encounter = self._plan.targets.encounter(self._plan.point, *self._scope[:2])
        # 本轮初见仅用于整场否决，不抵扣端口四拍。上一个实体结算后必须重新读库存。
        snapshot = visible if first else None
        if first:
            require(encounter.intent(visible[identity], self._now) == action, "初见目标状态或星结卡未确认")
        samples: list[Sight] = []
        receipt: float | None = None
        unchecked: float | None = None

        def active() -> bool:
            # EncounterPort 在读帧和锁定回执之间再次调用。耗时的守卫也计入帧龄。
            nonlocal unchecked
            self._guard()
            if receipt is not None:
                require(self._pending is not None
                        and receipt <= self._now <= min(receipt+.25, self._pending[2]+8.),
                        "回执复核时间超限")
            elif unchecked is not None:
                require(self._now <= unchecked+.25, "目标复核时间超限")
                unchecked = None
            return True

        def read() -> Sight:
            nonlocal snapshot, unchecked
            scene = self._scene()
            require(scene.keys() == visible.keys(), "全场实体或特殊状态已变化")
            if snapshot is None:
                snapshot = scene
            else:
                require(_unchanged(snapshot, scene), "全场状态或卡页已变化")
            sight = scene[identity]
            require(encounter.intent(sight, self._now) == action, "目标状态或星结卡未确认")
            if action == "capture":
                require(sight.wheel is not None and sight.wheel.pages[0].batch not in self._card_batches,
                        "星结卡清单已使用，请独立核实")
            samples.append(sight)
            unchecked = sight.frame
            return sight

        port = EncounterPort(encounter, read, self._time, active)
        try:
            decisions = [port.step() for _ in range(3)]
            self._pending = encounter.pending
            if (decisions != [None, None, action] or len(samples) != 4
                    or self._pending is None or self._pending[:2] != (action, identity)):
                raise Hold("四拍目标复核失败或端口已占用")
            # 端口先取时再做最后一次守卫。反馈必须晚于提交完成，八秒上限仍从原取时算。
            completed = self._time()
            if action == "capture":
                wheel = samples[-1].wheel
                if wheel is None or not wheel.ready_for_capture(samples[-1].free_cards):
                    raise Hold("提交时星结卡已变化")
                require(port.capture_cards == [wheel.selected], "未使用已核实的最优星结卡")
                self._card_batches.add(wheel.pages[0].batch)
            self._guard()
            require(self._now <= self._pending[2]+8., "反馈等待时间超限")
            try:
                reply = self._feedback(action, identity)
            except StopIteration:
                raise Hold("缺少操作反馈") from None
            self._guard()
            require(type(reply) is Feedback and valid_identity(reply.identity) and reply.identity == identity
                    and valid_time(reply.frame) and completed < reply.frame <= self._now,
                    "缺少当前完整身份的反馈")
            receipt = reply.frame
            if action == "capture":
                ok = type(reply.outcome) is CatchFrame and port.catch_result(reply.identity, reply.outcome, reply.frame)
            else:
                ok = (type(reply.outcome) is str and reply.outcome == "defeated"
                      and port.receipt(reply.identity, reply.outcome, reply.frame))
            require(ok is True, "未核实最终回执，已停止且不重试")
            self._last_frame = reply.frame
            self._pending = None
        finally:
            port.stop()

    def _round(self, start: float) -> Round:
        self._last_frame = start
        visible = self._scene(first=True)
        fresh = {s.spawn for s in visible.values()}
        require(fresh.isdisjoint(self._spawns), "重复使用上一轮刷新批次")
        self._spawns.update(fresh)
        protected = any(s.kind in SPECIAL for s in visible.values())
        chosen = [key for key, s in visible.items() if s.kind in SPECIAL or
                  (not protected and s.kind == NORMAL and s.species in self._plan.allowed)]
        action: Action = "capture" if protected else "attack"
        if not chosen:
            require(_unchanged(visible, self._scene()), "跳过非目标时全场状态变化")
        for index, key in enumerate(chosen):
            self._resolve(key, visible, action, first=index == 0)
            del visible[key]
        self._guard()
        return Round(start, (action,)*len(chosen), protected)

    def run_round(self) -> Round | None:
        with _exclusive():
            return self._advance()

    def _advance(self) -> Round | None:
        try:
            require(not self._closed and self._pending is None, "群落循环已停止或仍有待核反馈")
            release = True
            try:
                self._check()
                self._guard()
                if self._now < self._next:
                    release = False
                    return None
                start = self._now
                self._next = start + self._plan.interval
                require(finite(self._next) and self._next > start, "下轮时钟无效")
                result = self._round(start)
            finally:
                if release:
                    released = self._release()
                    require(released is True or released is None, "未确认松键，循环已停止")
            self._check()
            self._time()
            return result
        except BaseException:
            self.stop()
            raise


def _sample_wheel() -> CardWheel:
    # 两个五行页面重叠四行。第二页才出现同档库存最多的普通卡。
    cards = (Card("甲", "standard", 1, 3), Card("乙", "standard", 2, 20),
             Card("丙", "standard", 1, 6), Card("金", "gold", 3, 25),
             Card("彩", "rainbow", 4, 99), Card("丁", "standard", 1, 9))
    pages = tuple(InventoryPage(2, "合成清单", i+1, i, cards[i:i+5], "丁",
                                first=i == 0, last=i == 1, unfiltered=True, verified=True)
                  for i in range(2))
    wheel = CardWheel.from_pages(pages)
    if wheel is None or not wheel.ready_for_capture(9):
        raise Hold("合成卡页未能通过复核")
    return wheel


def rehearse_cycle(point: susu.SusuPoint, targets: Targets, *, stopped: Callable[[], bool] = lambda: False,
                   progress: Callable[[str], None] = lambda text: None) -> CycleReport:
    """单点两轮演练。假时钟只供遭遇判定，外部取消、时限和目录仍独立核对。"""
    require(callable(stopped) and callable(progress), "缺少取消或进度回调")
    # 持有至目录复读结束，进度回调和轮次间隙也不允许另一轮插队。
    with _exclusive():
        return _rehearse(point, targets, stopped, progress)


def _rehearse(point: susu.SusuPoint, targets: Targets, stopped: Callable[[], bool],
              progress: Callable[[str], None]) -> CycleReport:
    began = last = time.monotonic()
    now = 10.
    number = 1
    released: list[int] = []

    def check() -> bool:
        nonlocal last
        require(stopped() is False, "群落循环演练已取消")
        current = time.monotonic()
        require(finite(began, current) and last <= current < began+habitat_round.ROUND_SECONDS,
                "群落循环演练超时或时钟异常")
        last = current
        return True

    def read_scene() -> Scene:
        nonlocal now
        now += .08
        species = cycle.plan.point.sub
        if not species:
            raise Hold("缺少群落物种")
        normal = Sight(1, 1, point.region, point.sid, f"模拟批次{number}", "普通", species, now,
                       kind=NORMAL, locked=True, world=True, at_site=True, passive_team=True,
                       no_pending_damage=True, isolated_normal=True, known_clear=number == 1,
                       single_target=True, skill_ready=True)
        if number == 1:
            return Scene((normal,), complete=True, refreshed=True)
        special = replace(normal, target="特殊", kind="异色", isolated_normal=False,
                          non_damaging=True, aimed=True, bag_space=True, free_cards=9, wheel=wheel)
        return Scene((normal, special), complete=True, refreshed=True)

    def feedback(action: Action, identity: Identity) -> Feedback:
        nonlocal now
        now += .1
        outcome: str | CatchFrame = ("defeated" if action == "attack"
                                     else CatchFrame(True, True, "异色", "异色"+point.name))
        return Feedback(identity, now, outcome)

    cycle = HabitatCycle(point, targets, 1, 1, clock=lambda: now, read_scene=read_scene,
                         feedback=feedback, active=check, release=lambda: released.append(number),
                         stopped=stopped)
    check()
    source = susu.load()
    rows = habitat_round._catalog_points(source)
    habitat_round._check_selection((point,), targets, rows)
    wheel = _sample_wheel()
    cycle._guard()
    progress(f"{point.name} · 第 1 轮，核对普通目标和单体反馈。{cycle.plan.card_notice}")
    first = cycle._advance()
    if first is None or first != Round(10., ("attack",), False):
        raise Hold("首轮普通目标演练未通过")
    now = first.started + INTERVAL - .001
    require(cycle._advance() is None, "演练提前进入下一轮")
    number = 2
    now = first.started + INTERVAL
    progress(f"{point.name} · 第 2 轮，核对全场特殊优先和星结卡")
    second = cycle._advance()
    if (second is None or second != Round(first.started + INTERVAL, ("capture",), True)
            or released != [1, 2]):
        raise Hold("次轮特殊保护或释放演练未通过")
    check()
    current = habitat_round._catalog_points(susu.load())
    check()
    cycle._check()
    require(rows == habitat_round._catalog_points(source) == current, "演练期间公开群落目录已变化")
    return CycleReport(replace(point), (first, second))
