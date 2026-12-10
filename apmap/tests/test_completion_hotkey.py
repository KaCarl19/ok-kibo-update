from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock

from bsm.poi import POIIndex, Point
from bsm.render import METERS_PER_PIXEL
from bsm.store import UserStore, sanitize
from bsm.ui import DONE_RADIUS_METERS, DONE_UNDO_SECONDS, MapWindow, nearest_done_candidate


def fix(region):
    return SimpleNamespace(region=region, x=0, y=0)


class CompletionHotkeyTests(unittest.TestCase):
    def test_candidate_respects_filters_done_region_and_radius(self):
        for region, scale in METERS_PER_PIXEL.items():
            with self.subTest(region=region):
                close = Point("close", "宝箱", "宝箱", (DONE_RADIUS_METERS - 1) / scale, 0)
                far = Point("far", "宝箱", "宝箱", (DONE_RADIUS_METERS + 1) / scale, 0)
                hidden = Point("hidden", "乌咪", "乌咪", 1, 0)
                done = Point("done", "宝箱", "宝箱", 2, 0)
                index = POIIndex([close, far, hidden, done])
                filters = {"乌咪": False}
                candidate = nearest_done_candidate(index, fix(region), region, filters, {"done"})
                self.assertEqual(candidate[0], close)
                self.assertAlmostEqual(candidate[1], DONE_RADIUS_METERS - 1)
                for position, completed in ((None, set()), (fix("other"), set()),
                                            (fix(region), {"close", "done"})):
                    self.assertIsNone(nearest_done_candidate(index, position, region, filters, completed))

    def test_second_press_prefers_candidate_and_undo_expires(self):
        with TemporaryDirectory() as directory:
            window = MapWindow.__new__(MapWindow)
            window.region = "xysg"
            window.fix = fix(window.region)
            window.selected = window.last_hotkey_mark = None
            window.undo_stack = deque()
            window.store = UserStore(Path(directory) / "user.json")
            window.schedule_save = Mock()
            window.refresh_completion = Mock()
            window.show_done_feedback = Mock()
            first = Point("a", "宝箱", "宝箱", 5, 0)
            second = Point("b", "乌咪", "乌咪", 10, 0)
            window.pois = {window.region: POIIndex([first, second])}
            window.mark_nearby_done(1)
            window.mark_nearby_done(2)
            self.assertEqual(window.done, {"a", "b"})
            window.fix = None
            window.mark_nearby_done(3)
            self.assertEqual(window.done, {"a", "b"})
            window.fix = fix(window.region)
            unrelated_edit = (window.region, "elsewhere", False)
            window.undo_stack.append(unrelated_edit)
            window.mark_nearby_done(2 + DONE_UNDO_SECONDS)
            self.assertEqual(window.done, {"a"})
            self.assertEqual(list(window.undo_stack), [(window.region, "a", False), unrelated_edit])
            window.mark_nearby_done(20)
            window.mark_nearby_done(21 + DONE_UNDO_SECONDS)
            self.assertEqual(window.done, {"a", "b"})
            self.assertEqual(window.schedule_save.call_count, 4)

    def test_space_skips_entries(self):
        window = SimpleNamespace(selected=Point("a", "宝箱", "宝箱", 0, 0),
                                 toggle_selected=Mock())
        for widget in (Mock(spec=tk.Entry), Mock(spec=ttk.Entry)):
            self.assertIsNone(MapWindow.done_space(window, SimpleNamespace(widget=widget)))
        window.toggle_selected.assert_not_called()
        self.assertEqual(MapWindow.done_space(window, SimpleNamespace(widget=object())), "break")
        window.toggle_selected.assert_called_once()

    def test_combo_validation_and_conflicts(self):
        button, notice, binding = Mock(), Mock(), Mock()
        window = SimpleNamespace(hotkey_control=lambda _: ([button], notice, binding),
                                 hotkey_capture="done_hotkey", overlay_changed=Mock(),
                                 overlay=SimpleNamespace(settings={"hotkey": "Ctrl+Alt+M",
                                                                   "done_hotkey": "Ctrl+Alt+D"}))
        MapWindow.apply_hotkey_combo(window, "done_hotkey", None)
        notice.set.assert_called_with("请使用 Ctrl 或 Alt 搭配字母、数字或 F1–F12")
        MapWindow.apply_hotkey_combo(window, "done_hotkey", "Ctrl+Alt+M")
        notice.set.assert_called_with("快捷键被占用")
        binding.start.assert_not_called()
        binding.start.return_value = False
        MapWindow.apply_hotkey_combo(window, "done_hotkey", "Alt+Shift+F10")
        binding.start.assert_called_once_with("Alt+Shift+F10")
        button.update_label.assert_not_called()
        notice.set.assert_called_with("快捷键被占用")
        self.assertEqual(window.overlay.settings["done_hotkey"], "Ctrl+Alt+D")
        window.overlay_changed.assert_not_called()
        binding.start.return_value = True
        MapWindow.apply_hotkey_combo(window, "done_hotkey", "Alt+Shift+F10")
        self.assertEqual(window.overlay.settings["done_hotkey"], "Alt+Shift+F10")
        button.update_label.assert_called_once_with("Alt+Shift+F10")
        window.overlay_changed.assert_called_once()

    def test_store_sanitizes_and_round_trips_combos(self):
        for overlay, expected in (({"done_hotkey": "XX"}, "Ctrl+Alt+D"),
                                  ({"done_hotkey": "m"}, "Ctrl+Alt+D"),
                                  ({"hotkey": "D"}, "Ctrl+Alt+M"),
                                  ({"hotkey": "Shift+Alt+F12", "done_hotkey": "alt+shift+f12"}, "Ctrl+Alt+D"),
                                  ({"done_hotkey": " k "}, "Ctrl+Alt+K"),
                                  ({"done_hotkey": "shift+ctrl+2"}, "Ctrl+Shift+2")):
            with self.subTest(overlay=overlay), TemporaryDirectory() as directory:
                path = Path(directory) / "user.json"
                store = UserStore(path)
                store.data = sanitize({"overlay": overlay})
                store.save()
                self.assertEqual(UserStore(path).data["overlay"]["done_hotkey"], expected)
