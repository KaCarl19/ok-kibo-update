import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from bsm.heading import estimate_heading
from bsm.locator import CENTER, Fix, Matcher, Tracker
from bsm.mapdata import NATIVE, ROOT, SIZE, MapData, read_image as _read_image
from bsm import poi
from bsm.poi import FILES, POIIndex, Point, decode, enabled
from bsm.store import UserStore, beijing_now
from r18_fixtures import poi_bytes


def read_image(path):
    """缺少本地私有样本（samples/ 不进仓库）时跳过，而不是报错。"""
    path = Path(path)
    if "samples" in path.parts and not path.exists():
        raise unittest.SkipTest(f"缺少本地样本 {path.name}")
    return _read_image(path)


class PointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        """点位文件不再随软件带，现编几份一样格式的。以前自己下过的人，老窗口照样读得了。"""
        box = tempfile.TemporaryDirectory(dir=ROOT)
        cls.addClassCleanup(box.cleanup)
        cls.root = Path(box.name)
        rows = [{"id": f"p{i}", "categoryLabel": "宝箱" if i % 2 else "星律", "markerType": "chest" if i % 2 else "normal",
                 "map": {"lng": 200 + i % 60 * 30, "lat": 3600 + i // 60 * 30}} for i in range(1800)]
        rows.append({"id": "s", "categoryLabel": "实体", "markerType": "spawner", "map": {"lng": 1, "lat": 1}})
        for filename in FILES.values():
            path = cls.root / "maps" / "poi" / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(poi_bytes(rows))
        cls.enterClassContext(patch.object(poi, "ROOT", cls.root))
        cls.index = POIIndex.load("fls")

    def test_decode_coordinates(self):
        for region, filename in FILES.items():
            with self.subTest(region=region):
                index = POIIndex.load(region)
                source = decode(self.root / "maps" / "poi" / filename)
                row = next(p for p in source["points"] if p["markerType"] == "chest")
                point = next(p for p in index.points if p.id == row["id"])
                _, height, offset = NATIVE.get(region, (None, SIZE, 0))
                self.assertEqual((point.x, point.y),
                                 (row["map"]["lng"] + offset, height - row["map"]["lat"] + offset))
                self.assertNotIn("实体", index.categories)
                self.assertEqual(len(index.points), 1800)

    def test_filter_defaults(self):
        for category in ("宝箱", "传送设施", "解谜(水)", "奇波蛋", "闪光调查点", "自定义标记"):
            self.assertTrue(enabled(category, {}))
        for category in ("采集物", "实体", "NPC", "装饰蛋", "出生与传送落点"):
            self.assertFalse(enabled(category, {}))
        self.assertTrue(enabled("采集物", {"采集物": True}))
        self.assertFalse(enabled("宝箱", {"宝箱": False}))

    def test_search_name_or_category(self):
        self.assertTrue(list(self.index.search("宝箱")))
        index = POIIndex([Point("a", "Sample Title", "宝箱", 1, 1)])
        self.assertEqual([p.id for p in index.search(" TITLE ")], ["a"])
        self.assertEqual([p.id for p in index.search("宝箱")], ["a"])
        self.assertEqual(list(index.search("absent")), [])

    def test_nearby_order_filters_and_direction(self):
        index = POIIndex([Point("a", "箱", "宝箱", 253, 255), Point("b", "箱", "宝箱", 257, 253),
                          Point("c", "箱", "宝箱", 280, 255), Point("d", "草", "采集物", 255, 255)])
        result = index.nearby(255, 255, {}, {"a"})
        self.assertEqual([(p.id, direction) for p, _, direction in result], [("b", "东北"), ("c", "东")])
        self.assertAlmostEqual(result[0][1], math.sqrt(8))

    def test_visible_thins_and_preserves_selection(self):
        center = (1100, 3700)
        visible = self.index.visible(center, .5, 900, 650, {}, set(), False)
        self.assertTrue(visible)
        self.assertLessEqual(len(visible), 400)
        point = visible[0]
        self.assertNotIn(point, self.index.visible(center, .5, 900, 650, {}, {point.id}, True))
        self.assertIn(point, self.index.visible(center, .1, 900, 650, {}, set(), False, selected=point))


class StoreTests(unittest.TestCase):
    def test_done_persists_per_region(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "user.json"
            store = UserStore(path)
            self.assertTrue(store.toggle("fls", "point"))
            reloaded = UserStore(path)
            self.assertEqual(reloaded.done("fls"), {"point"})
            self.assertEqual(reloaded.done("xysg"), set())
            self.assertFalse(reloaded.toggle("fls", "point"))
            self.assertEqual(UserStore(path).done("fls"), set())

    def test_atomic_roundtrip(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            path = Path(directory) / "data" / "user.json"
            store = UserStore(path)
            marker = store.add_marker("fls", "营地", 123, 456)
            store.data["collapsed"] = True
            store.data["filters"]["宝箱"] = False
            store.save()
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["user.json", "user.json.bak"])
            reloaded = UserStore(path)
            self.assertEqual(reloaded.data, store.data)
            self.assertEqual(reloaded.markers("fls"), [marker])
            self.assertTrue(beijing_now().endswith("+08:00"))


class MinimapTests(unittest.TestCase):
    def test_tracker_recovers_through_minimap_rim_haze(self):
        tracker = Tracker(Matcher({"fls": MapData("fls")}))
        tracker.offer_global(Fix("fls", 814, 4672, 1.70, .8, .2), 0)
        frame = read_image(ROOT / "samples" / "live1" / "0510.png")
        fix, state, _ = tracker.step(frame, .4)
        self.assertEqual(state, "已定位")
        self.assertLess(math.dist((fix.x, fix.y), (822, 4682)), 4)

    def test_heading_rotated_sample(self):
        frame = read_image(ROOT / "samples" / "mini_0080.png")
        x, y = CENTER
        patch = frame[y-14:y+15, x-14:x+15]
        base = estimate_heading(frame)
        self.assertAlmostEqual(base, 90, delta=15)
        for rotation in (90, 180, 270):
            transformed = np.zeros_like(frame)
            matrix = cv2.getRotationMatrix2D((14, 14), rotation, 1)
            transformed[y-14:y+15, x-14:x+15] = cv2.warpAffine(patch, matrix, (29, 29))
            heading = estimate_heading(transformed)
            self.assertIsNotNone(heading)
            self.assertAlmostEqual((heading-base+rotation+180) % 360-180, 0, delta=5)
        self.assertIsNone(estimate_heading(np.zeros_like(frame)))
