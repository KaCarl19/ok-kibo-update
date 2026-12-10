import base64
from collections import deque
from http.cookiejar import CookieJar
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener
import zlib

from PIL import Image

from bsm.lan import LanServer
from bsm.mapdata import SIZE
from bsm.render import PRESET_ROUTE_ALPHA, PresetOverlayViewport, preset_route_layer
from bsm.store import (DRAW_COLORS, MAX_STROKES, ROUTE_FILE_LIMIT, SHARE_LIMIT, SHARE_PREFIX,
                       UserStore, decode_share_code, encode_share_code, load_route_presets,
                       read_route_file, validate_route, write_route_file)
from bsm.sweep import SweepTracker
from bsm.ui import MapWindow


def stroke(stroke_id="synthetic", color=DRAW_COLORS[0]):
    return {"id": stroke_id, "color": color, "points": [[20, 40], [250, 40]], "label": "1"}


def packed(content):
    return SHARE_PREFIX + base64.urlsafe_b64encode(zlib.compress(content)).decode().rstrip("=")


class RoutePresetTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.routes = self.folder / "assets" / "routes"
        self.path = self.routes / "synthetic.apbroute.json"
        self.preset_id = "synthetic"

    def create_preset(self, region="xysg", path=None):
        self.routes.mkdir(parents=True, exist_ok=True)
        write_route_file(path or self.path, region, [stroke(color="#1a2B3c"), stroke("second")],
                         name="测试路线", author="测试作者", source="https://example.com/route",
                         description="测试说明")

    def make_window(self):
        window = MapWindow.__new__(MapWindow)
        window.store = UserStore(self.folder / "user.json")
        window.route_presets = load_route_presets(self.routes.parent)
        window.region = "xysg"
        window.status = Mock()
        window.root = Mock()
        window.request_draw = Mock()
        window.refresh_preset_rows = Mock()
        window.schedule_save = window.store.save
        window.drawing_undo = deque()
        window.overlay_revision = 0
        return window

    def test_v2_validation_and_v1_import(self):
        self.create_preset()
        raw = json.loads(self.path.read_bytes())
        raw.update(extra=True, description="长" * 2000)
        raw["strokes"][0].update(label="123456789", extra=True)
        route = validate_route(raw)
        self.assertEqual(route["source"], "https://example.com/route")
        self.assertEqual(len(route["description"]), 1000)
        self.assertEqual(route["strokes"][0]["label"], "12345678")
        self.assertEqual(route["strokes"][0]["color"], "#1a2B3c")
        self.assertNotIn("extra", route)
        self.assertNotIn("extra", route["strokes"][0])
        with self.assertRaises(ValueError):
            validate_route(dict(raw, source="http://example.com/route"))
        write_route_file(self.path, route["region"], route["strokes"], name=route["name"], author=route["author"])
        self.assertEqual(read_route_file(self.path)["xysg"][0]["label"], "12345678")
        raw.update(version=1, strokes=[stroke()])
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(read_route_file(self.path), {"xysg": [stroke()]})

    def test_loader_and_per_region_persistence(self):
        self.assertEqual(load_route_presets(self.routes.parent), {})
        self.create_preset()
        self.create_preset("fls", self.routes / "foreign.apbroute.json")
        self.create_preset(path=self.routes / "second.apbroute.json")
        (self.routes / "bad.apbroute.json").write_bytes(b"invalid")
        with self.assertLogs(level="WARNING") as logs:
            window = self.make_window()
            reopened = self.make_window()
        self.assertIn("bad.apbroute.json", logs.output[0])
        self.assertEqual(set(window.route_presets), {self.preset_id, "foreign", "second"})
        window.toggle_preset(self.preset_id)
        window.toggle_preset("second")
        window.region = "fls"
        window.toggle_preset("foreign")
        reopened.store = UserStore(window.store.path)
        self.assertEqual(len(reopened.shown_presets("xysg")), 2)
        self.assertEqual(len(reopened.shown_presets("fls")), 1)
        self.assertEqual(reopened.shown_presets("xll"), ())
        reopened.toggle_preset(self.preset_id)
        self.assertEqual(len(reopened.shown_presets("xysg")), 1)

    def test_copy_cap_and_undo(self):
        self.create_preset()
        window = self.make_window()
        preset = window.route_presets[self.preset_id]
        before = [stroke(str(i)) for i in range(MAX_STROKES - 1)]
        window.drawings().extend(before)
        window.copy_preset_to_mine(preset)
        self.assertEqual(len(window.drawings()), MAX_STROKES)
        copy = window.drawings()[-1]
        self.assertNotEqual(copy["id"], preset["strokes"][0]["id"])
        self.assertEqual(copy["color"], "#1a2B3c")
        self.assertIsNot(copy["points"][0], preset["strokes"][0]["points"][0])
        self.assertEqual(UserStore(window.store.path).data["drawings"]["xysg"][-1], copy)
        window.copy_preset_to_mine(preset)
        self.assertEqual(len(window.drawing_undo), 1)
        window.undo_drawing()
        self.assertEqual(window.drawings(), before)

    def test_preset_pixels_include_arrows_and_end_ring(self):
        image = preset_route_layer([{"strokes": [stroke()]}], (150, 50), 1, 300, 100)
        self.assertEqual(image.getpixel((135, 45))[3], PRESET_ROUTE_ALPHA)
        self.assertEqual(image.getpixel((250, 36))[3], PRESET_ROUTE_ALPHA)
        self.assertEqual(image.getpixel((20, 46))[3], PRESET_ROUTE_ALPHA)
        self.assertEqual(image.getpixel((250, 50))[3], 0)

    def test_overlay_reuses_padded_layer_as_player_moves(self):
        viewport = PresetOverlayViewport()
        preset = {"strokes": [stroke()]}
        first = Image.new("RGBA", (300, 100))
        second = first.copy()
        with patch("bsm.render.preset_route_layer", wraps=preset_route_layer) as render:
            viewport.composite(first, [preset], (150, 50), 1)
            viewport.composite(second, [preset], (155, 50), 1)
            render.assert_called_once()
        self.assertEqual(first.getpixel((250, 36)), second.getpixel((245, 36)))

    def test_phone_endpoint_includes_only_shown_presets(self):
        self.create_preset()
        self.create_preset(path=self.routes / "hidden.apbroute.json")
        window = self.make_window()
        window.lan = LanServer(lambda: {}, self.folder / "lan.json")
        window.sweep = SweepTracker()
        window.pois = window.spawn_layers = window.source_pois = {}
        window.spawn_revision = 0
        window.sweep_stats = Mock(return_value={"kibo": (0, 0), "boss": (0, 0), "uncovered": ()})
        window.map_catches = Mock(return_value=())
        window.toggle_preset(self.preset_id)
        window.sync_lan_sweep()
        window.lan.start(port=0, host="127.0.0.1")
        self.addCleanup(window.lan.stop)
        base = f"http://127.0.0.1:{window.lan.port}"
        opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        with opener.open(f"{base}/?k={window.lan.token}", timeout=3):
            pass
        for region, count in (("xysg", 1), ("fls", 0)):
            with opener.open(f"{base}/api/sweep?region={region}", timeout=3) as response:
                self.assertEqual(len(json.load(response)["presets"]), count)
        window.toggle_preset(self.preset_id)
        window.sync_lan_sweep()
        self.assertEqual(window.lan.sweep_data["xysg"]["presets"], ())

    def test_share_code_round_trip_and_text_import(self):
        original = dict(stroke(), points=[[20.1, 40.2], [250.2, 40.4], [10, 20]])
        code = encode_share_code("xysg", [original])
        self.assertTrue(code.startswith(SHARE_PREFIX))
        token = code[len(SHARE_PREFIX):]
        payload = json.loads(zlib.decompress(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))))
        self.assertEqual(payload["strokes"][0]["points"], [[20, 40], [230, 0], [-240, -20]])
        self.assertNotIn("name", payload)
        self.assertNotIn("author", payload)
        self.assertNotIn("id", payload["strokes"][0])  # 分享码不带 id，节省长度
        window = self.make_window()
        txt = self.folder / "share.txt"
        txt.write_text(code + "\n", encoding="utf-8-sig")
        decoded = decode_share_code(code)["xysg"]
        # 导入时按内容生成稳定 id：同一分享码重复解码得到同一 id，便于去重。
        self.assertEqual(decoded, decode_share_code(code)["xysg"])
        self.assertNotEqual(decoded[0]["id"], original["id"])
        expected = [dict(original, id=decoded[0]["id"], points=[[20, 40], [250, 40], [10, 20]])]
        self.assertEqual(decoded, expected)
        with patch("bsm.ui.filedialog.askopenfilename", return_value=txt):
            window.import_route()
        self.assertEqual(window.drawings(), expected)
        window.undo_drawing()
        self.assertEqual(window.drawings(), [])
        window.route_share_card = window.route_share_job = None
        window.root.clipboard_get.return_value = code
        window.paste_route_share_code()
        self.assertEqual(window.drawings(), expected)
        window.copy_route_share_code()
        window.root.clipboard_clear.assert_called_once_with()
        window.root.clipboard_append.assert_called_once_with(code)

    def test_share_code_simplifies_and_refuses_overlong_routes(self):
        rng = random.Random(44)
        x = 0
        points = []
        for _ in range(750):
            x += rng.randrange(1, 10)
            points.append([x, 100 + rng.randrange(-3, 4)])
        code = encode_share_code("xysg", [dict(stroke(), points=points)])
        simplified = decode_share_code(code)["xysg"][0]["points"]
        self.assertLessEqual(len(code), SHARE_LIMIT)
        self.assertLess(len(simplified), len(points))
        self.assertEqual([simplified[0], simplified[-1]], [points[0], points[-1]])
        random_points = [[rng.randrange(SIZE), rng.randrange(SIZE)] for _ in range(1000)]
        with self.assertRaisesRegex(ValueError, "路线太长，请用导出文件分享"):
            encode_share_code("xysg", [dict(stroke(), points=random_points)])

    def test_share_rejects_garbage_oversize_and_out_of_range(self):
        route = {"app": "APbetterMap", "kind": "route", "version": 2, "region": "xysg",
                 "strokes": [dict(stroke(), points=[[SIZE, SIZE], [1, 0]])]}
        for code in ("junk", SHARE_PREFIX + "+?", SHARE_PREFIX + "a" * SHARE_LIMIT,
                     packed(json.dumps(route).encode()),
                     packed(b"x" * (ROUTE_FILE_LIMIT + 1))):
            with self.subTest(code=code[:25]), self.assertRaises(ValueError):
                decode_share_code(code)


if __name__ == "__main__":
    unittest.main()
