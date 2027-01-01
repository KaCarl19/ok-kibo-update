"""进程内大地图服务：在 ok-kibo 进程里运行 apmap 的定位线程（LiveWorker），只读截屏。

- 界面线程定期调用 `poll()` 取事件；定位线程只往事件队列里放数据，不碰界面。
- `state()` 给跑图任务用，返回和 `/api/state` 同结构的 MapState。
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import importlib.util
import logging
import math
from numbers import Real
import sys
import time
from pathlib import Path
from threading import RLock, Thread, current_thread

from src.kibo import far_sight, helpers_alive, launcher_off, scan_range
from src.kibo.apmap_client import MapState
from src.kibo.kibo_marks import FLOATS, KiboMarks, SCREEN_ONLY, SCREEN_SEEN, by_eye, is_confirmed, is_sure
from src.kibo.live_height import LiveHeight
from src.kibo.rings import Rings

APMAP_DIR = Path(__file__).resolve().parents[2] / "apmap"
if str(APMAP_DIR) not in sys.path:
    sys.path.insert(0, str(APMAP_DIR))

SPECIAL_KIBO_MESSAGE = "附近有特殊奇波"
NOTICE_SECONDS = 8


class _ProvisionalState(MapState):
    """保留普通弱跟踪的导航行为，落地判断可原子地识别同一帧的临时标记。"""
    provisional = True


logger = logging.getLogger(__name__)
notice_log = logging.getLogger("ok.kibo.notice")


def uses_child_session():
    from ok import og
    return bool(og.device_manager and og.device_manager.uses_child_session())


def _child_project_dir():
    """Choose the project identity owning the active child-session agent.

    The development checkout can be reached through a junction.  Resolving
    ``__file__`` therefore may point at a different path identity than the
    host process used when it registered the agent.  Prefer a registration
    whose session matches the current child session, then fall back to the
    host working directory without ever selecting an unrelated stale agent.
    """
    from ok.child_session import protocol, win_api

    current_session = None
    try:
        current_session = win_api.child_session_id()
    except Exception:
        pass
    candidates = []
    for root in (Path.cwd(), APMAP_DIR.parent):
        root = Path(root)
        if root not in candidates:
            candidates.append(root)
    for root in candidates:
        info = protocol.read_json(protocol.agent_file(str(root)))
        if not isinstance(info, dict) or not info.get("port"):
            continue
        if current_session is not None and info.get("session") != current_session:
            continue
        return str(root)
    return str(candidates[0] if candidates else APMAP_DIR.parent)


_seen = None, 0., 0.            # 从这里要到的最后一张整窗画面；最近一次去要是什么时候；那一张是几时到的（和框架一样用 time.time）


def _see(frame, gone=False):
    """记下刚要到的那一张。没有新的（None）就还是上一张；要不到（gone）的不能再当成现在的样子。"""
    global _seen
    _seen = (None, 0., 0.) if gone else (_seen[0], time.monotonic(), _seen[2]) if frame is None else (frame, time.monotonic(), time.time())
    return frame


def latest(within=10.):
    """画面上现在是什么样：定位那条线手里最后一张整窗画面，只许看不许改。画面一动不动时截图接口不给新的，那一张就还是现在的样子。
    有一会儿没去要过了（定位没开、正在开游戏、助手断了）是 None。"""
    frame, asked, _ = _seen
    return frame if frame is not None and time.monotonic() - asked <= within else None


def newest(executor, since=0.):
    """手里最晚的那张整窗画面，没有新的一张时用。跑图和定位各要各的，一张只给一边：弹出来的框可能只有定位那边拿到了。
    since（time.time）：比这还早的不要，那可能是上一回开着游戏时留下的。"""
    frame, _, came = _seen
    ours, at = getattr(executor, "_last_frame", None), getattr(executor, "_last_frame_time", 0.)
    if ours is None or frame is not None and came > at:
        ours, at = frame, came
    return ours if at >= since else None


def child_capture():
    """后台桌面的画面，定位和认游戏号都从这里要。

    正在开游戏的时候一张也不要：那会儿助手对着的是启动器窗口，画面不动就好几秒才有一张，这边拿走了那边就等不到；
    两边同时重开截图还会把助手挤崩（2026-12-22 各碰到一次，「启动游戏」都没点成）。
    """
    from bsm.capture import ExternalFrameCapture
    from ok.child_session.client import AgentClient
    from ok.child_session.protocol import AgentError
    from src.kibo.game_launcher import LOCK
    client = AgentClient(_child_project_dir())

    def read():
        if LOCK.locked():
            return None
        try:
            return _see(client.frame())
        except AgentError as error:
            _see(None, gone=True)
            helpers_alive.KEEPER.doubt(f"定位取不到画面：{error}")
            raise
    return ExternalFrameCapture(read, client.close)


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
            return _see(None, gone=True)
        try:
            return _see(method.get_frame(busy_wait=.25))
        except Exception:
            return _see(None, gone=True)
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


LANDING_PLACE_M = 20.   # 地图图标离登记的落点最远 14.8 米（两张图 25 个传送站）


def landing_place(region, x, y):
    """传送点图标旁边登记的准确落点（底图像素）。本机没有数据包、附近没有登记时返回 None。"""
    from src.kibo import game_data
    try:
        data = game_data.load(region)
        spots = [data.pixel(p.x, p.z) for p in data.places] if data else []
    except Exception:
        logger.warning("读取登记的传送落点失败，按没有数据处理", exc_info=True)
        return None
    near = min(spots, key=lambda spot: math.dist(spot, (x, y)), default=None)
    return near if near and math.dist(near, (x, y)) * data.scale <= LANDING_PLACE_M else None


FIX_STALE_SECONDS = 1.5
FLOAT_SECONDS = 3.              # 浮标半秒到一秒看一次，慢的电脑两三秒；这么久没再读到才算看不到了
WORKER_STALL_SECONDS = 10.0
FIRST_FRAME_SECONDS = 60.0      # 刚读好地图、头一张画面还没出来：慢电脑要久一些，早早重来只会永远出不来
LOCATOR_RESET_COOLDOWN = 600.0

# 队列里带代号的事件。旧回放只有六个定位字段，原生线程另附截图时刻和可用性。
_EVENT_SIZES = {
    "frame": (6, 8), "mount_state": (2,), "sweep_fix": (4,),
    "region_fallback": (2,), "region_unavailable": (2,), "auto_done": (4,),
    "special_kibo_batch": (5,), "special_kibo_frame": (3,),
}


def _current_event(event, payload, generation):
    if event in ("special_kibo_region", "sweep_break"):
        return type(payload) is int and payload == generation
    sizes = _EVENT_SIZES.get(event)
    return sizes is None or (isinstance(payload, (tuple, list)) and len(payload) in sizes
                             and type(payload[0]) is int and payload[0] == generation)


def _number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and -1e20 < value < 1e20


def _map_point(region, x, y):
    return (isinstance(region, str) and bool(region) and _number(x) and _number(y)
            and 0 <= x < 8192 and 0 <= y < 8192)


def _edges(edge):
    """这一拍小地图边上的几个方向。以前存下来的一拍只有一个，不是一串。"""
    return () if edge is None else (edge,) if len(edge) and isinstance(edge[0], str) else tuple(edge)


def _beyond(service, edges, precise):
    """这一拍边上的哪几个（第几个）证明得出在很远的地方，或者就是先前证明过的那一只。说不准的、只凭画面上浮标的都不算。出了错当谁都不算，照旧提醒。"""
    try:
        looks = {n: look for n, one in enumerate(edges) if (look := far_sight.looked(one)) is not None}
        if not looks:
            return frozenset()
        near = [one[1:3] for one in (*precise, *(one for one in edges if far_sight.reach(one) < far_sight.FAR_M))]
        return frozenset(n for n, far in zip(looks, service.far_today().see(list(looks.values()), near)) if far)
    except Exception:
        logger.exception("看特殊奇波离得多远的时候出了错，当说不准")
        return frozenset()


def _consistent_sightings(payload):
    """同拍的方向线索和精确点各走原有通道。错位或残缺的一拍不占用时刻。"""
    if len(payload) == 5:
        edge, points, alerted = payload[2:]
        if type(alerted) is not bool:
            return False
        if edge is not None and not (isinstance(edge, (tuple, list)) and all(
                isinstance(one, (tuple, list)) and len(one) in (5, 7, 8) and one[3] is True and _map_point(*one[:3])
                for one in _edges(edge))):
            return False
    else:
        points = payload[2]
    return isinstance(points, (tuple, list)) and all(
        isinstance(p, (tuple, list)) and len(p) == 8 and p[3] is False and _map_point(*p[:3])
        for p in points)


class MapService:
    has_capture_stamp = True
    _instance: "MapService | None" = None
    _no_helper_at = 0.          # 最近一次看见截图助手断着
    _beat_at = 0.               # 最近一次定位线程交了一拍画面。太旧、不能用的也算：线程没卡住
    _framed = True              # 这个定位线程交过画面没有
    _polled_at, _late_said = 0., -60.  # 上一次收取的时候；上一次记「画面来得太晚」的时候
    _ring_far = False           # 提醒还留着的这几秒里，小地图上看到的全是证明过在远处的（far_sight.py）：不当成就在旁边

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
        self._created_mono = time.perf_counter()
        self._last_contact = None
        self._special_stamp = None
        self.worker = None
        self._child_session = None
        self._native_only = False
        self._hz = 8.0
        self.maps: dict = {}
        self.fix = None
        self.fix_frame_at = None
        self._source_at = None   # 包含失锁、弱跟踪帧，用于拦截后来才送到的更早结果
        self._sure = None        # 最后一次认准（不是临时）的位置，换代也留着：传送后用它排除「人其实没走成」
        self._sure_at = 0.       # 那是什么时候。传送、换图、重启定位就清掉：lately() 不许拿走之前的地方
        self._frame_revision = 0
        self._await_mount = False
        self.fix_at = 0.0       # 最近一次收到定位结果的时间：太久没更新就不算已定位
        self.frame_at = 0.0     # 最近一次收到画面事件的时间：太久没有就重启定位线程
        self.restart_requested = False  # 跑图发现定位结果卡住时置位，由界面线程的 poll() 重启
        self._pending_locator_reset = None
        self._last_locator_reset = -float("inf")
        self.region: str | None = None
        self.heading: float | None = None
        self.mounted = None
        self.status = "还没开始定位"
        self.loading: str | None = None
        self.fps = 0.0
        self.special_kibo_at = 0.0
        self.by_float = False           # 上面那一声是画面上的浮标报的，不是小地图图标
        self.kibo_sights = deque(maxlen=64)         # 最近几拍在小地图上看到的特殊奇波：(什么时候, 看准了位置的几只, 只看到方向的几只)，每一只的格式和 special_kibo_seen 一样。响了可没看出在哪的，两样都空着
        self._mark_feedback = None
        self._alert_unlocated = False
        self._rings = Rings()
        self.far, self._far_of = far_sight.FarSight(self.clock), None         # 哪几只离得很远；是照哪一份标记记的，见 far_today
        self.special_alerts = None
        self._recorded_marks = set()
        self._retry_after = {}
        self._record_errors = {}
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
        self.height = LiveHeight()      # 自动飞的时候人在多高，跑图任务放进来
        self.listeners = []  # 回调 (event, payload)，在界面线程里调用
        self._lock = RLock()
        self._selected_region = None
        self._locator_region = None  # 路线指定的搜索区域，独立于地图页的手动选择
        self._generation = 0

    @property
    def kibo_marks(self):
        if self._marks is None:
            self._marks = KiboMarks.shared()
        return self._marks

    @property
    def marks_version(self):
        return self.kibo_marks.version

    def _clear_pose(self, *, keep_stamp=False):
        self.fix = self.fix_frame_at = self.heading = self.mounted = None
        self.fix_at = self._sure_at = 0.
        if not keep_stamp:
            self._source_at = None
        self._frame_revision += 1

    def _refresh_mount(self):
        # 骑乘事件只有代号，没有拍摄时间，且只在状态变化时发出。换日或跨区须重新采样。
        self.mounted = None
        self._await_mount = getattr(self.worker, "include_frame_source", False) is True
        reset = getattr(self.worker, "mount_reset", None)
        if self._await_mount and reset is not None:
            reset.set()

    def _check_day(self):
        now = self.clock()
        day = KiboMarks._day(now)
        store = self._marks
        if isinstance(store, KiboMarks) and KiboMarks._older(day, store.data.get("day")):
            store.ensure_day(now)
            if day != store.data.get("day"):
                return None  # 回拨期间重开程序，不能把新日存档当成旧日底图
        if KiboMarks._older(day, self._day):
            return None  # 保留已经开始的新日，时钟恢复前不接收旧日证据
        if self._day != day:
            self._clear_pose()
            self._refresh_mount()
            self.kibo_marks.ensure_day(now)
            self.route_events.clear()
            self.scans.clear()
            self.special_kibo_at = 0
            self._mark_feedback = None
            self._alert_unlocated = False
            self._rings = Rings()
            self.far.reset()
            if self.special_alerts is not None:
                self.special_alerts.stop()
            self._day = day
            self._recorded_marks.clear()
            self._retry_after.clear()
            self._record_errors.clear()
        return day

    def _same_day(self, day, generation, stamp=None):
        if (day is None or generation != self.generation or self.restart_requested
                or self._pending_locator_reset is not None or self._check_day() != day):
            return False
        # 监听器可能重入 poll 并先交付更新的一拍，外层旧拍不能再触发提醒。
        return stamp is None or (self._fresh_event(stamp)
                                 and (self._special_stamp is None or stamp >= self._special_stamp))

    def _fresh_event(self, stamp):
        """原生工作线程使用 perf_counter，标点与记录簿使用北京时间。"""
        if type(stamp) not in (int, float) or not 0 <= stamp < 1e20:
            return False
        wall = self.clock()
        mono = time.perf_counter()
        age = mono - stamp
        if KiboMarks._day(wall) != self._day:
            return False
        # 旧离线回放可用从零计的相对时间。原生线程始终声明 include_frame_source。
        relative = age > WORKER_STALL_SECONDS or (mono < self._created_mono and age < 0)
        if (getattr(self.worker, "include_frame_source", False) is not True
                and stamp < self._created_mono and relative):
            return True
        return 0 <= age <= FIX_STALE_SECONDS and KiboMarks._day(wall - age) == self._day

    @property
    def generation(self):
        return self._generation

    # ---- 生命周期 ----
    def start(self, hz: float = 8.0, *, recovery_region=None, native_only=False):
        with self._lock:
            if self.worker is not None:
                return
            child = uses_child_session()
            if native_only and not child:
                self.status = "原生 PC 子会话不可用，自动标记已停止"
                return
            app = load_apmap()
            if self._generation == 0:
                import cv2
                cv2.setNumThreads(2)
            self._next_generation()
            self._child_session = child
            self._hz = hz
            capture_factory = child_capture if self._child_session else (lambda: desktop_capture(app))

            def fresh_capture():
                capture = capture_factory()
                # 仅忽略这次抓屏的自动圆环缓存，从新帧重新校准；保留玩家手动框选。
                capture.calibration = {}
                return capture

            worker = app.LiveWorker(hz, self._locator_region or self._selected_region, include_pois=False,
                                    capture_factory=fresh_capture if recovery_region else capture_factory)
            worker.include_frame_source = True
            worker.recovery_region = recovery_region
            self._select_worker_region(worker)
            worker.start()
            self.worker = worker
            self._native_only = native_only
            self._framed = False
            self.frame_at = self._contact()
            self.status = "正在加载地图"

    def stop(self):
        with self._lock:
            if self.worker is not None:
                self._generation += 1  # 监听器重入停止后，外层半拍不得继续写簿或发提醒
            self._disconnect()

    def _disconnect(self):
        worker, self.worker = self.worker, None
        self._native_only = False
        if self.special_alerts is not None:
            self.special_alerts.stop()
        self._mark_feedback = None
        self.special_kibo_at = 0
        self.far.reset()                         # 定位线程停了、重来：中间可能换过服
        self._pending_locator_reset = None
        self.restart_requested = False
        if worker is not None:
            self._clear_pose()
            self.status = "还没开始定位"
            worker.stop.set()
            # 截图句柄由原线程 finally 释放。界面只短等一次，绝不消费旧队列。
            thread = getattr(worker, "thread", None)
            if isinstance(thread, Thread) and thread is not current_thread() and thread.is_alive():
                thread.join(timeout=.1)
                if thread.is_alive():
                    logger.warning("定位线程仍在退出，已停止接收旧结果")

    # ---- 事件 ----

    def request_landing_prior(self, region: str, x: float, y: float) -> bool:
        """传送后只给当前路线一次短时局部搜索。换代排除传送前在途结果。
        (x, y) 是地图上的图标。知道登记的准确落点和传送前的位置时，站着不动也能认；缺一样就照旧要动一下。"""
        before = self._sure
        place = landing_place(region, x, y) if before else None  # 第一次要读零点几秒文件，放在锁外
        with self._lock:
            request = getattr(self.worker, "request_landing_prior", None)
            if (not callable(request) or not region or self._locator_region != region
                    or self._pending_locator_reset is not None or self.restart_requested
                    or not (0 <= x < 8192 and 0 <= y < 8192)):
                return False
            self._next_generation()
            if place is None:
                request(self._generation, region, x, y)
            else:
                self.worker.selection.put((self._generation, region, True, (*place, time.perf_counter(), before)))
            return True

    def recent_route_detail(self) -> bool:
        """仅供路线延后一次丢失重启，不返回或恢复旧坐标。"""
        with self._lock:
            signal = getattr(self.worker, "route_detail", None)
            return bool(self._locator_region and isinstance(signal, tuple)
                        and signal[0] == self.generation and 0 <= time.perf_counter() - signal[1] <= 1.5)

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
            self._clear_pose()
            self.region = None
            return True

    def _accept_region_fallback(self, payload):
        if not _current_event("region_fallback", payload, self.generation):
            return False
        selected = payload[1]
        if self._locator_region is not None or selected is None or selected != self._selected_region:
            return False
        # 同代接管，不再发 selection 丢掉刚确认的锚点。
        self._selected_region = None
        self._mark_feedback = None
        self.special_kibo_at = 0.
        return True

    def _notify_region_fallback(self):
        day, generation = self._day, self.generation
        self._notify("auto_region", None)
        if self._same_day(day, generation):
            self._notify("region_notice", "当前不在所选区域，已改为自动")

    def _restart_worker(self):
        self._mark_feedback = None
        pending = self._pending_locator_reset
        coverage = self.worker.sweep_active.is_set()
        old = self.worker
        native_only = self._native_only
        # 只继承停止请求前已经排队的回退。退出等待期间新增的结果一律丢弃。
        fallbacks = old.events.pending_fallbacks()
        self._disconnect()
        fallback = any(self._accept_region_fallback(p) for p in fallbacks)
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
        self.start(self._hz, recovery_region=region, native_only=native_only)
        if self.worker is None:
            self._notify("sweep_break", self.generation)
            return
        if coverage:
            self.worker.sweep_active.set()
        day, generation = self._day, self.generation
        self._notify("sweep_break", self.generation)
        if not self._same_day(day, generation):
            return
        if fallback:
            self._notify_region_fallback()
        elif conflicting_region:
            self._notify("auto_region", None)

    def _accept_frame(self, payload):
        day = self._check_day()
        if not day:
            return False
        if payload[2] == "已定位":
            fix = payload[1]
            if (not _map_point(getattr(fix, "region", None), getattr(fix, "x", None), getattr(fix, "y", None))
                    or not _number(getattr(fix, "score", None))
                    or payload[5] is not None and not _number(payload[5])):
                return False
        if len(payload) == 6:
            return getattr(self.worker, "include_frame_source", False) is not True
        captured, unavailable = payload[6:]
        return (type(unavailable) is bool and type(captured) in (float, int)
                and 0 < captured <= self.clock() <= captured + FIX_STALE_SECONDS
                and (self._source_at is None or captured > self._source_at)
                and KiboMarks._day(captured) == day)

    def _accept_mount(self, mounted):
        if type(mounted) is not bool or not self._check_day():
            return False
        if self._await_mount:
            reset = getattr(self.worker, "mount_reset", None)
            if self.fix is None or self._source_at is None or (reset is not None and reset.is_set()):
                self._refresh_mount()
                return False
            self._await_mount = False
        return True

    def _contact(self):
        """对外仍给系统时刻。定位等了多久看另一只钟，不受系统校时影响。"""
        stamp = time.time()
        self._last_contact = stamp, time.perf_counter()
        return stamp

    def _silence(self, now):
        stamps = self.frame_at, self._no_helper_at, self._beat_at
        if self._last_contact and self._last_contact[0] in stamps:
            return now - self._last_contact[1]
        return time.time() - max(stamps)          # 外部直接给的时刻，没有配对的单调时间

    def _patience(self):
        """多久没有新画面算卡住。线程还活着、头一张还没出来的时候多等一会儿。"""
        if self._framed:
            return WORKER_STALL_SECONDS
        alive = getattr(getattr(self.worker, "thread", None), "is_alive", None)
        return FIRST_FRAME_SECONDS if callable(alive) and alive() else WORKER_STALL_SECONDS

    def _note_late(self, payload):
        """画面送到时已经旧了、位置不能用：一分钟最多记一句，不然日志里看不出是电脑太忙。"""
        age = self.clock() - payload[6] if len(payload) == 8 and _number(payload[6]) else 0
        if age > FIX_STALE_SECONDS and payload[1] is None and payload[2] == "抓屏失败":      # 等了几秒也没等到画面，多半是游戏最小化了
            self.frame_at, self.status, self.fix, self.heading = self._contact(), payload[2], None, None
            return
        now = time.perf_counter()
        if age > FIX_STALE_SECONDS and not 0 <= now - self._late_said < 60:
            self._late_said = now
            logger.warning("画面来得太晚，这一拍的位置没用上：晚了 %.1f 秒，这一拍算了 %.0f 毫秒", age, payload[3] or 0)

    def poll(self):
        with self._lock:
            now, before = time.perf_counter(), self._polled_at
            self._polled_at = now
            frozen = before and now - before > 2      # 界面自己停了一阵，排着队的画面还没收，这一轮先不判
            today = self._check_day()
            if self.worker is None:
                return
            if self._pending_locator_reset is not None:
                self._restart_worker()
                return
            if helpers_alive.KEEPER.broken and self._child_session is not False:      # 用自己的桌面时，画面不从它那里来
                self._no_helper_at = self._contact()     # 没有助手就没有画面，重启定位没用，还要重新加载整张地图。接上以后重新等
            elif today and self._source_at is not None and self._source_at > self.clock() + FIX_STALE_SECONDS:
                # 系统时钟大幅回拨。旧队列里有“未来”的画面，不能放宽先后顺序，也不能等它一小时。
                logger.warning("电脑时间往回调了，重新定位")
                self._restart_worker()
                return
            waited = 0. if frozen or not self.frame_at else self._silence(now)
            loading = self.status == "正在加载地图"
            stalled = not loading and waited > self._patience()
            if self.restart_requested or stalled:
                logger.warning("定位卡住（%s），重启定位线程", "跑图请求" if self.restart_requested else "没有新画面")
                self._restart_worker()
                return
            if self._child_session is not None and self._child_session != uses_child_session():
                self.region = None
                self.special_kibo_at = 0
                if self._native_only:
                    self.stop()
                    self.status = "原生 PC 子会话不可用，自动标记已停止"
                    self._notify("sweep_break", self.generation)
                    return
                self._restart_worker()
                return
            # 重启会换队列并递增 generation。监听器也可能在轮询中重入并换掉工作线程。
            source = self.worker
            # 读底图不限时。线程确实退了也先收完它留下的消息，免得盖住读图失败的缘故。
            exited = False
            if loading and waited > WORKER_STALL_SECONDS:
                alive = getattr(getattr(source, "thread", None), "is_alive", None)
                exited = callable(alive) and alive() is False
            for event, payload in source.drain():
                if source is not self.worker or self.restart_requested or self._pending_locator_reset is not None:
                    break
                if event in ("pois", "sweep_catch") or not _current_event(event, payload, self.generation):
                    continue
                if event == "region_fallback":
                    if self._accept_region_fallback(payload):
                        self._notify_region_fallback()
                    continue
                if event == "special_kibo_region":
                    if self.special_alerts is not None:
                        self.special_alerts.changed_region()
                    self._clear_pose(keep_stamp=True)
                    self._refresh_mount()
                    self._mark_feedback = None
                    self._alert_unlocated = False
                    self._rings.lost()
                    self.special_kibo_at = 0.
                    continue
                if event in ("special_kibo_batch", "special_kibo_frame"):
                    stamp = payload[1]
                    if (not self._check_day() or not self._fresh_event(stamp) or not _consistent_sightings(payload)
                            or self._special_stamp is not None and stamp <= self._special_stamp):
                        continue
                    self._special_stamp = stamp
                    if event == "special_kibo_batch":
                        self._kibo_batch(*payload)
                    else:
                        self.apply_sightings(payload[2], stamp)
                    continue
                if event in ("frame", "sweep_fix"):
                    self._framed, self._beat_at = True, self._contact()
                if event == "frame":
                    if not self._accept_frame(payload):
                        self._note_late(payload)
                        continue
                if event == "mount_state" and not self._accept_mount(payload[1]):
                    continue
                if (event in ("special_kibo", "special_kibo_seen")
                        and getattr(source, "include_frame_source", False) is True):
                    continue  # 原生模式只收带采集时刻和代次的整拍
                if event in ("sweep_fix", "special_kibo"):
                    stamp = payload[3] if event == "sweep_fix" else payload
                    day = self._check_day()
                    if not day or not self._fresh_event(stamp):
                        continue
                    if event == "special_kibo":
                        self._apply(event, payload, expected_day=day)
                    if self._same_day(day, self.generation):
                        self._notify(event, payload)
                    continue
                day = self._day
                self._apply(event, payload, expected_day=day)
                if day != self._day:
                    continue
                self._notify(event, payload[:6] if event == "frame" else payload)
            if exited and source is self.worker and self.status == "正在加载地图":
                logger.warning("读地图时定位线程已经退出，重启定位线程")
                self._restart_worker()

    def far_today(self):
        """看远近的那一份。换了一天、换了游戏号，今天的标记换了一份，先前证明过的也都不算了：图名、坐标一样，可不是同一批奇波。"""
        if (book := getattr(self.kibo_marks, "data", None)) is not self._far_of:
            self.far.reset()
            self._far_of = book
        return self.far

    def _all_beyond(self):
        """提醒留着的这几秒里，小地图上看到的是不是全在很远的地方。看准过近处的一只、有一个说不准的、最后一拍没看出在哪的，都不是。
        头一两拍还说不准、后来走过一段才证明的也算：提醒要留八秒，人这时候多半刚落地。浮标报的不看，和 beside 一样。"""
        now, rows = self.clock(), []
        for at, sure, edges in tuple(self.kibo_sights):
            icons = [one for one in edges if len(one) < 6 or one[5] not in FLOATS]
            if 0 <= now - at <= NOTICE_SECONDS + 1 and (sure or icons or not edges):
                rows.append((at, sure, icons))
        return bool(rows) and bool(rows[-1][2]) and all(not sure and self.far.all_far(icons, at) for at, sure, icons in rows)          # 最后一拍说的是眼前：证明以前的那几眼才放宽着认

    def _kibo_batch(self, generation, stamp, edge, precise, alerted):
        """同一拍的提示只认该拍实际保存的结果，绝不反查附近的历史标点。"""
        day = self._check_day()
        if not self._same_day(day, generation, stamp):
            return
        self.kibo_sights.append((self.clock(), tuple(precise), _edges(edge)))
        alerts = self.special_alerts
        pairs = []                                              # 这一拍每个图标：(看到什么, 算到了哪条标点上)
        if alerted:
            self._mark_feedback = None
        # 先认近处看准的：远远看着、后来飞到跟前的那条是它的，不能先被另一只的方向占了
        confirmed = self.apply_sightings(precise, stamp, pairs=pairs, expected_day=day)
        if not self._same_day(day, generation, stamp):
            return
        said = self._mark_feedback if precise else None
        edges = list(_edges(edge))
        beyond = _beyond(self, edges, precise)
        # 证明在很远的那几个，不交给标记本：猜在 71 米外的那个点跟着人走，飞一路就多出一长串没用的。范围调大了的照旧交，那一套自己会去对刷新点
        beyond = beyond if scan_range.metres() <= 100 else frozenset()
        waiting = [one for n, one in enumerate(edges) if n not in beyond]
        while waiting:
            index = self.kibo_marks.next_edge(waiting, stamp) if len(waiting) > 1 else 0
            one, waiting = waiting[index], waiting[:index] + waiting[index+1:]
            mark = self._apply("special_kibo_seen", ((*one, None, None, None)[:8] + (stamp,)), expected_day=day)
            if not self._same_day(day, generation, stamp):
                return
            pairs.append((one, mark))
            self._notify("special_kibo_seen", one)
            if not self._same_day(day, generation, stamp):
                return
        self._mark_feedback = said or self._mark_feedback       # 看清了的那句比「只看到个方向」要紧
        if edges and not precise and len(beyond) == len(edges):         # 边上看到了、而且个个都在很远的地方：不响。一个图标都没看出在哪的不算这种，照旧响。同一拍里还有方向没定下来的，晚一两拍定下来，由 Rings 补响（special-kibo.md）
            alerted = False
        else:
            alerted = self._rings.ring([mark and {**mark, "source": one[5] if len(one) > 5 else ""} for one, mark in pairs], confirmed, stamp, alerted)       # 刚响过一只，一分钟里冒出来的另一只也要响；同一只不响两回
        if alerts is not None and alerts is self.special_alerts:
            try:
                alerts.receive(generation, stamp, pairs if alerted else [pair for pair in pairs if len(pair[0]) < 6 or pair[0][5] != SCREEN_ONLY], alerted)       # 路过时顺眼看到的，不弹提示
            except Exception:
                alerts.stop()
        if not self._same_day(day, generation, stamp):
            return
        self._ring_far = self._all_beyond()                     # 先算这个，再记几时响的：打的那条线随时会问
        if alerted:
            by_float = bool(edges) and not precise and all(len(one) > 5 and one[5] in FLOATS for one in edges)
            self.by_float = by_float and not self.beside()          # 图标刚报过的那只还在眼前，浮标接着又报了远处的：照旧当眼前有
            self.special_kibo_at = self.clock()
            self._alert_unlocated = not edges and not precise
            # 仅汇总本拍证据；边缘方向和旧星标都不是本次精确坐标。
            outcome = ("有坐标，精确确认" if confirmed else "无确认坐标，候选待核" if precise else
                       "画面标记，位置是推的" if by_float else "无确认坐标，仅边缘方向" if edges else "本帧无可信定位，等待新的独立观测")
            notice_log.info("特殊奇波提醒：%s，精确确认数=%d", outcome, len(confirmed))
        for mark in confirmed:
            if not self._same_day(day, generation, stamp):
                return
            self._record_confirmation(mark, stamp, alerted)
        if alerted and self._same_day(day, generation, stamp):
            self._notify("special_kibo", stamp)

    def _record_confirmation(self, mark, stamp, alerted):
        """只有本拍精确确认、而且够得上长期记录的（is_sure）能触发写簿。失败不缓存坐标，在下次精确观测时重试。"""
        if not is_sure(mark):
            return
        day = self._check_day()
        if not day or ("last" in mark and KiboMarks._day(mark["last"]) != day):
            return
        key = mark["region"], mark.get("id")
        if not key[1]:
            return
        if not alerted and (key in self._recorded_marks or stamp < self._retry_after.get(key, 0)):
            return
        # 界面尚未就绪、写入异常时限频，防止高频读写和回调重入。
        self._retry_after[key] = stamp + 1.
        generation = self.generation
        if self._notify("special_kibo_record", mark) and self._same_day(day, generation, stamp):
            self._recorded_marks.add(key)
            self._retry_after.pop(key, None)

    def apply_sightings(self, sightings, stamp, *, pairs=None, expected_day=None):
        """同一张小地图的精确峰一起分配，整帧处理完成后再通知界面。"""
        pending = list(sightings)
        confirmed = []
        if not pending:
            return confirmed
        with self._lock:
            ordered = []
            day, generation = self._check_day(), self.generation
            if (expected_day is not None and expected_day != day) or not self._same_day(day, generation, stamp):
                return []
            store = self.kibo_marks
            with store.lock:
                while pending:
                    index = store.next_sighting(pending, stamp) if len(pending) > 1 else 0
                    observation = (*pending.pop(index), stamp)
                    mark = self._apply("special_kibo_seen", observation, expected_day=day)
                    if not self._same_day(day, generation, stamp):
                        return []
                    if pairs is not None:
                        pairs.append((observation, mark))
                    if mark and not observation[3] and is_confirmed(mark):
                        confirmed.append(mark)
                    ordered.append(observation)
            for observation in ordered:
                if not self._same_day(day, generation, stamp):
                    return []
                self._notify("special_kibo_seen", observation)
            return confirmed if self._same_day(day, generation, stamp) else []

    def _notify(self, event, payload):
        acknowledged = False
        day, generation = self._day, self.generation
        source, revision = self.worker, self._frame_revision
        special = event.startswith("special_kibo")
        stamp = payload if event == "special_kibo" else self._special_stamp if special else None
        for listener in list(self.listeners):
            if source is not self.worker or not self._same_day(day, generation, stamp):
                break
            if event == "frame" and (revision != self._frame_revision or
                    self._source_at is not None and not 0 <= self.clock() - self._source_at <= FIX_STALE_SECONDS):
                break
            if event == "mount_state" and payload[1] is not self.mounted:
                break
            if event == "sweep_fix" and not self._fresh_event(payload[3]):
                break
            key = None
            if event == "special_kibo_record" and isinstance(payload, dict) and payload.get("id"):
                key = (id(listener), payload["region"], payload["id"])
            try:
                if listener(event, payload) is True:
                    acknowledged = True
                    if key is not None:
                        self._record_errors.pop(key, None)
            except Exception as exc:
                # 同一记录簿持续异常时只压掉重复报错，不降低新的精确观测补写机会。
                if key is not None:
                    cause = (type(exc), getattr(exc, "errno", None), getattr(exc, "winerror", None))
                    if self._record_errors.get(key) == cause:
                        continue
                    self._record_errors[key] = cause
                logger.exception("地图事件回调出错")
        return acknowledged

    def _apply(self, event, payload, *, expected_day=None):
        with self._lock:
            day = self._check_day()
            if (expected_day is not None and expected_day != day) or (not day and event.startswith("special_kibo")):
                return
            if event == "maps":
                self.maps = payload
            elif event == "loading":
                self.loading = payload
                if self.status == "正在加载地图" and not payload:
                    self.status = "定位中"
                    self.frame_at = self._contact()
            elif event in ("status", "worker_failed"):
                if self.status == "正在加载地图":
                    self.frame_at = self._contact()      # 有一张图没读成时没有「读好了」那一声，从这里数起
                self.status = payload
            elif event == "frame":
                _generation, fix, state, _elapsed, fps, heading, *source = payload
                self._frame_revision += 1
                self._source_at = source[0] if len(source) == 2 else None
                self.fix_frame_at = None
                self.status, self.fps = state, fps
                self.frame_at = self._contact()
                if state == "已定位" and fix is not None:
                    self.fix, self.region = fix, fix.region
                    self.fix_at = self.frame_at
                    if not getattr(fix, "provisional", False):
                        self._sure, self._sure_at = fix, self.frame_at
                        launcher_off.in_world()
                    if (len(source) == 2 and source[1] is False and _generation == self.generation
                            and not getattr(fix, "provisional", False) and type(source[0]) in (float, int)
                            and 0 < source[0] <= self.frame_at):
                        self.fix_frame_at = source[0]
                    self.heading = heading
                else:
                    self.fix = self.heading = None
            elif event == "mount_state":
                self.mounted = payload[1]
            elif event == "special_kibo_seen":
                region, x, y, edge, _score, *detail = payload
                now = self.clock()
                if KiboMarks._day(now) != day:
                    return
                mark = self.kibo_marks.observe(region, x, y, edge, now=now, **(dict(
                    source=detail[0], radius=detail[1], ray=detail[2] if len(detail)>2 else None,
                    frame_key=detail[3] if len(detail)>3 else None
                ) if detail else {}))
                if mark is None:
                    reason = "这附近你说过看错了，没有再标"
                elif detail and detail[0] == SCREEN_ONLY and not is_confirmed(mark):
                    reason = "画面上看到了它头上的标记，大概在这一带，飞近了才知道在哪"
                elif detail and detail[0] == SCREEN_SEEN and not by_eye(mark):
                    reason = f"照它头上的标记标在地图上了，位置是推的，可能差 {detail[1]:.0f} 米"
                elif not is_confirmed(mark):
                    reason = "以前就没看清，这次也还没" if mark.get("review") else "只看到个方向，飞近了才知道在哪"
                elif mark.get("same_as") and not (mark.get("snap") or {}).get("id"):
                    reason = "旁边标过一只，这一眼先算它的。再看清一眼，才当另一只标上"
                elif edge:
                    reason = "就是标过的那一只"
                elif mark.get("precise_hits") == 1:
                    reason = "看清了，已经标在地图上"
                else:
                    reason = "还是标过的那一只，位置更准了"
                now = self.clock()
                old = self._mark_feedback
                if not old or old[:2] != (region, reason) or now - old[2] >= NOTICE_SECONDS:
                    notice_log.info("特殊奇波观测：%s", reason)
                self._mark_feedback = (region, reason, now)
                return mark
            elif event == "special_kibo":
                self._alert_unlocated = self._ring_far = False
                self.kibo_sights.append((self.clock(), (), ()))
                self.special_kibo_at = self.clock()
                feedback = self._mark_feedback
                if (not feedback or not 0 <= self.clock() - feedback[2] <= 1
                        or (self.region is not None and self.region != feedback[0])):
                    self._mark_feedback = None
                notice_log.info("特殊奇波提醒：无本拍精确坐标（独立通知）")

    def beside(self) -> bool:
        """这几秒里提醒过，特殊奇波就在附近。放哨的问这个，打的时候每一帧都问，所以不等锁。
        浮标报的不算：那一只可能在几十米外，它自己会看画面。证明在一百多米以外的也不算。"""
        return not self.by_float and not self._ring_far and 0 <= self.clock() - self.special_kibo_at < NOTICE_SECONDS

    def mark_notice(self, region):
        """仅用于大地图提示，不改变跑图判断或已确认数量。"""
        with self._lock:
            if not self._check_day():
                return "还没定出位置，再看几眼就有了"
            feedback = self._mark_feedback
            if feedback and feedback[0] == region and 0 <= self.clock() - feedback[2] < NOTICE_SECONDS:
                if self._alert_unlocated and 0 <= self.clock() - self.special_kibo_at < NOTICE_SECONDS:
                    return "这一下没定出位置。刚才那次：" + feedback[1]
                return feedback[1]
            return "还没定出位置，再看几眼就有了"

    def record_scan(self, sample):
        with self._lock:
            day = self._check_day()
            stamp = getattr(sample, "t", None)
            now = self.clock()
            if not day or KiboMarks._day(now) != day:
                return
            if stamp is not None and (type(stamp) not in (int, float) or not 0 < stamp <= now
                                      or KiboMarks._day(stamp) != day):
                return
            self.scans.append((sample.region, sample.x, sample.y, now))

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
                self.height.clear()
            if route is None:
                self.height.rest()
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
        """图上画的红圈。有真实地形就画照它飞时不去的那些：捡蛋、捡宝箱、打群落、去这里都一定照真实地形飞，跑图平常也是。"""
        from src.kibo.no_go import drawn
        return drawn(region)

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

    def _next_generation(self):
        self._clear_pose()
        self._await_mount = False
        self._special_stamp = None
        self._generation += 1
        self._mark_feedback = None
        self._rings.lost()
        self.far.moved()                        # 传送前看到的一只和后来看到的另一只，别连成一条视线。证明过的留着
        self.special_kibo_at = 0.

    def _change_search(self):
        if self.worker is not None:
            self._next_generation()
            self._select_worker_region(self.worker)

    @staticmethod
    @contextmanager
    def icons_only():
        """打、抓时由各自的放哨管浮标，定位线程只照旧认小地图图标。"""
        screen = getattr(sys.modules.get("apmap_app"), "kibo_screen", None)
        if not hasattr(screen, "held"):
            yield
            return
        screen.held += 1
        try:
            yield
        finally:
            screen.held -= 1

    @staticmethod
    @contextmanager
    def looking():
        """这一段是专门去看「那里像有一只」的：画面上的浮标连着三眼对得上，就算看到了。"""
        screen = getattr(sys.modules.get("apmap_app"), "kibo_screen", None)
        if not hasattr(screen, "keen"):
            yield
            return
        screen.keen += 1
        try:
            yield
        finally:
            screen.keen -= 1

    @staticmethod
    def floating(now=None):
        """画面上这会儿还看得到的浮标：(图, 最近的几米, 推出来的 (x, y, 差几米) 或 None)。看不到是 None。"""
        seen = getattr(getattr(sys.modules.get("apmap_app"), "kibo_screen", None), "floating", None)
        return seen[1:] if seen and 0 <= (time.perf_counter() if now is None else now) - seen[0] <= FLOAT_SECONDS else None

    @staticmethod
    def face(way: float | None):
        """人停着、只转镜头的时候，告诉定位线程镜头朝哪边（度，北是 0，往东转为正）；转完给 None。"""
        if app := sys.modules.get("apmap_app"):
            app.kibo_screen.facing = way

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

    def locator_facts(self) -> str:
        """停着不动时写进日志：定位线程死了，和小地图认不出，要分得开。只写时间和分数，不写人在哪。"""
        with self._lock:
            now, thread, sure = time.time(), getattr(self.worker, "thread", None), self._sure
            rows = [f"状态「{self.status}」", f"{now - self.fix_at:.1f} 秒前认出过位置" if self.fix_at else "还没认出过位置"]
            if (score := getattr(sure, "score", None)) is not None:
                rows.append(f"最后认准的那次 {float(score):.2f} 分")
            rows.append(f"{now - self.frame_at:.1f} 秒前看过画面" if self.frame_at else "还没看过画面")
            if self._beat_at - self.frame_at > 1:
                rows.append(f"{now - self._beat_at:.1f} 秒前那张来得太晚，没用上")
            if isinstance(thread, Thread):
                rows.append("定位线程在跑" if thread.is_alive() else "定位线程没了")
            return "，".join(rows)

    def lately(self, seconds):
        """刚刚丢了位置的：最后一次认准在哪，(那时候的 MapState, 过了几秒)。太久的、传送过的、换过图的是 None。
        只拿来问「离哪里还有多远」，不当成现在的位置：fix 是假，朝向一律不给。"""
        with self._lock:
            fix, age = self._sure, time.time() - self._sure_at
            if fix is None or not self._sure_at or not 0 <= age <= seconds or self._check_day() is None:
                return None
            from apmap.bsm.render import METERS_PER_PIXEL
            return MapState(region=fix.region, x=float(fix.x), y=float(fix.y), heading=None, score=float(fix.score), fix=False,
                            m_per_px=METERS_PER_PIXEL.get(fix.region), notice=None, t=self._sure_at), age

    def state(self) -> MapState:
        with self._lock:
            current = (self._check_day() is not None and not getattr(self, "restart_requested", False)
                       and getattr(self, "_pending_locator_reset", None) is None)
            fix = self.fix
            now = time.time()
            captured = getattr(self, "_source_at", None)
            # 定位结果超过 FIX_STALE_SECONDS 没更新（画面卡住、被界面挡住）就不算已定位：
            # 否则跑图会拿着旧位置和旧朝向一直原地转向。
            located = (current and fix is not None and self.status == "已定位"
                       and 0 <= now - self.fix_at <= FIX_STALE_SECONDS
                       and (captured is None or 0 <= now - captured <= FIX_STALE_SECONDS))
            if not located:
                fix = None
            m_per_px = None
            if fix is not None:
                from apmap.bsm.render import METERS_PER_PIXEL
                m_per_px = METERS_PER_PIXEL.get(fix.region)
            notice = (SPECIAL_KIBO_MESSAGE if current and self.special_kibo_at
                      and 0 <= self.clock() - self.special_kibo_at < NOTICE_SECONDS else None)
            snapshot = _ProvisionalState if getattr(fix, "provisional", False) else MapState
            look = getattr(getattr(self, "worker", None), "look", None) if located else None          # (哪一刻的画面, 镜头朝哪边)：比位置早一步算好，新的老的都行，自己带着时刻
            view_at, view = look if type(look) is tuple and len(look) == 2 and look[1] is not None and 0 <= now - look[0] <= FIX_STALE_SECONDS else (None, None)
            return snapshot(region=fix.region if fix else None,
                            x=float(fix.x) if fix else None, y=float(fix.y) if fix else None,
                            heading=self.heading if located else None, score=float(fix.score) if fix else None,
                            fix=located, m_per_px=m_per_px, notice=notice, t=now,
                            mounted=self.mounted if current else None,
                            fix_at=(captured or getattr(self, "fix_frame_at", None) or self.fix_at) if located else None,
                            view=view, view_at=view_at)
