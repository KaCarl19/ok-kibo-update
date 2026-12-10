"""Offline region layers, geometry, and viewport regressions."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from bsm import assets, regions
from bsm.mapdata import ROOT, SIZE, cache_paths
from bsm.imageio import imread_any
from bsm.poi import FILES, decode, point_entries
from bsm.render import viewport_image
from bsm.store import REGION_LAYER_KEYS, UserStore, sanitize


LAYERS = (True, True, True)
VORTEX_CENTER = (3845, 4060)  # Canvas position of the visible whirlpool in the xysg basemap.


class CachedMapFixture:
    def __init__(self, region):
        self.display = {
            factor: imread_any(cache_paths(ROOT / "maps" / "cache", region, factor)[0])
            for factor in (2, 8)
        }

    def original_crop(self, x1, y1, x2, y2):
        return cv2.resize(self.display[2][y1//2:y2//2, x1//2:x2//2], (x2-x1, y2-y1))


def assignment(entries):
    return regions.ASSIGNMENT + "=" + json.dumps({"maps": {"tc-100000": entries}})


class RegionTests(unittest.TestCase):
    def test_missing_corrupt_and_recursive_files_log_once(self):
        with (TemporaryDirectory() as directory, patch.object(regions.logging, "warning") as warn,
              patch.object(regions, "load_game_boundary", return_value={})):
            for i, payload in enumerate((None, "unsupported", "window.RegionExplorationData=" + "[" * 2000)):
                path = Path(directory) / str(i)
                if payload is not None:
                    path.write_text(payload, encoding="utf-8")
                self.assertEqual(regions.load_regions(path), {})
                regions.load_regions.cache_clear()
                self.assertEqual(regions.load_regions(path), {})
            self.assertEqual(warn.call_count, 3)

    def test_validation_rejects_odd_shapes_and_accepts_concave_outline(self):
        polygon = [[101, 100], [101, 101], [100.8, 101], [100.8, 100.2], [100, 100.2], [100, 100]]
        for outline in (False, [[0, 0], [1, 1], [2, 2]], [[0, 0], [1, 1], [2, True]],
                        [[0, 0], [1, 1], [2, float("inf")]], [1, 2, 3]):
            self.assertFalse(assets._valid(Path(regions.FILENAME),
                                           assignment([{"name": "test", "outline": outline}]).encode()))
        decoded = regions.decode_regions(assignment([{"name": "test", "outline": polygon}]))
        item, = regions._geometry(decoded["xysg"]).regions
        self.assertGreater(cv2.pointPolygonTest(item.polygon, item.anchor, False), 0)

    @unittest.skipUnless(regions.REGION_FILE.is_file() and (ROOT / "maps" / "poi" / FILES["xysg"]).is_file(),
                         "downloaded region and POI fixtures are required")
    def test_live_geometry_and_chest_coordinates(self):
        maps = regions.load_regions()
        self.assertEqual({key: len(value.regions) for key, value in maps.items()}, {"xysg": 5, "fls": 4, "xll": 0})
        xysg = maps["xysg"]
        woodland = next(r for r in xysg.regions if r.name == "倚风林地")
        points = point_entries(decode(ROOT / "maps" / "poi" / FILES["xysg"]))
        chests = [(p["map"]["lng"], SIZE - p["map"]["lat"]) for p in points
                  if p.get("category") == "chest" and str(p.get("raw", {}).get("worldAreaIds")) == "100001"]
        self.assertTrue(chests)
        self.assertGreaterEqual(sum(cv2.pointPolygonTest(woodland.polygon, p, False) >= 0
                                    for p in chests) / len(chests), .8)
        self.assertGreater(cv2.pointPolygonTest(xysg.outer[0], VORTEX_CENTER, False), 0)
        for region_map in maps.values():
            self.assertEqual(len(region_map.outer), 1)
            contour, = region_map.outer
            self.assertGreater(cv2.contourArea(contour), 0)
            for item in region_map.regions:
                self.assertGreater(cv2.pointPolygonTest(item.polygon, tuple(map(float, item.anchor)), False), 0)
        # 地图外缘取自游戏红色边界：新芽山谷五个区域的标注点都在边界内（弗利斯城邦的终战之痕目前在边界外）
        for item in xysg.regions:
            self.assertGreater(cv2.pointPolygonTest(xysg.outer[0], tuple(map(float, item.anchor)), False), 0)

    def test_outer_contour_fills_internal_hole(self):
        outline = np.array([[100, 100], [100, 1000], [1000, 1000], [1000, 100],
                            [670, 100], [670, 670], [330, 670], [330, 100]], np.float32)
        bridge = np.array([[315, 115], [315, 220], [685, 220], [685, 115]], np.float32)
        hole = (500, 450)
        geometry = regions._geometry([("horseshoe", outline), ("bridge", bridge)])
        self.assertLess(cv2.pointPolygonTest(outline, hole, False), 0)
        self.assertLess(cv2.pointPolygonTest(bridge, hole, False), 0)
        self.assertGreater(cv2.pointPolygonTest(geometry.outer[0], hole, False), 0)

    def test_shared_border_midway_through_overlap_or_gap(self):
        def square(left):
            return np.array([[left, 100], [left + 100, 100],
                             [left + 100, 200], [left, 200]], np.float32)

        for second_left in (180, 220):
            with self.subTest(second_left=second_left):
                geometry = regions._geometry([("left", square(100)), ("right", square(second_left)),
                                              ("detached", square(400))])
                self.assertEqual(len(geometry.outer), 2)
                line, = geometry.borders
                midpoint = (200 + second_left) / 2
                self.assertTrue(np.all(np.abs(line[:, 0] - midpoint) <= 3), line)
                self.assertGreater(np.ptp(line[:, 1]), 80)

    def test_optional_asset_download(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stop = SimpleNamespace(is_set=lambda: False)
            with patch.object(assets, "_fetch", return_value=1) as fetch:
                self.assertEqual(assets.download_all(lambda *_: None, stop, root=root, regions=(),
                                                     include_poi=False, include_regions=True), 1)
                fetch.assert_called_once_with(root / "poi" / regions.FILENAME,
                                              f"{assets.POI_BASE}/js/{regions.FILENAME}", False, stop)

    def test_layer_preferences_persist(self):
        self.assertTrue(all(sanitize({})[key] for key in REGION_LAYER_KEYS))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "user.json"
            store = UserStore(path)
            for key in REGION_LAYER_KEYS:
                store.data[key] = False
            store.save()
            self.assertEqual([UserStore(path).data[key] for key in REGION_LAYER_KEYS], [False] * 3)

    @unittest.skipUnless(regions.REGION_FILE.is_file() and all(
        cache_paths(ROOT / "maps" / "cache", region, factor)[0].is_file()
        for region in ("xysg", "fls", "xll") for factor in (2, 8)
    ), "downloaded region data and basemap caches are required")
    def test_viewport_smoke_and_layer_isolation(self):
        ready = threading.Event()
        regions.set_ready_listener(ready.set)
        self.addCleanup(regions.set_ready_listener, None)
        regions.forget_regions()
        data = CachedMapFixture("xysg")
        args = (data, (4096, 4096), .08, 800, 660)
        first, _, _ = viewport_image(*args, region="xysg", region_layers=LAYERS)
        self.assertEqual(first.tobytes(), viewport_image(*args)[0].tobytes())  # 边界在后台算，首帧不等待
        self.assertTrue(ready.wait(30))
        for region in ("xysg", "fls", "xll"):
            data = CachedMapFixture(region)
            for zoom in (.08, .18, .9):
                with self.subTest(region=region, zoom=zoom):
                    args = (data, (4096, 4096), zoom, 800, 660)
                    image, x, y = viewport_image(*args, region=region, region_layers=LAYERS)
                    baseline, bx, by = viewport_image(*args)
                    self.assertEqual((x, y, image.size), (bx, by, baseline.size))
                    if zoom == .08:  # 夏露露村也有游戏边界（地图外缘）
                        self.assertNotEqual(image.tobytes(), baseline.tobytes())
                    if region == "xysg" and zoom in (.08, .9):
                        labels, _, _ = viewport_image(*args, region=region, region_layers=(False, True, False))
                        self.assertEqual(labels.tobytes() == baseline.tobytes(), zoom == .9)


if __name__ == "__main__":
    unittest.main()
