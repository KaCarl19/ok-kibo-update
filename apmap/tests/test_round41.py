import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from bsm import capture, diagnose
from bsm.store import UserStore
from bsm.ui import MapWindow


def mock_windows(windows, front=1):
    def enumerate_windows(callback, data):
        for hwnd in windows:
            callback(hwnd, data)

    def copy_text(index):
        def read(hwnd, buffer, _size):
            buffer.value = windows[hwnd][index]
            return len(buffer.value)
        return read

    def client_rect(hwnd, pointer):
        pointer._obj.right, pointer._obj.bottom = windows[hwnd][3]
        return True

    def window_pid(hwnd, pointer):
        pointer._obj.value = windows[hwnd][4]

    def process_image(pid, _, buffer, _size):
        buffer.value = next(row[0] for row in windows.values() if row[4] == pid)
        return True

    return patch.multiple(
        capture, enum_windows=enumerate_windows, foreground=lambda: front,
        visible=lambda _: True, iconic=lambda _: False, window_pid=window_pid,
        client_rect=client_rect, window_class=copy_text(1), window_title=copy_text(2),
        open_process=lambda _access, _inherit, pid: pid,
        process_image=process_image, close_handle=Mock(), window_style=lambda *_: 0)


class GameWindowTest(unittest.TestCase):
    def test_title_detection(self):
        for title in ("蓝色星原：旅谣", "蓝色星原", "旅谣", "频道版 · AZUR  Promilia"):
            for kind, expected in (("UnrealWindow", 1), ("UnityWndClass", 1),
                                   ("Chrome_WidgetWin_1", None), ("OtherWindow", None)):
                with self.subTest(title=title, kind=kind), mock_windows({
                    1: ("Unknown.exe", kind, title, (1280, 720), 1),
                }):
                    self.assertEqual(capture.find_game(), expected)

    def test_executable_detection_and_exclusions(self):
        for stem, expected in (("AzurPromilia_TapTap", 1), ("TapAzurPromilia", 1),
                               ("AzurPromiliaTap-Win64-Shipping", 1),
                               ("AzurPromilia-Win64-Shipping", 1), ("AzurPromiliaLauncher", None)):
            with self.subTest(stem=stem), mock_windows({
                1: (stem + ".exe", "OtherWindow", "", (1280, 720), 1),
            }):
                self.assertEqual(capture.find_game(), expected)
        with mock_windows({
            1: ("Promilia.exe", "UnrealWindow", "", (1280, 720), capture.os.getpid()),
            2: ("Promilia.exe", "MozillaWindowClass", "", (1280, 720), 2),
            3: ("Promilia.exe", "Chrome_WidgetWin_1", "", (1280, 720), 3),
            4: ("Promilia.exe", "UnrealWindow", "", (639, 720), 4),
            5: ("Launcher.exe", "UnrealWindow", "蓝色星原", (1280, 720), 5),
        }):
            self.assertIsNone(capture.find_game())

    def test_saved_choice_preferred_then_cleared(self):
        with TemporaryDirectory() as directory, mock_windows({
            1: ("AzurPromilia.exe", "UnrealWindow", "", (1920, 1080), 1),
            2: ("ChannelGame.exe", "OtherWindow", "新标题", (1280, 720), 2),
        }):
            path = Path(directory) / "user.json"
            window = MapWindow.__new__(MapWindow)
            window.store = UserStore(path)
            window.worker = Mock()
            window.restore_game_window = Mock()
            window.status_label = Mock()
            window.tracking_notice = Mock()
            choice = {"exe_stem": "channelgame", "class": "OtherWindow", "title": "旧标题"}
            self.assertTrue(window.set_game_window(choice))
            self.assertEqual(UserStore(path).data["game_window"], choice)
            self.assertEqual(capture.find_game(window.worker.game_window), 2)
            self.assertEqual(capture.find_game({**choice, "class": "UnrealWindow"}), 1)
            self.assertTrue(window.set_game_window(None))
            self.assertIsNone(UserStore(path).data["game_window"])
            self.assertEqual(capture.find_game(window.worker.game_window), 1)

    def test_picker_delay_restarts_on_state_change(self):
        window = MapWindow.__new__(MapWindow)
        window.game_missing_since = None
        window.game_window_buttons = Mock()
        window.game_window_buttons.winfo_manager.return_value = ""
        window.update_game_window_buttons("未找到游戏", 0)
        window.update_game_window_buttons("未找到游戏", 4.99)
        window.update_game_window_buttons("小地图不可见", 5)
        window.update_game_window_buttons("未找到游戏", 6)
        window.update_game_window_buttons("未找到游戏", 10.99)
        window.game_window_buttons.pack.assert_not_called()
        window.status_label = Mock()
        window.update_game_window_buttons("未找到游戏", 11)
        window.game_window_buttons.pack.assert_called_once()

    def test_diagnostics_list_only_engine_windows_when_game_missing(self):
        with TemporaryDirectory() as directory, mock_windows({
            1: (r"C:\Private\ChannelGame.exe", "UnrealWindow", "频道", (1280, 720), 1),
            2: ("Browser.exe", "Chrome_WidgetWin_1", "网页", (1280, 720), 2),
            3: ("Other.exe", "OtherWindow", "其他", (1280, 720), 3),
            4: ("UnityGame.exe", "UnityWndClass", "旅谣", (640, 360), 4),
        }):
            root = Path(directory)
            for missing in (True, False):
                folder = diagnose.export((None, False, False, {"game_not_found": missing}),
                                         directory=root, temp_directory=root, log_path=root / "log")
                data = json.loads((folder / "diag.json").read_text(encoding="utf-8"))
                if missing:
                    self.assertEqual(data["candidate_windows"], [
                        {"exe_stem": "ChannelGame", "class": "UnrealWindow",
                         "size": [1280, 720]},
                        {"exe_stem": "UnityGame", "class": "UnityWndClass",
                         "size": [640, 360]},
                    ])
                else:
                    self.assertNotIn("candidate_windows", data)
