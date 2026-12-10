from http.cookiejar import CookieJar
from io import BytesIO
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import numpy as np
from PIL import Image

from bsm.lan import REGION_FILE, SSE_PING_SECONDS, LanServer, is_local_ipv4
from bsm.poi import Point
from bsm.regions import forget_regions
from bsm.store import REGION_LAYER_KEYS, UserStore
from bsm.ui import MapWindow


class LocalAddressTests(unittest.TestCase):
    def test_local_ipv4_ranges(self):
        for address in ("10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.1",
                        "127.0.0.1", "169.254.1.1"):
            with self.subTest(address=address):
                self.assertTrue(is_local_ipv4(address))
        for address in ("172.15.0.1", "172.32.0.1", "192.0.2.1", "100.64.0.1",
                        "0.0.0.0", "8.8.8.8", "::1", "::ffff:127.0.0.1", "broken"):
            with self.subTest(address=address):
                self.assertFalse(is_local_ipv4(address))

    def test_requested_completion_is_idempotent(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "user.json"
            store = UserStore(path)
            self.assertEqual(store.data["lan"], {"enabled": False, "port": 8765})
            self.assertTrue(store.set_done("xysg", "one", True))
            self.assertFalse(store.set_done("xysg", "one", True))
            store.save()
            self.assertEqual(UserStore(path).done("xysg"), {"one"})
            self.assertFalse(store.toggle("xysg", "one"))
            self.assertEqual(UserStore(path).done("xysg"), set())


class LanTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        class FakeMap:
            tiles = root
            display = {2: np.full((256, 256, 3), 120, dtype=np.uint8)}
            levels = {2: (display[2], np.ones((256, 256), dtype=np.uint8), 0, 0)}

        Image.new("RGB", (256, 256), (200, 100, 50)).save(root / "-16_-16.png")
        maps = {"xysg": FakeMap()}
        self.server = LanServer(lambda: maps, root / "lan.json")
        self.server.publish_state(dict(region="xysg", fix=True, x=25, y=50, trail=[(20, 49)]))
        self.points = [Point("one", "宝箱一", "宝箱", 25, 50),
                       Point("two", "隐藏传送点", "传送点", 26, 50),
                       Point("three", "已完成", "宝箱", 27, 50)]
        self.publish()
        self.server.start(port=0, host="127.0.0.1")
        self.addCleanup(self.server.stop)
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def publish(self, hide=False):
        self.server.publish_pois("xysg", self.points, {"传送点": False}, {"three"}, hide)

    def request(self, path, *, data=None, headers=None):
        request = Request(self.base + path, data=data, headers=headers or {})
        return self.opener.open(request, timeout=3)

    def login(self):
        with self.request("/?k=" + self.server.token) as response:
            self.assertIn("HttpOnly; SameSite=Strict", response.headers["Set-Cookie"])
            self.assertIn(b"EventSource", response.read())

    def assert_status(self, code, path, **options):
        with self.assertRaises(HTTPError) as caught:
            self.request(path, **options)
        self.assertEqual(caught.exception.code, code)
        caught.exception.close()

    def test_phone_serves_only_daily_coverage(self):
        self.login()
        self.assert_status(404, "/api/explore")
        with self.request("/api/sweep?region=xysg") as response:
            sweep = json.load(response)
        self.assertTrue(sweep["enabled"])
        self.assertIn("coverage_key", sweep)
        self.assertNotIn("show_explored", sweep)
        with self.request("/") as response:
            html = response.read()
        self.assertIn(b'id="sweepVisibility"', html)
        self.assertIn(b"/api/explore", html)

    def test_token_cookie_state_and_nonlocal_client(self):
        self.assert_status(403, "/")
        self.assert_status(403, "/api/state?k=%E9%94%99")
        with patch("bsm.lan.is_local_ipv4", return_value=False):
            self.assert_status(403, "/?k=" + self.server.token)
        self.login()
        with self.request("/api/state") as response:
            self.assertEqual(json.load(response), dict(region="xysg", fix=True, x=25, y=50,
                                                       trail=[[20, 49]]))
        self.assertEqual(json.loads(self.server.token_path.read_text()), {"token": self.server.token})

    def test_pois_and_icons(self):
        self.login()
        with self.request("/api/pois?region=xysg") as response:
            first = json.load(response)
        self.assertEqual({p["id"]: p["done"] for p in first["points"]}, {"one": False, "three": True})
        for key in (first["categories"]["宝箱"]["icon"], "done"):
            with self.request(f"/icons/{key}.png") as response:
                self.assertTrue(response.read().startswith(b"\x89PNG"))
        self.publish(hide=True)
        with self.request("/api/pois?region=xysg") as response:
            second = json.load(response)
        self.assertGreater(second["version"], first["version"])
        self.assertEqual([p["id"] for p in second["points"]], ["one"])

    def test_regions_auth_and_unknown_region(self):
        self.assert_status(403, "/api/regions?region=xysg")
        self.login()
        self.assert_status(404, "/api/regions?region=unknown")

    @unittest.skipUnless(REGION_FILE.is_file(), "downloaded region fixture is required")
    def test_region_asset_shape(self):
        self.login()
        with self.request("/api/regions?region=xysg") as response:
            data = json.load(response)
        self.assertEqual(set(data), {"outer", "borders", "names"})
        for layer in ("outer", "borders"):
            self.assertTrue(data[layer])
            for line in data[layer]:
                self.assertGreaterEqual(len(line), 2)
                for x, y in line:
                    self.assertIs(type(x), int)
                    self.assertIs(type(y), int)
        self.assertEqual(len(data["names"]), 5)
        for item in data["names"]:
            self.assertEqual(set(item), {"name", "x", "y", "w"})
            self.assertIsInstance(item["name"], str)
            self.assertGreater(item["w"], 0)

    def test_missing_region_asset(self):
        self.login()
        with patch("bsm.lan.REGION_FILE", self.server.token_path.with_suffix(".missing")):
            with self.request("/api/regions?region=xysg") as response:
                self.assertEqual(json.load(response), dict(outer=[], borders=[], names=[]))

    def test_lan_state_follows_pc_layers_and_asset_revision(self):
        target = MapWindow.__new__(MapWindow)
        vars(target).update(lan_start=None, lan=self.server, lan_dirty=False, lan_published=0,
                            lan_state=None, fix=None, region="xysg",
                            heading=None, trail=[], maps={}, lan_status=Mock())
        target.drain_lan_actions = target.sync_lan_sweep = Mock()
        target.chip = Mock(text="等待定位")
        target.store = Mock(data=dict(zip(REGION_LAYER_KEYS, (False, True, False))))
        target.poll_lan(1)
        self.assertEqual(self.server.state["region_layers"], (False, True, False))
        revision = self.server.state["region_revision"]
        forget_regions()
        target.poll_lan(2)
        self.assertGreater(self.server.state["region_revision"], revision)

    def test_tiles_and_traversal(self):
        self.login()
        for level in (0, 1):
            with self.request(f"/tiles/xysg/{level}/0_0.jpg") as response:
                self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                self.assertIn("max-age=86400", response.headers["Cache-Control"])
                with Image.open(BytesIO(response.read())) as image:
                    self.assertEqual((image.format, image.size), ("JPEG", (256, 256)))
        with self.request("/tiles/xysg/0/1_0.jpg") as response:
            self.assertEqual(response.status, 204)
        self.assert_status(404, "/tiles/xysg/1/16_0.jpg")
        self.assert_status(404, "/tiles/xysg/0/../../data/lan.json")
        self.assert_status(404, "/icons/%2e%2e%2fdata%2flan.json")

    def test_done_payload_and_limit(self):
        self.login()
        headers = {"Content-Type": "application/json"}
        data = b'{"region":"xysg","id":"one","done":true}'
        with self.request("/api/done", data=data, headers=headers) as response:
            self.assertEqual(response.status, 202)
        self.assertEqual(self.server.next_action(), ("xysg", "one", True))
        self.assert_status(413, "/api/done", data=b" " * 4097, headers=headers)
        self.assert_status(400, "/api/done", data=data.replace(b"true", b"1"), headers=headers)
        self.assert_status(404, "/api/done", data=data.replace(b'"one"', b'"two"'), headers=headers)
        self.assert_status(415, "/api/done", data=data)

    def test_sse_sends_state_and_poi_revision(self):
        self.login()
        with self.request("/events") as response:
            self.assertEqual(response.headers.get_content_type(), "text/event-stream")
            self.assertEqual(response.readline(), b"event: state\n")
            self.assertEqual(json.loads(response.readline()[6:])["region"], "xysg")
            self.assertEqual(response.readline(), b"\n")
            self.assertEqual(response.readline(), b"event: pois\n")
            version = int(response.readline()[6:])
            self.assertEqual(response.readline(), b"\n")
            self.publish(hide=True)
            self.assertEqual(response.readline(), b"event: pois\n")
            self.assertGreater(int(response.readline()[6:]), version)

    def test_sse_sends_named_ping_while_idle(self):
        self.assertLessEqual(SSE_PING_SECONDS, 15)
        self.login()
        with patch("bsm.lan.SSE_PING_SECONDS", .2), self.request("/events") as response:
            for _ in range(6):
                self.assertTrue(response.readline())
            for _ in range(2):
                self.assertEqual(response.readline(), b"event: ping\n")
                self.assertEqual(response.readline(), b"data: 1\n")
                self.assertEqual(response.readline(), b"\n")

    def test_port_fallback(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            if port == 65535:
                self.skipTest("ephemeral port at upper limit")
            other = LanServer(token_path=self.server.token_path)
            other.start(port, host="127.0.0.1")
            self.addCleanup(other.stop)
            self.assertLessEqual(port + 1, other.port)
            self.assertLessEqual(other.port, port + 10)
            self.assertEqual(self.server.token, other.token)


if __name__ == "__main__":
    unittest.main()
