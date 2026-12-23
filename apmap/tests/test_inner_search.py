"""只用合成峰和合成地形，验证内圈不得绕过全局竞争和当帧复核。"""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from bsm import locator as loc, mapdata
from test_night_locator import map_levels, minimap, terrain


class InnerSearchTests(unittest.TestCase):
    def setUp(self):
        self.matcher = loc.Matcher({})
        self.matcher.levels = {region: {} for region in mapdata.REGIONS}
        self.frame = np.zeros((290, 310, 3), np.uint8)
        self.home = loc.Fix("xysg", 512, 512, 1.74, .48)
        self.rival = replace(self.home, x=900, score=.466)
        self.inner = replace(self.home, x=514, score=.65)
        self.other = replace(self.rival, score=.53)

    def search(self, *, inner=None, rival_corr=.08, home=None, region="xysg",
               scales=loc.SCALES, inner_corr=.56):
        templates = {1.74: None, 1.70: None}
        self.matcher._global_peaks = Mock(side_effect=[
            ([home or self.home, self.rival], templates),
            ([inner or self.inner, self.other], templates)])
        self.matcher.detail_correlation = lambda h, tpl: (
            rival_corr if h.x == 900 else inner_corr if h.score > .6 else .54)
        return self.matcher.global_search(self.frame, scales, region, clean=loc.base_mask())

    def test_default_keeps_regular_vote_without_inner_search(self):
        vote = self.search()
        self.assertEqual(self.matcher._global_peaks.call_count, 1)
        self.assertEqual(self.matcher.detail_reason, "primary")
        self.assertFalse(vote.pair_only)
        self.assertEqual(vote.score, self.home.score)
        self.assertFalse(loc.eligible(vote))

    @patch.object(loc, "INNER_RESEARCH", True)
    def test_only_pair_with_full_frame_verification(self):
        vote = self.search()
        self.assertTrue(vote.pair_only)
        self.assertEqual(self.matcher.detail_reason, "inner-pair")
        np.testing.assert_array_equal(self.matcher._global_peaks.call_args.args[-1], loc.base_mask(105))
        self.assertFalse(loc.strong(vote))
        self.assertFalse(loc.temporal_peak(vote))
        tracker = loc.Tracker(self.matcher, "xysg")
        self.matcher.local = Mock(side_effect=[self.home, None, self.home, self.home])
        for i in range(3):
            self.assertIsNone(tracker.verify_search(vote, self.frame, i, i, "xysg"))
            self.assertIsNone(tracker.confirmed_fix)
        self.assertEqual(tracker.verify_search(replace(vote, x=512), self.frame, 3, 3, "xysg"), self.home)
        self.assertEqual(tracker.search_outcome, "paired")
        self.assertEqual(tracker.confirmed_fix, self.home)

    @patch.object(loc, "INNER_RESEARCH", True)
    def test_skip_if_rival_plausible_or_wrong_scope(self):
        for args in (dict(rival_corr=.34), dict(rival_corr=None), dict(region=None),
                     dict(scales=loc.WIDE_SCALES), dict(home=replace(self.home, score=.469)),
                     dict(home=replace(self.home, score=.466))):
            with self.subTest(args=args):
                self.assertFalse(self.search(**args).pair_only)
                self.assertEqual(self.matcher._global_peaks.call_count, 1)

    @patch.object(loc, "INNER_RESEARCH", True)
    def test_inner_must_be_strong_same_peak_and_scale(self):
        for args in (dict(inner=replace(self.inner, x=518)), dict(inner=replace(self.inner, scale=1.70)),
                     dict(inner=replace(self.inner, score=.625)), dict(inner_corr=.33)):
            with self.subTest(args=args):
                vote = self.search(**args)
                self.assertEqual(vote.score, self.home.score)
                self.assertEqual(self.matcher.detail_reason, "primary")
                self.assertFalse(loc.eligible(vote))

    @patch.object(loc, "INNER_RESEARCH", True)
    def test_conflicting_or_expired_pair_cannot_confirm(self):
        vote = self.search()
        for second, now in ((replace(vote, x=530), 1.), (replace(vote, scale=1.7), 1.), (vote, 9.)):
            tracker = loc.Tracker(self.matcher, "xysg")
            self.assertIsNone(tracker.offer_global(vote, 0.))
            self.assertIsNone(tracker.offer_global(second, now))
            self.assertIsNone(tracker.confirmed_fix)

    @patch.object(loc, "INNER_RESEARCH", True)
    def test_pair_never_takes_over_an_existing_anchor(self):
        vote = self.search()
        for kind in ("landing", "detail", "temporal"):
            for x in (vote.x, 900):
                for direct in (True, False):
                    with self.subTest(kind=kind, x=x, direct=direct):
                        tracker = loc.Tracker(self.matcher, "xysg")
                        tracker.provisional = True
                        held = replace(self.home, x=x, provisional=True)
                        tracker.lock(held, 0., landing_until=8. if kind == "landing" else None)
                        if kind == "detail":
                            tracker.detail_recovery = 0
                        self.matcher.local = Mock(return_value=self.home)
                        self.matcher.detail_unique = Mock(return_value=True)
                        for t in (1., 2., 3.):
                            if direct:
                                hit = tracker.offer_global(vote, t)
                            else:
                                hit = tracker.verify_search(vote, self.frame, t, t, "xysg")
                            self.assertIsNone(hit)
                            self.assertEqual(tracker.candidate, (vote, t))
                            self.assertEqual(tracker.anchor, (held, 0.))
                            self.assertTrue(tracker.provisional)
                            self.assertIsNone(tracker.confirmed_fix)


