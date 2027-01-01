"""蓝原更好的地图（APbetterMap）入口。"""
import argparse
from collections import OrderedDict, deque
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import replace
import logging
import math
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from tempfile import TemporaryFile
from threading import Event, Lock, Thread, current_thread
from time import perf_counter, sleep, time as wall_time
from typing import NamedTuple

import cv2
import numpy as np

from bsm.assets import download_all, download_bundle, missing_assets
from bsm import capture as capture_api
from bsm.capture import Capture, configure_process
from bsm.calibrate import prior_circle, prior_distance
from bsm.config import load, setup_logging
from bsm.heading import estimate_heading, estimate_view
from bsm.kibo_catch import WinOcr
from bsm import special_kibo, kibo_screen
from bsm.automark import (AutoMarkMonitor, EXP_INTERVAL, FIX_MAX_AGE, TOAST_INTERVAL, classify_toasts,
                         exp_popup_region, has_exp_badge, has_pickup_text, pickup_region,
                         pickup_text_band, read_exp)
from bsm.overlay import intersects_roi
from bsm.mount import (MountMonitor, MountState, detect_flight_keycaps, detect_mobile_mount_state, detect_mount_state, mount_crop,
                       mount_from_bands, mount_text_bands, mount_text_region)
from bsm.poi import FILES, POIIndex
from bsm.locator import FOG_STATE, Matcher, SCALES, SEARCH_INTERVAL, WIDE_SCALES, Tracker, strong
from bsm.mapdata import ROOT, MapData, build_maps, read_image


SEARCH_TIMEOUT_MIN = 10
MOUNT_SAMPLE_INTERVAL = .25
SEARCH_TIMEOUT_MULTIPLIER = 5
SEARCH_TIMEOUT_GRACE = 15
WORKER_RETRY_JOIN = .1
POLL_EVENT_LIMIT = 64
MANUAL_REGION_TIMEOUT = 4.


class LiveEvents:
    """Replace telemetry in place in the stream, preserving the order of actions."""

    telemetry = frozenset({"frame", "roi", "assets_progress", "ocr_capability"})

    def __init__(self):
        self.pending = OrderedDict()
        self.lock = Lock()

    def put(self, event):
        with self.lock:
            coalesces = event[0] in self.telemetry or event == ("status", "正在校准小地图")
            key = event[0] if coalesces else object()
            self.pending[key] = event
            self.pending.move_to_end(key)

    def get_nowait(self):
        with self.lock:
            if not self.pending:
                raise Empty
            return self.pending.popitem(last=False)[1]

    def pending_fallbacks(self):
        # 重启只继承已到达的选区决定。队列可能超过一次 poll 的 64 条上限。
        with self.lock:
            return [payload for event, payload in self.pending.values() if event == "region_fallback"]


def map_error_message(error):
    return f"地图文件读取失败：{error}。请完整解压到可写的普通文件夹后重试"


def available_region(region, levels):
    return region if region is not None and region in levels else None


class TrackingSelection(NamedTuple):
    generation: int
    region: str | None
    route_only: bool = False


class ManualRegionProbe:
    """内置地图页的跨区试搜。外区票不进入手选区的跟踪、配对或弱定位。"""
    def __init__(self):
        self.owner = self.since = self.last = self.evidence = None
        self.active = False
        self.next_search = self.next_wide = 0.

    @staticmethod
    def home_pending(tracker):
        return bool(tracker.candidate or tracker.temporal or tracker.local_candidate or tracker.provisional)

    def sample(self, tracker, now, enabled):
        usable = (enabled and tracker.visible and tracker.matchable and not tracker.fogged
                  and not (tracker.anchor and not tracker.provisional))
        if not usable or tracker is not self.owner or not 0 < now - self.last <= 1.2:
            self.owner = tracker
            self.since = None
            self.active = False
            self.evidence = None
        self.last = now
        if usable:
            if self.since is None:
                self.since = now
            if not self.active and now - self.since >= MANUAL_REGION_TIMEOUT:
                self.active = True
                self.next_search = self.next_wide = now

    def verify(self, vote, frame, now, captured, elapsed):
        tracker = self.owner
        if (not self.active or self.home_pending(tracker) or captured < self.since or not strong(vote)
                or vote.region == tracker.region):
            self.evidence = None
            return None
        # 每票用新 Tracker 执行原有当前帧复核。前两票的坐标不对外发布。
        fresh = Tracker(tracker.matcher)
        fresh.prepared_frame, fresh.prepared_clean = tracker.prepared_frame, tracker.prepared_clean
        hit = fresh.verify_search(vote, frame, now, captured, None)
        if not hit or hit.region != vote.region:
            self.evidence = None
            return None
        if self.evidence is None:
            self.evidence = Tracker(tracker.matcher)
        self.evidence.last_search_s = elapsed
        if self.evidence.temporal_agreement(vote, captured, True):
            fresh.visible, fresh.matchable = True, True
            return fresh
        return None


class SearchExecutor:
    """Run one search at a time without joining stuck native code at process exit."""

    def __init__(self):
        self.thread = self.future = None
        self.closed = False

    def submit(self, search, *args):
        if self.closed or (self.future is not None and not self.future.done()):
            raise RuntimeError("全图搜索执行器不可用")
        future = self.future = Future()

        def run():
            if future.set_running_or_notify_cancel():
                try:
                    result = search(*args)
                except BaseException as error:
                    future.set_exception(error)
                else:
                    future.set_result(result)

        self.thread = Thread(target=run, daemon=True, name="全图搜索")
        self.thread.start()
        return future

    def shutdown(self, *, wait=True, cancel_futures=False):
        self.closed = True
        if self.future is not None and cancel_futures:
            self.future.cancel()
        if self.thread is not None and wait:
            self.thread.join()


