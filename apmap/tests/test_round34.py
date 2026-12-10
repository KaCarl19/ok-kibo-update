from collections import deque
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from bsm.mapdata import REGIONS, SIZE
from bsm.overlay import draw_lines
from bsm.store import DRAW_COLORS, MAX_POINTS, MAX_STROKES, ROUTE_FILE_LIMIT, UserStore
from bsm.ui import MapWindow


def stroke(stroke_id, y=20):
    return {"id": str(stroke_id), "color": DRAW_COLORS[0], "points": [[10, y], [30, y]]}


class RouteShareTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.directory / "routes.apbroute.json"
        self.window = self.make_window("user.json")
        self.save_dialog = self.enterContext(patch("bsm.ui.filedialog.asksaveasfilename",
                                                  return_value=str(self.path)))
        self.open_dialog = self.enterContext(patch("bsm.ui.filedialog.askopenfilename",
                                                  return_value=str(self.path)))

    def make_window(self, filename):
        window = MapWindow.__new__(MapWindow)
        window.store = UserStore(self.directory / filename)
        window.region = "xysg"
        window.draw_mode = "pen"
        window.drawing_undo = deque()
        window.overlay_revision = 0
        window.root = Mock()
        window.status = Mock()
        window.schedule_save = Mock(side_effect=window.store.save)
        window.request_draw = Mock()
        return window

    def route(self, strokes, region="xysg"):
        payload = {"app": "APbetterMap", "kind": "route", "version": 1,
                   "region": region, "strokes": strokes}
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        return payload

    def notice(self):
        return self.window.status.set.call_args.args[0]

    def test_empty_export_and_round_trip(self):
        self.window.export_route()
        self.save_dialog.assert_not_called()
        self.assertIn("没有", self.notice())
        expected = [stroke("保留编号"), stroke("second", 30)]
        self.window.drawings().extend(expected)
        self.window.drawings("fls").append(stroke("other map"))
        self.window.store.replace_done("xysg", {"done"})
        self.window.store.add_marker("xysg", "私有标记", 10, 20)
        self.window.export_route()
        self.assertEqual(self.save_dialog.call_args.kwargs["initialfile"],
                         f"{REGIONS['xysg']}路线.apbroute.json")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"app": "APbetterMap", "kind": "route", "version": 2,
                          "region": "xysg", "name": "", "author": "", "strokes": expected})
        self.window = self.make_window("empty.json")
        self.window.import_route()
        self.assertEqual(self.window.drawings(), expected)
        self.assertEqual(UserStore(self.window.store.path).data["drawings"], {"xysg": expected})
        self.window.import_route()
        self.assertIn("已导入 0 条", self.notice())
        self.assertEqual(self.window.drawings(), expected)
        self.assertEqual(len(self.window.drawing_undo), 1)
        self.assertEqual(self.window.overlay_revision, 1)
        image = Image.new("RGB", (40, 40))
        draw_lines(image, self.window.drawings(), (20, 20), 1, 40, 40)
        self.assertNotEqual(image.getpixel((17, 20)), (0, 0, 0))
        self.assertEqual(self.window.undo_last(), "break")
        self.assertEqual(self.window.drawings(), [])
        self.assertEqual(self.window.overlay_revision, 2)

    def test_capacity_and_batch_undo(self):
        before = [stroke(i) for i in range(MAX_STROKES - 2)]
        self.window.drawings().extend(before)
        self.route([stroke("0"), stroke("a"), stroke("b"), stroke("c"), stroke("d")])
        self.window.import_route()
        self.assertEqual(len(self.window.drawings()), MAX_STROKES)
        self.assertEqual(self.notice(), "已导入 2 条，2 条因上限未导入，1 条重复")
        self.window.undo_drawing()
        self.assertEqual(self.window.drawings(), before)

    def test_region_switch_confirmation(self):
        self.route([stroke("foreign")], "fls")
        self.window.region_picker = Mock()
        self.window.choose = Mock(side_effect=lambda region: setattr(self.window, "region", region))
        with patch("bsm.ui.messagebox.askyesno", side_effect=[False, True]) as confirm:
            self.window.import_route()
            self.assertEqual(self.window.store.data["drawings"], {})
            self.window.import_route()
        self.assertIn(REGIONS["fls"], confirm.call_args.args[1])
        self.window.region_picker.set.assert_called_once_with("fls")
        self.window.choose.assert_called_once_with("fls")
        self.assertEqual(self.window.store.data["drawings"], {"fls": [stroke("foreign")]})

    def test_invalid_files_leave_state_intact(self):
        invalid = [
            b"{", b"\xff", b" " * (ROUTE_FILE_LIMIT + 1),
            json.dumps(self.route([stroke("huge", 10**200)])).encode(),
            json.dumps(self.route([stroke("outside", SIZE + 1)])).encode(),
            json.dumps(self.route([stroke("\ud800")])).encode(),
            json.dumps(self.route([dict(stroke("points"), points=[[0, 0]] * (MAX_POINTS + 1))])).encode(),
            json.dumps(self.route([stroke(i) for i in range(MAX_STROKES + 1)])).encode(),
            json.dumps(self.route([stroke("wrong region")], "unknown")).encode(),
        ]
        for contents in invalid:
            with self.subTest(prefix=contents[:32], size=len(contents)):
                self.path.write_bytes(contents)
                self.window.import_route()
                self.assertIn("导入路线失败", self.notice())
                self.assertEqual(self.window.store.data["drawings"], {})
                self.assertFalse(self.window.drawing_undo)

    def test_progress_export_only_imports_drawings_from_all_regions(self):
        source = UserStore(self.directory / "source.json")
        source.data["drawings"] = {"xysg": [stroke("a")], "fls": [dict(stroke("b"), color="unknown")]}
        source.replace_done("xysg", {"done"})
        source.add_marker("xysg", "标记", 10, 20)
        source.data["auto_done"] = False
        source.export_to(self.path)
        self.window.import_route()
        data = self.window.store.data
        self.assertEqual(data["drawings"], {"xysg": [stroke("a")], "fls": [stroke("b")]})
        self.assertEqual(data["done"], {})
        self.assertEqual(data["markers"], {})
        self.assertTrue(data["auto_done"])
        self.window.undo_drawing()
        self.assertFalse(any(data["drawings"].values()))

    def test_colliding_file_ids_are_stable_on_reimport(self):
        self.route([stroke("same"), stroke("same", 30), stroke("same")])
        self.window.import_route()
        first, second = self.window.drawings()
        self.assertEqual(first["id"], "same")
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["points"], stroke("same", 30)["points"])
        self.window.import_route()
        self.assertEqual(self.window.drawings(), [first, second])
        self.assertEqual(self.notice(), "已导入 0 条，3 条重复")
