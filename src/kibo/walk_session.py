"""试走前的独立复核。仅保存最近一次预览的身份，不持久化画面、角色位置或命令。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from math import dist
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace

import numpy as np
from typing import TYPE_CHECKING

from . import foot_approach, susu
from .ai_control import paid_screen
from .daily_search import game_day
from .game_locale import observe as observe_language
from .menu_ocr import MenuOCR
from .habitat_patrol import Targets
from .patrol import PROJECTIONS, Hold, Route, VERSION, require
from .patrol_mesh import apc_session
from .patrol_mesh.apc_entry import Capture, PreviewTrack, current_fix
from .patrol_mesh.apc_flight import Terrain, coordinate, finite
from .patrol_mesh.apc_observer import Evidence, FrameLocator
from .patrol_mesh.apc_local import cached, load

if TYPE_CHECKING:
    from .patrol_mesh.apc_observer import BoundFrames

Point = tuple[float, float]
Stop = Callable[[], bool]


@dataclass(frozen=True, repr=False)
class Review:
    report: apc_session.FieldReport
    targets: Targets
    route: Route
    point: susu.SusuPoint
    session: int
    source: tuple[int, float]
    window: tuple[int, int, int]
    day: str
    created: float

    def verify(self, frames: BoundFrames) -> None:
        require(self.day == game_day() and 0 <= monotonic() - self.created <= 120.,
                "现场核对已过期，请重新核对")
        require((self.session, self.source, self.window) == (frames.session, frames.source, frames.window),
                "核对后的子会话或窗口已变化")


_lock = Lock()
_latest: Review | None = None


def remember(report: apc_session.FieldReport, targets: Targets, frames: BoundFrames, day: str) -> None:
    """只由成功的现场核对调用。保存的是原对象，复制报告不能重放。"""
    global _latest
    with _lock:
        _latest = None
        if (type(report) is not apc_session.FieldReport or type(report.route) is not Route
                or type(report.point) is not susu.SusuPoint or report.example is not None
                or report.route.key != "field-preview" or type(targets) is not Targets
                or day != game_day()):
            return
        PreviewTrack(report.route, report.point)
        require(type(frames.session) is int and frames.session > 0 and type(frames.source) is tuple
                and len(frames.source) == 2 and type(frames.source[0]) is int and frames.source[0] > 0
                and finite(frames.source[1]) and frames.source[1] > 0 and type(frames.window) is tuple
                and len(frames.window) == 3 and all(type(v) is int and v > 0 for v in frames.window),
                "原生窗口信息不完整")
        _latest = Review(report, targets, report.route, report.point, frames.session, frames.source,
                         frames.window, day, monotonic())


def consume(report: apc_session.FieldReport, targets: Targets) -> Review:
    global _latest
    with _lock:
        review = _latest
        _latest = None
    if (review is None or report is not review.report or type(targets) is not Targets
            or targets != review.targets or report.route is not review.route or report.point is not review.point):
        raise Hold("请为当前群落重新核对现场")
    require(review.day == game_day() and 0 <= monotonic() - review.created <= 120.,
            "现场核对已过期，请重新核对")
    return review


def prepare(review: Review, folder: Path, stopped: Stop) -> foot_approach._Prepared:
    region = review.point.region
    require(not stopped() and folder.name == VERSION and folder.is_dir() and region in PROJECTIONS,
            "地图版本不符或试走已停止")
    catalog = susu.load()
    terrain = load(folder, region, catalog)
    apc_session._selected(catalog.points, region, terrain.scale, review.targets, review.point)
    return foot_approach.prepare(terrain, cached(folder, region), catalog, stopped=stopped)


def paired_line(review: Review, prepared: foot_approach._Prepared, origin: Point, stopped: Stop) -> foot_approach.FootLine:
    terrain = prepared.terrain
    previous = review.route
    require(terrain.region == previous.region and coordinate(origin)
            and terrain.scale == PROJECTIONS[previous.region][2] / 8192
            and dist(origin, previous.points[0]) * terrain.scale <= 1., "已离开核对起点，请重新核对")
    deadline = monotonic() + 10.
    result = foot_approach.diagnose(prepared, terrain.region, origin, target=review.point.sid,
                                    stopped=stopped, deadline=deadline, clock=monotonic, paired=True)
    require(not stopped() and monotonic() < deadline, "试走复核超时或已取消")
    if result.code != "candidate" or type(result.line) is not foot_approach.FootLine:
        raise Hold("正常与延迟两档未同时通过，请换起点核对")
    route = apc_session._preview(result, review.point, origin, terrain.scale)
    PreviewTrack(route, review.point)
    # 同一目标也可能挑中不同的绕行方向。不能把另一条线当成用户刚选中的路线。
    require(all(dist(a, b) * terrain.scale <= 1. for a, b in zip(previous.points, route.points, strict=True)),
            "复核路线已变，请查看新的现场预览")
    return result.line


def check_fix(fix: Capture, region: str, generation: int, wall: float,
              previous: Capture | None, heading: float | None) -> None:
    require(current_fix(fix, region, generation, wall) and fix.mounted is None,
            "定位、比例、时限或采集代次变化")
    require(finite(heading) and 0 <= heading < 360., "朝向不明确，请保持小地图清晰")
    if previous is not None:
        require(previous.generation == fix.generation and previous.region == fix.region
                and previous.scale == fix.scale and previous.received < fix.frame,
                "定位帧没有推进或连接变化")


class WalkOCR(MenuOCR):
    """复用三路读屏，另以本帧全文验证简中服和交易提示。"""

    def _three(self, frame: np.ndarray, end: float, *,
               during: Callable[[], None] | None = None) -> tuple:
        full, crops = super()._three(frame, end, during=during)
        if during is not None:
            names = [text for text, score in full if score >= .50]
            language = SimpleNamespace()
            observe_language(language, names)
            require(getattr(language, "_game_lang", None) == "zh-CN", "请在已识别的简中游戏画面试走")
            require(not paid_screen([SimpleNamespace(name=name) for name in names]), "当前画面含交易提示")
        return full, crops


def stationary(reader: FrameLocator, terrain: Terrain, guard: Callable[[], None]) -> Capture:
    """独立读取本次起点。与原地菜单不同，必须能确定方向。"""
    frames = reader.frames
    evidence = Evidence(terrain, frames.changed)
    end = frames.clock() + 12.
    headings: list[float] = []
    while True:
        guard()
        item = reader.read()
        fix = item.fix
        require(item.special is False and item.label == "步行提示" and fix.mounted is False
                and frames.clock() < end, "疑似特殊、步行提示不连续或静止核对超时")
        require(type(item.heading) in (int, float) and finite(item.heading) and 0 <= item.heading < 360.
                and all(abs((item.heading - angle + 180.) % 360. - 180.) <= 4. for angle in headings),
                "静止朝向不稳定，请保持角色和视角不动")
        headings.append(item.heading)
        require(current_fix(fix, terrain.region, frames.generation, frames.wall())
                and all(dist(old.xy, fix.xy) * terrain.scale <= 1.5 for old, _, _ in evidence.stream.samples),
                "本次核对的位置或采集连接不稳定")
        if evidence.add(item, frames.wall(), frames.clock()):
            break
        sleep(.12)
    result = evidence.finish(frames.wall())
    require(result["continuous_frames"] >= 12 and result["duration"] >= 3. and result["votes"] >= 8
            and result["signals"] == 0 and result["label"] == "步行提示", "静止证据不足")
    return fix


@dataclass(frozen=True)
class Sample:
    fix: Capture
    heading: float
    expires: float
    fresh: Callable[[], float]


class Readings:
    """每次动作消耗一张新帧。转向后没有新的位移观测时也要重新读屏。"""

    def __init__(self, reader: FrameLocator, ocr: WalkOCR, anchor: Capture,
                 guard: Callable[[], None]) -> None:
        self.reader = reader
        self.ocr = ocr
        self.guard = guard
        self.anchor = self.last = anchor
        self.ready: Sample | None = None

    def read(self) -> Sample:
        self.ready = None
        self.guard()
        frames = self.reader.frames
        start = frames.wall(), frames.clock(), perf_counter()
        image, wall, stamp, _ = frames.read()
        fix, heading, _ = self.reader._locate(image, wall, stamp, warming=False)
        check_fix(fix, self.anchor.region, self.anchor.generation, frames.wall(), self.last, heading)
        if self.last is self.anchor:
            require(dist(fix.xy, self.anchor.xy) * self.anchor.scale <= 1., "读屏时已离开本次起点")
        try:
            current = self.ocr.check(image, frames, fix, stamp, start)
        except Hold as error:
            raise Hold(str(error).replace("开菜单", "试走")) from None
        self.guard()
        require(callable(current), "未取得同帧步行证据")
        current()
        self.last = fix
        self.ready = Sample(fix, heading, start[1] + .65, current)
        return self.ready

    def take(self) -> Sample:
        previous = self.last
        sample = self.ready or self.read()
        self.ready = None
        require(dist(sample.fix.xy, previous.xy) * previous.scale <= .6,
                "转向后位置变化过大，请重新核对")
        self.guard()
        sample.fresh()
        return sample