class LockDiagnostics:
    """只在状态或全局结论变化时报告。冷却期内合并到最新状态。"""

    interval = 5.
    outcomes = {
        "timeout": "超时", "error": "异常", "epoch-reset": "画面变化丢弃",
        "stale-dropped": "过期丢弃", "verify-failed": "当前帧复核失败",
        "weak": "弱票或分差不足", "region-pending": "跨区待确认",
        "region-rejected": "跨区未通过", "region-confirmed": "跨区确认",
        "paired": "配对确认", "temporal": "时序确认", "accepted": "强峰确认",
    }
    details = {
        "primary": "首峰", "detail-rejected": "细节否决", "runner-up": "递补峰",
        "inner-pair": "内圈同位待配对", "rim-conflict": "内外圈相关矛盾",
        "no-peaks": "无峰", "scale-refined": "尺度精化", "cancelled": "已取消",
    }

    def __init__(self):
        self.state = self.owner = self.result = None
        self.first_loss = self.verification = None
        self.probe = self.verify_reason = None
        self.changed = False
        self.next_log = -math.inf

    @staticmethod
    def number(value):
        return f"{value:.3f}" if isinstance(value, (float, int, np.number)) else "无"

    def sample(self, now, state, tracker, result=None, *, pending=False, missing_route=False,
               capture=None, calibrating=False):
        previous, self.state = self.state, state
        reset = self.owner is not tracker
        self.owner = tracker
        if reset or state == "已定位" or not tracker.matchable:
            self.result = self.verification = None
        if reset or state == "已定位":
            self.first_loss = None
            self.probe = self.verify_reason = None
        if state == "已定位":
            self.changed = False
            return
        probe = getattr(tracker, "continuity_probe", None)
        if isinstance(probe, tuple) and len(probe) == 4:
            self.probe = probe
            self.changed = True
        if self.first_loss is None and tracker.loss_reason:
            # 短断后马上再掉锁，限频结束时可能已进入全局搜索，保留触发时的证据。
            self.first_loss = tracker.loss_reason, tracker.local_peak, tracker.check_peak
        if previous != state and (previous is not None or state != "搜索中"
                                  or missing_route or not tracker.matchable):
            self.changed = True
        # 不能沿用上次锁定前的全局票。新工作线程即使从未锁定也能报首个失败结论。
        if result is not None:
            key = (result["outcome"], result["detail"])
            if self.result is None or key != (self.result["outcome"], self.result["detail"]):
                self.changed = True
            self.result = result
            self.verification = tracker.check_peak if result["outcome"] == "verify-failed" else None
            self.verify_reason = getattr(tracker, "verify_reason", None)
        if not self.changed or now < self.next_log:
            return
        self.changed = False
        self.next_log = now + self.interval
        reason, peak, check = self.first_loss or (
            "跟踪器重置" if reset else "无可用锚点", tracker.local_peak, tracker.check_peak)
        if tracker.loss_reason and reason != tracker.loss_reason:
            reason += f"（当前{tracker.loss_reason}）"
        if missing_route:
            reason = "路线地图未加载"
        veto = "未执行" if peak is None else "是" if peak.rejected else "否"

        def review(hit):
            if hit is None:
                return "无"
            return (f"{self.number(hit.score)}/{self.number(hit.correlation)}"
                    + ("首峰否决" if hit.rejected else "首峰通过"))

        search = "等待结果" if pending else "未执行"
        if self.result:
            r = self.result
            conclusion = self.outcomes.get(r["outcome"], "未确认")
            if r["outcome"] == "weak" and r["score"] is None:
                conclusion = "无候选"
            search = (f"{conclusion}/"
                      f"{self.details.get(r['detail'], '无复核结果')} "
                      f"区域={r['region'] or '自动'} 分数={self.number(r['score'])} "
                      f"分差={self.number(r['margin'])} 耗时={r['elapsed_ms']:.0f}毫秒")
            if r["outcome"] == "verify-failed":
                search += f" 当前帧复核峰/相关={review(self.verification)}"
                search += f" 失败条件={self.verify_reason or '未知'}"
        if self.probe is not None:
            search += " 续接候选分数/分差/细节相关=" + "/".join(self.number(v) for v in self.probe[:3])
            search += f"（{self.probe[3]}）"
            self.probe = None
        circle = getattr(capture, "circle", None)
        source = getattr(capture, "circle_source", None)
        source = {"cache": "缓存", "manual": "手动", "prior": "先验圆", "band": "圆环",
                  "hough": "霍夫", "default": "默认框"}.get(source, "未知")
        radius = self.number(circle[2] if isinstance(circle, (list, tuple)) and len(circle) == 3 else None)
        status = "有圆" if radius != "无" else "无圆"
        if calibrating:
            status += "（本拍校准）"
        # ok-script 的文件处理器挂在 ok 上，根日志不会反向传给它。
        logging.getLogger("ok.apmap").info(
            "定位诊断 状态=%s 初始原因=%s 可见=%s 雾占比=%s 可用占比=%s "
            "局部峰=%s 细节相关=%s 跟踪否决=%s 复核峰/相关=%s 全局=%s 校准圆=%s 半径=%s 来源=%s",
            state, reason, "是" if tracker.visible else "否", self.number(tracker.fog_ratio),
            self.number(tracker.usable_ratio), self.number(peak.score if peak else None),
            self.number(peak.correlation if peak else None), veto, review(check), search, status, radius, source)


class _KiboSamples:
    """内置地图只用相邻的独立画面投票。恢复定位可重新处理本拍。"""

    def __init__(self):
        self.region = None
        self.previous = None

    def changed_region(self, region):
        if region is None:
            return False
        old, self.region = self.region, region
        if old is not None and old != region:
            self.previous = None
            return True
        return False

    def fresh(self, frame, located):
        current = located, frame.shape, frame.tobytes()
        if current == self.previous:
            return False
        self.previous = current
        return True


class _QuietLog:
    """空白从图标第一次缺席算起。两种日志各十秒最多一行，只记间隔和读数。
    不到两秒的是漏认了几拍，不写也不占名额；十秒里不止一段的攒着，一行里写最长的那段。中间丢过定位的照算，写明。"""
    SHORT = 2.
    IDLE = 3.           # 图标一直没出现过时，隔这么久看一眼就够：看一次要一个核心四五十毫秒，只为写日志不值得每秒看

    def __init__(self):
        self.next_gap = self.next_detail = 0.
        self.clear()

    def clear(self):
        self.gaps = []
        self._restart()

    def _restart(self):
        self.last_icon = self.missing = None
        self.looks = self.read = 0
        self.lost = False

    def unplaced(self):
        """丢了定位的那几拍：图标亮没亮说不准，这一段接着算，写的时候注明。"""
        self.lost = self.lost or self.missing is not None

    def sample(self, now, single, checked, measured):
        if not single:
            if self.missing is not None and now - self.missing >= self.SHORT:
                self.gaps.append((now - self.missing, self.looks, self.read, self.lost))
            if self.gaps and now >= self.next_gap:
                seconds, looks, read, lost = max(self.gaps)
                logging.getLogger("ok.apmap").info("图标没亮 %.2f 秒，看了 %d 次浮标，读出米数 %d 次%s%s", seconds, looks, read,
                                                    "，中间丢过定位" if lost else "", f"（攒了 {len(self.gaps)} 段，这是最长的）" if len(self.gaps) > 1 else "")
                self.gaps, self.next_gap = [], now + 10
            self._restart()
            self.last_icon = now
        elif self.last_icon is not None:
            if self.missing is None:
                self.missing = now
            self.looks += checked
            self.read += measured

    def detail(self, now, stats, spot):
        if now >= self.next_detail:
            count, first, last, moved = stats
            ago = "还没亮过" if self.last_icon is None else f"距上次亮 {now-self.last_icon:.2f} 秒"
            logging.getLogger("ok.apmap").info("画面标记 %d 眼，从 %d 米到 %d 米，人挪了 %.1f 米，%s，图标%s",
                                                count, first, last, moved, "会标" if spot else "不标", ago)
            self.next_detail = now + 10


