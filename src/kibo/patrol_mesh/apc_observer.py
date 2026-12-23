"""从已有原生子会话独立核对同帧证据。只在内存中保留本次试算。"""
from dataclasses import dataclass, field, replace
from hashlib import blake2b
from math import dist
import time

import cv2
import numpy as np

from apmap.bsm import locator
from apmap.bsm.calibrate import calibrate_minimap, crop_roi, roi_bounds
from apmap.bsm.heading import estimate_heading
from apmap.bsm.mount import detect_flight_keycaps, detect_mount_state
from apmap.bsm.special_kibo import detect_location, load_template
from src.kibo import nearby_patrol
from src.kibo.patrol import PROJECTIONS
from .apc_entry import Capture, Stationary
from .apc_flight import Hold, coordinate, finite, require
from .apc_hud import checked_window, classify, foot_keycaps


class BoundFrames:
    def __init__(self, client, session, current, *, wall=time.time, clock=time.monotonic, stopped=lambda: False,
                 interval_clock=None):
        self.client = client
        self.session = session
        self.current = current
        self.wall = wall
        self.clock = clock
        # Windows Python 3.12 的 monotonic 用于跨进程时戳，短间隔可能量化到零。
        self.interval = (time.perf_counter if clock is time.monotonic else clock) if interval_clock is None else interval_clock
        self.stopped = stopped
        require(not self.stopped(), "已停止")
        self.source = self.identity()
        self.window = checked_window(client, session, self.changed)
        # ok 的只读代理断线时可能在同一请求中重连。动作证据不得跨连接拼接。
        self.connection = getattr(client, "_sock", None)
        self.fingerprints = set()
        self.timing_ms = None
        self.generation = time.monotonic_ns()

    def identity(self):
        info = self.client.agent_info()
        require(type(self.session) is int and self.session > 0 and isinstance(info, dict)
                and type(info.get("session")) is int and info["session"] == self.session
                and type(info.get("pid")) is int and info["pid"] > 0
                and finite(info.get("started")) and info["started"] > 0, "原生子会话未就绪")
        return info["pid"], info["started"]

    def changed(self):
        return self.stopped() or self.current() != self.session or self.identity() != self.source

    def guard(self):
        require(not self.stopped(), "已停止")
        require(checked_window(self.client, self.session, self.changed) == self.window, "窗口或尺寸变化")
        require(getattr(self.client, "_sock", None) is self.connection, "原生取帧连接已变化")

    def read(self):
        self.timing_ms = None
        self.guard()
        stamp, started = self.wall(), self.clock()
        mark = started if self.interval is self.clock else self.interval()
        begin = time.perf_counter()
        frame = self.client.frame()
        fetched = time.perf_counter()
        self.guard()
        verified = time.perf_counter()
        received, finished = self.wall(), self.clock()
        elapsed = (finished if self.interval is self.clock else self.interval()) - mark
        age, coarse = received-stamp, finished-started
        require(finite(age, elapsed, coarse) and age > 0 and elapsed > 0 and coarse >= 0
                and max(age, elapsed, coarse)-min(age, elapsed, coarse) <= .025, "取帧超时或时钟变化")
        self.timing_ms = tuple(round(v*1000) for v in (fetched-begin, verified-fetched))
        require(age <= .15 and elapsed <= .15, "取帧超时（时钟间隔超过 150 毫秒）")
        _, width, height = self.window
        require(isinstance(frame, np.ndarray) and frame.dtype == np.uint8
                and frame.shape == (height, width, 3), "子会话画面缺失或尺寸不符")
        fingerprint = blake2b(np.ascontiguousarray(frame), digest_size=16).digest()
        require(fingerprint not in self.fingerprints, "子会话返回重复画面")
        self.fingerprints.add(fingerprint)
        return frame, stamp, started, max(age, elapsed)


@dataclass(frozen=True)
class Observation:
    fix: Capture
    heading: float | None
    label: str | None
    special: bool
    latency: float
    stationary_marker: bytes | None = field(default=None, repr=False)


