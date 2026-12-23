"""145 仅用合成地形验证细节续接、校准和诊断。"""
import math
import unittest
from unittest.mock import Mock, patch

import numpy as np

import app
from bsm import capture, locator as loc
from test_night_locator import terrain, minimap, map_levels


def overlay(seed, slope=.4, shift=0):
    gray = np.clip(118 + 16 * terrain(seed), 30, 210).astype(np.uint8)
    clear = minimap(np.roll(gray, -shift, axis=1), .5, (60, 60, 60))
    # 单纯乘增益不改变 NCC。叠加缓变明暗场，保留圆环及中心 HUD。
    mask = loc.base_mask().astype(bool)
    gradient = (np.indices(mask.shape)[1] - loc.CENTER[0]) * slope
    frame = clear.astype(float)
    frame[mask] += gradient[mask, None]
    return gray, clear, np.clip(frame, 0, 255).astype(np.uint8)


def anchored(matcher, region="fls"):
    tracker = loc.Tracker(matcher, region)
    tracker.lock(loc.Fix(region, 512, 512, 1.74, .9, .2), 0.)
    return tracker


def gate_twins(gray):
    # 真点两侧各 12 区域像素，均在 5 Hz 的 24 像素运动门内。
    mixed = .5 * (np.roll(gray.astype(float), -6, axis=1) + np.roll(gray, 6, axis=1))
    return minimap(mixed.astype(np.uint8), .5, (60, 60, 60))


def provisional_track(matcher):
    # 模拟原 .40 弱跟踪分支，仍有此前的正式锚和连续画面。
    t = anchored(matcher)
    t.provisional = True
    t.lock(loc.replace(t.confirmed_fix, score=.44, provisional=True), .1)
    return t


