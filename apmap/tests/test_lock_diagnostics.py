"""P0-4 合成丢锁与内置日志测试，不访问玩家配置、记录或实机。"""
from concurrent.futures import Future
from itertools import count
import unittest
from unittest.mock import Mock, patch

import numpy as np

import app
from bsm import locator as loc
from test_night_locator import map_levels, minimap, terrain


class LockDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.log = app.LockDiagnostics()
        self.matcher = loc.Matcher({})
        self.tracker = loc.Tracker(self.matcher, "xysg")
        self.fix = loc.Fix("xysg", 512, 512, 1.74, .85, .2)
        self.tracker.visible = self.tracker.matchable = True
        self.tracker.lock(self.fix, 0)
        self.log.sample(0, "已定位", self.tracker)

    def test_relock_counts_gap_repeat_and_final_detail_veto(self):
        frame = np.zeros((17, 20, 3), dtype=np.uint8)[:, ::2]
        with (patch.object(self.matcher, "continuity", return_value=self.fix),
              patch.object(self.tracker, "_recheck_detail", return_value=False) as check):
            for t in (1., 1.5, 3., 3.5, 4.):
                self.assertIsNone(self.tracker.try_continuity_relock(frame, t))
            check.assert_called_once()
        self.assertEqual(self.tracker._relock_counts, {
            "相邻画面相同": 4, "积票1": 2, "积票2": 2, "采样断档": 1, "三拍细节未过": 1})
        self.assertIsNone(self.tracker.local_candidate)
        self.assertFalse(self.tracker.provisional)

    def test_relock_limited_events_do_not_change_location_or_leak_data(self):
        from dataclasses import replace
        values = [None, replace(self.fix, score=.1), replace(self.fix, margin=.01),
                  replace(self.fix, x=3000), self.fix, replace(self.fix, x=600)]
        with patch.object(self.matcher, "continuity", side_effect=values):
            for i in range(6):
                self.assertIsNone(self.tracker.try_continuity_relock(None, 1. + .5*i))
        with self.assertLogs("ok", level="INFO") as log:
            self.tracker.lock(self.fix, 4.)
        line, = log.output
        for name in ("无可用峰", "分数不足", "分差不足", "超出锚点范围", "相邻位移过大"):
            self.assertIn(name+"=1", line)
        self.assertNotIn("512", line)
        self.assertNotIn("xysg", line)
        self.assertEqual(self.tracker._relock_counts, {})

    def test_relock_accepts_third_fresh_hit_even_if_reporting_fails(self):
        with (patch.object(self.matcher, "continuity", return_value=self.fix),
              patch("logging.Logger.info", side_effect=OSError("busy"))):
            for i in range(3):
                hit = self.tracker.try_continuity_relock(np.full((6, 6), i, np.uint8), i+1.)
                self.assertEqual(hit, None if i < 2 else self.fix)
            self.assertTrue(self.tracker.provisional)
            self.assertNotIn("相邻画面相同", self.tracker._relock_counts)
            self.tracker.lock(hit, 3.)
            self.assertEqual(self.tracker.last_fix, hit)

    def test_verification_failures_have_distinct_reasons(self):
        from dataclasses import replace
        for hit, reason in ((None, "无峰"), (replace(self.fix, score=.1), "分数不足"),
                            (replace(self.fix, x=750), "位移超限"), (self.fix, "细节唯一性")):
            tracker = loc.Tracker(self.matcher, "xysg")
            with (patch.object(self.matcher, "local", return_value=hit),
                  patch.object(tracker, "_recheck_detail", return_value=False)):
                self.assertIsNone(tracker.verify_search(self.fix, None, 1., 1., "xysg"))
            self.assertIn(reason, tracker.verify_reason)
            tracker._reset_diagnostics()
            self.assertIsNone(tracker.verify_reason)

    def test_rejected_peak_never_lends_correlation_to_runner_up(self):
        self.tracker.check_peak = loc.PeakEvidence(.85, .19, True)
        self.tracker._note_continuity(self.fix)
        self.assertIsNone(self.tracker.continuity_probe[2])
        self.tracker._note_continuity(None)
        self.assertEqual(self.tracker.continuity_probe[:3], (.85, None, .19))

    def test_continuity_logs_the_same_peak_once(self):
        self.tracker.check_peak = loc.PeakEvidence(.85, .81, False)
        self.tracker._note_continuity(self.fix)
        with self.assertLogs("ok", level="INFO") as logs:
            self.log.sample(1, "未定位", self.tracker)
            self.tracker._reset_diagnostics()
            self.log.sample(8, "未定位", self.tracker)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("续接候选分数/分差/细节相关=0.850/0.200/0.810", logs.output[0])

    def test_weak_local_detail_can_pass_filter_but_fail_bridge(self):
        frame = minimap(np.full((512, 512), 110, np.uint8))
        weak = loc.Fix("xysg", 512, 512, 1.74, .456)
        with (patch.object(self.matcher, "peaks", return_value=[weak]),
              patch.object(self.matcher, "detail_correlation", return_value=.629),
              self.assertLogs("ok", level="INFO") as logs):
            hit, state, _ = self.tracker.step(frame, .125)
            self.log.sample(.125, state, self.tracker)
        self.assertEqual(hit, self.fix)
        self.assertEqual(state, "跟踪中(弱)")
        self.assertIn("弱峰细节不足以续接", logs.output[0])
        self.assertIn("跟踪否决=否", logs.output[0])

    def test_veto_survives_different_continuity_result(self):
        frame = minimap(np.full((512, 512), 110, np.uint8))
        with (patch.object(self.matcher, "peaks", return_value=[self.fix]),
              patch.object(self.matcher, "detail_correlation", side_effect=[.21, .82, .82]),
              self.assertLogs("ok", level="INFO") as logs):
            _, state, _ = self.tracker.step(frame, .125)
            self.assertEqual(state, "跟踪中(弱)")
            self.log.sample(.125, state, self.tracker)
        self.assertEqual(len(logs.records), 1)
        for field in ("状态=跟踪中(弱)", "原因=局部细节否决", "局部峰=0.850", "细节相关=0.210",
                      "跟踪否决=是", "可见=是", "雾占比=0.000", "可用占比=1.000",
                      "复核峰/相关=0.850/0.820", "全局=未执行"):
            self.assertIn(field, logs.output[0])

    def test_stationary_edge_brightness_can_lose_without_veto(self):
        gray = np.clip(118 + 16 * terrain(12), 30, 210).astype(np.uint8)
        tracker = loc.Tracker(loc.Matcher({"xysg": map_levels(gray)}), "xysg")
        tracker.lock(self.fix, 0)
        frame = minimap(gray, .66, (36, 36, 36))
        self.assertEqual(tracker.step(frame, .125)[1], "已定位")
        yy, xx = np.ogrid[:290, :310]
        radius = np.hypot(xx - 153, yy - 145)
        frame[(radius > 82) & (radius < 114) & (xx < 153)] += 80
        with self.assertLogs("ok", level="INFO") as logs:
            _, state, _ = tracker.step(frame, .25)
            self.log.sample(.25, state, tracker)
        self.assertTrue(tracker.visible and tracker.matchable)
        self.assertLess(tracker.local_peak.score, loc.WEAK_TRACK_SCORE)
        self.assertGreater(tracker.local_peak.correlation, loc.DETAIL_MIN_CORRELATION)
        self.assertIn("跟踪否决=否", logs.output[0])
        self.assertIn("低于弱跟踪门槛", logs.output[0])
        states = [tracker.step(frame, i / 8)[1] for i in range(3, 18)]
        self.assertIn("未定位", states)
        self.assertEqual(states[-1], "搜索中")

    def test_coalesce_changes_and_ignore_identical_results_or_scores(self):
        sample = self.log.sample
        result = app.search_outcome(None, 105, "xysg", "weak", "detail-rejected")
        with self.assertLogs("ok", level="INFO") as logs:
            sample(1, "跟踪中(弱)", self.tracker)
            sample(2, "未定位", self.tracker)
            sample(3, "搜索中", self.tracker, result)
            sample(5.99, "搜索中", self.tracker)
            self.assertEqual(len(logs.records), 1)
            sample(6, "搜索中", self.tracker)
            sample(20, "搜索中", self.tracker, dict(result, elapsed_ms=399))
            sample(30, "搜索中", self.tracker)
            self.assertEqual(len(logs.records), 2)
            sample(31, "已定位", self.tracker)
            sample(32, "未定位", self.tracker, pending=True)
        self.assertIn("全局=无候选/细节否决", logs.output[1])
        self.assertIn("全局=等待结果", logs.output[2])
        self.assertNotIn("细节否决", logs.output[2])

    def test_second_drop_during_cooldown_keeps_first_peak_and_global_verification(self):
        with self.assertLogs("ok", level="INFO") as logs:
            self.log.sample(1, "未定位", self.tracker)
            self.log.sample(2, "已定位", self.tracker)
            self.tracker.loss_reason = "局部细节否决"
            self.tracker.local_peak = loc.PeakEvidence(.65, .24, True)
            self.log.sample(3, "跟踪中(弱)", self.tracker)
            self.tracker._reset_diagnostics()
            self.tracker.check_peak = loc.PeakEvidence(.73, .16, True)
            result = app.search_outcome(self.fix, 85, "xysg", "verify-failed", "primary")
            self.log.sample(4, "搜索中", self.tracker, result)
            self.tracker._reset_diagnostics()
            self.log.sample(6, "搜索中", self.tracker)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("局部峰=0.650 细节相关=0.240 跟踪否决=是", logs.output[1])
        self.assertIn("当前帧复核峰/相关=0.730/0.160首峰否决", logs.output[1])

    def test_recovered_during_cooldown_drops_deferred_report(self):
        with self.assertLogs("ok", level="INFO") as logs:
            for now, state in enumerate(("未定位", "搜索中", "已定位", "已定位", "已定位",
                                         "已定位", "已定位"), 1):
                self.log.sample(now, state, self.tracker)
        self.assertEqual(len(logs.records), 1)

    def test_capture_and_mask_reasons_clear_old_peak(self):
        bright = minimap(np.full((512, 512), 110, np.uint8))
        bright[loc.base_mask().astype(bool)] = 250
        for index, (frame, reason) in enumerate((
                (None, "无画面"), (np.zeros((290, 310, 3), np.uint8), "圆环不可见"),
                (minimap(np.full((512, 512), 20, np.uint8)), "雾区过大"),
                (bright, "可用面积不足"))):
            with self.subTest(reason=reason), self.assertLogs("ok", level="INFO") as logs:
                now = index * 6 + 1
                self.log.sample(now - .1, "已定位", self.tracker)
                self.tracker.local_peak = loc.PeakEvidence(.88, .1, True)
                _, state, _ = self.tracker.step(frame, now)
                self.log.sample(now, state, self.tracker)
                self.assertIn("原因=" + reason, logs.output[0])
                self.assertIn("局部峰=无", logs.output[0])
                self.assertIn("跟踪否决=未执行", logs.output[0])

    def test_worker_cold_restart_reports_first_completed_search_to_ok(self):
        worker = app.LiveWorker(8, "xysg", include_pois=False)
        worker.special_kibo_enabled = False
        worker.stop = Mock()
        worker.stop.is_set.side_effect = [False] * 5 + [True]
        capture = Mock(circle=None, client_key=None, circle_source="prior", last_good=0,
                       is_foreground=True, window_snapshot=(1, None, None))
        capture.grab.return_value = object(), None
        future = Future()
        future.set_result((self.fix, 47, "primary"))
        matcher = Mock(levels={"xysg": None})
        matcher.local.return_value = None
        executor = Mock()
        executor.submit.return_value = future
        with (patch.object(app, "perf_counter", side_effect=count(step=.125)),
              patch.object(loc, "minimap_visible", return_value=True),
              patch.object(app, "SweepSampler"), self.assertLogs("ok", level="INFO") as logs):
            worker.track(capture, matcher, executor)
        self.assertEqual(len(logs.records), 1)
        for field in ("全局=当前帧复核失败/首峰", "区域=xysg", "分数=0.850", "分差=0.200"):
            self.assertIn(field, logs.output[0])
