"""只读截屏，记录玩家手动飞行的路线。"""
import math
import threading
import time
from datetime import datetime
from pathlib import Path

from ok import BaseTask

from src.kibo.game_locale import LocaleOCR
from src.kibo.json_file import replace_json
from src.kibo.map_service import MapService
from src.kibo.records import BEIJING
from src.kibo.route_recorder import save_recording
from src.kibo.speed_gauge import speed_digits
from src.tasks.KiboRouteTask import FULL_REGIONS, MY_REPLAY, KiboRouteTask

# 只读按键状态（主人 2026-12-10：「非常精准的录制我的操作和画面和路线」，供只能飞坐骑学习）。
# 只查游戏里会用到的键和鼠标按键，只在录制期间查，不记打字内容。
FLIGHT_KEYS = {"W": 0x57, "A": 0x41, "S": 0x53, "D": 0x44, "Space": 0x20, "Ctrl": 0x11, "Shift": 0x10,
               "Alt": 0x12, "Q": 0x51, "E": 0x45, "R": 0x52, "F": 0x46, "T": 0x54, "Z": 0x5A, "M": 0x4D,
               "1": 0x31, "2": 0x32, "3": 0x33, "Esc": 0x1B, "Tab": 0x09,
               "鼠标左键": 0x01, "鼠标右键": 0x02, "鼠标中键": 0x04}
KEY_POLL_S = 0.01  # 100 Hz：双击空格（间隔约 0.1–0.5 秒）也能分清两下


def _key_reader():
    try:
        import ctypes
        state = ctypes.windll.user32.GetAsyncKeyState
    except Exception:
        return lambda: {}
    return lambda: {name: True for name, code in FLIGHT_KEYS.items() if state(code) & 0x8000}


def _cursor_reader():
    try:
        import ctypes
        from ctypes import wintypes
        point = wintypes.POINT()
        get = ctypes.windll.user32.GetCursorPos
    except Exception:
        return lambda: None
    def read():
        return (point.x, point.y) if get(ctypes.byref(point)) else None
    return read


class KeyLog:
    """后台 100 Hz 轮询按键，记录按下/松开的精确时刻和鼠标位置变化（鼠标视角转动）。"""

    def __init__(self, start, keys=None, cursor=None, clock=time.monotonic):
        self.start, self.keys, self.cursor, self.clock = start, keys or _key_reader(), cursor or _cursor_reader(), clock
        self.events, self.mouse = [], []
        self._stop = threading.Event()
        self._thread = None

    def poll(self, held, last_cursor):
        now = round(self.clock() - self.start, 3)
        current = set(self.keys())
        for name in sorted(current - held):
            self.events.append((now, name, 1))
        for name in sorted(held - current):
            self.events.append((now, name, 0))
        cursor = self.cursor()
        if cursor is not None and cursor != last_cursor:
            self.mouse.append((now, *cursor))
        return current, cursor

    def _run(self):
        held, cursor = set(), None
        while not self._stop.is_set():
            try:
                held, cursor = self.poll(held, cursor)
            except Exception:
                pass
            self._stop.wait(KEY_POLL_S)

    def begin(self):
        self._thread = threading.Thread(target=self._run, name="record-keys", daemon=True)
        self._thread.start()
        return self

    def end(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1)


