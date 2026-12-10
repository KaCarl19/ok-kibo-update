"""回归测试：顶栏按钮不能被换行用的行容器盖住（v1.4.0 开发中出现过整条顶栏空白）。"""
import queue
import tempfile
from pathlib import Path
from threading import Event
import tkinter as tk
import unittest
from unittest import mock

import bsm.ui as ui
from bsm.store import UserStore


class Worker:
    def __init__(self):
        self.events, self.selection, self.stop = queue.SimpleQueue(), queue.SimpleQueue(), Event()

    def drain(self):
        return iter(())

    def start_asset_download(self):
        return False

    def cancel_asset_download(self):
        pass


class ToolbarTests(unittest.TestCase):
    def test_toolbar_widgets_stack_above_their_row_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = tk.Tk()
            root.withdraw()
            try:
                with mock.patch.object(ui, "UserStore", lambda: UserStore(Path(directory) / "user.json")):
                    window = ui.MapWindow(root, {"region": "auto", "zoom": 1, "geometry": "1200x800+0+0",
                                                 "hz": 5}, Worker(), lambda *a, **k: None, None)
                top = window.sidebar_button.master
                for width in (1200, 700, 400):  # 宽窗口一行、窄窗口多行都要检查
                    top.event_generate("<Configure>", width=width, height=40)
                    root.update_idletasks()
                    order = [str(w) for w in top.winfo_children()]  # 堆叠顺序：靠后的在上层
                    for widget in (window.sidebar_button, window.region_picker, window.follow_button,
                                   window.chip, window.overlay_button.master):
                        container = widget.winfo_manager() and widget.pack_info()["in"]
                        self.assertGreater(order.index(str(widget)), order.index(str(container)),
                                           f"{widget} 被 {container} 盖住了（宽度 {width}）")
                window.worker.stop.set()
            finally:
                root.destroy()


if __name__ == "__main__":
    unittest.main()
