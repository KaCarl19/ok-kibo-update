"""每张地图分别记住缩放：村子默认放大，手动调过的值按区域保留，回到野外不受影响。"""
import queue
import tempfile
from pathlib import Path
from threading import Event
import tkinter as tk
import unittest
from unittest import mock

import bsm.ui as ui
from bsm.locator import Fix
from bsm.store import UserStore


class Worker:
    def __init__(self):
        self.events, self.selection, self.stop = queue.SimpleQueue(), queue.SimpleQueue(), Event()

    def drain(self):
        while True:
            try:
                yield self.events.get_nowait()
            except queue.Empty:
                return


class NoHotkey:
    events = queue.SimpleQueue()

    def start(self, letter):
        pass


class RegionZoomTests(unittest.TestCase):
    def test_zoom_is_remembered_per_region(self):
        with tempfile.TemporaryDirectory() as directory:
            root = tk.Tk()
            root.withdraw()
            try:
                with mock.patch.object(ui, "UserStore", lambda: UserStore(Path(directory) / "user.json")):
                    win = ui.MapWindow(root, {"region": "auto", "zoom": 0.6, "geometry": "900x600+0+0", "hz": 5},
                                       Worker(), lambda *a, **k: None, NoHotkey())

                def arrive(region):
                    win.worker.events.put(("frame", (0, Fix(region, 4100, 4100, 1.7, .8, .2), "已定位", 5, 5, 0)))
                    win.poll()

                arrive("xysg")
                self.assertAlmostEqual(win.zoom, 0.6)
                arrive("xll")  # 第一次进村：默认放大
                self.assertAlmostEqual(win.zoom, 1.2)
                self.assertAlmostEqual(win.overlay.settings["zoom"], 1.0)
                win.zoom, win.overlay.settings["zoom"] = 1.5, 0.8  # 在村里手动调整
                arrive("fls")  # 回到野外：不受村子缩放影响
                self.assertAlmostEqual(win.zoom, 0.6)
                self.assertAlmostEqual(win.overlay.settings["zoom"], 0.5)
                arrive("xll")  # 再进村：沿用刚才手动调的值
                self.assertAlmostEqual(win.zoom, 1.5)
                self.assertAlmostEqual(win.overlay.settings["zoom"], 0.8)
                win.worker.stop.set()
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
