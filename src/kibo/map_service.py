"""进程内大地图服务：在 ok-kibo 进程里运行 apmap 的定位线程（LiveWorker），只读截屏。

- 界面线程定期调用 `poll()` 取事件；定位线程只往事件队列里放数据，不碰界面。
- `state()` 给跑图任务用，返回和 `/api/state` 同结构的 MapState。
"""

from __future__ import annotations

from collections import deque
import importlib.util
import logging
import sys
import time
from pathlib import Path
from threading import RLock

from src.kibo.apmap_client import MapState
from src.kibo.kibo_marks import KiboMarks

APMAP_DIR = Path(__file__).resolve().parents[2] / "apmap"
if str(APMAP_DIR) not in sys.path:
    sys.path.insert(0, str(APMAP_DIR))

SPECIAL_KIBO_MESSAGE = "附近有特殊奇波"
NOTICE_SECONDS = 8

logger = logging.getLogger(__name__)


def uses_child_session():
    from ok import og
    return bool(og.device_manager and og.device_manager.uses_child_session())


def child_capture():
    from bsm.capture import ExternalFrameCapture
    from ok.child_session.client import AgentClient
    client = AgentClient(str(APMAP_DIR.parent))
    return ExternalFrameCapture(client.frame, client.close)


def ok_capture():
    """ok 已连上的游戏窗口截图（WGC/BitBlt）；没有就返回 None。"""
    try:
        from ok import og
        method = getattr(og.device_manager, "capture_method", None) if og.device_manager else None
        return method if method is not None and method.connected() else None
    except Exception:
        return None


def desktop_capture(app, source=ok_capture):
    """桌面模式定位截图。

    玩家反馈（2026-12-10，2560×1440）：ok 截图里小地图正常、离线能定位，但定位线程一直认不出——
    旧做法用 mss 截桌面，独占全屏、窗口遮挡或缩放时会截到黑屏或错位。ok 的窗口截图连上时直接用同一帧，
    只读画面；连不上时退回原来的桌面截图。Claude"""
    from bsm.capture import HAS_MSS, ExternalFrameCapture
    if source() is None and HAS_MSS:
        return app.Capture()
    # 安装包没有 mss：一律用 ok 截图，ok 还没连上游戏时这一帧为空，下个周期再读。

    def read():
        method = source()
        if method is None:
            return None
        try:
            return method.get_frame(busy_wait=.25)
        except Exception:
            return None
    return ExternalFrameCapture(read, lambda: None)