def _axis_marker(mini):
    """仅在原算法的主轴正反不明时检查中心连通域。绝不生成方向值。"""
    x, y = locator.CENTER
    patch = locator.normalized(mini)[y-14:y+15, x-14:x+15]
    mask = cv2.inRange(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV), (12, 100, 185), (42, 255, 255))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    parts = [i for i in np.unique(labels[11:18, 11:18]) if i]
    require(len(parts) == 1, "小地图中心标记不唯一")
    component, = parts
    left, top, width, height, area = stats[component]
    require(24 <= area <= 260 and left > 0 and top > 0 and left+width < 29 and top+height < 29,
            "小地图中心标记缺失或有遮挡")
    rows, cols = np.where(labels == component)
    points = np.column_stack((cols, rows)).astype(np.float32)
    points -= points.mean(axis=0)
    values, axes = np.linalg.eigh(points.T @ points)
    projection = points @ axes[:, 1]
    require(values[0] > 0 and values[1] >= 1.22*values[0]
            and abs(projection.min()+projection.max()) < .35, "小地图方向证据不完整")
    return blake2b(mask, digest_size=16).digest()


class StationaryMarker:
    """绑定一次原地菜单观察。角度未知时仅比较完全相同的图形，不能用于导航。"""
    def __init__(self):
        self.angle = self.digest = None

    def check(self, mini, heading):
        if heading is None:
            marker = _axis_marker(mini)
            require(self.angle is None and self.digest in (None, marker), "静止标记发生变化")
            self.digest = marker
        else:
            require(self.digest is None and finite(heading) and 0 <= heading < 360.
                    and (self.angle is None or abs((heading-self.angle+180.) % 360.-180.) <= 4.),
                    "静止朝向发生变化")
            if self.angle is None:
                self.angle = heading


def pose(frame, recognize):
    height = frame.shape[0]
    state = detect_mount_state(frame)
    if state is None and not foot_keycaps(frame):
        return None, None
    text = recognize(frame[round(height*.48):round(height*.80), -round(height*.45):])
    if not text:
        return (state.mounted if state is not None else None), None
    if state is None:
        return False, classify(text, False, False)
    return state.mounted, classify(text, state.mounted, detect_flight_keycaps(frame, height))


class _SearchNotes:
    """只解释本轮原始搜索的现象，不储存位置、画面或用于决策的分数。"""
    waiting = "待重复确认，请保持角色静止"
    blocked = {
        "无画面": "未读到游戏画面，请检查子会话",
        "圆环不可见": "小地图圆环不可见，请回到大世界",
        "雾区过大": "小地图雾区过大，可辨认的地形不足",
        "可用面积不足": "小地图可用区域不足，请检查是否有遮挡",
    }

    def __init__(self, progress):
        self.progress = progress
        self.hint = self.waiting
        self.previous = None
        self.matchable = False

    def update(self, tracker, searched, vote):
        try:
            if not tracker.matchable:
                self.hint = self.blocked.get(tracker.loss_reason, self.waiting)
            elif searched:
                self.searched(vote)
            elif not self.matchable:
                self.hint = self.waiting
            self.matchable = tracker.matchable
        except Exception:
            # 诊断信息残缺时不影响原定位，也不沿用上一张画面的提示。
            self.hint = self.waiting
            self.matchable = False

    def searched(self, vote):
        self.hint = self.waiting
        if (not isinstance(vote, locator.Fix) or vote.pair_only or vote.provisional
                or not finite(vote.score, vote.margin)):
            return
        if not (-1.001 <= vote.score <= 1.001 and 0 <= vote.margin <= 2.002):
            return
        if vote.score < locator.GLOBAL_SCORE:
            self.hint = "小地图与底图匹配度偏低，请检查画面是否清晰"
        elif vote.margin < locator.GLOBAL_MARGIN:
            self.hint = "多处地形相似，暂时无法区分位置"

    def notify(self):
        if self.hint == self.previous:
            return
        self.previous = self.hint
        try:
            self.progress("正在定位 · " + self.hint)
        except Exception:
            # 界面可能正在退出。停止与否仍由原会话和任务状态决定。
            pass


