"""Round 50 palette and desktop interaction regressions."""
import gc
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bsm import widgets
from bsm.poi import Point
from bsm.theme import PALETTES
import test_ui_smoke as smoke


def luminance(color):
    channels = [int(color[i:i+2], 16) / 255 for i in (1, 3, 5)]
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
    return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))


def contrast(first, second):
    dark, light = sorted((luminance(first), luminance(second)))
    return (light + .05) / (dark + .05)


class PaletteTests(unittest.TestCase):
    def test_contrast(self):
        surfaces = ("PANEL", "FIELD", "SELECTED")
        pairs = [(fg, bg) for fg in ("TEXT", "MUTED", "HINT") for bg in surfaces]
        pairs += [("PRIMARY_TEXT", "ACCENT"), ("PRIMARY_TEXT", "PRIMARY_HOVER"),
                  ("ON_TEXT", "ON_FILL"), ("ON_TEXT", "ON_HOVER"),
                  ("DANGER_TEXT", "DANGER"), ("DANGER_TEXT", "DANGER_HOVER"),
                  ("ACCENT_TEXT", "SEGMENT_ON")]
        for name, palette in PALETTES.items():
            for fg, bg in pairs:
                with self.subTest(theme=name, foreground=fg, background=bg):
                    self.assertGreaterEqual(contrast(palette[fg], palette[bg]), 4.5)
            for group, color in palette["GROUPS"].items():
                for bg in surfaces:
                    with self.subTest(theme=name, group=group, background=bg):
                        self.assertGreaterEqual(contrast(color, palette[bg]), 4.5)
            for dot in ("STATUS_OK", "STATUS_WAIT", "STATUS_OFF"):
                for bg in ("PANEL", "STATUS"):
                    with self.subTest(theme=name, dot=dot, background=bg):
                        self.assertGreaterEqual(contrast(palette[dot], palette[bg]), 3)