class RecordRouteTask(LocaleOCR, BaseTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "录制路线"
        self.description = f"手动飞行，点停止后保存路线和你的升降按键到 user_data/recorded_routes；之后可在自动跑图里选「{MY_REPLAY}」照着复现。"
        self.default_config.update({"地图": "自动识别", "录制间隔(秒)": 0.25, "画面间隔(秒)": 0.5,
                                    "保存名称": ""})
        self.config_type["地图"] = {"type": "drop_down", "options": [*FULL_REGIONS, "自动识别"]}

    def run(self):
        interval = float(self.config.get("录制间隔(秒)", .5))
        if not math.isfinite(interval) or interval <= 0:
            self.log_info("录制间隔必须是大于零的秒数")
            return
        service = MapService.ensure_running()
        if service is None:
            self.log_info("无法启动定位，请打开大地图页后再录制", notify=True)
            return
        region = FULL_REGIONS.get(self.config.get("地图"))
        previous = service._locator_region
        selection = service._selected_region
        samples = []
        scale = None
        keys = _key_reader()
        frames_dir = None
        next_frame_t = 0.
        frame_every = float(self.config.get("画面间隔(秒)", .5) or .5)
        start = time.monotonic()
        key_log = KeyLog(start, keys).begin()
        try:
            if region is None and selection:
                service.set_region(None)
            service.set_locator_region(region)
            self.log_info("开始录制：请自己飞这一段，飞完点停止", notify=True)
            while self.enabled:
                tick = time.monotonic()
                frame = self.next_frame()
                t = round(time.monotonic() - start, 3)
                shot = None
                if frame is not None and t >= next_frame_t:
                    next_frame_t = t + frame_every
                    frames_dir = frames_dir or _frames_dir()
                    shot = _save_frame(frames_dir, t, frame)
                if KiboRouteTask._loading_screen(frame):
                    if samples and not samples[-1].get("loading"):
                        samples.append(dict(t=t, x=None, y=None, loading=True))
                else:
                    fix = service.state()
                    if fix.located and fix.region in FULL_REGIONS.values() and fix.m_per_px and region in (None, fix.region):
                        region, scale = fix.region, fix.m_per_px
                        flags = dict(mounted=fix.mounted, landed=KiboRouteTask._landed(self),
                                     speed_digits=speed_digits(frame), keys=keys(),
                                     heading=getattr(fix, "heading", None), score=getattr(fix, "score", None),
                                     notice=getattr(fix, "notice", None), frame=shot)
                        samples.append(dict(t=t, x=fix.x, y=fix.y, region=region, located=True, flags=flags))
                    elif shot is not None:
                        samples.append(dict(t=t, x=None, y=None, located=False, frame=shot))
                self.sleep(max(0., interval - (time.monotonic() - tick)))
        finally:
            key_log.end()
            service.set_locator_region(previous)
            if self.config.get("地图") == "自动识别" and selection and service._selected_region is None:
                service.set_region(selection)
            label = next((key for key, value in FULL_REGIONS.items() if value == region), "")
            name = str(self.config.get("保存名称") or "").strip() or f"录制_{label}_{datetime.now(BEIJING):%Y%m%d_%H%M}"
            if frames_dir is not None:
                self.log_info(f"录制画面已存到 {frames_dir}（每 {frame_every:g} 秒一张，只留本地）")
            folder = Path("user_data/recorded_routes")
            result = save_recording(folder, name, region, samples, scale)
            # 按键记录和路线同名（重名时路线会存成 名称_2.json，按键也要跟着），回放靠它找到升降操作
            stem = result[0].stem if result else name
            try:
                folder.mkdir(parents=True, exist_ok=True)
                replace_json(folder / f"{stem}.keys.json",
                             {"poll_s": KEY_POLL_S, "frames": str(frames_dir) if frames_dir else None,
                              "events": key_log.events, "mouse": key_log.mouse})
                self.log_info(f"按键记录 {len(key_log.events)} 次按下/松开，鼠标移动 {len(key_log.mouse)} 次")
            except Exception as error:
                self.log_info(f"按键记录保存失败：{error}")
            if result:
                path, count, distance = result
                self.log_info(f"已保存录制路线：{path}，{count} 个点，约 {distance:.0f} 米")
                self.log_info(f"回放：在「自动跑图」把路线来源选「{MY_REPLAY}」，录制文件选 {path.name}。"
                              "请骑录制时的同一只坐骑（试验功能，建议先录一小段试回放）", notify=True)
            else:
                self.log_info("有效路线点少于 2 个，未保存录制路线")


def _frames_dir():
    folder = Path("user_data/recorded_routes") / f"frames_{datetime.now(BEIJING):%Y%m%d_%H%M%S}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _save_frame(folder, t, frame):
    try:
        import cv2
        h, w = frame.shape[:2]
        if w > 1280:
            frame = cv2.resize(frame, (1280, round(h * 1280 / w)))
        name = f"{t:08.2f}.jpg"
        cv2.imwrite(str(folder / name), frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        return name
    except Exception:
        return None