class FrameLocator:
    def __init__(self, frames, matcher, recognize, *, stationary_menu=False):
        self.frames = frames
        self.tracker = locator.Tracker(matcher)
        self.recognize = recognize
        self.bounds = None
        self.template = load_template()
        self.scaled = {}
        self.marker = StationaryMarker() if stationary_menu is True else None
        self._notes = None

    def _locate(self, frame, stamp, started, *, warming):
        if self.bounds is None:
            circle, _ = calibrate_minimap(frame)
            require(circle is not None, "未确认小地图圆环")
            self.bounds = roi_bounds(*circle[:3])
        mini = crop_roi(frame, self.bounds)
        tracker = self.tracker
        position, _, _ = tracker.step(mini, started)
        searched, vote = False, None
        if (warming and (not position or tracker.provisional or position.provisional)
                and tracker.matchable and tracker.search_due(started)):
            # 临时锚仍可能逐帧返回局部峰。沿用全地图独立复搜，不能等弱锚自己消失。
            vote = tracker.matcher.global_search(mini, locator.SCALES, None, clean=tracker.prepared_clean)
            searched = True
            position = tracker.verify_search(vote, mini, started, started, None)
        confirmed = (position and position.region in PROJECTIONS and not tracker.provisional
                     and position.provisional is False and position == tracker.confirmed_fix
                     and tracker.confirmed_fix_time == started and locator.TRACK_SCORE <= position.score <= 1.001)
        if warming:
            if self._notes is not None:
                self._notes.update(tracker, searched, vote)
            if position and not tracker.provisional:
                require(position.region in PROJECTIONS, "本区无对应三维地形")
            return position.region if confirmed else None
        require(confirmed, "定位过弱、失锁或尚未确认")
        located = float(position.x), float(position.y)
        heading = estimate_heading(mini)
        require(coordinate(located), "定位或朝向无效")
        if self.marker is None:
            require(finite(heading) and 0 <= heading < 360., "定位或朝向无效")
        else:
            self.marker.check(mini, heading)
        captured = self.frames.wall()
        require(0 < captured-stamp <= .15, "同帧定位耗时过长")
        scale = PROJECTIONS[position.region][2]/8192
        fix = Capture(self.frames.generation, captured, stamp, position.region, located, scale, True, None)
        return fix, heading, mini

    def menu_frame(self):
        """只提供本次新画面的定位，供调用方在同一帧独立核对步行、特殊提示和菜单。"""
        frame, stamp, started, _ = self.frames.read()
        fix, _, _ = self._locate(frame, stamp, started, warming=False)
        return frame, started, fix

    def read(self, *, warming=False):
        frame, stamp, started, latency = self.frames.read()
        result = self._locate(frame, stamp, started, warming=warming)
        if warming:
            return result
        fix, heading, mini = result
        mounted, label = pose(frame, self.recognize)
        special = detect_location(mini, self.template, scaled_templates=self.scaled)[0]
        return Observation(replace(fix, mounted=mounted), heading, label, special, latency,
                           self.marker.digest if self.marker is not None else None)

    def acquire(self, timeout=24., *, progress=None):
        deadline = self.frames.clock()+timeout
        notes = self._notes = _SearchNotes(progress) if progress is not None else None
        try:
            while self.frames.clock() < deadline:
                region = self.read(warming=True)
                if region:
                    require(self.frames.clock() <= deadline, "未能独立定位")
                    self.frames.guard()
                    require(region in PROJECTIONS, "本区无对应三维地形")
                    return region
                if notes:
                    notes.notify()
                time.sleep(.12)
            raise Hold("未能独立定位" + (" · " + notes.hint if notes else ""))
        finally:
            self._notes = None


