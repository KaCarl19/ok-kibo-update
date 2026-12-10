"""在后台录制真实地图界面，使用模拟定位和临时用户数据。"""
import argparse
import ctypes as c
from ctypes import wintypes as w
import math
from pathlib import Path
from queue import SimpleQueue
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, sleep
import tkinter as tk
from unittest.mock import patch

from PIL import Image

from common import DOCS, FPS, ROOT, frames

sys.path.insert(0, str(ROOT))
from bsm import capture, config, ui
from bsm.locator import Fix
from bsm.mapdata import MapData
from bsm.poi import POIIndex
from bsm.store import UserStore
from bsm.theme import dark_title, set_noactivate

SIZE = (1280, 800)
SECONDS = 6
REGION = "fls"


class FakeWorker:
    def __init__(self):
        self.selection = SimpleQueue()
        self.generation = 0
        self.t = 0
        self.events = [("maps", {REGION: MapData(REGION)}),
                       ("pois", {REGION: POIIndex.load(REGION)})]

    def drain(self):
        while not self.selection.empty():
            self.generation, _ = self.selection.get_nowait()
        yield from self.events
        self.events.clear()
        angle = self.t * .33
        x = 1150 + 230 * math.sin(angle)
        y = 3750 + 210 * math.cos(angle)
        heading = math.degrees(math.atan2(230 * math.cos(angle), 210 * math.sin(angle))) % 360
        yield "frame", (self.generation, Fix(REGION, x, y, 1, .97), "已定位", 0, 5, heading)


class WindowCapture:
    """PrintWindow 只绘制目标窗口的客户区，画面不经过屏幕采集。"""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.user = user = c.WinDLL("user32", use_last_error=True)
        self.gdi = gdi = c.WinDLL("gdi32", use_last_error=True)
        self.print_window = capture.bind(user, "PrintWindow", w.BOOL, w.HWND, w.HDC, w.UINT)
        self.delete_dc = capture.bind(gdi, "DeleteDC", w.BOOL, w.HDC)
        self.delete_object = capture.bind(gdi, "DeleteObject", w.BOOL, w.HANDLE)
        self.select = capture.bind(gdi, "SelectObject", w.HANDLE, w.HDC, w.HANDLE)
        self.move = capture.bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND,
                                 c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
        create_dc = capture.bind(gdi, "CreateCompatibleDC", w.HDC, w.HDC)
        create_bitmap = capture.bind(gdi, "CreateDIBSection", w.HANDLE, w.HDC, c.c_void_p,
                                     w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD)
        width, height = SIZE
        # BITMAPINFOHEADER，负高度表示从上到下排列。
        header = (c.c_uint32 * 10)(40, width, (-height) & 0xffffffff, 32 << 16 | 1)
        self.dc = create_dc(None)
        if not self.dc:
            raise c.WinError(c.get_last_error())
        self.bits = c.c_void_p()
        self.bitmap = create_bitmap(self.dc, header, 0, c.byref(self.bits), None, 0)
        if not self.bitmap:
            self.delete_dc(self.dc)
            raise c.WinError(c.get_last_error())
        self.old = self.select(self.dc, self.bitmap)

    def place(self, x, y):
        # HWND_BOTTOM, SWP_NOACTIVATE | SWP_NOSIZE
        if not self.move(self.hwnd, 1, x, y, 0, 0, 0x11):
            raise c.WinError(c.get_last_error())

    def grab(self):
        length = SIZE[0] * SIZE[1] * 4
        for flags in (3, 1):  # PW_CLIENTONLY | PW_RENDERFULLCONTENT，再尝试普通客户区绘制
            c.memset(self.bits, 0, length)
            if self.print_window(self.hwnd, self.dc, flags):
                image = Image.frombytes("RGB", SIZE, c.string_at(self.bits, length), "raw", "BGRX")
                # 状态栏背景固定，确认客户区已实际绘制。
                if image.getpixel((640, 790)) == (21, 28, 40):
                    return image
        raise CaptureError("PrintWindow 未返回完整地图客户区，可指定 --position 后重试")

    def close(self):
        self.select(self.dc, self.old)
        self.delete_object(self.bitmap)
        self.delete_dc(self.dc)


class CaptureError(RuntimeError):
    pass


