import json
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bsm.lan import LanServer
from bsm.overlay import OverlayWindow
from bsm.poi import POIIndex, Point
from bsm.store import UserStore, overlay_defaults, sanitize
from bsm.ui import MapWindow


class Round33Tests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "user.json"
        self.store = UserStore(self.path)

    def test_profile_defaults_validation_and_round_trip(self):
        self.path.write_text(json.dumps({"done": {"xysg": ["old"]}}), encoding="utf-8")
        store = UserStore(self.path)
        self.assertEqual(store.done("xysg"), {"old"})
        self.assertEqual(store.hidden("xysg"), set())
        self.assertEqual(store.data["main_opacity"], 100)
        store.data["main_opacity"] = 60
        store.hide_point("xysg", "hidden")
        store.save()
        saved = UserStore(self.path)
        self.assertEqual(saved.data["main_opacity"], 60)
        self.assertEqual(saved.hidden("xysg"), {"hidden"})
        self.assertEqual(saved.hidden("fls"), set())
        self.assertEqual(sanitize({"main_opacity": 5})["main_opacity"], 40)
        self.assertEqual(sanitize({"main_opacity": 200})["main_opacity"], 100)
        self.assertEqual(sanitize({"main_opacity": False})["main_opacity"], 100)
        self.assertEqual(sanitize({"hidden": {"xysg": [1, "1", True, {}]}})["hidden"], {"xysg": ["1"]})

    def test_clear_current_region_and_undo_one_batch(self):
        window = MapWindow.__new__(MapWindow)
        window.store, window.region, window.draw_mode = self.store, "xysg", None
        window.undo_stack = deque()
        window.root = Mock()
        window.canvas = Mock()
        window.status = Mock()
        window.refresh_completion = Mock()
        window.cancel_done_feedback = Mock()
        self.store.replace_done("xysg", {"a", "b"})
        self.store.replace_done("fls", {"c"})
        marker = self.store.add_marker("xysg", "标记", 1, 2)
        with patch("bsm.ui.messagebox.askyesno", side_effect=[False, True]) as confirm:
            window.clear_region_done()
            self.assertEqual(self.store.done("xysg"), {"a", "b"})
            window.clear_region_done()
        self.assertIn("2 条", confirm.call_args.args[1])
        self.assertIn("导出进度", confirm.call_args.args[1])
        self.assertEqual(UserStore(self.path).done("xysg"), set())
        self.assertEqual(len(window.undo_stack), 1)
        window.region = "fls"
        self.assertEqual(window.undo_last(), "break")
        saved = UserStore(self.path)
        self.assertEqual(saved.done("xysg"), {"a", "b"})
        self.assertEqual(saved.done("fls"), {"c"})
        self.assertEqual(saved.markers("xysg"), [marker])
        self.assertEqual(window.refresh_completion.call_count, 2)

    def test_hidden_index_used_by_map_search_nearby_and_lan(self):
        window = MapWindow.__new__(MapWindow)
        hidden = Point("hidden", "宝箱甲", "宝箱", 0, 0)
        visible = Point("visible", "宝箱乙", "宝箱", 50, 0)
        self.store.hide_point("xysg", hidden.id)
        marker = self.store.add_marker("xysg", "宝箱备注", 0, 70)
        window.store, window.region = self.store, "xysg"
        window.source_pois = {"xysg": POIIndex([hidden, visible])}
        window.pois = {}
        window.explore_playable = {}
        window.update_poi_index("xysg")
        window.hide_done = Mock(get=Mock(return_value=False))
        window.search_allowed_ids = None
        points, _ = window.visible_pins("xysg", (0, 0), 1, 240, 240)
        self.assertEqual({p.id for p in points}, {visible.id, marker["id"]})
        index = window.pois["xysg"]
        self.assertEqual(list(index.search("宝箱")), [visible])
        self.assertEqual([hit[0] for hit in index.nearby(0, 0, {}, set())], [visible])
        window.lan = LanServer(token_path=self.path.with_name("lan.json"))
        window.lan_start, window.lan_dirty, window.lan_published = None, True, 1
        window.lan_status = Mock()
        window.sync_lan_sweep = Mock()
        window.poll_lan(1)
        records, _, ids = window.lan.points["xysg"]
        self.assertEqual({p["id"] for p in records}, {visible.id, marker["id"]})
        self.assertEqual(ids, {visible.id})
        self.store.restore_hidden("xysg")
        window.update_poi_index("xysg")
        self.assertEqual(list(window.pois["xysg"].search("宝箱")), [hidden, visible])

    def test_chrome_uses_chip_state_and_caches_short_text(self):
        window = MapWindow.__new__(MapWindow)
        window.chip = SimpleNamespace(text="等待地图")
        window.chip.update_state = lambda text, _: setattr(window.chip, "text", text)
        overlay = window.overlay = OverlayWindow(None, overlay_defaults(), None)
        overlay.canvas = Mock()
        overlay.canvas.itemcget.return_value = ""
        for item in ("border", "status", "status_bg", "keys_text", "keys_bg", "hint", "hint_bg", "grip"):
            setattr(overlay, item, item)
        for state in ("未找到游戏", "小地图不可见", "搜索中", "未探索区域", "搜索中（正在检查地图）"):
            window.update_tracker_status(state, "wait")
            overlay.draw_chrome(300, 300, True, ("", False))
            _, options = next(call for call in overlay.canvas.itemconfigure.call_args_list
                              if call.args == ("status",))
            self.assertEqual(options["text"], state.split("（")[0][:8])
            overlay.canvas.reset_mock()
            overlay.draw_chrome(300, 300, True, ("", False))
            overlay.canvas.itemconfigure.assert_not_called()
