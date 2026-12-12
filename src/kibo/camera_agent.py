"""子会话输入助手：在 ok 子会话里以管理员身份运行，只做按键和鼠标相对移动。

为什么需要：游戏在子会话里以较高权限运行，ok 的子会话代理是普通权限，它发的键鼠会被 Windows（UIPI）拦掉；
ok 的「以管理员运行代理」又会变成 SYSTEM 身份连不上。所以由跑图/AI 操控任务通过 ok 代理把本脚本启动进子会话，
本脚本自己申请管理员身份（UAC），再按任务的命令发键鼠。

安全：只监听 127.0.0.1，随机口令；只有 ping / key_down / key_up / tap / move_relative / click / drag / release_all / quit；
click / drag（拖动地图）只能在游戏窗口客户区内（按 0–1 比例坐标，助手自己找游戏窗口换算）；不能输入文字或启动程序。连接断开、或有键按着但 2 秒没收到命令，就松开所有键。
只由勾选了「我已了解键鼠模拟的封号风险」的任务启动（见 CLAUDE.md 安全分层）。
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ok-kibo"
CONN_FILE = STATE_DIR / "child_input.json"
LOG_FILE = STATE_DIR / "child_input.log"
MUTEX = "Local\\ok-kibo-child-input"
HOLD_TIMEOUT = 2.0      # 有键按着时，多久没命令就全部松开
IDLE_EXIT = 600.0       # 没有任何连接多久后自己退出
FIRST_CONNECT = 60.0    # 启动后多久没人连就退出
COMMANDS = {"ping", "key_down", "key_up", "tap", "move_relative", "click", "drag", "release_all", "quit"}
VERSION = 5  # GPT：让旧助手重启，以按游戏进程名验证各服窗口。
GAME_CLASS = "UnityWndClass"

VK = {"space": 0x20, "shift": 0x10, "lshift": 0xA0, "ctrl": 0x11, "alt": 0x12, "esc": 0x1B, "escape": 0x1B,
      "tab": 0x09, "enter": 0x0D, "return": 0x0D, "capslock": 0x14, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27}
VK.update({f"f{i}": 0x6F + i for i in range(1, 13)})
EXTENDED = {0x26, 0x28, 0x25, 0x27}


def vk_code(key) -> int:
    """任务里的键名 → 虚拟键码；未知键名抛 ValueError。"""
    name = str(key).strip().lower()
    if name in VK:
        return VK[name]
    if len(name) == 1 and (name.isascii() and (name.isalpha() or name.isdigit())):
        return ord(name.upper())
    raise ValueError(f"不支持的按键：{key}")



def runtime_pythonw(project_dir):
    """和当前 ok-kibo 同一个 Python 的 pythonw.exe。

    安装版的 Python 在 data/apps/ok-kibo/python/，没有 .venv（1.0.3 实测子会话输入助手因此启动失败，
    报 FileNotFoundError）。开发环境的 sys.executable 就在 .venv/Scripts 里。Claude 2026-12-10"""
    import sys
    here = Path(sys.executable).resolve().parent
    for candidate in (here / "pythonw.exe", Path(project_dir) / ".venv" / "Scripts" / "pythonw.exe",
                      here / "python.exe"):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("找不到 pythonw.exe，无法启动子会话输入助手")

class SendInputBackend:
    """真正发键鼠（只在子会话里的助手进程使用）。"""

    def __init__(self):
        import ctypes
        self.user32 = ctypes.windll.user32

    def key(self, vk, down):
        scan = self.user32.MapVirtualKeyW(vk, 0)
        flags = (0 if down else 2) | (1 if vk in EXTENDED else 0)
        self.user32.keybd_event(vk, scan, flags, 0)

    def move_relative(self, dx, dy):
        from src.kibo.camera import move_mouse_relative
        move_mouse_relative(int(dx), int(dy))

    def _game_point(self, nx, ny):
        """游戏窗口客户区内 (nx, ny)（0–1）→ 屏幕坐标。找不到游戏窗口就报错。"""
        import ctypes
        from ctypes import wintypes
        u = self.user32
        hwnd = u.FindWindowW(GAME_CLASS, None)
        import psutil
        from src.kibo.game_locale import game_exe
        pid = wintypes.DWORD()
        if hwnd:
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            name = psutil.Process(pid.value).name() if pid.value else ""
        except psutil.Error:
            name = ""
        if not game_exe(name):
            raise ValueError("子会话里没找到游戏窗口")
        rect = wintypes.RECT()
        u.GetClientRect(hwnd, ctypes.byref(rect))
        point = wintypes.POINT(round(rect.right * nx), round(rect.bottom * ny))
        u.ClientToScreen(hwnd, ctypes.byref(point))
        return point.x, point.y

    def drag(self, x1, y1, x2, y2, seconds):
        """按住左键从 (x1,y1) 拖到 (x2,y2)（都在游戏窗口内，0–1），用于拖动冒险地图。"""
        u = self.user32
        ax, ay = self._game_point(x1, y1)
        bx, by = self._game_point(x2, y2)
        # 2026-12-08：只用 SetCursorPos 不产生原始输入，游戏地图时拖得动时拖不动；
        # 改用绝对坐标的 mouse_event 移动（会产生鼠标移动事件），按下后和松开前各停一会儿防止被当成点击/甩动。
        self._move_abs(ax, ay)
        time.sleep(.08)
        u.mouse_event(0x0002, 0, 0, 0, 0)
        try:
            time.sleep(.1)
            steps = max(10, int(seconds / .015))
            for i in range(1, steps + 1):
                t = i / steps
                self._move_abs(round(ax + (bx - ax) * t), round(ay + (by - ay) * t))
                time.sleep(seconds / steps)
            time.sleep(.2)
        finally:
            u.mouse_event(0x0004, 0, 0, 0, 0)

    def _move_abs(self, x, y):
        """屏幕坐标 → mouse_event 绝对移动（虚拟桌面归一化到 0–65535）。"""
        u = self.user32
        vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
        vw, vh = max(1, u.GetSystemMetrics(78) - 1), max(1, u.GetSystemMetrics(79) - 1)
        nx = round((x - vx) * 65535 / vw)
        ny = round((y - vy) * 65535 / vh)
        u.SetCursorPos(x, y)
        u.mouse_event(0x0001 | 0x8000 | 0x4000, nx, ny, 0, 0)

    def click(self, nx, ny):
        """点游戏窗口客户区内 (nx, ny)（0–1）。找不到游戏窗口就报错。"""
        u = self.user32
        # 2026-12-10：只用 SetCursorPos 不产生原始输入，骑乘轮盘的高亮不跟着走，点头像选不中
        # （子会话里「仅点击」换坐骑从没成功过，成功的都是本来就骑着的格）。和拖地图一样用会产生移动事件的绝对移动。
        self._move_abs(*self._game_point(nx, ny))
        time.sleep(.08)
        u.mouse_event(0x0002, 0, 0, 0, 0)  # 左键按下
        time.sleep(.05)
        u.mouse_event(0x0004, 0, 0, 0, 0)  # 左键松开


class InputServer:
    """命令处理（与 socket 无关，便于测试）。"""

    def __init__(self, backend, token, clock=time.monotonic):
        self.backend, self.token, self.clock = backend, token, clock
        self.held = set()
        self.last = clock()
        self.lock = threading.Lock()
        self.quit = threading.Event()

    def handle(self, msg: dict) -> dict:
        cmd = msg.get("cmd")
        if cmd not in COMMANDS:
            return {"error": f"未知命令 {cmd}"}
        with self.lock:
            self.last = self.clock()
            if cmd == "ping":
                return {"ok": True, "session": _session_id(), "admin": _is_admin(), "held": sorted(self.held),
                        "version": VERSION}
            if cmd == "release_all":
                self._release_all()
                return {"ok": True}
            if cmd == "quit":
                self._release_all()
                self.quit.set()
                return {"ok": True}
            if cmd == "click":
                try:
                    nx, ny = float(msg["x"]), float(msg["y"])
                except (KeyError, TypeError, ValueError):
                    return {"error": "点击坐标无效"}
                if not (0 <= nx <= 1 and 0 <= ny <= 1):
                    return {"error": "点击坐标必须在游戏窗口内（0–1）"}
                try:
                    self.backend.click(nx, ny)
                except ValueError as e:
                    return {"error": str(e)}
                return {"ok": True}
            if cmd == "drag":
                try:
                    pts = [float(msg[k]) for k in ("x1", "y1", "x2", "y2")]
                    seconds = min(max(float(msg.get("seconds", .5)), .1), 2)
                except (KeyError, TypeError, ValueError):
                    return {"error": "拖动坐标无效"}
                if not all(0 <= v <= 1 for v in pts):
                    return {"error": "拖动坐标必须在游戏窗口内（0–1）"}
                try:
                    self.backend.drag(*pts, seconds)
                except ValueError as e:
                    return {"error": str(e)}
                return {"ok": True}
            if cmd == "move_relative":
                dx, dy = int(msg.get("dx", 0)), int(msg.get("dy", 0))
                if abs(dx) > 2000 or abs(dy) > 2000:
                    return {"error": "移动幅度过大"}
                self.backend.move_relative(dx, dy)
                return {"ok": True}
            try:
                vk = vk_code(msg.get("key"))
            except ValueError as e:
                return {"error": str(e)}
            if cmd == "key_down":
                self.backend.key(vk, True)
                self.held.add(vk)
            elif cmd == "key_up":
                self.backend.key(vk, False)
                self.held.discard(vk)
            else:  # tap
                seconds = min(max(float(msg.get("seconds", .08)), 0), 5)
                self.backend.key(vk, True)
                self.held.add(vk)
        if cmd == "tap":
            time.sleep(seconds)
            with self.lock:
                self.backend.key(vk, False)
                self.held.discard(vk)
        return {"ok": True}

    def _release_all(self):
        for vk in list(self.held):
            try:
                self.backend.key(vk, False)
            except Exception:
                pass
        self.held.clear()

    def release_all(self):
        with self.lock:
            self._release_all()

    def watchdog_tick(self):
        """有键按着但超过 HOLD_TIMEOUT 没命令 → 全部松开；返回是否松开了。"""
        with self.lock:
            if self.held and self.clock() - self.last > HOLD_TIMEOUT:
                self._release_all()
                return True
        return False


def serve_connection(server: InputServer, conn):
    """一个连接：先 hello 鉴权，之后一行一个 JSON 命令。断开时松开所有键。"""
    conn.settimeout(.5)
    buf = b""
    authed = False
    try:
        while not server.quit.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            if len(buf) > 65536:
                break
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    conn.sendall(b'{"error": "bad json"}\n')
                    continue
                if not authed:
                    if msg.get("cmd") == "hello" and secrets.compare_digest(str(msg.get("token", "")), server.token):
                        authed = True
                        reply = {"ok": True, "session": _session_id(), "admin": _is_admin(), "version": VERSION}
                    else:
                        conn.sendall(b'{"error": "unauthorized"}\n')
                        return
                else:
                    reply = server.handle(msg)
                conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode())
    finally:
        server.release_all()
        try:
            conn.close()
        except OSError:
            pass


# ---------------- 子会话里的进程入口 ----------------

def _is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _session_id():
    try:
        import ctypes
        from ctypes import wintypes
        sid = wintypes.DWORD()
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        return int(sid.value)
    except Exception:
        return None


def _log(message):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"pid={os.getpid()} {message}\n")
    except OSError:
        pass


def _write_conn(info):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    tmp.replace(CONN_FILE)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    import ctypes
    if not _is_admin():
        if "--elevated" in argv:
            _log("提权后仍不是管理员，退出")
            return 1
        # 申请管理员身份重启自己（UAC）；本进程退出
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable,
                                                f'"{os.path.abspath(__file__)}" --elevated', str(ROOT), 0)
        _log(f"申请管理员重启 -> {r}")
        return 0 if r > 32 else 1
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        _log("已有助手在运行，退出")
        return 0
    sys.path.insert(0, str(ROOT))
    token = secrets.token_hex(16)
    server = InputServer(SendInputBackend(), token)
    sock = socket.create_server(("127.0.0.1", 0))
    sock.settimeout(.5)
    port = sock.getsockname()[1]
    _write_conn(dict(port=port, token=token, pid=os.getpid(), session=_session_id(), started=time.time()))
    _log(f"已启动 session={_session_id()} admin={_is_admin()} port={port}")

    def watchdog():
        while not server.quit.is_set():
            if server.watchdog_tick():
                _log("超时未收到命令，已松开所有键")
            time.sleep(.2)

    threading.Thread(target=watchdog, daemon=True).start()
    started = last_seen = time.monotonic()
    clients = 0
    lock = threading.Lock()

    def run_conn(conn):
        nonlocal clients, last_seen
        try:
            serve_connection(server, conn)
        finally:
            with lock:
                clients -= 1
                last_seen = time.monotonic()

    try:
        while not server.quit.is_set():
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                with lock:
                    idle = clients == 0 and time.monotonic() - last_seen > (
                        FIRST_CONNECT if last_seen == started else IDLE_EXIT)
                if idle:
                    _log("长时间没有连接，退出")
                    break
                continue
            if addr[0] != "127.0.0.1":
                conn.close()
                continue
            with lock:
                clients += 1
                last_seen = time.monotonic()
            threading.Thread(target=run_conn, args=(conn,), daemon=True).start()
    finally:
        server.release_all()
        try:
            CONN_FILE.unlink()
        except OSError:
            pass
        _log("已退出")
    return 0


# ---------------- 主桌面（ok 进程）里的客户端 ----------------

class ChildInputError(RuntimeError):
    pass


class ChildInputClient:
    START_HELP = ("子会话输入助手没能以管理员身份启动：请在 ok「子会话」页关掉「仅查看」，"
                  "在子会话画面里同意管理员权限提示后重试")

    def __init__(self, project_dir=ROOT, agent_factory=None, conn_file=CONN_FILE):
        self.project_dir = Path(project_dir)
        self.agent_factory = agent_factory
        self.conn_file = Path(conn_file)
        self.sock = None
        self.buf = b""
        self.lock = threading.Lock()

    def _connect(self, sleep=time.sleep):
        info = json.loads(self.conn_file.read_text(encoding="utf-8"))
        sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=3)
        sock.settimeout(8)
        self.sock, self.buf = sock, b""
        reply = self._roundtrip({"cmd": "hello", "token": info["token"]})
        if reply.get("ok") and reply.get("version") != VERSION:
            # 旧版助手（命令不全）：让它退出，交给调用方重新启动
            try:
                self._roundtrip({"cmd": "quit"})
            except (OSError, ValueError, ConnectionError):
                pass
            self.close()
            sleep(1.5)
            raise ConnectionError("旧版助手已退出")
        if not reply.get("ok") or not reply.get("admin"):
            self.close()
            raise ChildInputError(self.START_HELP)
        return reply

    def _roundtrip(self, msg):
        self.sock.sendall((json.dumps(msg) + "\n").encode())
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("助手断开")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def _launch(self):  # noqa: D401
        if self.agent_factory is None:
            from ok.child_session.client import AgentClient
            agent = AgentClient(str(self.project_dir))
        else:
            agent = self.agent_factory()
        pythonw = runtime_pythonw(self.project_dir)
        script = Path(__file__).resolve()
        agent.call("launch", path=str(pythonw), args=f'"{script}"', cwd=str(self.project_dir))

    def ensure(self, timeout=15.0, sleep=time.sleep):
        """连上助手；没在跑就通过 ok 子会话代理启动它。返回 ping 结果。"""
        with self.lock:
            if self.sock is not None:
                try:
                    return self._roundtrip({"cmd": "ping"})
                except (OSError, ValueError, ConnectionError):
                    self.close()
            try:
                return self._connect(sleep)
            except (OSError, ValueError, KeyError):
                pass
            self._launch()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                sleep(.5)
                try:
                    return self._connect(sleep)
                except (OSError, ValueError, KeyError):
                    continue
            raise ChildInputError(self.START_HELP)

    def call(self, cmd, **kwargs):
        with self.lock:
            for attempt in range(2):
                try:
                    if self.sock is None:
                        self._connect()
                    reply = self._roundtrip({"cmd": cmd, **kwargs})
                    break
                except (OSError, ValueError, KeyError, ConnectionError):
                    self.close()
                    if attempt:
                        raise ChildInputError("和子会话输入助手的连接断开了")
        if reply.get("error"):
            raise ChildInputError(reply["error"])
        return reply

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None


if __name__ == "__main__":
    sys.exit(main())