def inner_twins(seed, blend, blur):
    # 真图中心对应小地图。错图左侧贴入相似内圈，右侧放一个低细节、外缘相同的竞争峰。
    day = np.clip(125 + 24 * terrain(seed), 25, 225).astype(np.uint8)
    other = np.clip(125 + 24 * terrain(seed + 1), 25, 225).astype(np.uint8)
    noisy = np.clip(125 + 58 * terrain(seed + 2), 15, 235).astype(np.uint8)
    frame = minimap(day)
    edge = loc.base_mask() > loc.base_mask(105)
    frame[edge] = minimap(noisy)[edge]
    y, x = np.ogrid[-110:111, -110:111]
    inner = x*x + y*y <= 92**2
    tile = day[146:367, 146:367]
    patch = other[146:367, 18:239]
    patch[inner] = np.round(blend * tile[inner] + (1 - blend) * patch[inner])
    rival = other[146:367, 274:495]
    rival[:] = cv2.GaussianBlur(tile, (0, 0), blur)
    rival[~inner] = noisy[146:367, 146:367][~inner]
    return frame, loc.Matcher({"fls": map_levels(day), "xysg": map_levels(other),
                               "xll": map_levels(np.roll(noisy, 170, axis=0))})


class InnerTwinTests(unittest.TestCase):
    @patch.object(loc, "INNER_RESEARCH", True)
    def test_wrong_region_inner_copy_with_outer_interference(self):
        for case in ((7, .54, 16), (2, .58, 16), (2, .62, 13), (11, .62, 16)):
            with self.subTest(case=case):
                frame, matcher = inner_twins(*case)
                # 仅改变竞争范围，实际执行粗搜、精搜和当帧复核。先验证确实能产出内圈票。
                source = matcher.levels.pop("fls")
                partial = matcher.global_search(frame, loc.SCALES, "xysg")
                self.assertFalse(loc.eligible(partial) or loc.temporal_peak(partial))
                matcher.levels["fls"] = matcher.levels["xll"]
                vote = matcher.global_search(frame, loc.SCALES, "xysg")
                self.assertTrue(vote.pair_only)
                self.assertEqual(matcher.detail_reason, "inner-pair")
                self.assertEqual(vote.x, 256)
                tracker = loc.Tracker(matcher, "xysg")
                tracker.step(frame, 0.)
                self.assertIsNone(tracker.verify_search(vote, frame, 0., 0., "xysg"))
                self.assertEqual(tracker.candidate, (vote, 0.))
                for t in (1., 2.):
                    tracker.step(frame, t)
                    repeated = matcher.global_search(frame, loc.SCALES, "xysg")
                    self.assertTrue(repeated.pair_only)
                    self.assertIsNone(tracker.verify_search(repeated, frame, t, t, "xysg"))
                    self.assertIsNone(tracker.anchor)
                # 真图参与竞争后，连续重复同一张错区画面，已有候选也不得配对成功。
                matcher.levels["fls"] = source
                for t in (3., 4., 5.):
                    tracker.step(frame, t)
                    self.assertTrue(tracker.matchable)
                    hit = matcher.global_search(frame, loc.SCALES, "xysg")
                    self.assertFalse(loc.eligible(hit) or loc.temporal_peak(hit))
                    self.assertIsNone(tracker.verify_search(hit, frame, t, t, "xysg"))
                    self.assertIsNone(tracker.anchor)
                    self.assertIsNone(tracker.confirmed_fix)
