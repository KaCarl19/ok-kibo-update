from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import numpy as np

from bsm.explore import cell_point
from bsm.lan import LanServer
from bsm.poi import Point
from bsm.render import METERS_PER_PIXEL, viewport_image
from bsm.store import BEIJING, UserStore, sanitize, sweep_defaults
from bsm.sweep import (
    SWEEP_RADIUS_METERS,
    SweepTracker,
    delete_catch_image,
    prune_catch_images,
    radius_px,
    save_catch_image,
    sweep_day_key,
)


class SweepDayTests(unittest.TestCase):
    def test_day_key_rolls_over_at_four_am_beijing_time(self):
        before = datetime(2026, 12, 2, 3, 59, 59, tzinfo=BEIJING)
        at_four = datetime(2026, 12, 2, 4, 0, 0, tzinfo=BEIJING)
        self.assertEqual(sweep_day_key(before), "2026-12-01")
        self.assertEqual(sweep_day_key(at_four), "2026-12-02")

        utc_before = datetime(2026, 12, 1, 19, 59, 59, tzinfo=timezone.utc)
        utc_at_four = datetime(2026, 12, 1, 20, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(sweep_day_key(utc_before), "2026-12-01")
        self.assertEqual(sweep_day_key(utc_at_four), "2026-12-02")

    def test_ensure_fresh_day_and_from_data_clear_previous_day(self):
        day1 = datetime(2026, 12, 2, 3, 50, 0, tzinfo=BEIJING)
        day2 = datetime(2026, 12, 2, 4, 5, 0, tzinfo=BEIJING)
        tracker = SweepTracker(enabled=True, visible=False, day=sweep_day_key(day1))
        self.assertTrue(tracker.record("xysg", 1000, 1000, now=day1, mono=10.0))
        tracker.add_catch("xysg", 1000, 1000, name="异色小夜蝠", prefix="异色", shiny=True, now=day1)
        self.assertTrue(tracker.grid("xysg").cells[cell_point(1000, 1000)[::-1]])
        self.assertEqual(len(tracker.catches), 1)

        self.assertFalse(tracker.ensure_fresh_day(now=day1 + timedelta(minutes=5)))
        self.assertTrue(tracker.ensure_fresh_day(now=day2))
        self.assertEqual(tracker.day, "2026-12-02")
        self.assertFalse(tracker.grid("xysg").cells.any())
        self.assertEqual(tracker.today_catches(), [])
        self.assertEqual(len(tracker.catches), 1)
        self.assertFalse(tracker.grid("xysg").cells.any())
        self.assertTrue(tracker.enabled)
        self.assertFalse(tracker.visible)

        reloaded = SweepTracker.from_data({
            "enabled": True, "visible": True, "mount_radius": 120,
            "foot_radius": 25, "day": "2026-12-01",
            "strokes": {"xysg": [[[1000, 1000]]]},
            "catches": [{"id": "c1", "time": "03:50:00", "region": "xysg", "x": 1000, "y": 1000,
                         "name": "星彩", "prefix": "星彩", "shiny": False, "source": "auto"}],
        }, now=day2)
        self.assertEqual(reloaded.day, "2026-12-02")
        self.assertFalse(reloaded.grid("xysg").cells.any())
        self.assertEqual(reloaded.today_catches(), [])
        self.assertEqual(len(reloaded.catches), 1)
        self.assertTrue(reloaded.enabled)
        self.assertEqual(reloaded.mount_radius, 120)
        self.assertEqual(reloaded.foot_radius, 25)


class SweepRecordingTests(unittest.TestCase):
    def test_radius_pixels_match_hundred_meters(self):
        for region in ("xysg", "fls", "xll"):
            self.assertAlmostEqual(radius_px(region), SWEEP_RADIUS_METERS / METERS_PER_PIXEL[region])

    def test_catches_add_upgrade_undo_and_summary(self):
        now = datetime(2026, 12, 2, 10, 0, 0, tzinfo=BEIJING)
        tracker = SweepTracker(enabled=True, day=sweep_day_key(now))
        c1 = tracker.add_catch("xysg", 1000, 1000, name="异色小夜蝠", prefix="异色", shiny=False, now=now)
        self.assertTrue(tracker.update_catch(c1["id"], shiny=True))
        tracker.add_catch("fls", 2000, 2000, name="星彩咕噜球", prefix="星彩", shiny=False, now=now)
        self.assertEqual(tracker.catch_summary(), {"total": 2, "shiny": 1, "star": 1, "variant": 1})
        tracker.undo_catch()
        self.assertEqual(tracker.catch_summary(), {"total": 1, "shiny": 1, "star": 0, "variant": 1})

    def test_stats_counts_and_uncovered_sorting(self):
        now = datetime(2026, 12, 2, 10, 0, 0, tzinfo=BEIJING)
        tracker = SweepTracker(enabled=True, day=sweep_day_key(now))
        tracker.record("xysg", 1000, 1000, now=now)
        points = [
            Point("k1", "奇波1", "可捕捉奇波", 1050, 1000),
            Point("k2", "候选1", "奇波候选出生位置", 4000, 4000),
            Point("b1", "首领1", "地区首领", 1000, 1080),
            Point("b2", "首领2", "地区首领", 5000, 5000),
            Point("e1", "蛋1", "奇波蛋", 1020, 1020),
            Point("e2", "蛋候选1", "奇波蛋刷新候选", 6000, 6000),
            Point("c1", "宝箱1", "宝箱", 2000, 2000),
        ]
        st = tracker.stats("xysg", points)
        self.assertEqual(st["kibo"], (1, 2))
        self.assertEqual(st["boss"], (1, 2))
        self.assertEqual(st["egg"], (1, 2))
        # Without origin, bosses appear before kibo.
        self.assertEqual([p.id for p in st["uncovered"]], ["b2", "k2"])

        st_origin = tracker.stats("xysg", points, origin=(3900, 3900))
        self.assertEqual([p.id for p in st_origin["uncovered"]], ["k2", "b2"])


class SweepPersistenceAndRenderTests(unittest.TestCase):
    def test_store_sanitizes_and_merges_catch_records(self):
        self.assertEqual(sanitize({})["sweep"], sweep_defaults())
        sanitized_catches = sanitize({
            "sweep": {
                "catches": [{"id": "c1", "time": "03:50:00", "region": "xysg", "x": 1000, "y": 1000,
                             "name": "星彩", "prefix": "星彩", "shiny": False, "source": "auto",
                             "image": "data/catches/2026-12-02/120000_xysg_星彩_c1.jpg"},
                            {"id": "c2", "time": "03:51:00", "region": "xysg", "x": 1000, "y": 1000,
                             "name": "异色", "prefix": "异色", "shiny": False, "source": "auto",
                             "image": "../../evil.jpg"}],
            }
        })["sweep"]["catches"]
        self.assertEqual(len(sanitized_catches), 2)
        self.assertEqual(sanitized_catches[0]["image"], "data/catches/2026-12-02/120000_xysg_星彩_c1.jpg")
        self.assertEqual(sanitized_catches[1]["image"], "")

        # Catch screenshot save / overwrite / delete on Chinese path
        with TemporaryDirectory() as directory:
            root_dir = Path(directory)
            frame = np.full((120, 200, 3), (80, 140, 200), dtype=np.uint8)
            rel1 = save_catch_image(frame, "2026-12-02", "abc123", "xysg", "星彩蒜绒", root=root_dir)
            self.assertTrue(rel1.startswith("data/catches/2026-12-02/"))
            self.assertTrue((root_dir / rel1).is_file())
            rel2 = save_catch_image(frame, "2026-12-02", "abc123", "xysg", "星彩蒜绒",
                                    root=root_dir, existing_rel=rel1)
            self.assertEqual(rel1, rel2)
            self.assertFalse(delete_catch_image("../outside.jpg", root=root_dir))
            self.assertTrue(delete_catch_image(rel1, root=root_dir))
            self.assertFalse((root_dir / rel1).exists())

        cleaned = sanitize({
            "sweep": {
                "enabled": True,
                "visible": "bad",
                "mount_radius": 3000, "foot_radius": -2,
                "day": "2026-12-02",
                "strokes": {
                    "xysg": [[[100, 200, 35], ["bad", 1], [-50, 99999, 100]], []],
                    123: [[[1, 2]]],
                },
            }
        })["sweep"]
        self.assertTrue(cleaned["enabled"])
        self.assertTrue(cleaned["visible"])
        self.assertEqual(cleaned["mount_radius"], 1000)
        self.assertEqual(cleaned["foot_radius"], 5)
        self.assertEqual(cleaned["day"], "2026-12-02")
        self.assertNotIn("strokes", cleaned)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "user.json"
            store = UserStore(path)
            cleaned["catches"] = sanitized_catches
            store.data["sweep"] = cleaned
            store.set_done("xysg", "p1", True)
            store.save()
            self.assertEqual(UserStore(path).data["sweep"], cleaned)

            exported = Path(directory) / "export.json"
            store.export_to(exported)
            payload = json.loads(exported.read_text(encoding="utf-8"))
            self.assertNotIn("strokes", payload["sweep"])
            self.assertTrue(all(not c["image"] for c in payload["sweep"]["catches"]))
            imported = UserStore(Path(directory) / "another.json")
            imported.import_from(exported)
            imported.import_from(exported)
            self.assertEqual([c["id"] for c in imported.data["sweep"]["catches"]], ["c1", "c2"])

    def test_prunes_old_screenshots_without_removing_latest(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            frame = np.zeros((120, 200, 3), np.uint8)
            first = root / save_catch_image(frame, "2026-12-02", "first", "xysg", root=root)
            latest = root / save_catch_image(frame, "2026-12-02", "latest", "xysg", root=root)
            prune_catch_images(root / "data" / "catches", latest, limit=1)
            self.assertTrue(latest.is_file())
            self.assertFalse(first.exists())

    def test_viewport_image_composites_explore_grid_and_uncovered_dots(self):
        now = datetime(2026, 12, 2, 10, 0, 0, tzinfo=BEIJING)
        tracker = SweepTracker(enabled=True, day=sweep_day_key(now))
        tracker.record("fls", 200, 200, now=now)
        cells = tracker.grid("fls").cells
        data = SimpleNamespace(
            display={8: np.full((1024, 1024, 3), 40, dtype=np.uint8)},
        )
        uncovered = (Point("b2", "首领2", "地区首领", 500, 500),
                     Point("k2", "奇波2", "可捕捉奇波", 600, 600))
        themes = []
        for theme in ("dark", "light"):
            image, x, y = viewport_image(data, (400, 400), 0.1, 160, 160,
                                         explored=cells, theme_name=theme, uncovered=uncovered)
            self.assertEqual(image.mode, "RGB")
            arr = np.asarray(image)
            self.assertFalse(np.all(arr == 40))
            themes.append(arr)
        self.assertFalse(np.array_equal(*themes))


class SweepLanTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.server = LanServer(lambda: {}, root / "lan.json")
        self.server.publish_state(dict(region="xysg", fix=True, x=100, y=100, trail=[]))
        self.server.publish_pois("xysg", (), {}, set(), False)
        self.server.start(port=0, host="127.0.0.1")
        self.addCleanup(self.server.stop)
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        with self.opener.open(Request(self.base + "/?k=" + self.server.token), timeout=3) as resp:
            resp.read()

    def test_api_sweep_get_post_and_sse(self):
        with self.opener.open(Request(self.base + "/api/sweep?region=xysg"), timeout=3) as resp:
            initial = json.load(resp)
        self.assertTrue(initial["enabled"])
        self.assertEqual(initial["version"], 0)

        headers = {"Content-Type": "application/json"}
        with self.opener.open(Request(
            self.base + "/api/sweep",
            data=b'{"region":"xysg","action":"toggle"}',
            headers=headers,
        ), timeout=3) as resp:
            self.assertEqual(resp.status, 202)
        self.assertEqual(self.server.next_sweep_action(), ("xysg", "toggle"))

        with self.assertRaises(HTTPError) as caught:
            self.opener.open(Request(
                self.base + "/api/sweep",
                data=b'{"region":"xysg","action":"bad"}',
                headers=headers,
            ), timeout=3)
        self.assertEqual(caught.exception.code, 400)
        caught.exception.close()

        with self.opener.open(Request(self.base + "/events"), timeout=3) as stream:
            # Skip initial state & pois events.
            for _ in range(6):
                stream.readline()
            self.server.publish_sweep("xysg", {
                "enabled": True, "visible": True, "radius_m": 100.0,
                "day": "2026-12-02", "strokes": [[[100, 100]]],
                "stats": {"kibo": [1, 2], "boss": [0, 1], "egg": [0, 0]},
            })
            self.assertEqual(stream.readline(), b"event: sweep\n")
            self.assertEqual(int(stream.readline()[6:]), 1)
            self.assertEqual(stream.readline(), b"\n")
