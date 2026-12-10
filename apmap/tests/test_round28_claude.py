"""第 28 轮：存档/设置/扫图记录/手机同步/素材下载的健壮性（全部在临时目录里，不碰真实数据）。"""
from io import BytesIO
import json
import math
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import numpy as np

from bsm import assets, config, explore, fsutil, lan, migrate, update
from bsm.render import scale_length
from r18_fixtures import image_bytes


class Temp(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)


class FsutilTests(Temp):
    def test_retries_transient_lock_then_succeeds(self):
        source, target = self.root / "a.tmp", self.root / "a.json"
        source.write_text("new")
        real, calls = fsutil.os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(32, "locked")
            real(a, b)

        with patch.object(fsutil.os, "replace", side_effect=flaky):
            fsutil.replace(source, target, sleep=lambda _: None)
        self.assertEqual(target.read_text(), "new")
        self.assertEqual(len(calls), 3)

    def test_gives_up_after_retries(self):
        with patch.object(fsutil.os, "replace", side_effect=PermissionError(5, "denied")):
            with self.assertRaises(PermissionError):
                fsutil.replace(self.root / "x", self.root / "y", retries=2, sleep=lambda _: None)

    def test_clears_read_only_target(self):
        source, target = self.root / "a.tmp", self.root / "a.json"
        source.write_text("new")
        target.write_text("old")
        target.chmod(stat.S_IREAD)
        self.addCleanup(lambda: target.chmod(stat.S_IWRITE | stat.S_IREAD))
        fsutil.replace(source, target, sleep=lambda _: None)
        self.assertEqual(target.read_text(), "new")


class ConfigTests(Temp):
    def setUp(self):
        super().setUp()
        path = patch.object(config, "PATH", self.root / "config.json")
        path.start()
        self.addCleanup(path.stop)

    def test_locked_config_is_not_overwritten_by_calibration(self):
        config.PATH.write_text(json.dumps({"zoom": 2.0, "hotkey": "F8"}), encoding="utf-8")
        original = Path.read_text

        def locked(path, *args, **kwargs):
            if path == config.PATH:
                raise PermissionError(32, "locked")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", locked):
            with self.assertRaises(OSError):
                config.save_calibration("1920x1080", (150, 130, 90))
        self.assertEqual(json.loads(config.PATH.read_text(encoding="utf-8")), {"zoom": 2.0, "hotkey": "F8"})
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_locked_config_save_keeps_calibration(self):
        config.PATH.write_text(json.dumps({"calibration": {"1920x1080": [150, 130, 90]}}), encoding="utf-8")
        original, calls = Path.read_text, []

        def locked_once(path, *args, **kwargs):
            if path == config.PATH and not calls:
                calls.append(1)
                raise PermissionError(32, "locked")
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", locked_once), patch.object(config.time, "sleep"):
            config.save({"zoom": 1.5})  # 短暂锁住：重试后合并，不丢校准
        self.assertEqual(config.load()["calibration"], {"1920x1080": [150, 130, 90]})
        with patch.object(Path, "read_text", side_effect=PermissionError(32, "locked")), \
                patch.object(config.time, "sleep"):
            with self.assertRaises(OSError):  # 一直锁着：放弃写入
                config.save({"zoom": 3})
        self.assertEqual(config.load()["zoom"], 1.5)

    def test_missing_config_still_saves_calibration(self):
        config.save_calibration("1920x1080", (150, 130, 90))
        self.assertEqual(config.load()["calibration"], {"1920x1080": [150, 130, 90]})


class ExploreTests(Temp):
    def test_unreadable_record_is_merged_not_overwritten(self):
        path = self.root / "xysg.png"
        old = explore.ExploreGrid(path)
        old.cells[0, 0] = 255
        old.save_due = 0
        old.save()
        original = Path.read_bytes
        with patch.object(Path, "read_bytes", side_effect=PermissionError(32, "locked")):
            grid = explore.ExploreGrid(path)
        self.assertTrue(grid.unread)
        grid.cells[1, 1] = 255
        grid.save_due = 0
        with patch.object(Path, "read_bytes", side_effect=PermissionError(32, "locked")):
            with self.assertRaises(OSError):  # 仍读不了：不覆盖
                grid.save()
        self.assertEqual(explore.ExploreGrid(path).cells[1, 1], 0)
        grid.save()  # 能读了：合并后再保存
        merged = explore.ExploreGrid(path).cells
        self.assertEqual((merged[0, 0], merged[1, 1]), (255, 255))
        self.assertIs(Path.read_bytes, original)

    def test_reset_while_unread_discards_old_record(self):
        path = self.root / "xysg.png"
        old = explore.ExploreGrid(path)
        old.cells[0, 0] = 255
        old.save_due = 0
        old.save()
        with patch.object(Path, "read_bytes", side_effect=PermissionError(32, "locked")):
            grid = explore.ExploreGrid(path)
        grid.reset()
        grid.save()
        self.assertFalse(explore.ExploreGrid(path).cells.any())

    def test_merge_bumps_version(self):
        path = self.root / "xysg.png"
        old = explore.ExploreGrid(path)
        old.cells[0, 0] = 255
        old.save_due = 0
        old.save()
        with patch.object(Path, "read_bytes", side_effect=PermissionError(32, "locked")):
            grid = explore.ExploreGrid(path)
        grid.cells[1, 1] = 255
        grid.changed()
        version = grid.version
        grid.save()
        self.assertGreater(grid.version, version)

    def test_corrupt_record_is_kept_aside(self):
        path = self.root / "xysg.png"
        path.write_bytes(b"not a png")
        grid = explore.ExploreGrid(path)
        self.assertFalse(grid.cells.any())
        self.assertEqual((self.root / "xysg.png.broken").read_bytes(), b"not a png")