class LiveWorker:
    def __init__(self, hz, region, *, capture_factory=None, include_pois=True):
        self.include_pois = include_pois
        self.capture_factory = capture_factory
        self.route_detail = None
        self.events = LiveEvents()
        self.selection = SimpleQueue()
        self.stop = Event()
        self.sweep_active = Event()
        self.mount_reset = Event()  # 界面「重新识别」：清掉骑乘识别的去抖状态
        self.auto_done_options = False, None
        self.special_kibo_enabled = True
        self.special_kibo_failed = False
        self.special_kibo_refresh = Event()
        self.asset_stop = Event()
        self.asset_thread = None
        self.asset_results = SimpleQueue()
        self.map_retry = Event()
        self.failed = Event()
        self.failed_thread = None
        self.calibration_reset = Event()
        self.minimap_shot = Event()          # 界面要一张游戏画面截图，用来手动框选小地图
        self.manual_minimap = SimpleQueue()  # (分辨率, (x, y, r) 或 None)
        self.resume_sampling = SimpleQueue()
        self.thread = None
        self.diagnostic_snapshot = None
        self.game_window = None
        self.region = region
        self.recovery_region = None  # 跑图冷启动时，仅在第一次全局搜索优先查落地区域
        self.tracking_selection = TrackingSelection(0, region)
        self.tracking_maps = None
        self.sampling_errors = {"自动标记": deque(), "刷奇波识别": deque()}
        self.sampling_logged = set()
        self.sampling_paused = set()
        self.map_error = None
        self.period = 1 / min(15, max(1, hz))

    def take_minimap_shot(self, capture):
        """游戏在前台时截一张完整客户区，交给界面手动框选小地图。"""
        if capture.client_key is None or not capture.foreground_now():
            return
        self.minimap_shot.clear()
        frame = capture.grab_client()
        size = capture.client_size()
        if frame is None or size is None:
            self.minimap_shot.set()  # 被悬浮窗挡住或刚切走：下一轮再试
            return
        self.events.put(("minimap_shot", (size, frame)))

    def drain(self):
        for _ in range(POLL_EVENT_LIMIT):
            try:
                yield self.events.get_nowait()
            except Empty:
                return

    def status(self, value):
        self.events.put(("status", value))

    def start(self):
        if self.stop.is_set() or (self.thread and self.thread.is_alive()):
            return False
        self._start_worker()
        return True

    def _start_worker(self, previous=None):
        def run():
            if previous is not None:
                previous.join()
            if not self.stop.is_set():
                self.run()

        self.failed.clear()
        self.failed_thread = None
        self.thread = Thread(target=run, daemon=True, name="地图定位")
        self.thread.start()

    def retry(self):
        if self.stop.is_set():
            return False
        if self.failed.is_set():
            previous = self.thread
            if previous and previous.is_alive():
                previous.join(timeout=WORKER_RETRY_JOIN)
                if previous.is_alive() and previous is self.failed_thread:
                    self._start_worker(previous)
                    return True
            return self.start()
        if self.start():
            return True
        self.map_retry.set()
        return True

    def report_worker_failed(self):
        self.failed_thread = current_thread()
        self.failed.set()
        self.events.put(("worker_failed", "运行错误，请查看日志"))

    def start_asset_download(self):
        if self.stop.is_set() or (self.asset_thread and self.asset_thread.is_alive()):
            return False
        self.asset_stop = Event()
        self.asset_thread = Thread(target=self.download_assets, args=(self.asset_stop,),
                                   daemon=True, name="素材下载")
        self.asset_thread.start()
        return True

    def cancel_asset_download(self):
        self.asset_stop.set()

    def download_assets(self, stop_event):
        report = lambda *progress: self.events.put(("assets_progress", progress))  # noqa: E731
        failures = []
        try:
            try:
                # 首选本项目 GitHub 发布页的素材包：一次下载，不给原站逐张抓取增加负担。
                download_bundle(report, stop_event)
            except Exception:  # noqa: BLE001 — 素材包不可用时再回退到原站
                if stop_event.is_set():
                    raise
                logging.warning("GitHub 素材包不可用，改从原站下载", exc_info=True)
            if not stop_event.is_set():
                download_all(report, stop_event, report_failures=failures.append)
        except Exception:
            logging.exception("地图素材下载失败")
            self.asset_results.put("下载失败，请检查网络和文件夹写入权限")
        else:
            if failures:
                self.asset_results.put(f"{failures[0]} 个素材下载失败，可重试")
            else:
                self.asset_results.put("已取消下载" if stop_event.is_set() else None)

    def assets_finished(self):
        if self.asset_thread is None or self.asset_thread.is_alive():
            return False, None
        try:
            return True, self.asset_results.get_nowait()
        except Empty:
            return False, None

    def publish_pois(self, regions):
        if not self.include_pois:
            return
        points = {}
        for region in regions:
            if not (ROOT / "maps" / "poi" / FILES[region]).is_file():
                continue
            try:
                points[region] = POIIndex.load(region)
            except (OSError, ValueError, KeyError):
                logging.exception("区域 %s 的点位载入失败", region)
        self.events.put(("pois", points))

    def load_maps(self):
        """逐个区域准备地图：先上次所在的区域，准备好一个就立刻显示，不必等三张都好。"""
        from bsm.mapdata import REGIONS, cache_paths
        first = self.region or getattr(self, "prefer", None)
        order = sorted(REGIONS, key=lambda region: region != first)
        cache = ROOT / "maps" / "cache"
        maps, points = {}, {}
        errors = []
        for i, region in enumerate(order, 1):
            name = REGIONS[region]
            try:
                cold = not all(path.is_file() for path in cache_paths(cache, region, 2))
                self.events.put(("loading", f"正在生成地图缓存 {i}/{len(order)}：{name}" if cold
                                 else f"正在读取地图 {i}/{len(order)}：{name}"))
                for available in build_maps(regions=[region]):
                    maps[available] = MapData(available)
            except (OSError, cv2.error) as error:
                logging.exception("区域 %s 的地图载入失败", region)
                errors.append(f"{name}：{error}")
                continue
            if region not in maps:
                continue
            self.events.put(("maps", dict(maps)))
            if self.include_pois and (ROOT / "maps" / "poi" / FILES[region]).is_file():
                try:
                    points[region] = POIIndex.load(region)
                except (OSError, ValueError, KeyError):
                    logging.exception("区域 %s 的点位载入失败", region)
                self.events.put(("pois", dict(points)))
        self.map_error = map_error_message(errors[0]) if errors else None
        self.events.put(("loading", self.map_error))
        if self.map_error:
            self.status(self.map_error)
        return maps

    def report_missing_assets(self):
        if not self.include_pois:
            return      # 嵌在别的软件里时没人看这个结果，而它要把两千张底图全解一遍：好电脑四秒，慢电脑十几秒
        summary = missing_assets()
        if any(tile["missing"] for tile in summary["tiles"].values()) or summary["poi"]["missing"]:
            self.events.put(("assets_missing", summary))

    def reload_requested(self):
        finished, message = self.assets_finished()
        if finished:
            self.map_retry.clear()
            return self.refresh_assets(message)
        if self.map_retry.is_set():
            self.map_retry.clear()
            self.special_kibo_refresh.set()
            maps = self.load_maps()
            self.report_missing_assets()
            if not maps and self.map_error is None:
                self.events.put(("loading", "地图文件读取失败：未找到地图瓦片"))
            return maps
        return None

    def refresh_assets(self, message=None):
        self.special_kibo_refresh.set()
        maps = self.load_maps()
        self.events.put(("assets_ready", message or (self.map_error if not maps else None)))
        self.report_missing_assets()
        if not maps and self.map_error is None:
            self.events.put(("loading", "地图文件读取失败：未找到地图瓦片"))
        return maps

    def run(self):
        try:
            # Cache building already discovers usable regions independently,
            # including native maps and regions with partial tile coverage.
            began = perf_counter()
            maps = self.load_maps()
            if self.stop.is_set():
                return
            self.report_missing_assets()
            logging.getLogger("ok.apmap").info("地图读好了，用了 %.1f 秒", perf_counter() - began)
            if not maps and self.map_error is None:
                self.events.put(("loading", "地图文件读取失败：未找到地图瓦片"))
            while not maps and not self.stop.wait(.1):
                maps = self.reload_requested() or {}
            if self.stop.is_set() or not maps:
                return
            self.tracking_maps = maps
            failures = deque()
            while not self.stop.is_set():
                try:
                    matcher = Matcher(self.tracking_maps, cancelled=self.stop.is_set)
                    capture = (self.capture_factory or Capture)()
                    try:
                        self.track(capture, matcher)
                    finally:
                        capture.close()
                    return
                except Exception:
                    logging.exception("地图工作线程错误")
                    if self.stop.is_set():
                        return
                    if self.count_recent_failure(failures) > 5:
                        self.report_worker_failed()
                        return
                    self.status("定位出错，正在重启定位…")
                    if self.stop.wait(1):
                        return
        except Exception:
            logging.exception("地图工作线程错误")
            self.report_worker_failed()

    @staticmethod
    def count_recent_failure(failures):
        now = perf_counter()
        while failures and now - failures[0] > 60:
            failures.popleft()
        failures.append(now)
        return len(failures)

    def sample_optional(self, feature, sample, *args):
        if feature in self.sampling_paused:
            return
        try:
            sample(*args)
        except Exception as error:
            key = feature, type(error)
            if key not in self.sampling_logged:
                self.sampling_logged.add(key)
                logging.exception("%s出错", feature)
            if self.count_recent_failure(self.sampling_errors[feature]) >= 3:
                self.sampling_paused.add(feature)
                suffix = "（详见日志）" if feature == "自动标记" else ""
                self.events.put(("sampling_paused", f"{feature}出错，已暂停{suffix}"))

    def track(self, capture, matcher, executor=None):
        with ExitStack() as shutdown:
            def replace_executor():
                shutdown.close()
                replacement = SearchExecutor()
                shutdown.callback(replacement.shutdown, wait=False, cancel_futures=True)
                return replacement

            if executor is None:
                executor = replace_executor()
            else:
                shutdown.callback(executor.shutdown, wait=False, cancel_futures=True)
            self._track(capture, matcher, executor, replace_executor)

    def request_landing_prior(self, generation, region, x, y):
        # 换代与先验同一条消息，避免先验被前一个航段取走。
        self.selection.put((generation, region, True, (x, y, perf_counter())))

    def _track(self, capture, matcher, executor, replace_executor):
        generation, region, route_only = self.tracking_selection
        probe = ManualRegionProbe()
        tracker = None
        epoch = 0
        outcomes = deque(maxlen=20)
        diagnostics = LockDiagnostics()
        next_wide = 0
        scope = None
        last_frame = None
        last_frame_at = None
        diagnostic_transitions = deque(maxlen=32)
        diagnostic_sample = None
        kibo_sample = None
        diagnostic_key = object()
        client_metadata = {}
        missing_selection = None
        pending = None
        retiring_searches = []
        search_durations = deque(maxlen=5)
        last_time = None
        previous_state = None
        previous_window = (None, None, None)
        sweep = SweepSampler(capture, self.events)
        sweep.reset_request = self.mount_reset
        kibo_monitor = special_kibo.SpecialKiboMonitor()
        kibo_samples = _KiboSamples()
        alert_search_until = -1.
        alert_shortcuts = 0
        # 只有内置地图持久化标点，独立地图仍使用原有提醒流程。
        tracks = special_kibo.IconTracks() if not self.include_pois else None
        kibo_template = None
        kibo_scaled = {}
        next_screen_probe = 0
        next_quiet_look = 0.
        screen_broken = False
        quiet_log = _QuietLog()
        held = 0
        reacquire_until = -1.
        next_kibo_sample = 0
        kibo_enabled = None
        capture_health = capture_api.CaptureHealth()
        while not self.stop.is_set():
            last_result = outcomes[-1] if outcomes else None
            refreshed = self.reload_requested()
            if refreshed:
                self.tracking_maps = refreshed
                matcher = Matcher(refreshed, cancelled=self.stop.is_set)
                tracker = None
                epoch += 1
            landing = None
            try:
                while True:
                    request = self.selection.get_nowait()
                    self.tracking_selection = TrackingSelection(*request[:3])
                    landing = request[3] if len(request) == 4 else None
                    generation, region, route_only = self.tracking_selection
                    kibo_monitor.reset()
                    quiet_log.clear()
                    kibo_samples = _KiboSamples()
                    alert_search_until = -1.
                    alert_shortcuts = 0
                    reacquire_until = -1.
                    if tracks:
                        tracks.reset()
                    tracker = None
                    epoch += 1
            except Empty:
                pass
            start = perf_counter()
            effective = available_region(region, matcher.levels)
            if region is not None and effective is None and missing_selection != generation:
                self.events.put(("region_unavailable", (generation, region)))
                missing_selection = generation
            missing_route = route_only and effective is None
            manual = not self.include_pois and not route_only and effective is not None
            if route_only:
                effective = region
            if tracker is None:
                tracker = Tracker(matcher, effective)
                if landing and route_only and not missing_route and not self.include_pois:
                    if tracker.set_landing_prior(*landing):
                        logging.getLogger("ok.apmap").info("先验重定位已启用，限本次落地 8 秒")
            if pending and not pending[0].done():
                future, request_epoch, sample_time, result_scope, probing = pending
                age = start - sample_time
                typical = sorted(search_durations)[len(search_durations) // 2] if search_durations else 0
                if age > max(SEARCH_TIMEOUT_MIN, SEARCH_TIMEOUT_MULTIPLIER * typical):
                    logging.warning("全图搜索超时（%.1f 秒），等待后重试", age)
                    outcomes.append(search_outcome(None, age * 1000, result_scope, "timeout"))
                    retiring_searches.append((future, start + SEARCH_TIMEOUT_GRACE))
                    executor = replace_executor()
                    pending = None
                    if request_epoch == epoch and tracker.matchable:
                        if probing:
                            probe.evidence = None
                        else:
                            tracker.finish_search(None, sample_time, result_scope, completed=start)
            while not self.resume_sampling.empty():
                feature = self.resume_sampling.get_nowait()
                self.sampling_paused.discard(feature)
                self.sampling_errors[feature].clear()
                self.sampling_logged = {key for key in self.sampling_logged if key[0] != feature}
                if feature == "刷奇波识别":
                    sweep.context = None
                else:
                    sweep.auto_context = None
            if self.calibration_reset.is_set():
                self.calibration_reset.clear()
                try:
                    message = ("已重置小地图校准" if capture.reset_calibration(start)
                               else "未找到游戏，无法重置小地图校准")
                except OSError as error:
                    message = f"重置小地图校准失败：{error}"
                else:
                    tracker = Tracker(matcher, effective)
                    epoch += 1
                    last_frame = None
                self.events.put(("tracking_notice", message))
            while not self.manual_minimap.empty():
                size, circle = self.manual_minimap.get_nowait()
                try:
                    capture.set_manual(size, circle, start)
                except (OSError, ValueError) as error:
                    message = f"保存小地图位置失败：{error}"
                else:
                    message = "已使用手动选择的小地图位置" if circle else "已恢复自动识别小地图"
                    tracker = Tracker(matcher, effective)
                    epoch += 1
                    last_frame = None
                self.events.put(("tracking_notice", message))
            if self.minimap_shot.is_set():
                self.take_minimap_shot(capture)
            calibrating = False

            def show_calibration():
                nonlocal calibrating
                calibrating = True
                self.status("正在校准小地图")

            previous_key = capture.client_key
            auto_options = self.auto_done_options
            if isinstance(capture, Capture):
                capture.overlay_rect = auto_options[1]
            game_window = self.game_window
            if capture.preferred_window is not game_window:
                capture.preferred_window = game_window
                capture.next_find = start
            try:
                previous_circle = capture.circle
                captured_at = wall_time()
                frame, capture_state = capture.grab(
                    start, show_calibration,
                    defer_recovery=tracker.matchable and bool(pending or tracker.candidate))
            except Exception:
                if previous_state != "抓屏失败":
                    logging.exception("抓屏失败")
                frame, capture_state = None, "抓屏失败"
            snapshot = capture.window_snapshot
            foreground = capture.is_foreground and capture_state != "抓屏失败"
            capture_hint = capture_health.update(
                start, frame, capture_state, getattr(capture, "fullscreen", False) is True,
                capture.is_foreground is True, snapshot[0],
                dark_client=getattr(capture, "dark_client", False) is True)
            if capture.circle != previous_circle or capture.client_key != previous_key:
                reacquire_until = -1.
                kibo_monitor.interrupt()
                if tracks:
                    tracks.reset()
                tracker = Tracker(matcher, effective)
                epoch += 1
                last_frame = None
            if snapshot[0] != previous_window[0] or capture.client_key != previous_key:
                quiet_log.clear()
                kibo_monitor.reset()
                kibo_samples = _KiboSamples()
                alert_search_until = -1.
                alert_shortcuts = 0
                if tracks:
                    tracks.reset()
                next_kibo_sample = 0
                kibo_sample = None
            if snapshot != previous_window:
                previous_window = snapshot
                self.events.put(("roi", snapshot))
            if kibo_enabled != self.special_kibo_enabled or self.special_kibo_refresh.is_set():
                self.special_kibo_refresh.clear()
                reacquire_until = -1.
                kibo_enabled = self.special_kibo_enabled
                self.special_kibo_failed = False
                kibo_template = None
                kibo_scaled.clear()
                quiet_log.clear()
                kibo_monitor.reset()
                kibo_samples = _KiboSamples()
                alert_search_until = -1.
                alert_shortcuts = 0
                if tracks:
                    tracks.reset()
                next_kibo_sample = 0
                kibo_sample = None
            was_visible = tracker.visible
            was_matchable = tracker.matchable
            fix, state, _ = tracker.step(frame, start, pending_global=pending is not None and pending[1] == epoch)
            self.route_detail = ((generation, tracker.recent_detail)
                                 if route_only and not capture_state and tracker.matchable else None)
            if isinstance(capture, Capture) and not capture_state and state != "已定位":
                capture.check_crop(frame, start, tracker.matchable)
            probe.sample(tracker, start, manual and not capture_state and not calibrating)
            if not tracker.visible:
                reacquire_until = -1.
                kibo_monitor.interrupt()
                if tracks:
                    tracks.reset()
            if (tracker.visible != was_visible or tracker.matchable != was_matchable
                    or (pending and fix and not tracker.provisional)):
                epoch += 1
            if pending and pending[0].done():
                future, request_epoch, sample_time, result_scope, probing = pending
                try:
                    vote, elapsed, *detail = future.result()
                    seconds = elapsed / 1000
                    search_durations.append(seconds)
                    logging.debug("全图搜索 %.1f 毫秒", elapsed)
                    if request_epoch != epoch or not tracker.matchable:
                        outcome = "epoch-reset"
                    elif probing:
                        # 探测单独验票、计时。包括空票、弱票和本区第一名都不提交给本区 Tracker。
                        if start - sample_time > min(10, max(5, 2 * SEARCH_INTERVAL + 2 * seconds)):
                            probe.evidence = None
                            outcome = "stale-dropped"
                        else:
                            confirmed = probe.verify(vote, frame, start, sample_time, seconds)
                            outcome = "region-pending" if probe.evidence else "region-rejected"
                            if confirmed:
                                self.events.put(("region_fallback", (generation, region)))
                                self.tracking_selection = TrackingSelection(generation, None)
                                region = self.region = None
                                tracker = confirmed
                                kibo_monitor.reset()
                                kibo_samples = _KiboSamples()
                                alert_search_until = -1.
                                alert_shortcuts = 0
                                reacquire_until = -1.
                                if tracks:
                                    tracks.reset()
                                fix, state, outcome = tracker.confirmed_fix, "已定位", "region-confirmed"
                                epoch += 1
                    else:
                        tracker.last_search_s = seconds
                        if start - sample_time > tracker.freshness:
                            tracker.finish_search(None, sample_time, result_scope, completed=start)
                            outcome = "stale-dropped"
                        else:
                            verified = tracker.verify_search(vote, frame, start, sample_time, result_scope)
                            outcome = tracker.search_outcome
                            if verified:
                                fix = verified
                                state = "已定位"
                    outcomes.append(search_outcome(vote, elapsed, result_scope, outcome,
                                                   detail[0] if detail else None))
                except Exception:
                    logging.exception("全图搜索失败")
                    outcomes.append(search_outcome(None, (start-sample_time)*1000, result_scope, "error"))
                    if request_epoch == epoch and tracker.matchable:
                        if probing:
                            probe.evidence = None
                        else:
                            tracker.finish_search(None, sample_time, result_scope, completed=start)
                pending = None
            if fix and fix.provisional and tracker.anchor is None:
                # 同拍异步票已撤销临时锚，不能把撤销前的结果发出去。
                fix, state = None, "搜索中"
            if route_only and fix:
                if state == "临时定位" or tracker.landing_until is not None:
                    # 同拍全局否决后不能把 step 返回的旧先验再发给服务。
                    fix = None
                    state = "临时定位" if tracker.landing_until is not None else "搜索中"
                elif tracker.provisional:
                    fix = replace(fix, provisional=True)
            state = capture_state or state
            # 先验完本拍的异步票再判定坐标。失锁时只记短期重采期限，绝不缓存图标位置。
            located = (fix is not None and state == "已定位" and not tracker.provisional
                       and not fix.provisional and not calibrating and tracker.landing_until is None)
            held, was_held = getattr(kibo_screen, "held", 0), held
            if tracks and (not located or bool(held) != bool(was_held)):
                # 丢定位、开打、打完，即使只在两次采样之间断了一拍，也不能跨过去凑三眼。
                tracks.looks.clear()
                if not located:
                    quiet_log.unplaced()
            if tracks and located and kibo_samples.changed_region(fix.region):
                quiet_log.clear()
                # 自动定位可能不换代就换区。新图不继承上一区的提醒票、冷却或反馈。
                kibo_monitor.reset()
                tracks.reset()
                kibo_sample = None
                next_kibo_sample = 0
                reacquire_until = -1.
                alert_search_until = -1.
                alert_shortcuts = 0
                self.events.put(("special_kibo_region", generation))
            sample_due = (kibo_enabled and not self.special_kibo_failed and tracker.visible
                          and getattr(frame, "ndim", 0) == 3
                          and (start >= next_kibo_sample or (located and start <= reacquire_until)))
            if sample_due:
                next_kibo_sample = start + special_kibo.DETECT_INTERVAL
            if sample_due and tracks and not kibo_samples.fresh(frame, located):
                # 静帧不增加命中或延长提醒冷却，仍保留恢复首拍的提前采样机会。
                if not located and reacquire_until >= 0:
                    reacquire_until = next_kibo_sample
                sample_due = False
            if located or not tracker.visible or capture_state or calibrating:
                alert_search_until = -1.
            if sample_due:
                reacquire_until = -1.
                try:
                    if kibo_template is None:
                        kibo_template = special_kibo.load_template()
                    ready = ()
                    edges = []
                    quiet = ""
                    screen_alert = False
                    if located:
                        extra = [] if tracks else None
                        sightings = []
                        hit, score, icon = special_kibo.detect_location(
                            frame, kibo_template, scaled_templates=kibo_scaled, extra=extra, circle=special_kibo.ring(frame))
                        single = not hit
                        candidate = icon if hit else kibo_screen.rim_candidate(frame, kibo_template)
                        icons = [] if candidate is None else [(score, candidate), *(extra or ())]
                        readings = []
                        if tracks and not screen_broken:
                            quiet = getattr(kibo_screen, "mode", "")
                        checked = measured = False
                        if icons and quiet in ("log", "hint"):
                            next_quiet_look = min(next_quiet_look, start + 1.)       # 出现过了，灭了以后照旧每秒看
                        if icons and start >= next_screen_probe:
                            next_screen_probe = start + .5
                            try:
                                readings = kibo_screen.markers(capture.grab_client(), kibo_template, sweep.ocr.recognize, capture.circle)
                            except (ValueError, OSError, cv2.error):
                                pass
                            checked = True
                        elif not icons and quiet and start >= next_quiet_look:
                            try:
                                before = perf_counter()
                                readings = kibo_screen.markers(capture.grab_client(), kibo_template, sweep.ocr.recognize, capture.circle)
                                cost = perf_counter() - before
                                checked = True
                                measured = any(r[1] is not None and getattr(r, "inside", True) for r in readings)
                                rare = quiet in ("log", "hint") and not readings and quiet_log.last_icon is None
                                next_quiet_look = start + max(.5 if measured else quiet_log.IDLE if rare else 1., cost * 12)
                            except Exception:
                                logging.getLogger("ok.apmap").error("画面标记读取出错，暂停单独看浮标")
                                screen_broken, quiet, readings = True, "", []
                        minis = []
                        for _, spot in icons:
                            x, y, edge = special_kibo.icon_to_map(fix.x, fix.y, fix.scale, spot, frame.shape[0])
                            minis.append((x, y, single or edge or kibo_screen.clamped(frame, spot)))
                        heading = estimate_heading(frame) if icons or readings else None
                        # 每个图标各配各的米数。画面上看得到米数、只有一个颜色像的又配不上，它连方向都不算。
                        results = [kibo_screen.estimate(fix, mini, heading, reading, single_channel=single)
                                   for mini, reading in zip(minis, kibo_screen.pair(fix, minis, heading, readings))]
                        ways = [i for i, mini in enumerate(minis) if mini[2] and not (
                            single and results[i] is None and any(metres is not None for _, metres in readings))]
                        angles = [math.atan2(minis[i][0]-fix.x, fix.y-minis[i][1]) for i in ways]
                        steady = {i: angle for i, angle, stable in
                                  zip(ways, angles, kibo_monitor.stable_edges(fix.region, angles)) if stable}
                        for i, result in enumerate(results):
                            if result is None or minis[i][2] and i not in steady:
                                continue
                            x, y, edge, source, radius = result
                            ray = (fix.x, fix.y, steady[i]) if edge else None
                            (edges if edge else sightings).append(
                                (fix.region, x, y, edge, icons[i][0], source, radius, ray))
                        if tracks:
                            ready = tracks.confirmed(sightings, frame, start, kibo_screen.METERS_PER_PIXEL[fix.region])
                            hit = bool(ready or edges)
                        else:
                            hit = bool(sightings or edges)
                            for observation in sightings + edges:
                                self.events.put(("special_kibo_seen", observation))
                    else:
                        kibo_monitor.last_rays = []
                        hit, score = special_kibo.detect_score(frame, kibo_template, scaled_templates=kibo_scaled, circle=special_kibo.ring(frame))
                        if tracks:
                            tracks.reset()
                            if hit:
                                reacquire_until = start + special_kibo.DETECT_INTERVAL
                    # 没有坐标时保留原来的两次命中提醒，不能借用轨迹确认或写入标点。
                    alerted = kibo_monitor.update(hit, start, confirmed=bool(ready))
                    if quiet:
                        try:
                            if single and icons and checked:
                                measured = any(r[1] is not None and getattr(r, "inside", True) for r in readings)
                            quiet_log.sample(start, single, checked, measured)
                            if readings:
                                heard, spot = tracks.on_screen(fix, estimate_view(frame), readings, start, kibo_screen.METERS_PER_PIXEL[fix.region], still=quiet == "on")
                                near = min((r[1] for r in readings if r[1] is not None and getattr(r, "inside", True)), default=None)
                                if near is not None:
                                    kibo_screen.floating = start, fix.region, near, spot or tracks.rough
                                if heard and single and not edges and not sightings:         # 图标亮着的照老办法，浮标只帮着凑眼数
                                    quiet_log.detail(start, tracks.screen_stats, spot)
                                    if quiet == "on" and spot is not None:
                                        # 连续看着同一个浮标，满一分钟也不能抢走下一只图标的提醒。
                                        if not alerted and start > tracks.screen_until:
                                            screen_alert = alerted = kibo_monitor.once(start)
                                        if alerted or start <= tracks.screen_until:          # 被冷却挡下的不算报过：冷却一到还看得见，就要响
                                            tracks.screen_until = start + special_kibo.SCREEN_S
                                    if quiet in ("on", "hint") and spot is not None:
                                        edges.append((fix.region, *spot[:2], True, score, kibo_screen.SCREEN_SEEN if quiet == "on" else kibo_screen.SCREEN_ONLY, spot[2], None))
                        except Exception:
                            logging.getLogger("ok.apmap").error("画面标记判断出错，暂停单独看浮标")
                            screen_broken = True
                    kibo_sample = start, bool(hit), round(float(score), 3), alerted
                    if tracks and not located and hit and not capture_state and not calibrating:
                        if alerted:
                            alert_search_until = start + 4.
                            alert_shortcuts = 0
                        # 只缩短失败退避，不启动额外线程、不改变搜索区域及确认门槛。
                        if (start <= alert_search_until and alert_shortcuts < 2
                                and tracker.matchable and pending is None and not retiring_searches
                                and not tracker.provisional and not tracker.candidate and not tracker.temporal
                                and not missing_route and tracker.landing_until is None
                                and not probe.evidence and tracker.global_interval > 2 * SEARCH_INTERVAL
                                and tracker.next_global > start + SEARCH_INTERVAL):
                            tracker.next_global = start + SEARCH_INTERVAL
                            alert_shortcuts += 1
                    if screen_alert:
                        logging.getLogger("ok.apmap").info("特殊奇波提醒：画面标记")
                    elif alerted:
                        logging.info("特殊奇波提醒 分数 %.2f", score)
                    if tracks:
                        # 一次性传给内置地图，避免旧观测借给无坐标提醒，换区时整批丢弃。
                        if alerted or ready or edges:
                            self.events.put(("special_kibo_batch", (generation, start, tuple(edges),
                                                                     tuple(ready), alerted)))
                    elif alerted:
                        self.events.put(("special_kibo", start))
                except Exception:
                    self.special_kibo_failed = True
                    logging.exception("特殊奇波提醒出错")
            if state == FOG_STATE:
                # A visible fogged minimap is evidence that the crop is still valid.
                capture.last_good = start
            detail_tracking = tracker.detail_recovery is not None and state == "已定位"
            # 细节保持和临时续接都不写校准缓存，只有后者排除覆盖。
            capture.report("跟踪中(弱)" if detail_tracking else state, start)
            retiring_searches = [(future, deadline) for future, deadline in retiring_searches
                                 if future.running()]
            # After the grace period one replacement may overlap a stuck search.
            can_search = (not retiring_searches or
                          (len(retiring_searches) == 1 and start >= retiring_searches[0][1]))
            idle = (tracker.matchable and (not fix or tracker.provisional)
                    and pending is None and can_search and not missing_route)
            home_due = idle and tracker.search_due(start)
            home_pending = probe.active and probe.home_pending(tracker)
            if home_pending:
                probe.evidence = None
            probe_due = (idle and not home_due and not home_pending
                         and probe.active and start >= probe.next_search)
            if home_due or probe_due:
                scales = SCALES
                if probe_due:
                    scope = None
                    probe.next_search = start + SEARCH_INTERVAL
                    if start - capture.last_good >= 10 and start >= probe.next_wide and not probe.evidence:
                        probe.next_wide = start + 9
                        scales = WIDE_SCALES
                else:
                    scope = tracker.search_region
                    recovery_probe = self.recovery_region in matcher.levels and scope in (None, self.recovery_region)
                    if recovery_probe and scope is None:
                        scope = self.recovery_region
                    self.recovery_region = None
                    wide = ((tracker.provisional or start - capture.last_good >= 10)
                            and start >= next_wide and not (tracker.candidate or tracker.temporal))
                    if wide or recovery_probe:
                        next_wide = start + 9
                        scales = WIDE_SCALES
                    elif tracker.candidate and tracker.candidate[0].scale not in SCALES:
                        scales = (*SCALES, tracker.candidate[0].scale)
                future = executor.submit(search_with_reason, matcher, frame, scope, scales,
                                         tracker.prepared_clean)
                pending = future, epoch, start, scope, probe_due
            if frame is not None and capture.is_foreground:
                last_frame = frame
                last_frame_at = start
            if capture.client_key != diagnostic_key:
                diagnostic_key = capture.client_key
                client = diagnostic_key[1:3] if diagnostic_key else None
                client_metadata = {"client_size": client, "window_dpi": capture.window_dpi(),
                                   "monitor": diagnostic_key[3] if diagnostic_key and len(diagnostic_key) > 3 else None,
                                   "prior": prior_circle(*client) if client else None}
            prior = client_metadata["prior"]
            window_metadata = getattr(game_window, "diagnostics", None)
            metadata = {**client_metadata, **(window_metadata if isinstance(window_metadata, dict) else {}),
                 "game_not_found": capture_state == "未找到游戏",
                 "dpi_awareness_result": capture_api.DPI_AWARENESS_RESULT,
                 "circle": capture.circle, "circle_source": capture.circle_source,
                 "capture_hint": capture_hint,
                 "prior_distance": prior_distance(capture.circle, prior) if capture.circle and prior else None,
                 "region_choice": region or "auto", "searched_scope": scope or "auto",
                 "loaded_regions": list(matcher.levels), "search_outcomes": tuple(outcomes)}
            located = frame is not None and fix is not None and state == "已定位"
            heading = estimate_heading(frame) if located else None
            self.look = (captured_at, estimate_view(frame)) if located else None      # 镜头朝哪边，连同是哪一刻的画面
            recordable = located and not (detail_tracking and tracker.provisional)
            elapsed = (perf_counter()-start)*1000
            fps = 1/(start-last_time) if last_time is not None else 0
            last_time = start
            if state != previous_state:
                logging.info("%s", state)
                previous_state = state
            # grab 已完成，能匹配的裁剪应显示实际搜索/定位状态。
            display_state = ("正在校准小地图" if calibrating and not tracker.matchable
                             and capture_state != "抓屏失败" else state)
            result = outcomes[-1] if outcomes and outcomes[-1] is not last_result else None
            diagnostics.sample(start, display_state, tracker, result,
                               pending=pending is not None, missing_route=missing_route,
                               capture=capture, calibrating=calibrating)
            payload = (generation, fix, display_state, elapsed, fps, heading)
            if getattr(self, "include_frame_source", False):
                payload += (captured_at, not (recordable and foreground and frame is not None))
            self.events.put(("frame", payload))
            if foreground and isinstance(capture, Capture):
                foreground = capture.foreground_now()
            recording = self.sweep_active.is_set() and foreground
            if not recording or not recordable or capture.client_key != previous_key:
                sweep.break_coverage()
            if not foreground or capture.client_key != previous_key:
                sweep.reset(keep_mount=capture.client_key == previous_key)
                sweep.auto_context = None
            sweep.publish_ocr(recording or (foreground and auto_options[0]))
            if "刷奇波识别" not in self.sampling_paused:
                self.sample_optional("刷奇波识别", sweep.sample, start, snapshot,
                                     fix if recordable else None, generation, recording)
            self.sample_optional("自动标记", sweep.sample_auto, start, snapshot,
                                 fix if recordable else None, generation,
                                 auto_options if foreground else (False, auto_options[1]))
            image, visible = last_frame, tracker.visible
            health = (display_state, bool(foreground), bool(visible), bool(tracker.matchable),
                      capture.circle_source, capture_hint)
            if health != diagnostic_sample:
                diagnostic_sample = health
                diagnostic_transitions.append((start, health))
            metadata.update(
                capture_state=capture_state, tracker_state=display_state,
                capture_flags={"foreground": bool(foreground),
                               "fullscreen": getattr(capture, "fullscreen", False) is True,
                               "cloud": getattr(capture, "cloud", False) is True,
                               "dark": getattr(capture, "dark_client", False) is True,
                               "overlay_present": auto_options[1] is not None,
                               "overlay_over_minimap": bool(auto_options[1] and
                                   intersects_roi(auto_options[1], snapshot[2], margin=0))},
                frame_shape=list(image.shape) if getattr(image, "ndim", 0) == 3 else None,
                frame_age_ms=round((start - last_frame_at) * 1000) if image is not None else None,
                tracking={"matchable": bool(tracker.matchable), "located": located,
                          "detail_rejections": getattr(matcher, "detail_rejections", 0),
                          "detail_empty_searches": getattr(matcher, "detail_empty_searches", 0),
                          "tracking_detail_rejections": getattr(matcher, "tracking_detail_rejections", 0),
                          "detail_substitutions": getattr(matcher, "detail_substitutions", 0),
                          "search_pending": pending is not None, "fps": round(fps, 1),
                          "tick_ms": round(elapsed, 1), "target_hz": round(1 / self.period, 1)},
                recognition={"sweep_enabled": self.sweep_active.is_set(),
                             "auto_mark_enabled": bool(auto_options[0]),
                             "mount_detected": getattr(sweep.mount.state, "mounted", None) is True,
                             "ocr_unavailable": getattr(sweep.ocr, "unavailable", None) is True,
                             "special_kibo_enabled": bool(kibo_enabled),
                             "special_kibo_failed": self.special_kibo_failed,
                             "last_special_kibo_sample": None if kibo_sample is None else
                             {"age_ms": round((start - kibo_sample[0]) * 1000),
                              "hit": kibo_sample[1], "score": kibo_sample[2], "alerted": kibo_sample[3]},
                             "paused_features": sorted(self.sampling_paused)},
                recent_transitions=[
                    {"ago_ms": round((start - observed) * 1000),
                     **dict(zip(("state", "foreground", "visible", "matchable",
                                 "circle_source", "hint"), values))}
                    for observed, values in diagnostic_transitions],
            )
            self.diagnostic_snapshot = image, foreground, visible, metadata
            period = 1 if capture_state == "未找到游戏" else self.period
            self.stop.wait(max(0, period - (perf_counter()-start)))


class SweepSampler:
    """游戏前台时读取按键状态和结算/HUD 像素。"""

    def __init__(self, capture, events):
        self.capture, self.events = capture, events
        self.reset_request = None
        self.mount = MountMonitor()
        self.ocr = WinOcr()
        self.context = None
        self.auto_context = None
        self.coverage_generation = None
        self.ocr_notice = object()
        self.mount_reported = None
        self.reset()

    def break_coverage(self):
        if self.coverage_generation is not None:
            self.events.put(("sweep_break", self.coverage_generation))
            self.coverage_generation = None

    def publish_ocr(self, requested):
        if requested:
            self.ocr.initialize()
        notice = self.ocr.notice if requested else None
        if notice != self.ocr_notice:
            self.ocr_notice = notice
            self.events.put(("ocr_capability", notice))

    def sample_auto(self, now, snapshot, fix, generation, options):
        enabled, overlay_rect = options
        hwnd, client, _ = snapshot
        context = hwnd, client[2:] if client else None, generation, enabled
        if context != self.auto_context:
            self.auto_context = context
            self.auto = AutoMarkMonitor()
            self.auto_fix = self.auto_start_fix = None
            self.next_exp = self.next_pickup = 0
        if not enabled or not client or self.ocr.unavailable:
            return
        if fix is not None:
            self.auto_fix = now, fix
        fresh = self.auto_fix is not None and now - self.auto_fix[0] <= FIX_MAX_AGE
        if not fresh:
            self.auto.finish(now, next_episode=True)
            self.auto_start_fix = None
            if self.auto.pending_puzzle is None:
                return
        size = client[2:]
        if now >= self.next_exp:
            self.next_exp = now + EXP_INTERVAL
            exp = exp_popup_region(*size)
            exp_screen = exp[0] + client[0], exp[1] + client[1], *exp[2:]
            crop = (None if overlay_rect is not None and intersects_roi(overlay_rect, exp_screen, margin=0)
                    else self.capture.grab_client(region=exp))
            if crop is None:
                self.auto.pending_puzzle = None
            else:
                visible = has_exp_badge(crop) and read_exp(crop, self.ocr.recognize) is not None
                started = self.auto.observe(now, visible, self.auto_fix[0] if fresh else None)
                puzzle = self.auto.finish_puzzle(now)
                if puzzle is not None:
                    self.events.put(("auto_done", (generation, puzzle[1], "puzzle_loot", now)))
                event = self.auto.finish(now, next_episode=started)
                if event and self.auto_start_fix is not None:
                    self.events.put(("auto_done", (generation, self.auto_start_fix, event[2], now)))
                    self.auto_start_fix = None
                if started:
                    self.auto.start(now)
                    self.auto_start_fix = self.auto_fix[1]
        if fresh and now >= self.next_pickup:
            self.next_pickup = now + TOAST_INTERVAL
            left = pickup_region(*size)
            left_screen = left[0] + client[0], left[1] + client[1], *left[2:]
            if overlay_rect is not None and intersects_roi(overlay_rect, left_screen, margin=0):
                return
            pickup = self.capture.grab_client(region=left)
            if pickup is None:
                return
            band = pickup_text_band(pickup)
            if has_pickup_text(band):
                hint = self.auto.observe_toast(now, classify_toasts(self.ocr.recognize(band)),
                                               self.auto_fix[1])
                if hint:
                    self.events.put(("auto_done", (generation, self.auto_fix[1], hint, now)))

    def reset(self, keep_mount=False):
        """keep_mount：只是游戏暂时失去焦点（比如点了地图软件切页签）时保留骑乘状态，不回到步行。"""
        self.active = False
        self.next_mount = 0
        if not keep_mount:
            self.mount.reset()
            self.mount_reported = None

    def sample_mount(self, now, client, generation):
        """游戏在前台且已定位时识别步行 / 骑乘；不需要开着「扫图」。结果变化时单独发给界面。"""
        if now < self.next_mount:
            return
        self.next_mount = now + MOUNT_SAMPLE_INTERVAL
        viewport = getattr(self.capture, "viewport", None)
        if getattr(self.capture, "cloud", False) is True and isinstance(viewport, tuple):
            # 云游戏多为手机版界面：在游戏画面里看右下角按钮。
            view = self.capture.grab_client(region=tuple(viewport))
            state = detect_mobile_mount_state(view)
            if state is None and view is not None:
                state = detect_mount_state(view)
        else:
            state = self.read_pc_mount(client[2:])
        if state is None:
            return
        mounted = self.mount.update(state).mounted
        if mounted != self.mount_reported:
            self.mount_reported = mounted
            self.events.put(("mount_state", (generation, mounted)))

    def read_pc_mount(self, size):
        """电脑版：先认右侧文字（退出骑乘 / Space = 骑乘，开启骑乘轮盘 = 步行），认不出再看技能栏形状。"""
        x, y, _, _ = region = mount_text_region(*size)
        view = self.capture.grab_client(region=region)
        if not isinstance(view, np.ndarray) or view.ndim != 3:
            return None
        if not self.ocr.unavailable:
            # 文字读不出（地图、菜单、过场、遮挡）就保持上一状态；形状判断误报较多，只在 OCR 不可用时用。
            state = mount_from_bands(map(self.ocr.recognize, mount_text_bands(view, size[1])))
            if state is not None:
                return state
            if not self.ocr.unavailable:
                return None
        # 只能飞的坐骑：右侧「提升高度 Space / 降低高度 Ctrl」键帽在 .57h 左右，落在 mount_crop（.68h 起）之外，
        # 底部技能栏形状也和能跑能飞的坐骑不同。先在整块文字区里找飞行键帽（安装版没有 winrt，只走这条路）。
        if detect_flight_keycaps(view, size[1]):
            return MountState(True)
        mx, my = mount_crop(*size)
        return detect_mount_state(view[max(0, my - y):, max(0, mx - x):], size)

    def sample(self, now, snapshot, fix, generation, recording=True):
        if self.reset_request is not None and self.reset_request.is_set():
            self.reset_request.clear()
            self.mount.reset()
            self.mount_reported = None
            self.next_mount = 0
        if getattr(self.capture, "is_foreground", None) is False:
            self.break_coverage()
            if self.active:
                self.reset(keep_mount=True)
            return
        hwnd, client, _ = snapshot
        context = hwnd, client[2:] if client else None, generation
        if context != self.context:
            self.context = context
            self.reset()
        if fix is not None and client:
            self.sample_mount(now, client, generation)
        if not recording:
            self.break_coverage()
            if self.active:
                self.reset(keep_mount=True)
            return
        if not client or (fix is None and self.capture.character_keys() is None):
            if self.active:
                self.reset(keep_mount=True)
            return
        self.active = True
        if fix is not None:
            if recording:
                self.coverage_generation = generation
                self.events.put(("sweep_fix", (generation, fix, self.mount.state.mounted, now)))
            return


def search_with_reason(matcher, *args):
    # 在执行搜索的同一线程取出原因，避免当前帧局部验证或迟到的旧搜索覆盖。
    vote, elapsed = timed_search(matcher, *args)
    return vote, elapsed, getattr(matcher, "detail_reason", None)


def search_outcome(vote, elapsed, scope, outcome, detail=None):
    return {"region": vote.region if vote else scope, "score": vote.score if vote else None,
            "margin": vote.margin if vote else None, "scale": vote.scale if vote else None,
            "elapsed_ms": round(elapsed, 1), "outcome": outcome, "detail": detail}


def timed_search(matcher, frame, region, scales=SCALES, clean=None):
    start = perf_counter()
    if clean is None:
        fix = matcher.global_search(frame, scales, region)
    else:
        fix = matcher.global_search(frame, scales, region, clean=clean)
    elapsed = (perf_counter()-start)*1000
    if scales is WIDE_SCALES:
        logging.info("宽范围搜索 %.1f 毫秒，最佳比例 %s，分数 %s", elapsed,
                     f"{fix.scale:.2f}" if fix else "—", f"{fix.score:.3f}" if fix else "—")
    return fix, elapsed


def replay(folder, matcher, region=None):
    tracker = Tracker(matcher, region)
    paths = sorted(folder.glob("*.png"))
    if not paths:
        raise ValueError(f"目录中没有截图 {folder}")
    for index, path in enumerate(paths):
        now = int(path.stem)/5 if path.stem.isdecimal() else index/5
        frame = read_image(path)
        start = perf_counter()
        fix, state, mode = tracker.step(frame, now)
        tracking_ms = (perf_counter()-start)*1000 if mode else None
        global_ms = None
        if (not fix or tracker.provisional) and tracker.matchable and tracker.search_due(now):
            scope = tracker.search_region
            vote, global_ms = timed_search(matcher, frame, scope, clean=tracker.prepared_clean)
            verified = tracker.verify_search(vote, frame, now, now, scope)
            if verified:
                fix = verified
                state = "已定位"
        yield path, now, fix, state, tracking_ms, global_ms


def selftest(folder):
    maps = {region: MapData(region) for region in build_maps(status=print)}
    matcher = Matcher(maps)
    total = locked = 0
    for path, now, fix, state, _, _ in replay(folder, matcher):
        frame = read_image(path)
        heading = estimate_heading(frame) if state != "小地图不可见" else None
        total += state != "小地图不可见"
        locked += state == "已定位"
        coordinates = (f"{fix.region} {fix.x:.0f},{fix.y:.0f} "
                       f"分数={fix.score:.3f}") if fix else "—"
        angle = "—" if heading is None else f"{heading:.0f}°"
        print(f"{path.name} {state} {coordinates} 朝向={angle}")
    if total:
        print(f"定位 {locked}/{total} ({locked/total:.1%})")


def make_lan(maps_getter):
    from bsm.lan import LanServer
    return LanServer(maps_getter)


def wait_for_existing_window(find, timeout=5):
    deadline = perf_counter() + timeout
    while True:
        hwnd = find()
        if hwnd:
            return hwnd
        remaining = deadline - perf_counter()
        if remaining <= 0:
            return None
        sleep(min(.1, remaining))


def bring_existing_window_to_front():
    """已经开着一个时：把它的窗口调到最前面（用户主动双击启动，属于正常激活）；
    如果窗口所在的显示器已断开（窗口在所有屏幕之外），先挪回主屏幕。"""
    import ctypes
    from ctypes import wintypes as w
    user = ctypes.windll.user32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except OSError:
        pass
    user.FindWindowW.restype = w.HWND
    hwnd = wait_for_existing_window(lambda: user.FindWindowW(None, "蓝原更好的地图 · APbetterMap"))
    if not hwnd:
        return
    hwnd = w.HWND(hwnd)
    if user.IsIconic(hwnd):
        user.ShowWindow(hwnd, 9)  # SW_RESTORE
    user.MonitorFromWindow.restype = w.HMONITOR
    if not user.MonitorFromWindow(hwnd, 0):  # MONITOR_DEFAULTTONULL：不在任何显示器上
        user.SetWindowPos(hwnd, None, 80, 80, 0, 0, 0x0001 | 0x0004)  # NOSIZE | NOZORDER
    user.ShowWindow(hwnd, 5)  # SW_SHOW
    user.SetForegroundWindow(hwnd)


def main():
    parser = argparse.ArgumentParser(description="蓝原更好的地图 APbetterMap")
    parser.add_argument("--selftest", type=Path, metavar="截图目录", help="离线跟踪截图")
    args = parser.parse_args()
    if args.selftest:
        cv2.setNumThreads(2)
        selftest(args.selftest)
        return
    try:
        run_window()
    except Exception as error:
        logging.exception("蓝原更好的地图启动失败")
        show_startup_error(error)


def show_startup_error(error):
    import ctypes
    ctypes.windll.user32.MessageBoxW(
        None, f"蓝原更好的地图启动失败：{error}，详见 logs\\bsm.log",
        "蓝原更好的地图", 0x10)


def acquire_instance_mutex(kernel):
    mutex = kernel.CreateMutexW(None, False, "Local\\APbetterMap.single")
    error = kernel.GetLastError()
    if not mutex:
        raise OSError(f"无法创建单实例互斥锁（Windows 错误 {error}）")
    return mutex, error == 183


def run_window():
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.windll.kernel32
    kernel.CreateMutexW.restype = w.HANDLE
    _mutex, exists = acquire_instance_mutex(kernel)
    if exists:
        kernel.CloseHandle(w.HANDLE(_mutex))
        bring_existing_window_to_front()
        return
    startup_error = None
    try:
        with TemporaryFile(dir=ROOT):
            pass
        setup_logging(console=sys.stderr is not None)
    except OSError as error:
        startup_error = map_error_message(f"软件目录或日志目录无法写入（{error}）")
    cv2.setNumThreads(2)
    configure_process()
    import tkinter as tk
    from bsm.ui import MapWindow
    settings = load()
    settings.pop("calibration", None)
    from bsm.hotkey import GlobalHotkey
    hotkey = GlobalHotkey()
    done_hotkey = GlobalHotkey(binding_id=2)
    try:
        from bsm.capture import foreground
        previous = foreground()  # 启动前的前台窗口（通常是游戏），稍后还给它
        try:  # 让任务栏显示本软件自己的图标，而不是 Python 的
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("APbetterMap")
        except (AttributeError, OSError):
            pass
        root = tk.Tk()
        root.withdraw()
        from bsm.mapdata import RESOURCES
        icon = RESOURCES / "assets" / "app.ico"
        if icon.exists():
            try:
                root.iconbitmap(default=str(icon))
            except tk.TclError:
                logging.warning("无法设置窗口图标", exc_info=True)
        worker = LiveWorker(float(settings["hz"]),
                            None if settings["region"] == "auto" else settings["region"])
        worker.prefer = settings.get("last_region")  # 先加载上次所在的区域
        if startup_error:
            worker.events.put(("loading", startup_error))
            worker.status(startup_error)
        worker.start()
        window = MapWindow(root, settings, worker, make_lan, hotkey, done_hotkey)
        window.show(previous)
        if not hotkey.start(window.overlay.settings["hotkey"]):
            window.overlay_key_notice.set("快捷键被占用")
        if not done_hotkey.start(window.overlay.settings["done_hotkey"]):
            window.done_key_notice.set("快捷键被占用")
        window.search_migration()
        root.mainloop()
    finally:
        hotkey.stop()
        done_hotkey.stop()
        kernel.CloseHandle(w.HANDLE(_mutex))


if __name__ == "__main__":
    main()

