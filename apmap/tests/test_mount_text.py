"""步行 / 骑乘文字识别：右侧「退出骑乘 / 开启骑乘轮盘」与技能栏 Space，适配各分辨率。"""
import unittest
from queue import SimpleQueue
from unittest.mock import MagicMock, patch

import numpy as np

import app
from bsm.mount import (MOUNT_TEXT_BANDS, MountState, mount_crop, mount_from_bands, mount_from_text, mount_text_bands,
                       mount_text_region, mount_text_scale)


class TextRuleTests(unittest.TestCase):
    def test_riding_text(self):
        for text in ("退出骑乘 T", "出骑乘", "星结奇波 Space Shift", "space"):
            self.assertEqual(mount_from_text(text), MountState(True), text)

    def test_walking_text_including_low_res_misreads(self):
        for text in ("骑乘@ 开启骑乘轮盘 长按", "开启乘轮盘长按", "开启轮长按 星结奇波", "廾启骑乘轮盘"):
            self.assertEqual(mount_from_text(text), MountState(False), text)

    def test_riding_wins_over_walking_words(self):
        self.assertEqual(mount_from_text("退出骑乘 开启骑乘轮盘"), MountState(True))

    def test_unreadable_is_none(self):
        for text in ("", None, "星结奇波 动作表情 Shift", "编队 F3 F5"):
            self.assertIsNone(mount_from_text(text), text)


class LeftoverTests(unittest.TestCase):
    """12-23 实机：下了坐骑以后，顶上还留着骑着时的「提升高度」「降低高度」两行，下面是「骑乘 T」。"""
    UP = "提升高度 Space 降低高度 Ctrl"

    def read(self, *texts):
        seen = []
        return mount_from_bands(seen.append(text) or text for text in texts), len(seen)

    def test_two_leftover_lines_do_not_mean_riding(self):
        for below in ("降低高度 Ctrl 骑乘 T 开启骑乘轮盘 长按 T", "Ctrl 骑乘T 开启骑乘轮盘长按", "骑乘 T"):
            self.assertEqual((MountState(False), 2), self.read(self.UP, below, "星结奇波"), below)
        self.assertEqual((MountState(False), 1), self.read(self.UP + " 骑乘 T", "用不着看"))

    def test_really_riding_stays_riding(self):
        for below in ("降低高度 Ctrl 退出骑乘 T 开启骑乘轮盘 长按 T", "Ctrl 退 出骑乘 T"):
            self.assertEqual((MountState(True), 2), self.read(self.UP, below, "星结奇波"), below)
        for below in ("Ctrl 迟山骑乘 T 开启骑乘轮盘 长按 T", "开启骑乘轮盘 长按 T", ""):          # 认错了、没认全的，不能当成站着
            self.assertEqual(MountState(True), self.read(self.UP, below, "", "")[0], below)

    def test_the_usual_ones_still_stop_at_the_first_line(self):
        self.assertEqual((MountState(False), 1), self.read("骑乘 T 开启骑乘轮盘 长按 T", "用不着看"))
        self.assertEqual((MountState(True), 1), self.read("退出骑乘 T", "用不着看"))
        self.assertEqual((None, 2), self.read("星结奇波", ""))


class ResolutionTests(unittest.TestCase):
    SIZES = ((1280, 720), (1366, 768), (1600, 900), (1920, 1080), (1920, 1200), (2560, 1080),
             (2560, 1440), (3440, 1440), (3840, 2160), (5120, 1440), (1024, 768))

    def test_region_contains_mount_crop_for_every_resolution(self):
        for w, h in self.SIZES:
            x, y, rw, rh = mount_text_region(w, h)
            mx, my = mount_crop(w, h)
            self.assertTrue(0 <= x <= mx and y <= my, (w, h))
            self.assertEqual((x + rw, y + rh), (w, h))

    def test_text_scaled_to_similar_size(self):
        for w, h in self.SIZES:
            self.assertTrue(1080 <= h * mount_text_scale(h) <= 2160, (w, h))

    def test_bands_cover_list_and_keycaps_at_every_resolution(self):
        for w, h in self.SIZES:
            x, y, rw, rh = mount_text_region(w, h)
            bands = list(mount_text_bands(np.zeros((rh, rw, 3), np.uint8), h))
            self.assertEqual(len(bands), len(MOUNT_TEXT_BANDS), (w, h))
            scale = mount_text_scale(h)
            for band, (a, b) in zip(bands, MOUNT_TEXT_BANDS):
                self.assertAlmostEqual(band.shape[0], (b - a) * h * scale, delta=4)


class ReadPcMountTests(unittest.TestCase):
    def sampler(self, texts):
        capture = MagicMock()
        _, _, rw, rh = mount_text_region(1280, 720)
        capture.grab_client.return_value = np.zeros((rh, rw, 3), np.uint8)
        sampler = app.SweepSampler(capture, SimpleQueue())
        sampler.ocr = MagicMock(unavailable=False)
        sampler.ocr.recognize.side_effect = list(texts)
        return sampler

    def test_text_first_and_stops_at_first_hit(self):
        sampler = self.sampler(["", "退出骑乘"])
        with patch.object(app, "detect_mount_state") as geo:
            self.assertEqual(sampler.read_pc_mount((1280, 720)), MountState(True))
        geo.assert_not_called()
        self.assertEqual(sampler.ocr.recognize.call_count, 2)
        sampler.capture.grab_client.assert_called_once_with(region=mount_text_region(1280, 720))

    def test_unreadable_text_keeps_state_without_shape_guess(self):
        sampler = self.sampler([""] * len(MOUNT_TEXT_BANDS))
        with patch.object(app, "detect_mount_state", return_value=MountState(True)) as geo:
            self.assertIsNone(sampler.read_pc_mount((1280, 720)))
        geo.assert_not_called()

    def test_shape_fallback_when_ocr_unavailable(self):
        sampler = self.sampler([])
        sampler.ocr.unavailable = True
        with patch.object(app, "detect_mount_state", return_value=MountState(False)) as geo:
            self.assertEqual(sampler.read_pc_mount((1280, 720)), MountState(False))
        crop = geo.call_args[0][0]
        mx, my = mount_crop(1280, 720)
        self.assertEqual(crop.shape[:2], (720 - my, 1280 - mx))

    def test_fly_only_keycaps_above_crop_count_as_mounted(self):
        """只能飞的坐骑键帽在 mount_crop 上方：没有 OCR 时也要在整块文字区里认出飞行键帽。"""
        sampler = self.sampler([])
        sampler.ocr.unavailable = True
        with patch.object(app, "detect_flight_keycaps", return_value=True) as caps, \
                patch.object(app, "detect_mount_state", return_value=None) as geo:
            self.assertEqual(sampler.read_pc_mount((1280, 720)), MountState(True))
        _, _, rw, rh = mount_text_region(1280, 720)
        self.assertEqual(caps.call_args[0][0].shape[:2], (rh, rw))
        self.assertEqual(caps.call_args[0][1], 720)
        geo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