class LanTokenTests(Temp):
    def test_unreadable_token_uses_temporary_without_overwriting(self):
        path = self.root / "lan.json"
        path.write_text(json.dumps({"token": "A" * 12}), encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=PermissionError(32, "locked")):
            token = lan.load_token(path)
        self.assertTrue(lan.TOKEN.fullmatch(token))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["token"], "A" * 12)

    def test_unwritable_folder_still_returns_token(self):
        path = self.root / "lan.json"
        with patch.object(Path, "write_text", side_effect=PermissionError(5, "denied")):
            token = lan.load_token(path)
        self.assertTrue(lan.TOKEN.fullmatch(token))


class AssetDownloadTests(Temp):
    def setUp(self):
        super().setUp()
        gap = patch.object(assets, "REQUEST_GAP", 0)
        gap.start()
        self.addCleanup(gap.stop)

    def test_one_failed_tile_does_not_stop_the_rest(self):
        def open_tile(url, *, timeout):
            if url.endswith("0_0.png"):
                raise URLError("reset")
            return BytesIO(image_bytes())

        with patch.object(assets, "CELLS", assets.CELLS[:4]), \
                patch.object(assets, "urlopen", side_effect=open_tile):
            with self.assertRaises(URLError):
                assets.download_all(lambda *_: None, Event(), root=self.root,
                                    regions=("xysg",), include_poi=False)
        written = sorted(p.name for p in (self.root / "tiles" / "xysg").glob("*.png"))
        self.assertEqual(len(written), 3)
        self.assertNotIn("0_0.png", written)


class MapStampTests(Temp):
    def test_locked_stamp_retries_then_reports_locked(self):
        from bsm import mapdata
        path = self.root / "xysg.json"
        path.write_bytes(b"sig")
        self.assertIsNone(mapdata._read_stamp(self.root / "missing.json"))
        self.assertEqual(mapdata._read_stamp(path), b"sig")
        with patch.object(Path, "read_bytes", side_effect=PermissionError(32, "locked")):
            self.assertIs(mapdata._read_stamp(path, sleep=lambda _: None), mapdata.LOCKED)


class SmallFixes(unittest.TestCase):
    def test_scale_length_float_edges(self):
        for zoom in (.1, 1, .5, .2, 5, .08):  # 界面缩放范围内恰好落在 10 的整数次幂附近
            for edge in (math.nextafter(zoom, 0), zoom, math.nextafter(zoom, math.inf)):
                self.assertGreater(scale_length(edge), 0)
        self.assertEqual(scale_length(1), 100)

    def test_release_page_only_github(self):
        def opener(payload):
            reply = Mock()
            reply.__enter__ = Mock(return_value=reply)
            reply.__exit__ = Mock(return_value=False)
            reply.read.return_value = json.dumps(payload).encode()
            return lambda request, timeout: reply

        good = update.latest_release(opener=opener({"tag_name": "v9.9.9",
                                                    "html_url": f"https://github.com/{update.REPO}/releases/tag/v9.9.9"}))
        self.assertTrue(good["page"].endswith("v9.9.9"))
        for page in ("javascript:alert(1)", "https://evil.example/", "file:///C:/x"):
            bad = update.latest_release(opener=opener({"tag_name": "v9", "html_url": page,
                                                       "assets": [{"size": "x"}]}))
            self.assertEqual(bad["page"], update.RELEASES_PAGE)
            self.assertEqual(bad["assets"][0]["size"], 0)

    def test_onedrive_cloud_only_files_skipped(self):
        info = Mock(st_mode=stat.S_IFREG, st_reparse_tag=0, st_file_attributes=0x00400000)
        path = Mock(spec=Path)
        path.lstat.return_value = info
        with patch.object(migrate, "isinstance", create=True, side_effect=lambda o, t: True):
            self.assertIsNone(migrate._plain_stat(path, stat.S_ISREG))
        info.st_file_attributes = 0
        self.assertIs(migrate._plain_stat(path, stat.S_ISREG), info)


if __name__ == "__main__":
    unittest.main()
