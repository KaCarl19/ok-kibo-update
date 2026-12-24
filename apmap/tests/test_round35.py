from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from bsm import lan, render
from bsm.assets import _BUNDLE_MEMBER, _valid
from bsm.poi import GAME_ICON_DIR, GAME_ICONS
from bsm.store import UserStore, sanitize
from bsm.ui import MapWindow


class GamePinTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.icons = self.root / "icons"
        folder = self.icons / GAME_ICON_DIR
        folder.mkdir(parents=True)
        self.path = folder / f"{GAME_ICONS['宝箱']}.png"
        patcher = patch.object(render, "ICONS", self.icons)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clear_caches()
        self.addCleanup(self.clear_caches)

    def clear_caches(self):
        render.pin.cache_clear()
        lan.pin_png.cache_clear()

    def write_icon(self, size=(96, 48)):
        Image.new("RGBA", size, (24, 208, 250, 255)).save(self.path)

    def test_pin_color_aspect_and_completion(self):
        self.write_icon()
        icon = render.pin("宝箱", False, render.GAME_PIN_STYLE)
        self.assertIs(icon, render.pin("宝箱", False, render.GAME_PIN_STYLE))
        self.assertEqual(icon.size, (26, 26))
        color = icon.getpixel((13, 13))
        self.assertEqual(color, (24, 208, 250, 255))
        self.assertEqual(icon.getpixel((13, 2))[3], 0)
        self.assertEqual(icon.getpixel((1, 13)), (23, 26, 36, 255))
        done = render.pin("宝箱", True, render.GAME_PIN_STYLE)
        grey = done.getpixel((13, 13))[:3]
        self.assertLess(max(grey) - min(grey), max(color[:3]) - min(color[:3]))
        self.assertLess(sum(grey), sum(color[:3]))
        self.assertNotEqual(done.getpixel((20, 24)), icon.getpixel((20, 24)))

    def test_missing_invalid_oversized_and_unmapped_fallback(self):
        for asset in ("missing", "corrupt", "too big"):
            with self.subTest(asset=asset):
                if asset == "corrupt":
                    self.path.write_bytes(b"invalid PNG")
                if asset == "too big":
                    self.write_icon((513, 8))
                self.clear_caches()
                for done in (False, True):
                    self.assertEqual(render.pin("宝箱", done, render.GAME_PIN_STYLE).tobytes(),
                                     render.pin("宝箱", done).tobytes())
        self.assertEqual(render.pin("观景点", True, render.GAME_PIN_STYLE).tobytes(),
                         render.pin("观景点", True).tobytes())

    def test_setting_off_and_lan_pngs(self):
        self.write_icon()
        window = MapWindow.__new__(MapWindow)
        window.store = UserStore(self.root / "progress.json")
        key = lan.ICON_KEYS["宝箱"]
        with Image.open(BytesIO(lan.pin_png(key, window.pin_style()))) as image:
            self.assertEqual(image.getpixel((13, 13)), (24, 208, 250, 255))
        with Image.open(BytesIO(lan.pin_png(f"{key}-done", window.pin_style()))) as image:
            self.assertEqual(image.tobytes(), render.pin("宝箱", True, window.pin_style()).tobytes())
        window.store.data["game_icons"] = False
        with Image.open(BytesIO(lan.pin_png(key, window.pin_style()))) as image:
            self.assertEqual(image.tobytes(), render.pin("宝箱").tobytes())

    def test_done_still_looks_done_without_the_pin_files(self):
        """小图标不随软件带了。自己标的点打完勾，画出来还得是勾，不能和没打勾的一个样。"""
        white = lambda image: {(x, y) for x in range(21) for y in range(21) if min(image.getpixel((x, y))[:3]) > 235}
        with patch.object(render, "ICONS", self.root / "没有"):
            render.pin.cache_clear()
            self.addCleanup(render.pin.cache_clear)
            todo, done = (white(render.pin("自定义标记", one, "legacy")) for one in (False, True))
        self.assertTrue(done - todo and todo - done)

    def test_bundle_member_and_image_validation(self):
        prefix = "maps/poi/icons/game/"
        for name in ("mapnode_playable_01.png", "build_hud_repair.png"):
            self.assertIsNotNone(_BUNDLE_MEMBER.fullmatch(prefix + name))
        for name in ("../chest.png", "sub/valid.png", "odd-name.png", "Upper.png", "a.png",
                     "a" * 41 + ".png", "file.svg", "file.png.exe", r"..\escape.png"):
            self.assertIsNone(_BUNDLE_MEMBER.fullmatch(prefix + name), name)
        self.write_icon()
        self.assertTrue(_valid(self.path, self.path.read_bytes()))
        self.write_icon((8, 513))
        self.assertFalse(_valid(self.path, self.path.read_bytes()))

    def test_store_migration_and_persistence(self):
        path = self.root / "progress.json"
        path.write_text('{"hide_done": true}', encoding="utf-8")
        store = UserStore(path)
        self.assertIs(store.data["game_icons"], True)
        self.assertIs(sanitize({"game_icons": "false"})["game_icons"], True)
        store.data["game_icons"] = False
        store.save()
        self.assertIs(UserStore(path).data["game_icons"], False)


class TeleportCategoryTests(unittest.TestCase):
    def test_unnamed_teleport_without_expand_id_moves_to_hidden_layer(self):
        from bsm.poi import point_category, CATEGORIES
        base = {"categoryLabel": "传送设施", "displayName": "传送点", "raw": {"expandId": 0}}
        self.assertEqual(point_category(base), "出生与传送落点")
        self.assertFalse(CATEGORIES["出生与传送落点"][2])
        self.assertEqual(point_category({**base, "raw": {"expandId": 1001469}}), "传送设施")
        self.assertEqual(point_category({**base, "displayName": "新芽山谷"}), "出生与传送落点")
        self.assertEqual(point_category({"categoryLabel": "宝箱", "displayName": "传送点", "raw": {}}), "宝箱")


class GameBoundaryTests(unittest.TestCase):
    def test_game_boundary_replaces_outer_and_rejects_bad_files(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from bsm import regions
        with TemporaryDirectory() as d:
            good = Path(d) / "b.json"
            good.write_text(json.dumps({"regions": {"xll": [[0, 0], [100, 0], [100, 100]],
                                                    "bad": [[0, 0], [1, 1], [2, 0]],
                                                    "fls": [[0, 0], [1, 1]]}}), encoding="utf-8")
            loaded = regions.load_game_boundary(good)
            self.assertEqual(set(loaded), {"xll"})
            broken = Path(d) / "c.json"
            broken.write_text("{", encoding="utf-8")
            with self.assertLogs(level="WARNING"):
                self.assertEqual(regions.load_game_boundary(broken), {})
        self.assertTrue(set(regions.load_game_boundary()) >= {"xysg", "fls", "xll"})