def scenes(window):
    def filter_group():
        index = next(i for i, group in enumerate(window.filter_actions) if len(group) > 1)
        window.click_filter(index)

    def nearby():
        window.recenter()
        window.show_tab("nearby")
        window.refresh_nearby()

    def select_nearest():
        window.select_point(window.nearby_list.points[0])

    def marker():
        window.recenter()
        window.edit_marker(window.fix.x + 140, window.fix.y + 65)
        window.marker_name.set("下次来这里")

    return (
        ("layers", "main", 5, [(0, window.recenter), (0, lambda: window.show_tab("layers")),
                               (1.3, filter_group), (3.5, filter_group)]),
        ("search", "search", 4, [(0, lambda: window.show_tab("search")),
                                 (1, lambda: window.query.set("宝箱")), (2, window.jump_first)]),
        ("nearby_done", "nearby", 2.6, [(0, nearby), (1.4, select_nearest),
                                        (3.5, window.toggle_selected)]),
        ("marker", "marker", 5, [(0, lambda: window.show_tab("markers")), (1, marker),
                                 (2.6, window.commit_marker)] +
         [(3.3 + i / FPS, lambda: window.adjust_zoom(.16)) for i in range(30)]),
    )


def record(out, position, screenshots_only=False):
    capture.configure_process()
    worker = FakeWorker()
    out.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=out) as temporary, capture.suppress_startup_activation():
        settings = {**config.DEFAULTS, "geometry": f"{SIZE[0]}x{SIZE[1]}+-4000+0",
                    "calibration": {}, "zoom": .95}
        root = tk.Tk()
        window_capture = None
        try:
            root.withdraw()
            with patch.object(ui, "UserStore", lambda: UserStore(Path(temporary) / "user.json")):
                window = ui.MapWindow(root, settings, worker)
            root.protocol("WM_DELETE_WINDOW", lambda: None)
            # CBT 钩子在整个录制和销毁期间阻止本线程激活窗口。
            root.update_idletasks()
            hwnd = capture.ancestor(root.winfo_id(), 2)
            set_noactivate(hwnd, True)
            dark_title(hwnd)
            window_capture = WindowCapture(hwnd)
            first_position = position or (-4000, 0)
            window_capture.place(*first_position)
            root.deiconify()
            root.update_idletasks()
            capture.show_window(hwnd, 4)  # SW_SHOWNOACTIVATE
            window_capture.place(*first_position)
            window.region_picker.set(REGION)
            window.choose(REGION)
            for _ in range(8):
                root.update()
                sleep(.02)
            if (root.winfo_width(), root.winfo_height()) != SIZE:
                raise RuntimeError("地图窗口尺寸与录制尺寸不一致")
            try:
                window_capture.grab()
            except CaptureError:
                if position is not None:
                    raise
                width, height = root.winfo_screenwidth(), root.winfo_screenheight()
                window_capture.place(max(0, width - SIZE[0] - 10),
                                     max(0, (height - SIZE[1]) // 2))
                for _ in range(5):
                    root.update()
                    sleep(.04)
                window_capture.grab()
                print("离屏抓取不可用，已将录制窗口置于屏幕右侧、其他窗口下方。", flush=True)

            def take_scene(scene_number, name, screenshot, shot_at, actions, write):
                start = perf_counter()
                pending = iter(actions)
                action = next(pending, None)
                for index in range(SECONDS * FPS):
                    t = index / FPS
                    worker.t = (scene_number * SECONDS + t) * .46
                    while action and action[0] <= t:
                        action[1]()
                        action = next(pending, None)
                    if not screenshots_only:
                        sleep(max(0, start + t - perf_counter()))
                    elif index % 2 == 0:
                        sleep(.021)
                    root.update()
                    if capture.foreground() == hwnd:
                        raise RuntimeError("录制窗口意外获得前台，已终止")
                    shot = index == round(shot_at * FPS)
                    if write or shot:
                        image = window_capture.grab()
                        if shot:
                            image.save(DOCS / f"screenshot-{screenshot}.png", optimize=True)
                        if write:
                            write(image.tobytes())
                print(f"{name}: {perf_counter() - start:.2f} s", flush=True)

            for scene_number, scene in enumerate(scenes(window)):
                if screenshots_only:
                    take_scene(scene_number, *scene, None)
                else:
                    with frames(out / f"demo_{scene[0]}.mp4", SIZE) as write:
                        take_scene(scene_number, *scene, write)
        finally:
            if window_capture:
                window_capture.close()
            root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--position", nargs=2, type=int, metavar=("X", "Y"),
                        help="指定录制坐标，默认先试离屏，再试屏幕右侧")
    parser.add_argument("--screenshots-only", action="store_true")
    args = parser.parse_args()
    record(args.out, args.position, args.screenshots_only)
