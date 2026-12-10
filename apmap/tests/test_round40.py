from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageColor

from bsm.explore import ExploreGrid, cell_point, scan_radius
from bsm.lan import LanServer
from bsm.poi import POIIndex, Point
from bsm.render import PALETTES, viewport_image
from bsm.store import BEIJING, UserStore
from bsm.sweep import SweepTracker, sweep_day_key
from bsm.theme import C
from bsm.ui import MapWindow


REGION, OTHER = "xysg", "fls"
BEFORE = datetime(2026, 12, 2, 3, 59, 59, tzinfo=BEIJING)
AFTER = BEFORE.replace(hour=4, minute=0, second=0)


def tracker_for(store, now):
    return SweepTracker.from_data(store.data["sweep"], now, store=store)


class Round40Tests(unittest.TestCase):
    def test_legacy_cells_survive_until_active_window_ticks_at_boundary(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for region in (REGION, OTHER):
                grid = ExploreGrid(root / "explored" / f"{region}.png")
                grid.mark(1200, 1200, 100)
                grid.save()
            store = UserStore(root / "profile.json")
            window = MapWindow.__new__(MapWindow)
            window.sweep = tracker_for(store, BEFORE)
            window.sweep_changed = Mock()
            window.schedule_save = Mock()
            self.assertTrue(all(window.sweep.grid(r).cells.any() for r in (REGION, OTHER)))
            store.save()
            self.assertTrue(tracker_for(UserStore(store.path), BEFORE).grid(OTHER).cells.any())
            for now in (BEFORE, AFTER):
                with patch("bsm.sweep.sweep_day_key", return_value=sweep_day_key(now)):
                    window.refresh_daily_explore(0)
            window.sweep_changed.assert_called_once_with()
            self.assertEqual(store.data["explore_day"], sweep_day_key(AFTER))
            self.assertTrue(all(not window.sweep.grid(r).cells.any() for r in (REGION, OTHER)))
            # Reopening the pre-reset profile at 04:00 also clears every region, including lazy grids.
            reloaded = UserStore(store.path)
            tracker = tracker_for(reloaded, AFTER)
            self.assertFalse(tracker.grid(OTHER).cells.any())
            reloaded.save()
            self.assertFalse(tracker_for(UserStore(store.path), AFTER).grid(OTHER).cells.any())

    def test_progress_roundtrip_legacy_and_expired_coverage(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = UserStore(root / "profile.json")
            tracker = tracker_for(store, BEFORE)
            legacy = ExploreGrid()
            legacy.mark(1200, 1200, 100)
            with patch("bsm.sweep.sweep_day_key", return_value=sweep_day_key(BEFORE)):
                store.import_data({"explored": {REGION: legacy.export()}})
                self.assertEqual(tracker.grid(REGION).export(), legacy.export())
                store.export_to(root / "progress.json")
            with patch("bsm.sweep.sweep_day_key", return_value=sweep_day_key(AFTER)):
                other = UserStore(root / "other.json")
                other.import_from(root / "progress.json")
                self.assertFalse(other.explore_grid(REGION).cells.any())

    def test_walk_and_ride_radius_applied_to_each_segment(self):
        tracker = SweepTracker(day=sweep_day_key(BEFORE))
        grid = tracker.grid(REGION)
        with patch.object(grid, "mark_segment", wraps=grid.mark_segment) as mark:
            tracker.record(REGION, 1200, 1200, BEFORE, mono=1, mounted=False)
            tracker.record(REGION, 1400, 1200, BEFORE, mono=2, mounted=True)
            tracker.foot_radius = 45
            tracker.record(REGION, 1500, 1200, BEFORE, mono=3, mounted=False)
        self.assertEqual([call.args for call in mark.call_args_list], [
            ((1200, 1200), (1200, 1200), scan_radius(REGION, 35)),
            ((1200, 1200), (1400, 1200), scan_radius(REGION, 100)),
            ((1400, 1200), (1500, 1200), scan_radius(REGION, 45)),
        ])
        self.assertTrue(grid.cells[cell_point(1300, 1400)[::-1]])
        tracker.record(REGION, 4000, 4000, BEFORE, mono=4)
        self.assertFalse(grid.cells[cell_point(2800, 2800)[::-1]])

    def test_stats_and_low_zoom_hints_come_from_explore(self):
        window = MapWindow.__new__(MapWindow)
        window.sweep = SweepTracker()
        grid = window.sweep.grid(REGION)
        grid.cells[cell_point(1024, 1024)[::-1]] = 255
        points = [Point("k", "", "可捕捉奇波", 1039, 1039),
                  Point("b", "", "地区首领", 1040, 1039)]
        window.pois = {REGION: POIIndex(points)}
        window.sweep_stats_cache = {}
        stats = window.sweep_stats(REGION)
        self.assertEqual((stats["kibo"], stats["boss"]), ((1, 1), (0, 1)))
        window.current_tab = "layers"
        self.assertEqual(window.uncovered_view(REGION, .1), ())
        window.current_tab = "sweep"
        self.assertEqual(window.uncovered_view(REGION, .1), points[1:])
        self.assertEqual(window.uncovered_view(REGION, .3), ())

    def test_desktop_and_phone_draw_yellow_cells_and_publish_clear(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            window = MapWindow.__new__(MapWindow)
            window.store = UserStore(root / "profile.json")
            window.lan = LanServer(lambda: {}, root / "lan.json")
            window.sweep = tracker_for(window.store, BEFORE)
            window.sweep.record(REGION, 4096, 4096, BEFORE, mounted=True)
            window.source_pois = window.pois = {}
            window.sweep_stats_cache = {}
            window.sweep_lan_key = None
            window.spawn_revision = 0
            window.sync_lan_sweep()
            payload = window.lan.sweep_data[REGION]
            self.assertNotIn("strokes", payload)
            key, png = window.lan.coverage[REGION]
            self.assertEqual(payload["coverage_key"], key)
            with Image.open(BytesIO(png)) as image:
                red, green, blue, alpha = image.getpixel(cell_point(4096, 4096))
                self.assertEqual((red, green, blue), ImageColor.getrgb(C.EXPLORED))
                self.assertGreater(alpha, 0)
            data = SimpleNamespace(display={8: np.full((1024, 1024, 3), 40, np.uint8)})
            cells = window.sweep.grid(REGION).cells
            image, _, _ = viewport_image(data, (4096, 4096), .125, 120, 120, cells)
            colors = {color for _, color in image.getcolors()}
            self.assertIn(ImageColor.getrgb(PALETTES["dark"]["EXPLORED"]), colors)
            self.assertNotIn(ImageColor.getrgb(PALETTES["dark"]["SWEEP"]), colors)
            window.sweep.ensure_fresh_day(AFTER)
            window.sync_lan_sweep()
            self.assertIsNone(window.lan.sweep_data[REGION]["coverage_key"])
            self.assertNotIn(REGION, window.lan.coverage)

    def test_clear_and_undo_preserve_other_regions_and_new_marks(self):
        tracker = SweepTracker(day=sweep_day_key(BEFORE))
        tracker.record(REGION, 1200, 1200, BEFORE)
        tracker.record(OTHER, 2200, 2200, BEFORE)
        self.assertTrue(tracker.clear(REGION))
        self.assertTrue(tracker.grid(OTHER).cells.any())
        self.assertFalse(tracker.can_undo_clear(OTHER))
        tracker.record(REGION, 3200, 3200, BEFORE)
        self.assertTrue(tracker.undo_clear(REGION))
        grid = tracker.grid(REGION)
        self.assertTrue(grid.cells[cell_point(1200, 1200)[::-1]])
        self.assertTrue(grid.cells[cell_point(3200, 3200)[::-1]])