class DesktopTests(unittest.TestCase):
    setUp = smoke.UISmokeTests.setUp
    destroy = smoke.UISmokeTests.destroy
    check_callbacks = smoke.UISmokeTests.check_callbacks
    dispatch = smoke.UISmokeTests.dispatch
    flush_geometry = smoke.UISmokeTests.flush_geometry

    @classmethod
    def tearDownClass(cls):
        # 在 Tk 主线程回收控件引用环，避免后续 HTTP 测试线程触发 Tk 析构。
        gc.collect()

    def test_pill_release_cancel_and_disabled(self):
        clicked = []
        pill = widgets.Pill(self.root, lambda: clicked.append(True), "测试")
        self.dispatch(pill, "<ButtonPress-1>")
        self.dispatch(pill, "<ButtonRelease-1>", x=-1)
        self.assertEqual(clicked, [])
        self.dispatch(pill, "<ButtonPress-1>")
        self.dispatch(pill, "<ButtonRelease-1>")
        self.assertEqual(clicked, [True])
        pill.set_enabled(False)
        self.dispatch(pill, "<ButtonPress-1>")
        self.dispatch(pill, "<ButtonRelease-1>")
        self.dispatch(pill, "<Return>")
        self.assertEqual(clicked, [True])

    def test_segmented_keyboard_skips_disabled_slot(self):
        selected = []
        control = widgets.Segmented(self.root, (("a", "甲"), ("b", "乙"), ("c", "丙")),
                                    selected.append, disabled_keys={"b"})
        self.assertEqual(int(control.cget("takefocus")), 1)
        self.assertEqual(self.dispatch(control, "<Right>"), "break")
        self.assertEqual(self.dispatch(control, "<Left>"), "break")
        self.assertEqual(selected, ["c", "a"])

    def test_dark_list_empty_and_search_clear(self):
        self.map_at_minimum()
        self.win.show_tab("search")
        self.root.update_idletasks()
        canvas = self.win.search_list.canvas
        texts = [canvas.itemcget(item, "text") for item in canvas.find_all() if canvas.type(item) == "text"]
        self.assertIn("搜索当前地图", texts)
        self.win.query.set("测试")
        clear = self.win.search_box.clear_button
        self.assertEqual(clear.winfo_manager(), "pack")
        self.dispatch(clear, "<Return>")
        self.assertEqual(self.win.query.get(), "")
        self.assertFalse(clear.winfo_manager())

    def test_marker_delete_undo(self):
        window = self.win
        region = window.region
        entry = window.store.add_marker(region, "塔", 50, 50)
        window.select_point(Point(entry["id"], "塔", "自定义标记", 50, 50))
        window.delete_marker()
        self.assertEqual(window.store.markers(region), [])
        self.assertEqual(window.marker_feedback.get(), "已删除标记「塔」")
        self.assertEqual(window.undo_marker_button.winfo_manager(), "pack")
        self.assertEqual(window.undo_last(), "break")
        self.assertEqual(window.store.markers(region), [entry])
        self.assertIsNone(window.marker_undo_timer)

    def test_detail_collapses_and_notice_dismisses(self):
        window = self.win
        self.assertFalse(window.detail_text.winfo_manager())
        window.select_point(smoke.POINT)
        self.assertIn("未完成", window.detail.get())
        self.assertEqual(window.detail_text.winfo_manager(), "pack")
        window.select_point(None)
        self.assertFalse(window.detail_text.winfo_manager())
        self.assertFalse(window.detail_actions.winfo_manager())
        window.store.notice = "已从备份恢复"
        window.show_store_notice()
        banner = window.notice_banner
        self.assertEqual(banner.winfo_manager(), "place")
        close = smoke.UISmokeTests.pills(banner, "×")[0]
        self.dispatch(close, "<Return>")
        self.assertIsNone(window.notice_banner)
        self.assertFalse(banner.winfo_exists())

    def map_at_minimum(self):
        self.win.ensure_sidebar()
        width, height = self.root.minsize()
        self.root.geometry(f"{width}x{height}+4000+0")
        self.root.after_cancel(self.win.poll_timer)
        self.win.poll_timer = None
        self.root.deiconify()
        self.flush_geometry()

    def test_tabs_fit_at_minimum_size(self):
        for scale in (1, 1.5):
            with self.subTest(scale=scale):
                # Rebuild on a new Tk interpreter so font and widget scaling use the same DPI.
                if scale != 1:
                    self.destroy()
                    self.run_layout_at_scale(scale)
                else:
                    self.check_tab_layout()

    def run_layout_at_scale(self, scale):
        from bsm import config, ui
        self.root = tk.Tk()
        self.root.withdraw()
        self.closed = False
        self.root.tk.call("tk", "scaling", scale * 96 / 72)
        self.worker = smoke.FakeWorker(5, smoke.REGION)
        self.win = ui.MapWindow(self.root, config.load(), self.worker, smoke.FakeLan,
                                smoke.FakeHotkey(), smoke.FakeHotkey())
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        if self.root.minsize() != (round(widgets.px(580)), round(widgets.px(620))):
            self.skipTest("屏幕太小，软件把最小窗口缩到了屏幕以内，这时本来就摆不全（GitHub 的打包机是 1024×768）")
        self.check_tab_layout()

    def check_tab_layout(self):
        self.map_at_minimum()
        window = self.win
        window.select_point(smoke.POINT)
        for key, frame in window.tab_frames.items():
            with self.subTest(tab=key):
                window.show_tab(key)
                self.root.update_idletasks()
                self.assertLessEqual(frame.winfo_reqwidth(), window.sidebar.winfo_width())
                self.assertGreater(frame.winfo_height(), 1)
                self.assert_fit(frame)
                self.assertTrue(window.detail_text.winfo_ismapped())
        window.edit_marker(50, 50)
        window.marker_name.set("")
        window.commit_marker()
        self.root.update_idletasks()
        self.assertEqual(window.marker_error.cget("text"), "名称不能为空")
        self.assert_fit(window.marker_tab)

    def assert_fit(self, parent):
        for widget in parent.winfo_children():
            if widget.winfo_manager() not in ("pack", "grid"):
                continue
            if isinstance(widget, widgets.Pill):
                self.assertGreaterEqual(widget.winfo_width() + 1, widget.winfo_reqwidth(), widget.label)
                self.assertGreaterEqual(widget.winfo_height() + 1, widget.winfo_reqheight(), widget.label)
            self.assert_fit(widget)

    def test_twenty_presets_scroll(self):
        self.map_at_minimum()
        window = self.win
        window.route_presets = {
            str(i): {"region": window.region, "name": f"路线 {i}", "author": "作者", "strokes": []}
            for i in range(20)
        }
        window.show_tab("routes")
        self.root.update_idletasks()
        self.assertEqual(len(window.preset_rows.winfo_children()), 20)
        canvas = window.preset_canvas
        self.assertLess(canvas.yview()[1], 1)
        window.scroll_canvas_by_wheel(canvas, SimpleNamespace(delta=-120))
        self.assertGreater(canvas.yview()[0], 0)

    def test_catch_viewer_previous_next(self):
        window = self.win
        window.sweep.catches.extend(
            {"id": name, "name": name, "prefix": "异色", "day": "2026-12-03",
             "time": time, "region": window.region, "image": None}
            for name, time in (("甲", "12:00"), ("乙", "13:00"))
        )
        with patch.object(window, "start_catch_preview"):
            window.open_catch_viewer()
            self.assertFalse(window.catch_prev.enabled)
            self.dispatch(window.catch_next, "<Return>")
            self.assertEqual(window.catch_choice.current(), 1)
            self.assertFalse(window.catch_next.enabled)
            self.dispatch(window.catch_prev, "<Return>")
            self.assertEqual(window.catch_choice.current(), 0)
