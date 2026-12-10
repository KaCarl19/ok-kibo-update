from http.cookiejar import CookieJar
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

import cv2
import numpy as np

from bsm.lan import LanServer
from bsm.mapdata import SIZE
from bsm.poi import POIIndex, Point
from bsm.render import (PALETTES, SPAWN_DIM_ALPHA, composite_spawn_bgr,
                        spawn_overlay_png)
from bsm.store import UserStore
from bsm.sweep import MASK_SCALE, MASK_SIZE, SweepTracker, spawn_mask
from bsm.ui import MapWindow


class SpawnRangeTests(unittest.TestCase):
    def test_radius_categories_union_and_index_revision(self):
        region = "xysg"
        center = 300
        radius = 40 / (2100 / SIZE) / MASK_SCALE
        offset = round(radius * 1.5)
        points = [
            Point("a", "", "可捕捉奇波", center * MASK_SCALE, center * MASK_SCALE),
            Point("b", "", "奇波候选出生位置", (center + offset) * MASK_SCALE, center * MASK_SCALE),
            Point("c", "", "普通生物", 600 * MASK_SCALE, center * MASK_SCALE),
        ]
        index = POIIndex(points)
        mask = spawn_mask(region, index)
        self.assertEqual(mask.shape, (MASK_SIZE, MASK_SIZE))
        self.assertEqual(mask.dtype, np.uint8)
        self.assertIs(mask, spawn_mask(region, index))
        self.assertEqual(mask[center - int(radius) + 1, center], 255)
        self.assertEqual(mask[center - int(radius) - 2, center], 0)
        self.assertEqual(mask[center, center + offset // 2], 255)
        self.assertEqual(mask[center, center + offset], 255)
        self.assertEqual(mask[center, 600], 0)
        np.testing.assert_array_equal(mask, spawn_mask(region, POIIndex(points[:1])) |
                                     spawn_mask(region, POIIndex(points[1:2])))
        self.assertEqual(spawn_mask(region, POIIndex(points[2:])).max(), 0)

    def test_spawn_dimming_and_outline(self):
        base = np.full((32, 32, 3), 150, np.uint8)
        mask = np.zeros(base.shape[:2], np.uint8)
        mask[8:24, 8:24] = 255
        bounds = (0, 0, SIZE, SIZE)
        for theme, palette in PALETTES.items():
            with self.subTest(theme=theme):
                rgb = bytes.fromhex(palette["CANVAS"][1:])
                expected = [int(150 * (1 - SPAWN_DIM_ALPHA) + channel * SPAWN_DIM_ALPHA)
                            for channel in reversed(rgb)]
                image = composite_spawn_bgr(base.copy(), mask, *bounds, theme)
                np.testing.assert_array_equal(image[0, 0], expected)
                np.testing.assert_array_equal(image[8:24, 8:24], base[8:24, 8:24])
                self.assertFalse(np.array_equal(image[7, 16], image[6, 16]))
                encoded = np.frombuffer(spawn_overlay_png(mask, theme), dtype=np.uint8)
                overlay = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
                self.assertEqual(overlay[16, 16, 3], 0)
                self.assertEqual(overlay[0, 0, 3], round(255 * SPAWN_DIM_ALPHA))

    def test_store_toggle_and_phone_revision(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            profile = root / "user.json"
            profile.write_text(json.dumps({"sweep": {"visible": True}}), encoding="utf-8")
            window = MapWindow.__new__(MapWindow)
            window.store = UserStore(profile)
            self.assertIs(window.store.data["show_spawn_range"], False)
            window.lan = LanServer(lambda: {}, root / "lan.json")
            window.sweep = SweepTracker()
            window.sweep_stats = Mock(return_value={"kibo": (0, 0), "boss": (0, 0), "uncovered": ()})
            window.map_catches = Mock(return_value=())
            window.pois = {}
            mask = np.zeros((1, 1), np.uint8)
            images = {theme: spawn_overlay_png(mask, theme) for theme in PALETTES}
            window.spawn_layers = {"xysg": (mask, images)}
            window.spawn_revision = 1
            window.sweep_lan_key = None
            window.schedule_save = window.store.save
            window.request_draw = Mock()
            window.refresh_sweep_ui = Mock()
            window.source_pois = {}
            window.sync_lan_sweep()
            revision = window.lan.sweep_version

            stopped = Mock()
            stopped.is_set.return_value = False
            self.assertEqual(window.lan.enqueue_sweep_action("xysg", "spawn", stopped), 202)
            window.sync_lan_sweep()
            self.assertGreater(window.lan.sweep_version, revision)
            self.assertIs(window.lan.sweep_data["xysg"]["show_spawn_range"], True)
            self.assertEqual(window.lan.spawn_images["xysg"], ("1", images))
            self.assertIs(UserStore(profile).data["show_spawn_range"], True)

            window.lan.start(port=0, host="127.0.0.1")
            self.addCleanup(window.lan.stop)
            base = f"http://127.0.0.1:{window.lan.port}"
            opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
            with opener.open(f"{base}/?k={window.lan.token}", timeout=3) as response:
                self.assertEqual(response.status, 200)
            with opener.open(f"{base}/api/sweep?region=xysg", timeout=3) as response:
                payload = json.load(response)
                self.assertEqual(payload["version"], window.lan.sweep_version)
                self.assertIs(payload["show_spawn_range"], True)
            url = f"{base}/api/spawn?region=xysg&v={payload['spawn_key']}&theme=light"
            with opener.open(url, timeout=3) as response:
                self.assertEqual(response.headers["Content-Type"], "image/png")
                self.assertEqual(response.read(), images["light"])

            revision = window.lan.sweep_version
            window.sync_lan_sweep()
            self.assertEqual(window.lan.sweep_version, revision)
            window.toggle_spawn_range()
            window.sync_lan_sweep()
            self.assertGreater(window.lan.sweep_version, revision)
            self.assertNotIn("xysg", window.lan.spawn_images)
            with self.assertRaises(HTTPError) as missing:
                opener.open(url, timeout=3)
            self.assertEqual(missing.exception.code, 404)
            missing.exception.close()
            self.assertIs(UserStore(profile).data["show_spawn_range"], False)
