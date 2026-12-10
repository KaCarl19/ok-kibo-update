"""Cloud gaming (mobile layout): minimap prior and mount detection on synthetic frames."""
import unittest

import cv2
import numpy as np

from bsm import calibrate
from bsm.mount import (MOBILE_MAIN_BUTTON, MOBILE_SKILL_BUTTONS, MountState,
                       detect_mobile_mount_state)


def ring(image, width, height, spec, color=(230, 230, 230)):
    dx, cy, r = spec
    # 用 shift=4 画亚像素圆，避免取整后圆环偏出评分采样带。
    center = (round((width - dx * height) * 16), round(cy * height * 16))
    cv2.circle(image, center, round(r * height * 16), color,
               max(1, round(r * height * 2 / 123)), cv2.LINE_AA, 4)


def hud(width=1920, height=1080, skills=True):
    image = np.full((height, width, 3), 60, np.uint8)
    ring(image, width, height, MOBILE_MAIN_BUTTON)
    if skills:
        for spec in MOBILE_SKILL_BUTTONS:
            ring(image, width, height, spec)
    return image


class MobileMountTests(unittest.TestCase):
    def test_walking_riding_and_no_hud(self):
        self.assertEqual(detect_mobile_mount_state(hud(skills=True)), MountState(False))
        self.assertEqual(detect_mobile_mount_state(hud(skills=False)), MountState(True))
        self.assertIsNone(detect_mobile_mount_state(np.full((1080, 1920, 3), 60, np.uint8)))
        self.assertIsNone(detect_mobile_mount_state(None))

    def test_scales_with_viewport(self):
        self.assertEqual(detect_mobile_mount_state(hud(2404, 1352, skills=False)), MountState(True))
        self.assertEqual(detect_mobile_mount_state(hud(1280, 720, skills=True)), MountState(False))


class MobilePriorTests(unittest.TestCase):
    def test_mobile_prior_matches_measured_ring(self):
        x, y, r = calibrate.mobile_prior_circle(2404, 1352)
        self.assertAlmostEqual(x, 250, delta=2)
        self.assertAlmostEqual(y, 212, delta=2)
        self.assertAlmostEqual(r, 144, delta=2)


if __name__ == "__main__":
    unittest.main()
