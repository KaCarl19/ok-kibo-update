"""仅使用合成地形，不访问设置、截图或个人记录。"""
import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from bsm import locator as loc


def terrain(seed):
    rng = np.random.default_rng(seed)
    noise = rng.normal(size=(512, 512)).astype(np.float32)
    blurred = cv2.GaussianBlur(noise, (0, 0), 3)
    return blurred / blurred.std()


def map_levels(gray):
    levels = {}
    for factor in (2, 8):
        size = 1024 // factor
        image = cv2.resize(gray, (size, size), interpolation=cv2.INTER_AREA)
        levels[factor] = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR), np.full_like(image, 255), 0, 0
    return SimpleNamespace(levels=levels)


def minimap(gray, gain=1., bias=(0, 0, 0), scale=1.74):
    ratio = scale / 2
    transform = np.float32([[ratio, 0, 256 - loc.CENTER[0]*ratio],
                            [0, ratio, 256 - loc.CENTER[1]*ratio]])
    view = cv2.warpAffine(gray, transform, loc.FRAME_SIZE,
                          flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    frame = np.clip(view[:, :, None] * np.float32(gain) + np.float32(bias), 0, 255).astype(np.uint8)
    cv2.circle(frame, loc.CENTER, loc.RADIUS, (205, 205, 205), 2)
    return frame


def twins(seed):
    broad = cv2.GaussianBlur(terrain(seed), (0, 0), 24)
    broad = 118 + 29 * broad / broad.std()
    day, other = [np.clip(broad + 16 * terrain(seed+i), 20, 210).astype(np.uint8)
                  for i in (1, 2)]
    return day, loc.Matcher({"fls": map_levels(day), "xysg": map_levels(other)})


def challenge(day, gain, obstruction, error):
    frame = minimap(day, gain, (0, 0, 0) if gain == 1 else (88, 55, 18), 1.74 * (1 + error))
    if obstruction:
        frame[:, :119] = 30
        if obstruction == 2:
            for center in ((157, 65), (230, 150), (155, 216), (200, 90)):
                cv2.circle(frame, center, 11, (255, 255, 255), -1)
                cv2.circle(frame, center, 7, (10, 200, 240), -1)
        cv2.circle(frame, loc.CENTER, loc.RADIUS, (205, 205, 205), 2)
    return frame


def wide_twins(seed):
    broad = cv2.GaussianBlur(terrain(seed), (0, 0), 24)
    broad = 118 + 60 * broad / broad.std()
    day, other = [np.clip(broad + 8 * terrain(seed+i), 20, 210).astype(np.uint8)
                  for i in (1, 2)]
    return day, loc.Matcher({"fls": map_levels(day), "xysg": map_levels(other)})


def fog_sequence():
    broad = cv2.GaussianBlur(terrain(42), (0, 0), 24)
    day = np.clip(118 + 29 * broad / broad.std() + 5 * terrain(43), 20, 210).astype(np.uint8)
    frame = minimap(day, .2, (150, 150, 150))
    frame[:, :150] = 5
    cv2.circle(frame, loc.CENTER, loc.RADIUS, (205, 205, 205), 2)
    return loc.Matcher({"fls": map_levels(day)}), frame


def stationary(matcher, frame):
    tracker = loc.Tracker(matcher)
    tracker.lock(loc.Fix("fls", 512, 512, 1.74, .9), 0.)
    for index in range(1, 26):
        now = index / 5
        fix, state, _ = tracker.step(frame, now)
        if (not fix or tracker.provisional) and tracker.matchable and tracker.search_due(now):
            scope = tracker.search_region
            vote = matcher.global_search(frame, loc.SCALES, scope, clean=tracker.prepared_clean)
            verified = tracker.verify_search(vote, frame, now, now, scope)
            if verified:
                fix, state = verified, "已定位"
        yield fix, state


class NightLocatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 相同缓变背景、完全不同的细节。灰度相关性很高，仍不可跨图认领。
        cls.day, cls.matcher = twins(12)

    def test_rim_conflict_rejects_whole_vote_without_promoting_competitor(self):
        day = np.clip(125 + 24*terrain(4), 25, 225).astype(np.uint8)
        noisy = np.clip(125 + 58*terrain(6), 15, 235).astype(np.uint8)
        matcher = loc.Matcher({"fls": map_levels(day)})
        frame = minimap(day)
        clean = loc.base_mask()
        rim = clean > loc.base_mask(105)
        exact = frame.copy()
        exact[rim] = minimap(noisy)[rim]
        # 与真地形相似但不重合的孪生，叠加同样的外缘噪声。
        corrupt = minimap(cv2.addWeighted(day, .7, np.roll(day, 42, axis=1), .3, 0))
        corrupt[rim] = exact[rim]
        best = loc.Fix("fls", 512, 512, 1.74, .68)
        other = loc.Fix("fls", 256, 512, 1.74, .55)
        for image, expected in ((frame, True), (exact, True), (corrupt, False)):
            tpl = matcher.template(image, best.scale, 2, "gray", clean=clean)
            with patch.object(matcher, "_global_peaks", return_value=([best, other], {best.scale: tpl})):
                vote = matcher.global_search(image, loc.SCALES, "fls", clean=clean)
            self.assertEqual(bool(vote), expected)
            if not expected:
                self.assertEqual(matcher.detail_reason, "rim-conflict")
        # 同样的外缘异常，没出现有竞争力的异峰时不能误拒真点。
        weak = loc.Fix("fls", 256, 512, 1.74, .2)
        with patch.object(matcher, "_global_peaks", return_value=([best, weak], {best.scale: tpl})):
            self.assertIsNotNone(matcher.global_search(corrupt, loc.SCALES, "fls", clean=clean))
        masked = matcher.template(corrupt, best.scale, 2, "gray", clean=loc.base_mask(105))
        self.assertFalse(matcher._rim_conflict(best, masked))

    def test_day_and_night_cold_and_tracking(self):
        tracker = loc.Tracker(self.matcher)
        for index, (gain, bias) in enumerate([
                (1., (0, 0, 0)), (.65, (70, 48, 0)), (.42, (88, 55, 18)),
                ((.75, .6, .5), (50, 50, 8))]):
            with self.subTest(gain=gain):
                frame = minimap(self.day, gain, bias)
                cold = loc.Tracker(self.matcher)
                cold.step(frame, 0.)
                self.assertTrue(cold.matchable)
                vote = self.matcher.global_search(frame, loc.SCALES, clean=cold.prepared_clean)
                fix = cold.verify_search(vote, frame, .1, 0., None)
                self.assertIsNotNone(fix)
                self.assertEqual(fix.region, "fls")
                self.assertLessEqual(math.dist((fix.x, fix.y), (512, 512)), 4)
                if index == 0:
                    tracker = cold
                else:
                    tracked, state, _ = tracker.step(frame, .1 + index * .2)
                    self.assertEqual(state, "已定位")
                    self.assertLessEqual(math.dist((tracked.x, tracked.y), (512, 512)), 4)

    def test_rejects_unrelated_terrain_even_with_matching_background(self):
        frame = minimap(self.day)
        wrong = loc.Fix("xysg", 512, 512, 1.74, .8)
        tpl = self.matcher.template(frame, wrong.scale, 2, "gray")
        raw = self.matcher.peaks("xysg", 2, wrong.scale, tpl, (512, 512, 30))
        self.assertGreater(raw[0].score, loc.STRONG_SCORE)
        self.assertIsNone(self.matcher.local(frame, wrong, 30))
        self.assertIsNone(self.matcher.reacquire(frame, wrong, 90))
        self.assertIsNone(self.matcher.continuity(frame, wrong, 90))
        self.assertIsNone(self.matcher.global_search(frame, loc.SCALES, "xysg"))

    def test_auto_releases_bad_anchor_without_bypassing_fixed_region(self):
        frame = minimap(self.day)
        for region in (None, "xysg"):
            tracker = loc.Tracker(self.matcher, region)
            tracker.lock(loc.Fix("xysg", 512, 512, 1.74, .8), 0.)
            self.assertEqual(tracker.step(frame, .2)[1], "跟踪中(弱)")
            for now in (1.1, 3.2):
                self.assertIsNone(tracker.step(frame, now)[0])
                self.assertTrue(tracker.search_due(now))
                scope = tracker.search_region
                vote = self.matcher.global_search(frame, loc.SCALES, scope)
                fix = tracker.verify_search(vote, frame, now, now, scope)
                if now < 2 or region:
                    self.assertIsNone(fix)
                else:
                    self.assertEqual(fix.region, "fls")

    def test_untextured_detail_does_not_invent_a_match(self):
        frame = minimap(np.full_like(self.day, 120))
        hit = self.matcher.global_search(frame, loc.SCALES)
        self.assertFalse(loc.eligible(hit) or loc.temporal_peak(hit))

    def test_dark_fog_icons_and_scale_error(self):
        for gain in (.25, .2):
            for error in (-.06, -.03, 0, .03, .06):
                with self.subTest(gain=gain, error=error):
                    frame = challenge(self.day, gain, 2, error)
                    self.assertGreater(loc.fog_fraction(frame), .2)
                    wrong = loc.Fix("xysg", 512, 512, 1.74, .8)
                    right = loc.Fix("fls", 512, 512, 1.74, .8)
                    self.assertFalse(loc.eligible(self.matcher.global_search(frame, loc.SCALES, "xysg")))
                    for search in (self.matcher.local, self.matcher.reacquire):
                        self.assertIsNone(search(frame, wrong, 30))
                        hit = search(frame, right, 30)
                        self.assertLessEqual(math.dist((hit.x, hit.y), (512, 512)), 5)
                        if abs(error) == .06:
                            self.assertNotEqual(hit.scale, right.scale)

    def test_dim_unobstructed_twin_still_vetoed_on_all_paths(self):
        wrong = loc.Fix("xysg", 512, 512, 1.74, .8)
        for gain in (.25, .2):
            frame = challenge(self.day, gain, 0, 0)
            tpl = self.matcher.template(frame, 1.74, 2, "gray")
            raw = self.matcher.peaks("xysg", 2, 1.74, tpl, (512, 512, 30))[0]
            self.assertGreater(raw.score, loc.STRONG_SCORE)
            self.assertIsNone(self.matcher.global_search(frame, loc.SCALES, "xysg"))
            for search in (self.matcher.local, self.matcher.reacquire, self.matcher.continuity):
                self.assertIsNone(search(frame, wrong, 90))

    def test_obscured_scale_shift_remains_within_five_pixels(self):
        day, matcher = twins(401)
        for gain in (.25, .20):
            frame = challenge(day, gain, 2, .06)
            hit = matcher.local(frame, loc.Fix("fls", 512, 512, 1.74, .9), 30)
            self.assertLessEqual(math.dist((hit.x, hit.y), (512, 512)), 5)
            self.assertEqual(matcher.detail_reason, "scale-refined")

    def test_stationary_dark_fog_does_not_drop_lock(self):
        for fix, state in stationary(*fog_sequence()):
            self.assertEqual(state, "已定位")
            self.assertLessEqual(math.dist((fix.x, fix.y), (512, 512)), 5)

    def test_masked_pixels_are_inert_and_flat_template_is_rejected(self):
        frame = minimap(self.day)
        hit = loc.Fix("fls", 512, 512, 1.74, .8)
        target, mask, half = self.matcher.template(frame, hit.scale, 2, "gray")
        mask[:, :80] = 0
        tpl = target, mask, half
        before = self.matcher.detail_correlation(hit, tpl)
        target[mask == 0] = 255
        self.assertAlmostEqual(self.matcher.detail_correlation(hit, tpl), before)
        target[:] = 120
        self.assertIsNone(self.matcher.detail_correlation(hit, tpl))

    def test_refined_winner_competes_against_rejected_primary(self):
        peaks = [loc.Fix(r, x, 512, 1.74, score) for r, x, score in
                 (("xysg", 512, .95), ("fls", 512, .85), ("fls", 700, .70))]
        with (patch.object(self.matcher, "detail_correlation", side_effect=[.05, .8, .6]),
              patch.object(self.matcher, "peaks", side_effect=[
                  peaks[1:], peaks[:1], peaks[:1], peaks[1:2], peaks[2:]])):
            hit = self.matcher.global_search(minimap(self.day), (1.74,))
        self.assertEqual(hit.region, "fls")
        self.assertAlmostEqual(hit.margin, -.10)

    def test_third_peak_never_inflates_margin(self):
        for scores, correlations, expected in (
                ((.70, .66, .55), (.10, .35, .35), -.04),
                ((.66, .655, .50), (.80, .10, .40), .005)):
            for n in (2, 3):
                peaks = [loc.Fix("xysg", 1000+i*60, 1000, 1.74, s)
                         for i, s in enumerate(scores[:n])]
                with self.subTest(scores=scores, n=n), patch.object(
                        self.matcher, "detail_correlation", side_effect=correlations):
                    vote = self.matcher._refined_best(peaks, {1.74: None})
                    self.assertAlmostEqual(vote.margin, expected)
                    self.assertFalse(loc.eligible(vote) or loc.strong(vote) or loc.temporal_peak(vote))

    def test_local_rejected_primary_cannot_move_vote_or_tracking(self):
        matcher = loc.Matcher({})
        vote = loc.Fix("xysg", 1000, 1000, 1.74, .66, .15)
        runner = loc.Fix("xysg", 1060, 1000, 1.74, .50)
        frame = minimap(self.day)
        tracker = loc.Tracker(matcher, "xysg")
        with (patch.object(matcher, "peaks", return_value=[vote, runner]),
              patch.object(matcher, "detail_correlation",
                           side_effect=lambda h, _: .10 if h is vote else .40)):
            self.assertIsNone(matcher.local(frame, vote, 80))
            self.assertIsNone(tracker.verify_search(vote, frame, 1., 0., "xysg"))
            self.assertIsNone(tracker.anchor)
            tracker.lock(vote, 1.)
            self.assertEqual(tracker.step(frame, 2.)[:2], (vote, "跟踪中(弱)"))
            self.assertEqual(tracker.anchor, (vote, 1.))
            self.assertEqual(matcher.detail_rejections, 0)
            self.assertEqual(matcher.tracking_detail_rejections, 3)
            self.assertEqual(matcher.detail_substitutions, 1)

    def test_scale_refinement_cannot_jump_to_unrelated_peak(self):
        vote = loc.Fix("xysg", 1000, 1000, 1.74, .66, .15)
        far = loc.Fix("xysg", 1060, 1000, 1.81, .80)
        with (patch.object(self.matcher, "peaks", side_effect=[[vote], [far], []]),
              patch.object(self.matcher, "detail_correlation", side_effect=[.40, .90])):
            self.assertEqual(self.matcher.local(minimap(self.day), vote, 80), vote)

    def test_reacquire_scale_refinement_cannot_promote_a_weak_raw_pair(self):
        matcher = loc.Matcher({})
        first = loc.Fix("xysg", 1000, 1000, 1.74, .66)
        second = loc.Fix("xysg", 1060, 1000, 1.74, .65)
        improved = loc.Fix("xysg", 1002, 1000, 1.81, .80)
        with (patch.object(matcher, "peaks", side_effect=[[first, second], [improved], []]),
              patch.object(matcher, "detail_correlation", side_effect=[.40, .90])):
            hit = matcher.reacquire(minimap(self.day), first, 90)
        self.assertFalse(loc.strong(hit))
        self.assertAlmostEqual(hit.margin, .01)

    def test_wide_singletons_fail_even_if_detail_passes(self):
        for seed in (217, 231):
            day, matcher = wide_twins(seed)
            frame = challenge(day, 1., 0, 0)
            with self.subTest(seed=seed), patch.object(matcher, "detail_correlation", return_value=.40):
                vote = matcher.global_search(frame, loc.SCALES, "xysg")
                self.assertGreater(vote.score, .97)
                self.assertIsNone(vote.margin)
                self.assertFalse(loc.eligible(vote))
                tracker = loc.Tracker(matcher, "xysg")
                for now in (0., 1., 2.):
                    self.assertIsNone(tracker.verify_search(vote, frame, now, now, "xysg"))
                self.assertIsNone(tracker.anchor)
            self.assertIsNone(matcher.local(frame, vote, 30))

    def test_filter_does_not_manufacture_singleton_confidence(self):
        winner = loc.Fix("fls", 512, 512, 1.74, .85)
        wrong = loc.Fix("xysg", 512, 512, 1.74, .96)
        with patch.object(self.matcher, "detail_correlation", side_effect=[.05, .8]):
            hit = self.matcher._refined_best([wrong, winner], {1.74: None})
        self.assertEqual(hit.region, "fls")
        self.assertAlmostEqual(hit.margin, -.11)
        self.assertFalse(loc.strong(hit) or loc.eligible(hit) or loc.temporal_peak(hit))

    def test_single_survivor_cannot_pair_against_rejected_raw_champion(self):
        peaks = [loc.Fix("xysg", x, 512, 1.74, score)
                 for x, score in ((512, .70), (612, .66), (712, .655))]
        with patch.object(self.matcher, "detail_correlation", side_effect=[.10, .35, .20]):
            vote = self.matcher._refined_best(peaks, {1.74: None})
        self.assertEqual(vote.x, 612)
        self.assertAlmostEqual(vote.margin, -.04)
        tracker = loc.Tracker(self.matcher, "xysg")
        with patch.object(self.matcher, "local", return_value=vote) as check:
            for now in (0., 1., 2.):
                self.assertIsNone(tracker.verify_search(vote, object(), now, now, "xysg"))
            check.assert_not_called()
        self.assertIsNone(tracker.anchor)
        self.assertIsNone(tracker.candidate)

    def test_primary_survives_without_counting_irrelevant_veto(self):
        matcher = loc.Matcher({})
        peaks = [loc.Fix("fls", x, 512, 1.74, score)
                 for x, score in ((512, .82), (612, .65), (712, .60))]
        with (patch.object(matcher, "detail_correlation", side_effect=[.8, .1, .2]),
              patch.object(loc.logging, "info") as log):
            vote = matcher._refined_best(peaks, {1.74: None})
            self.assertAlmostEqual(vote.margin, .17)
            self.assertTrue(loc.strong(vote))
            log.assert_not_called()
        self.assertEqual(matcher.detail_reason, "primary")
        self.assertEqual((matcher.detail_rejections, matcher.detail_empty_searches), (0, 0))

    def test_detail_veto_log_is_throttled(self):
        matcher = loc.Matcher({})
        hit = loc.Fix("fls", 512, 512, 1.74, .9)
        with (patch.object(matcher, "detail_correlation", return_value=.1),
              patch.object(loc, "monotonic", side_effect=[0., .2, 11.]),
              self.assertLogs(level="INFO") as logs):
            for _ in range(3):
                self.assertIsNone(matcher._refined_best([hit], {1.74: None}))
                self.assertEqual(matcher.detail_reason, "detail-rejected")
        self.assertEqual(len(logs.records), 2)
        self.assertIn("累计=3", logs.output[-1])
        self.assertIsNone(matcher._refined_best([], {}))
        self.assertEqual(matcher.detail_reason, "no-peaks")
        self.assertEqual(matcher.detail_empty_searches, 3)

    def test_wide_gradient_dark_fog_icons_rejects_independent_details(self):
        for seed in (12, 42, 72):
            with self.subTest(seed=seed):
                day, matcher = wide_twins(seed)
                frame = challenge(day, .25, 2, 0)
                template = matcher.template(frame, 1.74, 2, "gray")
                wrong = loc.Fix("xysg", 512, 512, 1.74, .9)
                right = loc.Fix("fls", 512, 512, 1.74, .9)
                self.assertLess(matcher.detail_correlation(wrong, template), .2)
                self.assertGreater(matcher.detail_correlation(right, template), .99)
                self.assertIsNone(matcher.global_search(frame, loc.SCALES, "xysg"))
                self.assertIsNone(matcher.local(frame, wrong, 30))
                self.assertEqual(matcher.local(frame, right, 30).region, "fls")

    def test_different_linear_ramps_have_no_detail(self):
        yy, xx = np.mgrid[-256:256, -256:256].astype(np.float32)
        mask = self.matcher.template(minimap(self.day), 1.74, 2, "gray")[1]
        hit = loc.Fix("xysg", 512, 512, 1.74, .9)
        for dtype in (np.float32, np.uint8):
            for slope in (.2, .5, 1.):
                target = (120 + .4*xx).astype(dtype)[157:356, 157:356]
                other = (120 + .4*(xx+slope*yy)).clip(0, 255).astype(dtype)
                matcher = loc.Matcher({"xysg": map_levels(other)})
                self.assertIsNone(matcher.detail_correlation(hit, (target, mask, 99)))

    def test_local_fail_closed_and_unique_paths_keep_original_competitor(self):
        matcher = loc.Matcher({})
        peaks = [loc.Fix("fls", x, 512, 1.74, score)
                 for x, score in ((512, .9), (612, .72), (712, .59))]
        frame = minimap(self.day)
        def correlation(hit, template):
            return .05 if hit is peaks[0] else .8

        for search in (matcher.reacquire, matcher.continuity):
            with (self.subTest(search=search), patch.object(matcher, "peaks", return_value=peaks),
                  patch.object(matcher, "detail_correlation", side_effect=correlation)):
                vote = search(frame, peaks[0], 220)
                self.assertEqual(vote.x, 612)
                self.assertAlmostEqual(vote.margin, -.18)
                self.assertEqual(matcher.detail_reason, "runner-up")
        self.assertEqual(matcher.detail_substitutions, 2)
        self.assertEqual(matcher.detail_rejections, 0)

        weak = loc.Fix("fls", 512, 512, 1.74, .41)
        with (patch.object(matcher, "peaks", side_effect=[[weak], peaks, [], []]),
              patch.object(matcher, "template", side_effect=["full", "inside", "small", "large"]),
              patch.object(matcher, "detail_correlation", side_effect=correlation) as detail):
            self.assertIsNone(matcher.local(frame, weak, 28))
            self.assertEqual(detail.call_args.args[1], "inside")


class LandingPriorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        day = terrain(60)
        base = np.clip(120 + 30 * day, 20, 220).astype(np.uint8)
        cls.matcher = loc.Matcher({"fls": map_levels(base)})
        cls.frames = []
        cls.moved = []
        for k in (.375, .4, .39, .46):
            mix = k * day + math.sqrt(1 - k*k) * terrain(61)
            gray = np.clip(120 + 30 * mix, 20, 220).astype(np.uint8)
            cls.frames.append(minimap(gray))
            cls.moved.append(minimap(np.roll(gray, -3, axis=1)))

    def tracker(self, x=475):
        tracker = loc.Tracker(self.matcher, "fls")
        self.assertTrue(tracker.set_landing_prior(x, 512, 10.))
        return tracker

    def pair(self, index=0):
        tracker = self.tracker()
        self.assertIsNone(tracker.step(self.frames[index], 10.)[0])
        fix, state, mode = tracker.step(self.moved[index], 10.6)
        self.assertEqual((state, mode), ("临时定位", "landing"))
        self.assertTrue(tracker.provisional and fix.provisional)
        self.assertIsNone(tracker.confirmed_fix)
        self.assertIsNone(tracker.landing_prior)
        self.assertEqual((fix.x, fix.y), (518, 512))
        return tracker

    def test_pair_is_provisional_and_does_not_rearm_or_erase_global(self):
        tracker = self.tracker()
        vote = loc.Fix("fls", 512, 512, 1.74, .59, .07)
        tracker.offer_global(vote, 10.)
        evidence = tracker.candidate, tracker.temporal
        self.assertTrue(all(evidence))
        for i in range(8):
            fix, state, _ = tracker.step(self.frames[0] if i < 2 else self.moved[0], 10 + .2*i)
            if i < 3:
                self.assertIsNone(fix)
            else:
                self.assertTrue(.40 <= fix.score < loc.TRACK_SCORE)
                self.assertEqual(state, "临时定位")
                self.assertIsNone(tracker.landing_prior)
            self.assertIsNone(tracker.confirmed_fix)
            self.assertEqual((tracker.candidate, tracker.temporal), evidence)
        self.assertTrue(tracker.search_due(11.6))
        self.assertIsNone(tracker.step(self.moved[0], 18.1)[0])
        self.assertIsNone(tracker.anchor)
        self.assertEqual((tracker.candidate, tracker.temporal), evidence)

    def test_global_conflict_revokes_even_before_second_global_vote(self):
        tracker = self.pair()
        far = loc.Fix("fls", 850, 512, 1.74, .59, .07)
        self.assertIsNone(tracker.offer_global(far, 10.7))
        self.assertFalse(tracker.provisional)
        self.assertIsNone(tracker.anchor)
        self.assertIsNone(tracker.confirmed_fix)
        self.assertEqual(tracker.candidate[0], far)
        self.assertIsNone(tracker.step(self.moved[1], 10.8)[0])
        self.assertEqual(tracker.offer_global(far, 11.7), far)
        self.assertEqual(tracker.confirmed_fix, far)

    def test_global_acceptance_or_normal_tracking_only(self):
        tracker = self.pair()
        tracker.offer_global(None, 10.7)
        self.assertIsNone(tracker.confirmed_fix)
        vote = loc.Fix("fls", 518, 512, 1.74, .75, .15)
        self.assertEqual(tracker.offer_global(vote, 10.8), vote)
        self.assertFalse(tracker.provisional)
        self.assertEqual(tracker.confirmed_fix, vote)
        for index in (0, 3):
            tracker = self.pair(index)
            self.assertEqual(tracker.step(self.moved[3], 10.8, pending_global=True)[1], "临时定位")
            self.assertIsNone(tracker.confirmed_fix)
            hit, state, _ = tracker.step(self.moved[3], 11.)
            self.assertEqual(state, "已定位")
            self.assertEqual(tracker.confirmed_fix, hit)
            self.assertFalse(tracker.provisional or hit.provisional)

    def test_landing_requires_two_unique_clear_frames_even_without_pending_search(self):
        tracker = self.pair()
        clear = self.moved[3]
        self.assertEqual(tracker.step(clear, 10.8)[1], "临时定位")
        ambiguous = loc.Fix("fls", 518, 512, 1.74, .8, .079)
        for i, check in enumerate((ambiguous, loc.replace(ambiguous, x=540, margin=.4), None)):
            with patch.object(self.matcher, "continuity", return_value=check):
                self.assertEqual(tracker.step(clear, 11. + i*.2)[1], "临时定位")
        self.assertEqual(tracker.step(clear, 11.6)[1], "临时定位")
        self.assertEqual(tracker.step(self.moved[0], 11.8)[1], "临时定位")
        self.assertEqual(tracker.step(clear, 12.)[1], "临时定位")
        self.assertIsNone(tracker.confirmed_fix)
        self.assertEqual(tracker.step(clear, 12.2)[1], "已定位")

    def test_static_noise_animation_and_false_peak_motion_do_not_vote(self):
        rng = np.random.default_rng(8)
        static = self.frames[0]
        noisy = np.clip(static.astype(int) + rng.integers(-2, 3, static.shape), 0, 255).astype(np.uint8)
        noisy[80:95, 160:175] = 200
        for frame in (static, noisy, self.frames[1]):
            tracker = self.tracker()
            tracker.step(static, 10.)
            self.assertIsNone(tracker.step(frame, 10.8)[0])
        # 即使低纹理误峰抖到 6 像素外，地形未移动也不能过关。
        for image in (noisy, minimap(np.full((512, 512), 124, np.uint8))):
            tracker = self.tracker()
            hits = [loc.Fix("fls", x, 512, 1.74, .42, .07) for x in (512, 518)]
            with patch.object(self.matcher, "landing_peak", side_effect=hits):
                tracker.step(image, 10.)
                self.assertIsNone(tracker.step(image.copy(), 10.8)[0])
            self.assertIsNone(tracker.anchor)

    def test_wrong_prior_and_clipped_strong_peak(self):
        for x in (360, 230):
            prior = self.tracker(x)
            for i, frame in enumerate(self.frames):
                self.assertIsNone(prior.step(frame, 10 + .2*i)[0])
        self.assertFalse(loc.Tracker(self.matcher).set_landing_prior(512, 512, 10))

    def test_no_duplicate_gap_or_interrupted_vote(self):
        a, b = self.frames[0], self.moved[0]
        for frames, times in (((a, a), (10., 10.2)), ((a, b), (10., 11.4)), ((a, b), (10., 10.59)),
                              ((a, b), (10., 10.)), ((a, b), (17.9, 18.1)),
                              ((a, None, b), (10., 10.2, 10.8))):
            prior = self.tracker()
            for image, now in zip(frames, times):
                self.assertIsNone(prior.step(image, now)[0])

    def test_no_runner_up_singleton_twin_or_bad_detail(self):
        frame = self.frames[0]
        origin = loc.Fix("fls", 512, 512, 1.74, 0.)
        primary = loc.replace(origin, score=.44)
        twin = loc.replace(primary, x=580, score=.43)
        for peaks, corr in (([primary], [.8]), ([primary, twin], [.8]),
                            ([primary, loc.replace(twin, score=.3)], [.21, .87])):
            with (patch.object(self.matcher, "peaks", return_value=peaks),
                  patch.object(self.matcher, "detail_correlation", side_effect=corr)):
                self.assertIsNone(self.matcher.landing_peak(frame, origin, clean=loc.base_mask()))

    def test_scale_error_cannot_pull_outside_truth_inside_prior(self):
        for seed, error, x in ((12, -.06, 360), (42, .06, 664)):
            day, matcher = twins(seed)
            wrong = loc.Tracker(matcher, "fls")
            right = loc.Tracker(matcher, "fls")
            wrong.set_landing_prior(x, 512, 10.)
            right.set_landing_prior(512, 512, 10.)
            for i, gain in enumerate((.25, .2)):
                frame = challenge(np.roll(day, -3*i, axis=1), gain, 2, error)
                self.assertIsNone(wrong.step(frame, 10. + i*.8)[0])
                hit = right.step(frame, 10. + i*.8)[0]
            self.assertIsNotNone(hit)
            self.assertLessEqual(math.dist((hit.x, hit.y), (518, 512)), 5)

    def test_wrong_region_broad_twins(self):
        for factory in (twins, wide_twins):
            day, matcher = factory(42)
            t = loc.Tracker(matcher, "xysg")
            t.set_landing_prior(512, 512, 10.)
            for i, gain in enumerate((1., .25, .2)):
                self.assertIsNone(t.step(challenge(day, gain, 2, 0), 10. + i*.8)[0])