class Evidence:
    def __init__(self, terrain, changed, *, marker=None):
        self.stream = Stationary({terrain.region: terrain}, changed)
        self.mount = self.label = None
        self.votes = self.signals = 0
        self.max_latency = 0.
        self.marker = marker

    def add(self, observation, wall, now):
        fix = observation.fix
        if observation.heading is None:
            require(type(self.marker) is StationaryMarker and type(self.marker.digest) is bytes
                    and observation.stationary_marker == self.marker.digest
                    and fix.mounted is False and observation.label == "步行提示"
                    and observation.special is False, "现场证据无效")
        else:
            require(finite(observation.heading) and 0 <= observation.heading < 360.
                    and observation.stationary_marker is None and
                    (self.marker is None or self.marker.digest is None), "现场证据无效")
        require(finite(observation.latency)
                and 0 < observation.latency <= .15 and type(observation.special) is bool
                and (fix.mounted is None or type(fix.mounted) is bool), "现场证据无效")
        require(not self.stream.samples or fix.frame > self.stream.samples[-1][0].frame, "定位帧时间未前进")
        if fix.mounted is not None:
            require(self.mount is None or self.mount is fix.mounted, "观察期间骑乘变化")
            self.mount = fix.mounted
        if observation.label is not None:
            allowed = ("升降提示", "下降提示", "起飞提示", "仅退出骑乘") if fix.mounted else ("步行提示",)
            require(fix.mounted is not None and observation.label in allowed
                    and (self.label is None or self.label == observation.label),
                    "观察期间动作提示变化")
        ready = self.stream.add(replace(fix, mounted=None), wall, now)
        if observation.label is not None:
            self.label = observation.label
            self.votes += 1
        self.signals += int(observation.special)
        self.max_latency = max(self.max_latency, observation.latency)
        return ready and self.votes >= 8

    def finish(self, wall):
        require(self.votes >= 8, "动作栏有效帧不足")
        result = self.stream.finish(wall)
        result.update(label=self.label, votes=self.votes, signals=self.signals,
                      latency_ms=round(1000*self.max_latency), executable=False)
        return result


@dataclass(frozen=True, repr=False)
class FieldSnapshot:
    """只供本次核对后的离线几何使用，不是动作凭证。"""
    origin: tuple
    latest: Capture
    walking: bool
    air: nearby_patrol.NearbyReport | None


def observe(reader, terrain, prepared, catalog, *, timeout=12., sleep=time.sleep, field=False):
    frames = reader.frames
    marker = reader.marker if field else None
    if field:
        require(type(marker) is StationaryMarker, "缺少本次静止核对")
    evidence = Evidence(terrain, frames.changed, marker=marker)
    deadline = frames.clock()+timeout
    walking = True
    latest = None

    def sample():
        nonlocal walking, latest
        observation = reader.read()
        require(frames.clock() <= deadline, "现场核对超时")
        ready = evidence.add(observation, frames.wall(), frames.clock())
        latest = observation.fix
        walking = (walking and latest.mounted is False and observation.label == "步行提示"
                   and observation.special is False)
        return ready

    while not sample():
        sleep(.12)
    origin = evidence.stream.samples[0 if field else -1][0].xy
    last_checked = frames.clock()
    failure = None

    def interrupted():
        nonlocal last_checked, failure
        if failure is not None:
            raise failure
        if frames.clock()-last_checked >= .20:
            try:
                sample()
            except Hold as error:
                failure = error
                raise
            last_checked = frames.clock()
        return False

    report = None
    if not field or (marker.digest is None and not evidence.signals):
        report = nearby_patrol.diagnose(terrain, prepared, catalog, origin, interrupted)
    if failure is not None:
        raise failure
    sleep(.08)
    sample()
    frames.guard()
    require(frames.clock() <= deadline, "现场核对超时")
    require(all(dist(origin, sample.xy)*terrain.scale <= 1.5 for sample, _, _ in evidence.stream.samples),
            "试算期间锚点已变化")
    if field:
        require(all(dist(latest.xy, sample.xy)*terrain.scale <= 1.5 for sample, _, _ in evidence.stream.samples),
                "末帧定位与观察期间位置不一致")
    result = evidence.finish(frames.wall())
    if field:
        return result, FieldSnapshot(origin, latest, walking, None if result["signals"] else report)
    return result, report
