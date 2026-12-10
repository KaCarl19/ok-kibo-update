from collections import deque
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from app import SweepSampler
from bsm.automark import (AutoMarkMonitor, CATEGORIES_BY_HINT, classify_toasts, exp_popup_region,
                         has_exp_badge, has_pickup_text, parse_exp)
from bsm.poi import POIIndex, Point
from bsm.render import METERS_PER_PIXEL
from bsm.store import UserStore, sanitize
from bsm.ui import MapWindow, nearest_auto_candidate


def badge():
    image = np.full((205, 384, 3), (110, 90, 60), np.uint8)
    cv2.circle(image, (192, 48), 54, (48, 30, 18), 4)
    cv2.putText(image, "16", (175, 52), cv2.FONT_HERSHEY_SIMPLEX, .8, (230, 230, 230), 2)
    cv2.putText(image, "400/3800", (144, 155), cv2.FONT_HERSHEY_SIMPLEX, .6, (230, 230, 230), 2)
    return image


class AutoMarkTests(unittest.TestCase):
    def test_parse_and_classify(self):
        for text, expected in (
            ("16星识等级·400/3800", (400, 3800)), ("16640/3800", (640, 3800)),
            ("星识等级420/5800", (420, 5800)), ("1在星识等490/3800", (490, 3800)),
            (["16", "犀识等级", "１４１０／４８００"], (1410, 4800)),
            ("12/300", None), ("1410/4800", None), ("星识等级", None),
        ):
            self.assertEqual(parse_exp(text), expected, text)
        for text, hint in (
            ("见习猎人短刀 x1", "chest"), ("卓行先锋耳饰 x1", "chest"),
            ("巡林者之披 x1", "chest"), ("精致的贝壳 x4", "puzzle_loot"), ("尤尼 x400", "chest"),
            ("星识经验 x20", "chest"), ("X元素微粒 x1", "chest"), ("…·荧 x1", "puzzle_loot"),
            ("潮水的回声．烁xl", "puzzle_loot"),
            ("尘石 x5 软木 x1 甜语果 x2 纤维 x1 普通的星脉结晶", None),
            ("尤尼 x400 星律·弗利斯城邦 x1", "astraxiom"),
            ("星律．新芽山合xl", "astraxiom"), ("星律．新芽合", "astraxiom"),
            ("用以平衡地脉能量分布的准则。", "astraxiom"),
            ("快捷阅读", "reading"), ("快睫阅读", "reading"),
            ("快阅读", "reading"), ("快0读", "reading"), ("获得 捷厠读", "reading"),
            ("捷厠读", None), ("获得精装典籍", None), ("阅读任务", None),
            ("美食更胜言语", None), ("菜鸡 新星1 8/10", None), ("星律等级", None),
        ):
            self.assertEqual(classify_toasts(text), hint, text)

    def test_badge_region_and_precheck(self):
        self.assertEqual(exp_popup_region(1920, 1080), (768, 0, 384, 205))
        self.assertEqual(exp_popup_region(2560, 1080), (1088, 0, 384, 205))
        self.assertTrue(has_exp_badge(badge()))
        self.assertFalse(has_exp_badge(np.zeros_like(badge())))

    def test_episode_gap_hint_window_and_fresh_fix(self):
        monitor = AutoMarkMonitor()
        self.assertFalse(monitor.observe(4, True, 0))
        self.assertFalse(monitor.observe(5, True, 5))
        monitor.observe(6, False, 6)
        self.assertFalse(monitor.observe(7.4, True, 7.4))
        monitor.observe(8, False, 8)
        self.assertTrue(monitor.observe(9.5, True, 8))
        monitor.start(9.5)
        self.assertIsNone(monitor.observe_toast(9.5, "chest"))
        self.assertIsNone(monitor.observe_toast(10, "astraxiom"))
        self.assertIsNone(monitor.observe_toast(11, "astraxiom"))
        self.assertIsNone(monitor.finish(12.4))
        self.assertEqual(monitor.finish(12.5), ("exp", 9.5, "astraxiom"))
        self.assertIsNone(monitor.finish(13))
        self.assertFalse(monitor.observe(13, True, 13))

    def test_toast_gap_tracks_last_sighting_per_kind(self):
        monitor = AutoMarkMonitor()
        self.assertEqual(monitor.observe_toast(0, "reading"), "reading")
        self.assertEqual(monitor.observe_toast(1, "astraxiom"), "astraxiom")
        self.assertIsNone(monitor.observe_toast(4, "reading"))
        self.assertIsNone(monitor.observe_toast(8, "reading"))
        self.assertEqual(monitor.observe_toast(12.1, "reading"), "reading")

    def test_puzzle_exp_window(self):
        for exp_time in (7, 10, 13, 14):
            with self.subTest(exp_time=exp_time):
                monitor = AutoMarkMonitor()
                if exp_time <= 10:
                    monitor.observe(exp_time, True, None)
                self.assertIsNone(monitor.observe_toast(10, "puzzle_loot", "anchor"))
                if exp_time > 10:
                    monitor.observe(exp_time, True, None)
                self.assertIsNone(monitor.finish_puzzle(14))
                monitor.observe_toast(14, "puzzle_loot", "later")
                self.assertIsNone(monitor.finish_puzzle(18))

        # 宝箱战利品在经验弹窗后 15 秒内陆续出现，不算解谜。
        monitor = AutoMarkMonitor()
        monitor.observe(0, True, 0)
        monitor.observe(0.2, False, 0.2)
        self.assertIsNone(monitor.observe_toast(9, "puzzle_loot", "chest loot"))
        self.assertIsNone(monitor.finish_puzzle(20))

        monitor = AutoMarkMonitor()
        monitor.observe(-5.01, True, -5.01)
        monitor.observe(-5, False, -5)
        monitor.observe_toast(10, "puzzle_loot", "anchor")
        monitor.observe_toast(11, "puzzle_loot", "later")
        self.assertIsNone(monitor.finish_puzzle(13.99))
        self.assertTrue(monitor.observe(14.01, True, 14.01))
        monitor.start(14.01)
        self.assertEqual(monitor.finish_puzzle(14.01), (10, "anchor"))
        self.assertIsNone(monitor.finish_puzzle(15))
        self.assertEqual(monitor.finish(18), ("exp", 14.01, None))

    def test_named_toast_suppresses_puzzle_loot(self):
        for named_at, loot_at in ((10, 11), (12, 10)):
            with self.subTest(named_at=named_at, loot_at=loot_at):
                monitor = AutoMarkMonitor()
                for when, hint in sorted(((named_at, "astraxiom"), (loot_at, "puzzle_loot"))):
                    monitor.observe_toast(when, hint, "anchor")
                self.assertIsNone(monitor.finish_puzzle(20))
        self.assertIn("乌咪", CATEGORIES_BY_HINT["puzzle_loot"])

    def test_sampler_gates_ocr_and_emits_once(self):
        top = badge()
        pickup = np.zeros((605, 634, 3), np.uint8)
        self.assertFalse(has_pickup_text(pickup))
        cv2.putText(pickup, "PICKUP", (30, 260), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
        self.assertTrue(has_pickup_text(pickup))
        capture = Mock()
        capture.grab_client.side_effect = lambda *, region: top if region[1] == 0 else pickup
        sampler = SweepSampler(capture, SimpleQueue())
        sampler.ocr = Mock(unavailable=False)
        sampler.ocr.recognize.side_effect = lambda frame: (
            "星律·弗利斯城邦 x1" if np.shares_memory(frame, pickup) else "星识等级420/5800")
        snapshot = (101, (0, 0, 1920, 1080), None)
        fix = SimpleNamespace(region="xysg", x=0, y=0)
        blank = np.zeros_like(top)
        top = blank
        sampler.sample_auto(0, snapshot, fix, 2, (True, (10, 300, 40, 40)))
        sampler.ocr.recognize.assert_not_called()
        top = badge()
        for step in range(1, 15):
            sampler.sample_auto(step * .41, snapshot, fix, 2, (True, None))
        event, (generation, anchor, hint, _) = sampler.events.get_nowait()
        self.assertEqual((event, generation, anchor, hint), ("auto_done", 2, fix, "astraxiom"))
        self.assertTrue(sampler.events.empty())
        capture.grab_client.return_value = None
        capture.grab_client.side_effect = None
        sampler.ocr.recognize.reset_mock()
        sampler.sample_auto(10, snapshot, fix, 2, (True, None))
        sampler.ocr.recognize.assert_not_called()

    def test_sampler_standalone_toasts_require_fresh_fix(self):
        capture = Mock()
        blank = np.zeros((205, 384, 3), np.uint8)
        capture.grab_client.side_effect = lambda *, region: blank if region[1] == 0 else badge()
        sampler = SweepSampler(capture, SimpleQueue())
        sampler.ocr = Mock(unavailable=False)
        sampler.ocr.recognize.side_effect = ["快捷阅读", "快0读", "星律．新芽合"]
        snapshot = (101, (0, 0, 1920, 1080), None)
        fix = SimpleNamespace(region="xysg", x=0, y=0)
        with patch("app.has_pickup_text", return_value=True):
            for now, anchor in ((0, None), (1, fix), (1.2, fix), (2, fix), (6, None), (7, fix)):
                sampler.sample_auto(now, snapshot, anchor, 2, (True, None))
        self.assertEqual(sampler.events.get_nowait(), ("auto_done", (2, fix, "reading", 1)))
        self.assertEqual(sampler.events.get_nowait(), ("auto_done", (2, fix, "astraxiom", 7)))
        self.assertTrue(sampler.events.empty())

    def test_sampler_puzzle_uses_original_fix(self):
        capture = Mock()
        blank = np.zeros_like(badge())
        capture.grab_client.side_effect = lambda *, region: blank if region[1] == 0 else badge()
        sampler = SweepSampler(capture, SimpleQueue())
        sampler.ocr = Mock(unavailable=False)
        sampler.ocr.recognize.return_value = "披荆斩棘·荧 x1"
        snapshot = (101, (0, 0, 1920, 1080), None)
        fix = SimpleNamespace(region="xysg", x=1, y=2)
        with patch("app.has_pickup_text", return_value=True):
            sampler.sample_auto(10, snapshot, fix, 2, (True, None))
            for now in (11, 12, 13, 13.5):
                sampler.sample_auto(now, snapshot, None, 2, (True, None))
            self.assertTrue(sampler.events.empty())
            sampler.sample_auto(14, snapshot, None, 2, (True, None))
        self.assertEqual(sampler.events.get_nowait(), ("auto_done", (2, fix, "puzzle_loot", 14)))
        self.assertTrue(sampler.events.empty())

    def test_candidates(self):
        puzzles = {"奇波解谜", "解谜(雷)", "解谜(风)", "解谜(水)"}
        self.assertEqual(CATEGORIES_BY_HINT["puzzle_loot"], puzzles | {"乌咪"})
        self.assertEqual(CATEGORIES_BY_HINT["chest"], puzzles | {"宝箱", "乌咪"})
        self.assertEqual(CATEGORIES_BY_HINT["reading"], {"阅读物", "精装典籍", "信件", "乌咪"})
        fix = SimpleNamespace(region="xysg", x=0, y=0)
        points = [
            Point(str(i), label, label, meters / METERS_PER_PIXEL["xysg"], 0)
            for i, (label, meters) in enumerate((("自定义标记", 1), ("乌咪", 2), ("星律", 3),
                                                  ("奇波解谜", 4), ("宝箱", 5), ("信件", 6),
                                                  ("信件", 21), ("特殊奇波", 1)))
        ]
        index = POIIndex(points)
        for hint, expected in ((None, 1), ("astraxiom", 2), ("chest", 1), ("reading", 1),
                               ("puzzle_loot", 1)):
            self.assertEqual(nearest_auto_candidate(index, fix, "xysg", {}, set(), hint)[0],
                             points[expected])
        self.assertEqual(nearest_auto_candidate(index, fix, "xysg", {"奇波解谜": False},
                                                {"1"}, "chest")[0], points[4])
        self.assertEqual(nearest_auto_candidate(index, fix, "xysg", {}, {"1"}, "reading")[0],
                         points[5])
        self.assertIsNone(nearest_auto_candidate(index, fix, "xysg", {}, {"1", "5"}, "reading"))
        self.assertIsNone(nearest_auto_candidate(index, fix, "fls", {}, set(), None))

    def test_ui_mark_undo_and_disable(self):
        with TemporaryDirectory() as directory, patch("bsm.ui.perf_counter", return_value=10):
            window = MapWindow.__new__(MapWindow)
            window.region, window.generation = "xysg", 2
            window.fix = SimpleNamespace(region=window.region, x=0, y=0)
            window.store = UserStore(Path(directory) / "user.json")
            window.schedule_save = Mock()
            window.refresh_completion = Mock()
            window.show_done_feedback = Mock()
            window.status = Mock()
            window.selected = None
            window.draw_mode = None
            window.auto_marked, window.auto_undone = set(), {}
            window.undo_stack = deque()
            chest = Point("c", "宝箱", "宝箱", 1, 0)
            book = Point("b", "书", "阅读物", 1, 0)
            window.pois = {window.region: POIIndex([chest, book])}
            window.mark_auto_done(1, window.fix, "chest", 10)
            self.assertEqual(window.done, set())
            window.mark_auto_done(2, window.fix, "chest", 10)
            self.assertEqual(window.done, {"c"})
            window.show_done_feedback.assert_called_once_with("✓ 自动标记：宝箱（0 米）", 10, chest)
            window.undo_last()
            window.mark_auto_done(2, window.fix, "chest", 10)
            self.assertEqual(window.done, set())
            window.mark_auto_done(2, window.fix, "reading", 10)
            self.assertTrue(window.undo_hotkey_mark(11))
            window.mark_auto_done(2, window.fix, "reading", 10)
            self.assertEqual(window.done, set())
            window.auto_undone.clear()
            window.sync_auto_done = Mock()
            window.toggle_auto_done()
            window.mark_auto_done(2, window.fix, None, 10)
            self.assertEqual(window.done, set())

    def test_setting_default_and_transfer(self):
        self.assertIs(sanitize({})["auto_done"], True)
        self.assertIs(sanitize({"auto_done": "false"})["auto_done"], True)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = UserStore(root / "source.json")
            source.data["auto_done"] = False
            source.save()
            self.assertIs(UserStore(source.path).data["auto_done"], False)
            source.export_to(root / "export.json")
            target = UserStore(root / "target.json")
            target.import_from(root / "export.json")
            # 普通进度导入不改本地设置（第 47 轮）；只有显式迁移才采用旧设置。
            self.assertIs(target.data["auto_done"], True)
