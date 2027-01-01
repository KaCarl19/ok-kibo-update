"""独立地图与无坐标提醒共用的单峰检测。仅合成图标。"""
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from bsm import special_kibo as sk


class SingleIconTests(unittest.TestCase):
    def setUp(self):
        self.hsv = np.full((24, 24, 3), (0, 0, 85), np.uint8)
        self.hsv[3:16, 4:10] = 135, 200, 235
        self.hsv[10:15, 14:19] = 15, 211, 240
        self.template = cv2.cvtColor(self.hsv, cv2.COLOR_HSV2BGR)

    def detect(self, hsv, noise=0):
        patch = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        jitter = np.random.default_rng(42).normal(size=(24, 24, 1))
        frame = np.full((290, 310, 3), 85, np.uint8)
        frame[80:104, 100:124] = np.clip(patch + noise*jitter, 0, 255).astype(np.uint8)
        hit, score, center = sk.detect_location(frame, self.template, extra=None)
        self.assertEqual(sk.detect_score(frame, self.template)[0], hit)
        self.assertEqual(center, (112., 92.) if hit else None)
        return hit, score

    def test_weak_peak_checks_both_color_positions(self):
        for shift, noise in ((0, 55), (6, 32)):
            icon = self.hsv.copy()
            icon[10:15, 14:19] = 0, 0, 85
            icon[10+shift:15+shift, 14:19] = 15, 211, 240
            hit, score = self.detect(icon, noise)
            self.assertTrue(sk.MIN_SCORE < score < .65, score)
            self.assertEqual(hit, shift == 0)

    def test_circle_is_reused_but_detections_are_not(self):
        frame = np.full((290, 310, 3), 85, np.uint8)
        circle = [131., 92., 20.]       # 目标中心正好在允许的边缘
        sk._outside.cache_clear()
        self.addCleanup(sk._outside.cache_clear)
        with patch.object(np, "hypot", wraps=np.hypot) as distances:
            self.assertFalse(sk.detect_location(frame, self.template, circle=circle)[0])
            frame[80:104, 100:124] = self.template
            got = sk.detect_location(frame, self.template, circle=circle)
            self.assertEqual((True, (112., 92.)), (got[0], got[2]))
            self.assertEqual(1, distances.call_count)
            # 真图标旁边偏一个像素也可能够分。只留正中的峰，单独测圆周的取舍。
            scores = np.zeros((267, 287), np.float32)
            scores[80, 100] = got[1]
            with patch.object(cv2, "matchTemplate", side_effect=lambda *args: scores.copy()):
                circle[0] += .000001
                self.assertFalse(sk.detect_location(frame, self.template, circle=circle)[0])
                circle[2] += .00001
                self.assertEqual(got, sk.detect_location(frame, self.template, circle=circle))

    def test_faded_strong_peak_requires_chroma_and_score(self):
        for saturation, expected in ((90, True), (65, False), (0, False)):
            icon = self.hsv.copy()
            icon[:, :, 1] = np.minimum(icon[:, :, 1], saturation)
            hit, score = self.detect(icon)
            self.assertEqual(hit, expected)
            if saturation:
                self.assertEqual(score >= .80, expected)