def load_apmap():
    """把 apmap/ 加入 sys.path 并以 apmap_app 名义加载 app.py（避免与其他 app 模块重名）。"""
    if "apmap_app" in sys.modules:
        return sys.modules["apmap_app"]
    spec = importlib.util.spec_from_file_location("apmap_app", APMAP_DIR / "app.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["apmap_app"] = module
    spec.loader.exec_module(module)
    from src.kibo.screen_marker import WorkerScreen
    module.kibo_screen = WorkerScreen(module.kibo_screen)
    return module


FIX_STALE_SECONDS = 1.5
WORKER_STALL_SECONDS = 10.0
LOCATOR_RESET_COOLDOWN = 600.0


class MapService:
    _instance: "MapService | None" = None

    @classmethod
    def instance(cls) -> "MapService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def running(cls) -> "MapService | None":
        service = cls._instance
        if service:
            with service._lock:
                return service if service.worker else None
        return None

    ui_start = None  # 大地图页注册：在界面线程开启定位与事件轮询（线程安全的信号 emit）

    @classmethod
    def ensure_running(cls, timeout=10.0, sleep=time.sleep) -> "MapService | None":
        """跑图任务用：定位没开就请大地图页开启，等到开启为止；没有界面时返回 None。"""
        if cls.running() is None and cls.ui_start is not None:
            cls.ui_start()
            deadline = time.monotonic() + timeout
            while cls.running() is None and time.monotonic() < deadline:
                sleep(.2)
        return cls.running()

    def __init__(self, marks=None, clock=None):
        self._marks = marks
        self.clock = clock or (marks.clock if isinstance(marks, KiboMarks) else time.time)
        self._day = KiboMarks._day(self.clock())
        self.worker = None
        self._child_session = None
        self._hz = 8.0
        self.maps: dict = {}
        self.fix = None
        self.fix_at = 0.0       # 最近一次收到定位结果的时间：太久没更新就不算已定位
        self.frame_at = 0.0     # 最近一次收到画面事件的时间：太久没有就重启定位线程
        self.restart_requested = False  # 跑图发现定位结果卡住时置位，由界面线程的 poll() 重启
        self._pending_locator_reset = None
        self._last_locator_reset = -float("inf")
        self.region: str | None = None
        self.heading: float | None = None
        self.mounted = None
        self.status = "未启动"
        self.loading: str | None = None
        self.fps = 0.0
        self.special_kibo_at = 0.0
        self.scans = deque(maxlen=20)
        self.route_events = []
        self.climbing = False
        self.route_revision = 0
        self.mountain_spans = ()
        self.route_region = None
        self.progress_text = ""
        self.flight_status = ""
        self.plan_counts = None
        self.segment_counts = {}
        self.route_points = ()
        self.target_index = None
        self.listeners = []  # 回调 (event, payload)，在界面线程里调用
        self._lock = RLock()
        self._selected_region = None
        self._locator_region = None  # 路线指定的搜索区域，独立于地图页的手动选择
        self._generation = 0

    @property
    def kibo_marks(self):
        return self._marks or KiboMarks.shared()

    @property
    def marks_version(self):
        return self.kibo_marks.version

    def _check_day(self):
        now = self.clock()
        day = KiboMarks._day(now)
        if self._day != day:
            self.kibo_marks.ensure_day(now)
            self.route_events.clear()
            self.scans.clear()
            self.special_kibo_at = 0
            self._day = day

    @property
    def generation(self):
        return self._generation

    # ---- 生命周期 ----
    def start(self, hz: float = 8.0, *, recovery_region=None):
        with self._lock:
            if self.worker is not None:
                return
            app = load_apmap()
            if self._generation == 0:
                import cv2
                cv2.setNumThreads(2)
            self._generation += 1
            self.mounted = None
            self._child_session = uses_child_session()
            self._hz = hz
            capture_factory = child_capture if self._child_session else (lambda: desktop_capture(app))

            def fresh_capture():
                capture = capture_factory()
                # 仅忽略这次抓屏的自动圆环缓存，从新帧重新校准；保留玩家手动框选。
                capture.calibration = {}
                return capture

            worker = app.LiveWorker(hz, self._locator_region or self._selected_region, include_pois=False,
                                    capture_factory=fresh_capture if recovery_region else capture_factory)
            worker.recovery_region = recovery_region
            self._select_worker_region(worker)
            worker.start()
            self.worker = worker
            self.frame_at = time.time()
            self.status = "正在加载地图"

    def stop(self):
        with self._lock:
            self._pending_locator_reset = None
            self.restart_requested = False
            if self.worker is not None:
                self.worker.stop.set()
                self.worker = None
                self.fix = self.heading = self.mounted = None
                self.status = "未启动"

    # ---- 事件 ----

    def request_locator_reset(self, region: str) -> bool:
        """路线线程请求冷启动。立即撤下旧结果，下一次界面轮询负责换代。"""
        with self._lock:
            now = time.monotonic()
            if (self.worker is None or not region or self._pending_locator_reset is not None
                    or now - self._last_locator_reset < LOCATOR_RESET_COOLDOWN):
                return False
            self._pending_locator_reset = region, self.generation
            if self._locator_region is not None:
                self._locator_region = region  # 以本次落地目标重建，丢弃旧路线的匹配范围
            self.fix = self.heading = self.mounted = self.region = None
            self.fix_at = 0.0
            return True

    def _restart_worker(self):
        pending = self._pending_locator_reset
        coverage = self.worker.sweep_active.is_set()
        self.stop()
        region = None
        conflicting_region = False
        if pending:
            from bsm import locator, mapdata
            region, generation = pending
            self._last_locator_reset = time.monotonic()
            self.maps = {}
            self.loading = None
            self.fps = self.special_kibo_at = 0
            locator.base_mask.cache_clear()
            locator.ring_coordinates.cache_clear()
            mapdata.clear_tiles()
            conflicting_region = (self._locator_region is None and generation == self.generation
                                  and self._selected_region not in (None, region))
            if conflicting_region:
                self._selected_region = None
        self.start(self._hz, recovery_region=region)
        if coverage:
            self.worker.sweep_active.set()
        self._notify("sweep_break", self.generation)
        if conflicting_region:
            self._notify("auto_region", None)

    def poll(self):
        with self._lock:
            self._check_day()
            if self.worker is None:
                return
            if self._pending_locator_reset is not None:
                self._restart_worker()
                return
            stalled = self.frame_at and self.status != "正在加载地图" and time.time() - self.frame_at > WORKER_STALL_SECONDS
            if self.restart_requested or stalled:
                logger.warning("定位卡住（%s），重启定位线程", "跑图请求" if self.restart_requested else "没有新画面")
                self._restart_worker()
                return
            if self._child_session is not None and self._child_session != uses_child_session():
                self.region = None
                self.special_kibo_at = 0
                self._restart_worker()
                return
            for event, payload in self.worker.drain():
                if event in ("frame", "sweep_fix", "mount_state", "sweep_catch") and payload[0] != self.generation:
                    continue
                if event == "sweep_break" and payload != self.generation:
                    continue
                if event in ("pois", "sweep_catch"):
                    continue
                self._apply(event, payload)
                self._notify(event, payload)

    def _notify(self, event, payload):
        for listener in list(self.listeners):
            try:
                listener(event, payload)
            except Exception:
                logger.exception("地图事件回调出错")

    def _apply(self, event, payload):
        with self._lock:
            self._check_day()
            if event == "maps":
                self.maps = payload
            elif event == "loading":
                self.loading = payload
                if self.status == "正在加载地图" and not payload:
                    self.status = "定位中"
                    self.frame_at = time.time()
            elif event in ("status", "worker_failed"):
                self.status = payload
            elif event == "frame":
                _generation, fix, state, _elapsed, fps, heading = payload
                self.status, self.fps = state, fps
                self.frame_at = time.time()
                if state == "已定位" and fix is not None:
                    self.fix, self.region = fix, fix.region
                    self.fix_at = self.frame_at
                    self.heading = heading
                else:
                    self.fix = self.heading = None
            elif event == "mount_state":
                self.mounted = payload[1]
            elif event == "special_kibo_seen":
                region, x, y, edge, _score, *detail = payload
                self.kibo_marks.observe(region, x, y, edge, **(dict(source=detail[0], radius=detail[1], ray=detail[2] if len(detail)>2 else None) if detail else {}))
            elif event == "special_kibo":
                self.special_kibo_at = time.time()

    def record_scan(self, sample):
        with self._lock:
            self._check_day()
            self.scans.append((sample.region, sample.x, sample.y, time.time()))

    def add_route_event(self, kind, region, x, y):
        with self._lock:
            self._check_day()
            if kind == "climb_end":
                self.climbing = False
            elif kind == "climb_start":
                self.climbing = True
            elif x is not None and y is not None:
                self.route_events.append((kind, region, x, y))

    def set_route(self, route):
        from src.kibo.terrain import mountain_spans
        with self._lock:
            self.set_locator_region(route.region if route else None)
            if route is None:
                self.plan_counts = None
                self.segment_counts.clear()
            if route and self.route_region is None:
                self.route_events.clear()
            self.climbing = False
            self.route_region = route.region if route else None
            self.route_points = tuple((p.x, p.y) for p in route.waypoints) if route else ()
            self.route_revision += 1
            self.mountain_spans = mountain_spans(self.route_region, self.route_points) if route else ()
            self.target_index = None

            self.progress_text = ""
            self.flight_status = ""

    def set_flight_status(self, message):
        with self._lock:
            self.flight_status = message

    def set_progress(self, index, segment, total, counts, *, reached=None):
        from apmap.bsm.mapdata import REGIONS
        with self._lock:
            size = len(self.route_points)
            if not size or not 1 <= segment <= total or len(counts) != total:
                return
            self.plan_counts = list(counts)
            self.plan_counts[segment-1] = size
            arrived = min(size, index if reached is None else reached)
            self.segment_counts[segment] = arrived
            self.target_index = index if index < size else None
            passed = sum(self.segment_counts.values())
            title = f"{REGIONS.get(self.route_region, '当前地图')} 第 {segment}/{total} 段"
            self.progress_text = (f"{title} · 点 {min(index+1,size)}/{size} · 本段 {arrived/size:.0%}"
                                  f" · 整图 {passed/sum(self.plan_counts):.0%}")

    def set_target(self, index):
        with self._lock:
            self.target_index = index

    @staticmethod
    def no_go(region):
        from src.kibo.no_go import definitions
        return definitions(region)

    def route_snapshot(self, region):
        with self._lock:
            self._check_day()
            here = region is not None and region == self.route_region
            scans = [(x, y, t) for r, x, y, t in self.scans if r == region]
            flight = getattr(self, "flight_status", "")
            paused = flight if flight == "4 点刷新弹窗，请点一下关闭" else ""
            progress = " · ".join(filter(None, (self.progress_text, flight, "翻山中" if self.climbing else "")))
            return dict(route_revision=self.route_revision, scans=scans, last_scan_t=scans[-1][2] if scans else 0,
                        events=[(k,x,y) for k,r,x,y in self.route_events if r == region],
                        mountains=self.mountain_spans if here else (),
                        pause_notice=paused, progress=progress if here else paused, route=self.route_points if here else (),
                        running=self.route_region is not None,
                        target_index=self.target_index if here else None)

    def events_by_region(self):
        with self._lock:
            self._check_day()
            grouped = {}
            for kind, region, x, y in self.route_events:
                grouped.setdefault(region, []).append((kind, x, y))
            return grouped

    def _select_worker_region(self, worker):
        if self._locator_region is not None:
            worker.selection.put((self._generation, self._locator_region, True))
        else:
            worker.selection.put((self._generation, self._selected_region))

    def _change_search(self):
        if self.worker is not None:
            self._generation += 1
            self.fix = self.heading = self.mounted = None
            self.fix_at = 0.0
            self._select_worker_region(self.worker)

    def set_locator_region(self, region: str | None):
        """同区换段保留跟踪；换图撤销旧搜索，保留最后实测区域供落地失败诊断。"""
        with self._lock:
            if self._locator_region != region:
                self._locator_region = region
                self._pending_locator_reset = None
                self._change_search()

    def set_region(self, region: str | None):
        with self._lock:
            self._selected_region = region
            if self._locator_region is None:
                self._change_search()

    # ---- 给跑图任务 ----

    def state(self) -> MapState:
        with self._lock:
            self._check_day()
            fix = self.fix
            # 定位结果超过 FIX_STALE_SECONDS 没更新（画面卡住、被界面挡住）就不算已定位：
            # 否则跑图会拿着旧位置和旧朝向一直原地转向。
            located = (fix is not None and self.status == "已定位"
                       and time.time() - self.fix_at <= FIX_STALE_SECONDS)
            if not located:
                fix = None
            m_per_px = None
            if fix is not None:
                from apmap.bsm.render import METERS_PER_PIXEL
                m_per_px = METERS_PER_PIXEL.get(fix.region)
            notice = SPECIAL_KIBO_MESSAGE if time.time() - self.special_kibo_at < NOTICE_SECONDS else None
            return MapState(region=fix.region if fix else None,
                            x=float(fix.x) if fix else None, y=float(fix.y) if fix else None,
                            heading=self.heading if located else None, score=float(fix.score) if fix else None,
                            fix=located, m_per_px=m_per_px, notice=notice, t=time.time(), mounted=self.mounted)