class DetailTrackTests(unittest.TestCase):
    def setUp(self):
        gray, self.clear, self.weak = overlay(12)
        self.matcher = loc.Matcher({"fls": map_levels(gray)})
        self.tracker = anchored(self.matcher)

    def test_motion_holds_confirmation_without_renewing_origin(self):
        t = self.tracker
        origin = t.confirmed_fix
        for i in range(1, 9):
            _, clear, weak = overlay(12, shift=i)
            hit, state, _ = t.step(weak, i / 5)
            self.assertEqual(state, "已定位")
            self.assertFalse(t.provisional or hit.provisional)
            self.assertTrue(.25 <= hit.score < .4)
            self.assertGreater(t.local_peak.correlation, .85)
            self.assertLessEqual(math.hypot(hit.x-512-2*i, hit.y-512), 3)
            self.assertEqual(t.confirmed_fix, origin)
        self.assertFalse(t.step(clear, 1.8)[0].provisional)
        self.assertEqual(t.confirmed_fix_time, 1.8)

    def test_alternating_weak_and_clear_never_downgrades(self):
        for seed in (12, 33):
            gray, clear, weak = overlay(seed)
            t = anchored(loc.Matcher({"fls": map_levels(gray)}))
            for i in range(1, 61):
                hit, state, _ = t.step(weak if i % 2 else clear, i/5)
                self.assertEqual(state, "已定位")
                self.assertFalse(hit.provisional or t.provisional)
                self.assertEqual(t.confirmed_fix_time, (i - i%2)/5)

    def test_ordinary_weak_peak_cannot_downgrade_a_confirmed_chain(self):
        t = self.tracker
        t.step(self.weak, .2)
        hit = loc.replace(t.confirmed_fix, score=.44, margin=.12)
        with (patch.object(self.matcher, "local", return_value=hit),
              patch.object(self.matcher, "continuity", return_value=hit)):
            fix, state, _ = t.step(self.weak, .4)
        self.assertFalse(t.provisional or fix.provisional)
        self.assertEqual(t.confirmed_fix_time, 0.)
        self.assertFalse(t.step(self.clear, .6)[0].provisional)
        self.assertEqual(t.confirmed_fix_time, .6)

    def test_provisional_chain_requires_two_clear_and_no_pending_vote(self):
        t = provisional_track(self.matcher)
        for i in range(1, 9):
            self.assertTrue(t.step(self.weak, i/5)[0].provisional)
        clear = self.clear
        self.assertTrue(t.step(clear, 1.8)[0].provisional)
        self.assertTrue(t.step(clear, 2., pending_global=True)[0].provisional)
        self.assertFalse(t.step(clear, 2.2)[0].provisional)
        self.assertFalse(t.provisional)
        self.assertEqual(t.confirmed_fix_time, 2.2)

    def test_near_twins_cannot_confirm_or_reacquire_after_chain(self):
        frame = gate_twins(overlay(12)[0])
        for t in (self.tracker, provisional_track(self.matcher)):
            for i in range(1, 8):
                self.assertEqual(t.step(self.weak, i/5)[1], "已定位")
            self.assertIsNotNone(t.detail_recovery)
            for i in range(8, 26):
                now = i / 5
                hit, state, _ = t.step(frame, now)
                self.assertNotEqual(state, "已定位")
                self.assertEqual(t.confirmed_fix_time, 0.)
                if hit:
                    self.assertEqual(hit.x, 512)
                if not t.anchor or t.provisional:
                    vote = self.matcher.global_search(frame, loc.SCALES, "fls")
                    self.assertIsNone(t.verify_search(vote, frame, now, now, "fls"))
            self.assertIsNone(t.anchor)
            self.assertEqual(t.step(self.clear, 5.2)[1], "已定位")
            self.assertEqual(t.confirmed_fix_time, 5.2)

    def test_same_site_replacement_requires_detail_and_uses_raw_margin(self):
        raw = self.tracker.last_fix
        other = loc.replace(raw, x=558, score=.75)
        for offset, corr, margin in ((2, .90, .15), (2, .46, -.04), (6, .90, -.04)):
            inner = loc.replace(raw, x=512+offset, score=.86)
            with patch.object(self.matcher, "detail_correlation", side_effect=[.1, corr]):
                hit = self.matcher._rank([(raw, None), (inner, None), (other, None)], tracking=True)
            self.assertAlmostEqual(hit.margin, margin)

    def test_wide_twin_veto_cannot_be_overturned_by_same_peak_inner_mask(self):
        from test_night_locator import challenge, wide_twins
        day, matcher = wide_twins(203)
        frame = challenge(day, 1., 2, 0)
        t = anchored(matcher, "xysg")
        for i in range(1, 19):
            self.assertNotEqual(t.step(frame, i/5)[1], "已定位")
            self.assertFalse(t.provisional)
        self.assertIsNone(t.anchor)

    def test_ambiguous_or_missing_competitor_is_not_unique(self):
        t = self.tracker
        hit = self.matcher.local(self.weak, t.last_fix, 24)
        for peaks in ([hit], [hit, loc.replace(hit, x=526, score=hit.score-.035)],
                      [loc.replace(hit, x=554, score=.45), hit]):
            with patch.object(self.matcher, "peaks", return_value=peaks):
                self.assertFalse(self.matcher.detail_unique(self.weak, t.last_fix, 24, hit,
                                                           clean=loc.base_mask()))

    def test_no_anchor_or_landing_or_interruption_or_wrong_region(self):
        cold = loc.Tracker(self.matcher, "fls")
        self.assertIsNone(cold.step(self.weak, .2)[0])
        t = self.tracker
        t.provisional = True
        t.landing_until = 8.
        self.assertEqual(t.step(self.weak, .2)[1], "临时定位")
        self.assertIsNone(t.detail_recovery)
        t = anchored(self.matcher)
        t.step(None, .1)
        self.assertIsNone(t.step(self.weak, .2)[0])
        self.assertIsNone(t.detail_recovery)
        t = anchored(self.matcher)
        t.region = "xysg"
        self.assertNotEqual(t.step(self.weak, .2)[1], "已定位")

    def test_below_floor_detail_or_distance_cannot_start(self):
        with patch.object(self.matcher, "detail_correlation", return_value=.84):
            self.assertNotEqual(self.tracker.step(self.weak, .2)[1], "已定位")
        for frame in (overlay(201)[2], overlay(12, shift=18)[2]):
            t = anchored(self.matcher)
            self.assertNotEqual(t.step(frame, .2)[1], "已定位")
            self.assertIsNone(t.detail_recovery)

    def test_global_confirmation_and_conflict(self):
        t = provisional_track(self.matcher)
        t.step(self.weak, .2)
        self.assertTrue(t.provisional)
        self.assertIsNotNone(t.offer_global(t.confirmed_fix, .3))
        self.assertFalse(t.provisional)
        self.assertIsNone(t.detail_recovery)
        t = provisional_track(self.matcher)
        t.step(self.weak, .4)
        self.assertTrue(t.provisional)
        self.assertIsNone(t.offer_global(loc.Fix("fls", 800, 800, 1.74, .55, .08), .5))
        self.assertIsNone(t.anchor)
        self.assertIsNotNone(t.candidate)

    def test_chain_cannot_renew_itself_or_start_from_relock(self):
        t = self.tracker
        for i in range(1, 41):
            hit, state, _ = t.step(self.weak, i/5)
            self.assertEqual(state, "已定位")
            self.assertFalse(hit.provisional)
            self.assertEqual(t.confirmed_fix_time, 0.)
        self.assertNotEqual(t.step(self.weak, 8.2)[1], "已定位")
        t = anchored(self.matcher)
        t.lose()
        t.provisional = True
        t.lock(t.confirmed_fix, .1)
        self.assertNotEqual(t.step(self.weak, .3)[1], "已定位")

    def test_clear_at_expiry_is_valid_for_both_chains(self):
        for t in (self.tracker, provisional_track(self.matcher)):
            for i in range(1, 41):
                self.assertEqual(t.step(self.weak, i/5)[1], "已定位")
            self.assertEqual(t.step(self.clear, 8.2)[1], "已定位")
            self.assertEqual(t.step(self.clear, 8.4)[1], "已定位")
            self.assertEqual(t.confirmed_fix_time, 8.4)

    def test_recent_detail_after_loss_is_advisory_only(self):
        t = self.tracker
        t.lose()
        self.assertIsNone(t.step(self.weak, 2.)[0])
        self.assertEqual(t.recent_detail, 2.)
        self.assertIsNone(t.anchor)
        t.step(None, 2.2)
        self.assertLess(t.recent_detail, 0)

    def source(self, cache, image=None):
        if image is None:
            image = np.zeros((1440, 2560, 3), np.uint8)
            image[20:310, 40:350] = self.clear
        with patch.object(capture, "load", return_value={"calibration": cache}):
            return capture.ExternalFrameCapture(lambda: image, lambda: None)

    def test_bad_cache_first_verified_fix_after_restart(self):
        for protect, expected in ((False, 10.), (True, .2)):
            source = self.source({"2560x1440": [198, 165, 123]})
            t = loc.Tracker(self.matcher, "fls")
            for i in range(55):
                now = i / 5
                frame, _ = source.grab(now)
                t.step(frame, now)
                if protect:
                    source.check_crop(frame, now, t.matchable)
                if t.matchable:
                    vote = self.matcher.global_search(frame, loc.SCALES, "fls")
                    if t.verify_search(vote, frame, now, now, "fls"):
                        break
            self.assertEqual(now, expected)
            self.assertLessEqual(math.hypot(t.confirmed_fix.x-512, t.confirmed_fix.y-512), 5)

    def test_cache_retry_waits_for_matchable_default_crop(self):
        image = np.zeros((1440, 2560, 3), np.uint8)
        source = self.source({"2560x1440": [198, 165, 123]}, image)
        roi = image[20:310, 40:350]
        t = loc.Tracker(self.matcher, "fls")
        calls = []
        for i in range(10):
            if i == 3:
                roi[:] = self.clear
                roi[loc.base_mask().astype(bool)] = 25  # 圆在，雾过大
            if i == 6:
                roi[loc.base_mask().astype(bool)] = 250  # 可用面积不足
            if i == 9:
                roi[:] = self.clear
            frame, _ = source.grab(i/5, lambda: calls.append(i))
            t.step(frame, i/5)
            source.check_crop(frame, i/5, t.matchable)
        self.assertEqual(calls, [9])
        self.assertTrue(t.matchable)

    def test_ring_guard_requires_all_quadrants_and_overall_support(self):
        for support, protected in (((.9, .92, .42, .95), True),
                                   ((.9, .92, .35, .95), False),
                                   ((.55, .55, .55, .55), False)):
            source = self.source({})
            with patch.object(capture, "visibility_quadrants", return_value=support):
                source.check_crop(self.clear, 9.8, True)
            self.assertEqual(source.next_calibration, 10 if protected else 0)

    def test_good_ring_preserves_crop_but_not_wide_search_clock(self):
        for protect in (False, True):
            source = self.source({"2560x1440": [193, 165, 123]})
            calls = []
            with patch.object(source, "_calibrate"):
                for i in range(141):
                    now = i / 5
                    frame, _ = source.grab(now, lambda: calls.append(now))
                    if protect:
                        source.check_crop(frame, now, loc.minimap_visible(frame))
                    source.report("搜索中", now)
            self.assertEqual(calls, [10, 15, 20, 25])
            self.assertEqual(source.last_good, 0)
            self.assertEqual(source.circle_source, "cache")
            if protect:
                with patch.object(source, "_calibrate") as calibrate:
                    for i in range(141, 161):
                        now = i / 5
                        frame, _ = source.grab(now)
                        source.check_crop(frame, now, True)
                    calibrate.assert_called_once()

    def test_recovery_keeps_identical_pixels_but_rotates_wrong_crop(self):
        image = np.zeros((1080, 1920, 3), np.uint8)
        circle = capture.prior_circle(1920, 1080)
        source = self.source({"1920x1080": list(circle)}, image)
        calls = []
        with patch.object(capture, "calibrate_minimap", return_value=(circle, "prior")):
            for i in range(201):
                source.grab(i/5, lambda: calls.append(i/5))
                self.assertEqual(source.circle, circle)
        self.assertEqual(calls, [10, 15, 20, 25, 30, 35, 40])
        source.circle = (circle[0]+9, *circle[1:])
        source.grab(45.)
        self.assertIsNone(source.circle)

    def test_confirmed_detail_hold_ignores_even_late_strong_conflicts(self):
        t = self.tracker
        t.step(self.weak, .2)
        self.assertIsNotNone(t.detail_recovery)
        before = t.anchor, t.confirmed_fix, t.confirmed_fix_time, t.detail_recovery
        far = loc.replace(t.confirmed_fix, x=900)
        self.assertTrue(loc.strong(far))
        with patch.object(self.matcher, "local", return_value=far) as local:
            for vote in (far, t.confirmed_fix, loc.replace(far, score=.58), None):
                self.assertIsNone(t.verify_search(vote, self.weak, .4, .2, "fls"))
                self.assertIsNone(t.offer_global(vote, .4))
                self.assertEqual(before, (t.anchor, t.confirmed_fix, t.confirmed_fix_time, t.detail_recovery))
                self.assertFalse(t.provisional)
                self.assertIsNone(t.candidate)
            local.assert_not_called()

    def test_worker_preserves_confirmed_coverage_only_searches_provisional(self):
        for tracker in (self.tracker, provisional_track(self.matcher)):
            with self.subTest(provisional=tracker.provisional):
                self.check_worker(tracker)

    def check_worker(self, tracker):
        worker = app.LiveWorker(5, "fls", include_pois=False)
        worker.tracking_selection = app.TrackingSelection(3, "fls", True)
        worker.special_kibo_enabled = False
        worker.sweep_active.set()
        worker.stop = Mock()
        worker.stop.is_set.side_effect = [False, True]
        source = Mock(circle=None, client_key=None, circle_source="default", last_good=0.,
                      is_foreground=True, window_snapshot=(1, None, None))
        source.grab.return_value = self.weak, None
        executor = Mock()
        with (patch.object(app, "Tracker", return_value=tracker),
              patch.object(app, "perf_counter", return_value=.2),
              patch.object(app, "SweepSampler") as sampler):
            worker.track(source, self.matcher, executor)
        self.assertEqual(executor.submit.call_count, int(tracker.provisional))
        source.report.assert_called_once_with("跟踪中(弱)", .2)
        self.assertEqual(sampler.return_value.sample.call_args.args[2] is None, tracker.provisional)
        payload = next(p for e, p in worker.drain() if e == "frame")
        self.assertEqual(payload[2], "已定位")
        self.assertEqual(payload[1].provisional, tracker.provisional)

    def test_circle_diagnostic_distinguishes_default_and_manual(self):
        for circle, source, expected in ((None, "default", "无圆（本拍校准） 半径=无 来源=默认框"),
                                         ((100, 120, 77), "manual", "有圆 半径=77.000 来源=手动")):
            cap = self.source({})
            cap.circle, cap.circle_source = circle, source
            with self.assertLogs("ok", "INFO") as logs:
                app.LockDiagnostics().sample(1., "未定位", self.tracker,
                                             capture=cap, calibrating=not circle)
            self.assertIn("校准圆=" + expected, logs.output[0])
