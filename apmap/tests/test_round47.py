from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from bsm import migrate, ui
from bsm.explore import ExploreGrid
from bsm.store import MAX_STROKES, UserStore
from bsm.sweep import SweepTracker, sweep_day_key


REGION = "xysg"


def stroke(stroke_id, points=None):
    return {"id": stroke_id, "points": points or [[1, 2], [3, 4]], "color": "#ffffff"}


class DurableProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = UserStore(self.root / "new" / "data" / "user.json")
        self.day = sweep_day_key()

    def fail_replace(self, target):
        replace = os.replace

        def locked(source, destination):
            if Path(destination) == target:
                raise OSError("locked")
            return replace(source, destination)

        return patch("os.replace", side_effect=locked)

    def window(self):
        window = ui.MapWindow.__new__(ui.MapWindow)
        window.root = Mock()
        window.status = Mock()
        window.tracking_notice = window.status.set
        window.store = self.store
        window.sweep = SweepTracker.from_data(self.store.data["sweep"], store=self.store)
        window.catch_root = self.store.path.parent.parent
        window.save_pending = None
        window.save_failures = 0
        window.pending_catch_deletes = set()
        window.sweep_changed = Mock(side_effect=lambda **kw: window.schedule_save() if not kw else None)
        window.refresh_catch_viewer = Mock()
        return window

    def old_install(self, raw):
        root = self.root / "old"
        path = root / "data" / "user.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(raw), encoding="utf-8")
        (root / "APbetterMap.exe").touch()
        return root

    def test_01_failed_import_does_not_publish_or_leak_into_later_save(self):
        self.store.set_done(REGION, "原记录", True)
        self.store.save()
        grid = self.store.explore_grid(REGION)
        grid.mark(160, 160, 16)
        before, due = deepcopy(self.store.data), grid.save_due
        with self.fail_replace(self.store.path), self.assertRaises(OSError):
            self.store.import_data({"done": {REGION: ["新记录"]}, "auto_done": False})
        self.assertEqual(self.store.data, before)
        self.assertIs(self.store.explore_grid(REGION), grid)
        self.assertEqual(grid.save_due, due)
        self.store.save()
        self.assertEqual(UserStore(self.store.path).done(REGION), {"原记录"})

    def test_02_discovers_and_migrates_dated_coverage_without_pngs(self):
        grid = ExploreGrid()
        grid.mark(200, 200, 16)
        old = self.old_install({"explore_day": self.day, "explored": {REGION: grid.export()}})
        self.store.path.parent.mkdir(parents=True)
        with patch.object(migrate, "_user_folders", return_value=[]):
            candidate = migrate.find_previous(self.store.path.parent.parent)
        self.assertEqual((candidate.folder, candidate.explored, candidate.done), (old, 1, 0))
        payload, _ = migrate.load_previous(candidate)
        self.store.import_data(payload, adopt_settings=True, migration_root=old)
        saved = UserStore(self.store.path)
        self.assertEqual(saved.data["explore_day"], self.day)
        self.assertEqual(saved.explore_grid(REGION).export(), grid.export())

    def test_02_dated_coverage_takes_precedence_over_legacy_pngs(self):
        grid = ExploreGrid()
        grid.mark(200, 200, 16)
        old = self.old_install({"explore_day": self.day, "explored": {REGION: grid.export()},
                                "done": {REGION: ["旧记录"]}})
        legacy = ExploreGrid(old / "data" / "explored" / f"{REGION}.png")
        legacy.mark(400, 400, 16)
        legacy.save()
        candidate, payload = migrate._read_progress(old)
        self.assertEqual((candidate.explored, candidate.done), (1, 1))
        self.store.import_data(payload, migration_root=old)
        self.assertEqual(self.store.explore_grid(REGION).export(), grid.export())

    def test_03_rollbacks_and_restart_keep_accepted_beijing_day(self):
        honolulu = timezone(timedelta(hours=-10))
        before = datetime(2026, 12, 2, 9, 59, tzinfo=honolulu)
        after = before + timedelta(minutes=2)
        self.assertEqual((sweep_day_key(before), sweep_day_key(after)), ("2026-12-02", "2026-12-03"))
        tracker = SweepTracker.from_data({}, now=before, store=self.store)
        tracker.grid(REGION).mark(160, 160, 16)
        self.assertTrue(tracker.ensure_fresh_day(after))
        self.assertFalse(tracker.grid(REGION).cells.any())
        tracker.grid(REGION).mark(160, 160, 16)
        self.assertFalse(tracker.ensure_fresh_day(before))
        self.assertEqual(tracker.day, "2026-12-03")
        self.store.save()
        loaded = UserStore(self.store.path)
        tracker = SweepTracker.from_data(loaded.data["sweep"], now=before, store=loaded)
        self.assertTrue(tracker.grid(REGION).cells.any())
        wake = after + timedelta(days=4)
        self.assertTrue(tracker.ensure_fresh_day(wake))
        self.assertFalse(tracker.ensure_fresh_day(wake))
        self.assertFalse(tracker.grid(REGION).cells.any())

    def test_04_save_retries_and_close_confirmation(self):
        window = self.window()
        grid = window.sweep.grid(REGION)
        grid.mark(160, 160, 16)
        with self.fail_replace(self.store.path):
            for delay in (2000, 5000, 15000, 30000, 30000):
                self.assertFalse(window.flush_store())
                window.root.after.assert_called_with(delay, window.flush_store)
                self.assertIsNotNone(grid.save_due)
            window.status.set.assert_called_with("保存失败，稍后自动重试")
            window.lan = window.lan_start = None
            window.region = window.choice = REGION
            window.zoom = 1
            window.overlay = Mock(settings={"zoom": 1})
            window.worker = Mock()
            window.settings = {}
            with patch.object(ui.messagebox, "askyesno", side_effect=[False, True]) as confirm, patch.object(ui, "save"):
                window.close()
                window.root.destroy.assert_not_called()
                self.assertIsNotNone(window.save_pending)
                window.worker.stop.set.assert_not_called()
                window.close()
                window.root.destroy.assert_called_once()
                self.assertIn("仍然退出？", confirm.call_args.args[1])
        self.assertTrue(window.flush_store())
        self.assertEqual(window.save_failures, 0)
        self.assertTrue(UserStore(self.store.path).explore_grid(REGION).cells.any())

    def test_05_primary_read_retries_and_blocks_fallback_writes(self):
        self.store.set_done(REGION, "备份", True)
        self.store.save()
        self.store.set_done(REGION, "原档", True)
        self.store.save()
        original = Path.read_text
        for failures in (1, 3):
            reads = 0

            def read(path, *args, **kwargs):
                nonlocal reads
                if path == self.store.path:
                    reads += 1
                    if reads <= failures:
                        raise PermissionError("locked")
                return original(path, *args, **kwargs)

            before = {path: path.read_bytes() for path in self.store.path.parent.iterdir()}
            with patch.object(Path, "read_text", read), patch("bsm.store.sleep"):
                loaded = UserStore(self.store.path)
            self.assertEqual(reads, failures + (failures == 1))
            if failures == 1:
                self.assertEqual(loaded.done(REGION), {"原档", "备份"})
                self.assertFalse(loaded.primary_unread)
            else:
                self.assertEqual(loaded.done(REGION), {"备份"})
                self.assertIn("已暂停保存", loaded.notice)
                with self.assertRaises(PermissionError):
                    loaded.save()
                with self.assertRaises(PermissionError):
                    loaded.import_data({"done": {REGION: ["其他"]}})
            self.assertEqual({path: path.read_bytes() for path in self.store.path.parent.iterdir()}, before)

    def test_06_catch_image_removed_only_after_profile_commit(self):
        window = self.window()
        rel = "data/catches/测试.jpg"
        image = window.catch_root / rel
        image.parent.mkdir(parents=True)
        image.touch()
        window.sweep.add_catch(REGION, 1, 2, image=rel)
        self.assertTrue(window.flush_store())
        window.undo_catch()
        with self.fail_replace(self.store.path):
            self.assertFalse(window.flush_store())
        self.assertTrue(image.exists())
        self.assertEqual(UserStore(self.store.path).data["sweep"]["catches"][0]["image"], rel)
        self.assertTrue(window.flush_store())
        self.assertFalse(image.exists())
        self.assertEqual(UserStore(self.store.path).data["sweep"]["catches"], [])

    def test_07_lone_surrogates_are_replaced_at_load_and_import(self):
        self.store.path.parent.mkdir(parents=True)
        self.store.path.write_text(json.dumps({"filters": {"中文\ud800": True},
                                               "done": {REGION: ["原\udfff"]}}), encoding="utf-8")
        loaded = UserStore(self.store.path)
        loaded.import_data({"markers": {REGION: [{"id": "标\ud800", "name": "中文\udfff", "x": 1, "y": 2}]}})
        reloaded = UserStore(self.store.path)
        self.assertEqual(reloaded.data["filters"], {"中文�": True})
        self.assertEqual(reloaded.done(REGION), {"原�"})
        self.assertEqual(reloaded.markers(REGION)[0]["name"], "中文�")
        self.assertEqual(reloaded.markers(REGION)[0]["id"], "标�")

    def test_08_export_short_write_leaves_previous_file_intact(self):
        target = self.root / "进度.json"
        self.store.export_to(target)
        before = target.read_bytes()
        self.store.set_done(REGION, "新增", True)

        def short_write(data, stream, **kwargs):
            stream.write("{")
            raise OSError("full")

        with patch("bsm.store.json.dump", side_effect=short_write), self.assertRaises(OSError):
            self.store.export_to(target)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [target])
        self.store.export_to(target)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["done"][REGION], ["新增"])

    def test_09_clear_import_undo_and_reload_respect_route_capacity(self):
        window = self.window()
        window.region = REGION
        window.drawing_undo = []
        window.drawings_changed = Mock()
        window.show_route_limit = Mock()
        self.store.data["drawings"][REGION] = [stroke(f"old{i}") for i in range(MAX_STROKES)]
        window.clear_drawings()
        incoming = [stroke(f"new{i}") for i in range(MAX_STROKES + 1)]
        self.store.import_data({"drawings": {REGION: incoming}})
        self.assertTrue(self.store.import_routes_full)
        window.undo_drawing()
        window.show_route_limit.assert_called_once()
        self.store.save()
        loaded = UserStore(self.store.path)
        self.assertEqual(loaded.data["drawings"][REGION], incoming[:MAX_STROKES])
        self.store.path.write_text(json.dumps({"drawings": {REGION: incoming}}), encoding="utf-8")
        loaded = UserStore(self.store.path)
        self.assertEqual(len(loaded.data["drawings"][REGION]), MAX_STROKES + 1)
        self.assertIn("旧路线超过", loaded.notice)
        window.drawing_undo.append(("delete", REGION, stroke("deleted"), 0))
        window.undo_drawing()
        self.assertEqual(len(window.drawings()), MAX_STROKES)
        window.status.set.assert_called_with("路线已达上限，1 条路线未恢复")

    def test_10_coverage_clear_undo_is_independent_per_region_and_day(self):
        now = datetime(2026, 12, 3, 8)
        tracker = SweepTracker.from_data({}, now=now, store=self.store)
        for region in (REGION, "xll"):
            tracker.grid(region).mark(160, 160, 16)
            self.assertTrue(tracker.clear(region))
            tracker.grid(region).mark(320, 320, 16)
        for region in (REGION, "xll"):
            self.assertTrue(tracker.undo_clear(region))
            self.assertFalse(tracker.can_undo_clear(region))
            both = ExploreGrid()
            both.mark(160, 160, 16)
            both.mark(320, 320, 16)
            self.assertEqual(tracker.grid(region).export(), both.export())
        tracker.clear(REGION)
        tracker.ensure_fresh_day(now + timedelta(days=1))
        self.assertFalse(tracker.can_undo_clear(REGION))

    def test_11_drawing_history_caps_operations_and_geometry(self):
        window = self.window()
        window.drawing_undo = []
        for i in range(55):
            window.remember_drawing(("delete", REGION, stroke(str(i)), 0))
        self.assertEqual(len(window.drawing_undo), 50)
        self.assertEqual(window.drawing_undo[0][2]["id"], "5")
        full = [stroke(str(i), [[1, 2]] * ui.MAX_POINTS) for i in range(MAX_STROKES)]
        for _ in range(3):
            window.remember_drawing(("clear", REGION, full))
        self.assertEqual(window.drawing_undo, [("clear", REGION, full)])

    def test_12_before_import_backup_contains_unsaved_progress_and_grid(self):
        self.store.ensure_explore_day(self.day)
        self.store.save()
        self.store.set_done(REGION, "未保存", True)
        grid = self.store.explore_grid(REGION)
        grid.mark(160, 160, 16)
        self.store.import_data({"done": {REGION: ["从文件导入"]}})
        backups = list(self.store.path.parent.glob("user.json.before-import-*"))
        self.assertEqual(len(backups), 1)
        backup = UserStore(backups[0])
        self.assertEqual(backup.done(REGION), {"未保存"})
        self.assertEqual(backup.explore_grid(REGION).export(), grid.export())

    def test_13_migration_copies_only_valid_local_jpegs_without_overwrite(self):
        names = ("正常.jpg", "缺失.jpg", "损坏.jpg", "已有.jpg", "../越界.jpg")
        records = [{"id": str(i), "time": "12:00", "day": self.day, "region": REGION, "x": 1, "y": 2,
                    "image": f"data/catches/{name}"} for i, name in enumerate(names)]
        old = self.old_install({"sweep": {"catches": records}})
        images = old / "data" / "catches"
        images.mkdir()
        for name in (names[0], names[3], names[4]):
            Image.new("RGB", (2, 2)).save(images / name)
        (images / names[2]).write_bytes(b"broken")
        target = self.store.path.parent / "catches"
        target.mkdir(parents=True)
        (target / names[3]).write_bytes(b"keep")
        candidate, _ = migrate._read_progress(old)
        payload, _ = migrate.load_previous(candidate)
        with self.fail_replace(self.store.path), self.assertRaises(OSError):
            self.store.import_data(payload, migration_root=old)
        self.assertFalse((target / names[0]).exists())
        self.store.import_data(payload, migration_root=old)
        self.assertEqual((target / names[0]).read_bytes(), (images / names[0]).read_bytes())
        self.assertEqual((target / names[3]).read_bytes(), b"keep")
        catches = UserStore(self.store.path).data["sweep"]["catches"]
        self.assertEqual([catch["image"] for catch in catches], [records[0]["image"], "", "", "", ""])

    def test_14_progress_import_preserves_local_settings(self):
        local = self.store.data["auto_done"]
        self.store.import_data({"auto_done": not local, "theme": "light"})
        self.assertIs(UserStore(self.store.path).data["auto_done"], local)
        self.store.import_data({"auto_done": not local}, adopt_settings=True)
        self.assertIs(UserStore(self.store.path).data["auto_done"], not local)


class ClockCorrectionTests(unittest.TestCase):
    def test_accepted_game_day(self):
        from bsm.store import accepted_game_day
        self.assertEqual(accepted_game_day("", "2026-12-03"), "2026-12-03")
        self.assertEqual(accepted_game_day("2026-12-03", "2026-12-04"), "2026-12-04")
        self.assertEqual(accepted_game_day("2026-12-04", "2026-12-03"), "2026-12-04")  # 回拨一天：保留
        self.assertEqual(accepted_game_day("2030-01-01", "2026-12-03"), "2026-12-03")  # 之前时钟错了：纠正
        self.assertEqual(accepted_game_day("bad", "2026-12-03"), "2026-12-03")
