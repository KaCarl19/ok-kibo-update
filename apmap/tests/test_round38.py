from datetime import datetime
from pathlib import Path
import json
from tempfile import TemporaryDirectory
import unittest

from bsm.store import UserStore, BEIJING, sanitize
from bsm.sweep import SweepTracker


class Round38MigrationTests(unittest.TestCase):
    def test_round38_flags_radii_and_catches_survive_obsolete_strokes(self):
        now = datetime(2026, 12, 2, 10, tzinfo=BEIJING)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "profile.json"
            path.write_text(json.dumps({"sweep": {
                "enabled": False, "visible": False, "foot_radius": 42, "mount_radius": 137,
                "day": "2026-12-02", "strokes": {"xysg": {"bad": ["data"]}},
                "catches": [{"id": "old", "region": "xysg", "x": 100, "y": 100, "time": "09:00:00"}],
            }}), encoding="utf-8")
            store = UserStore(path)
            tracker = SweepTracker.from_data(store.data["sweep"], now, store=store)
            self.assertFalse(tracker.enabled)
            self.assertFalse(tracker.visible)
            self.assertEqual((tracker.foot_radius, tracker.mount_radius), (42, 137))
            self.assertEqual([row["id"] for row in tracker.today_catches()], ["old"])
            self.assertFalse(tracker.grid("xysg").cells.any())
            store.data["sweep"] = tracker.to_data()
            store.save()
            self.assertNotIn("strokes", UserStore(path).data["sweep"])

    def test_single_radius_migrates_to_mount_and_both_are_clamped(self):
        data = sanitize({"explore_paused": True, "show_explored": False, "scan_meters": 140})
        self.assertEqual((data["sweep"]["foot_radius"], data["sweep"]["mount_radius"]), (35, 140))
        self.assertFalse(data["sweep"]["enabled"])
        self.assertFalse(data["sweep"]["visible"])
        defaults = sanitize({"scan_meters": 100})["sweep"]
        self.assertEqual((defaults["foot_radius"], defaults["mount_radius"]), (35, 100))
        clamped = sanitize({"sweep": {"foot_radius": -20, "mount_radius": 2500}})["sweep"]
        self.assertEqual((clamped["foot_radius"], clamped["mount_radius"]), (5, 1000))
