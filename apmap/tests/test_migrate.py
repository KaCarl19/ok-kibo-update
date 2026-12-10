import json
import os
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from bsm import config, migrate, ui
from bsm.explore import ExploreGrid
from bsm.store import UserStore
from test_toolbar import Worker


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "installs" / "new" / "APbetterMap"
        self.downloads = self.base / "下载 文件"
        self.downloads.mkdir()
        self.root.mkdir(parents=True)
        folders = patch.object(migrate, "_user_folders", return_value=[self.downloads])
        path = patch.object(config, "PATH", self.root / "config.json")
        for mock in (folders, path):
            mock.start()
            self.addCleanup(mock.stop)

    def install(self, folder, profile, *, mtime=None, backup=False):
        data = folder / "data"
        data.mkdir(parents=True, exist_ok=True)
        (folder / "APbetterMap.exe").touch()
        path = data / ("user.json.bak" if backup else "user.json")
        path.write_text(json.dumps(profile), encoding="utf-8-sig")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def coverage(self, folder, x=160):
        grid = ExploreGrid(folder / "data" / "explored" / "xysg.png")
        grid.mark(x, 160, 16)
        grid.save()

    def test_discovery_prefers_newest_and_uses_backup(self):
        self.install(self.root, {"done": {"xysg": ["current"]}}, mtime=300)
        older = self.root.parent / "蓝原 旧版"
        self.install(older, {"done": {"xysg": ["older"]}}, mtime=100)
        self.assertEqual(migrate.find_previous(self.root).folder, older)
        newest = self.downloads / "release" / "蓝原地图" / "APbetterMap"
        self.install(newest, {"done": {"xysg": ["newest"]}}, mtime=200, backup=True)
        primary = newest / "data" / "user.json"
        primary.write_bytes(b"{")
        self.coverage(newest)
        self.install(self.downloads / "APbetterMap-empty", {"done": {"xysg": []}})
        candidate = migrate.find_previous(self.root)
        self.assertEqual((candidate.folder, candidate.done, candidate.explored), (newest, 1, 1))
        self.assertEqual(primary.read_bytes(), b"{")

    def test_excludes_current_empty_and_non_install(self):
        self.install(self.root, {"done": {"xysg": ["current"]}})
        empty = self.root.parent / "empty"
        self.install(empty, {"markers": {"xysg": []}})
        unrelated = self.downloads / "backup"
        self.install(unrelated, {"done": {"xysg": ["old"]}})
        (unrelated / "APbetterMap.exe").unlink()
        self.assertIsNone(migrate.find_previous(self.root))
        self.coverage(empty)
        self.assertEqual(migrate.find_previous(self.root).folder, empty)

    def test_directory_and_time_budgets(self):
        deep = self.downloads
        for _ in range(12):
            deep /= "APbetterMap"
        self.install(deep, {"done": {"xysg": ["too-deep"]}})
        for index in range(20):
            (self.root.parent / f"folder{index}" / "APbetterMap" / "APbetterMap").mkdir(parents=True)
        self.assertIsNone(migrate.find_previous(self.root))
        with patch.object(migrate, "MAX_DIRS", 3), patch.object(
                migrate, "_plain_stat", wraps=migrate._plain_stat) as probe:
            self.assertIsNone(migrate.find_previous(self.root))
        exe_probes = [call for call in probe.call_args_list
                      if isinstance(call.args[0], Path) and call.args[0].suffix == ".exe"]
        self.assertLessEqual(len(exe_probes), 3)
        with patch.object(migrate.os, "scandir") as scan:
            self.assertIsNone(migrate.find_previous(self.root, limit_seconds=0))
            scan.assert_not_called()

    def test_import_merges_progress_and_only_adopts_settings_when_empty(self):
        old = self.root.parent.parent / "APbetterMap old"
        self.install(old, {
            "done": {"xysg": ["old"]},
            "markers": {"xysg": [{"id": "marker", "name": "旧标记", "x": 10, "y": 20}]},
            "drawings": {"xysg": [{"id": "route", "points": [[1, 1], [2, 2]]}]},
            "hide_done": True, "filters": {"宝箱": False},
            "overlay": {"hotkey": "Ctrl+Alt+Q"},
            "zooms": {"main": {"xysg": 2}},
        })
        self.coverage(old)
        (old / "config.json").write_text(json.dumps({
            "geometry": "900x700+10+20", "last_region": "xll",
            "calibration": {"800x600": [1, 2, 3], "1920x1080": [4, 5, 6]},
        }), encoding="utf-8-sig")

        def snapshot():
            return {path.relative_to(old): path.read_bytes()
                    for path in old.rglob("*") if path.is_file()}

        before = snapshot()
        candidate = migrate.find_previous(self.root)
        payload, previous = migrate.load_previous(candidate)
        store = UserStore(self.root / "data" / "user.json")
        settings = config.load()
        self.assertTrue(migrate.should_discover(store, settings))
        self.assertEqual(store.import_data(payload, adopt_settings=True), (1, 1))
        config.save_calibration("800x600", [7, 8, 9])
        migrate.finish(settings, previous)
        saved = config.load()
        self.assertTrue(saved["migration_handled"])
        self.assertEqual(saved["geometry"], "900x700+10+20")
        self.assertEqual(saved["last_region"], "xll")
        self.assertEqual(saved["calibration"], {"800x600": [7, 8, 9], "1920x1080": [4, 5, 6]})
        store = UserStore(store.path)
        self.assertTrue(store.data["hide_done"])
        self.assertEqual(store.data["filters"], {"宝箱": False})
        self.assertEqual(store.data["zooms"]["main"], {"xysg": 2.0})
        self.assertEqual(store.data["overlay"]["hotkey"], "Ctrl+Alt+Q")

        other = UserStore(self.root / "merge" / "user.json")
        other.set_done("xysg", "current", True)
        other.add_marker("xysg", "新标记", 20, 10)
        old_grid = ExploreGrid(other.path.parent / "explored" / "xysg.png")
        old_grid.mark(320, 160, 16)
        old_grid.save()
        old_coverage = old_grid.path.read_bytes()
        self.assertFalse(migrate.should_discover(other, {}))
        self.assertEqual(other.import_data(payload, adopt_settings=True), (1, 1))
        other = UserStore(other.path)
        self.assertEqual(other.done("xysg"), {"old", "current"})
        self.assertEqual(len(other.markers("xysg")), 2)
        self.assertEqual(other.data["drawings"]["xysg"][0]["id"], "route")
        self.assertFalse(other.data["hide_done"])
        self.assertEqual(old_grid.path.read_bytes(), old_coverage)
        self.assertEqual(snapshot(), before)

    def test_dismissal_persists_and_suppresses_empty_profile_prompt(self):
        store = UserStore(self.root / "data" / "user.json")
        settings = config.load()
        config.save_calibration("800x600", [1, 2, 3])
        migrate.finish(settings)
        saved = config.load()
        self.assertEqual(saved["calibration"], {"800x600": [1, 2, 3]})
        self.assertFalse(migrate.should_discover(store, saved))

    def test_manual_card_bypasses_dismissal_and_applies_import(self):
        old = self.root.parent / "旧 版本"
        self.install(old, {"done": {"xysg": ["old"]}, "hide_done": True,
                           "overlay": {"hotkey": "Ctrl+Alt+Q"}})
        root = tk.Tk()
        root.withdraw()
        try:
            hotkey, done_hotkey = Mock(), Mock()
            store = UserStore(self.root / "data" / "user.json")
            with patch.object(ui, "UserStore", return_value=store):
                window = ui.MapWindow(root, config.load(), Worker(), None, hotkey, done_hotkey)
            window.search_migration()
            candidate = window.migration_search.result(timeout=3)
            window.poll_migration()
            self.assertEqual(window.migration_card.winfo_manager(), "place")
            self.assertIsNone(root.grab_current())
            window.dismiss_migration()
            window.search_migration()
            self.assertIsNone(window.migration_search)
            window.search_migration(manual=True)
            self.assertEqual(window.migration_search.result(timeout=3), candidate)
            window.poll_migration()
            window.import_previous(candidate)
            self.assertIsNone(window.migration_card)
            self.assertTrue(window.hide_done.get())
            hotkey.start.assert_called_once_with("Ctrl+Alt+Q")
            self.assertIn("已导入旧版本进度", window.migration_notice.get())
            self.assertEqual(UserStore(store.path).done("xysg"), {"old"})
        finally:
            for callback in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(callback)
            root.destroy()
