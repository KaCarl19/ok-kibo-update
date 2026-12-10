from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from bsm.mapdata import MapData
from bsm.render import METERS_PER_PIXEL, scale_length, viewport_image


class RenderTests(unittest.TestCase):
    def test_native_zoom_threshold(self):
        native = Mock(side_effect=lambda x1, y1, x2, y2: np.zeros((y2-y1, x2-x1, 3), np.uint8))
        data = SimpleNamespace(display={2: np.zeros((96, 96, 3), np.uint8)}, original_crop=native)
        viewport_image(data, (128, 128), .749, 32, 32)
        native.assert_not_called()
        image, x, y = viewport_image(data, (128, 128), 2, 32, 32)
        native.assert_called_once_with(120, 120, 136, 136)
        self.assertEqual((image.size, x, y), ((32, 32), 0, 0))

    def test_crop_joins_tiles_and_uses_d2_for_missing_tile(self):
        data = MapData.__new__(MapData)
        data.tiles = Path("tiles")
        data.display = {2: np.full((128, 256, 3), 20, np.uint8)}
        native = np.full((256, 256, 3), 70, np.uint8)
        with patch("bsm.mapdata.read_tile", side_effect=(native, None)) as tile:
            crop = data.original_crop(254, 14, 259, 19)
        self.assertEqual(tile.call_args_list[0].args[0].name, "-16_-16.png")
        self.assertEqual(tile.call_args_list[1].args[0].name, "-15_-16.png")
        self.assertEqual(crop.shape, (5, 5, 3))
        self.assertTrue(np.all(crop[:, :2] == 70))
        self.assertTrue(np.all(crop[:, 2:] == 20))

    def test_round_meter_scale(self):
        self.assertEqual(scale_length(.5/METERS_PER_PIXEL["fls"]), 50)
        self.assertEqual(scale_length(2/METERS_PER_PIXEL["fls"]), 10)
