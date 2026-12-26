"""游戏进了大世界，就把它的启动器关掉（主人 2026-12-26）。约定见 docs/spec/start.md。

启动器开着占两三百 MB 内存，还会挡住下一回：自己的桌面上开着它，后台桌面里就开不了第二个（game_launcher.on_own_desktop）。
好多游戏的启动器都叫 launcher.exe，所以要装在正开着的游戏旁边、文件上写的产品名也是这个游戏才关。同一个游戏只关一回：他后来自己又打开的，不再动。
关它不会带走游戏：游戏是分开开出来的，启动器只在旁边等它退出（2026-12-26 看过启动器的写法）。
"""
from __future__ import annotations

from contextlib import suppress
import logging
from pathlib import Path
from threading import Lock, Thread
import time

logger = logging.getLogger("ok.kibo.launcher_off")
NAMES = "星原", "azurpromilia"          # 产品名里有这几个字的才是。国服写的是「蓝色星原：旅谣」
EVERY_S = 30.                           # 定位每一拍都会来说一声，隔这么久才真去看一眼
ON = False                              # 真打开了软件才关，跑测试的时候不碰这台电脑上开着的
BUSY_S, BUSY_B = 3., 3 << 20            # 这几秒里写了这么多，就是在下载、在装，先不关
_lock = Lock()
_next, _done = 0., None                 # 下回什么时候看；给哪个游戏关过了


def arm():
    global ON
    ON = True


def in_world():
    """看清人在大世界里了就叫，哪个线程都行，多叫没关系。马上回来，关在别的线程里做。"""
    global _next
    if not ON or time.monotonic() < _next:
        return
    _next = time.monotonic() + EVERY_S
    try:
        Thread(target=_once, name="kibo-launcher-off", daemon=True).start()
    except RuntimeError:                    # 软件正在退。叫它的地方拿着定位的锁，不能抛
        pass


def lend_hand():
    """后台桌面里的助手被叫来帮忙：它是管理员身份，关得掉。马上回来，不挡着它按键。"""
    Thread(target=_once, args=(None,), name="kibo-launcher-off", daemon=True).start()


def _ask():
    """后台桌面里的启动器是管理员身份开的，软件不是，Windows 不让关（2026-12-26 实机）：请那边的助手关。返回请到没有；没有助手可请是 None。"""
    from src.kibo.camera_agent import launcher_off
    return launcher_off()


def _once(ask=_ask):
    if _lock.acquire(blocking=False):
        try:
            shut(ask)
        except Exception:
            logger.warning("没能关掉启动器，不耽误别的", exc_info=True)
        finally:
            _lock.release()


def _is_ours(path):
    """这个 launcher.exe 是不是这个游戏的：看文件上写的产品名。"""
    import win32api
    try:
        for language, page in win32api.GetFileVersionInfo(path, r"\VarFileInfo\Translation"):
            name = win32api.GetFileVersionInfo(path, rf"\StringFileInfo\{language:04X}{page:04X}\ProductName") or ""
            if any(one in name.lower() for one in NAMES):
                return True
    except (win32api.error, TypeError):
        pass
    return False


def _beside(path, game):
    """启动器是不是装在这个游戏旁边的，规矩和 game_launcher.launcher_path 一样。另一个服的产品名里也有「星原」，它可能正在更新。"""
    near, roots = Path(path).parent, (Path(game).parent, Path(game).parent.parent)
    return near in roots or near.parent in roots


def _busy(ones):
    """在下载、在装。边玩边下大版本的，等它下完再关。"""
    wrote = lambda: sum(one.io_counters().write_bytes for one in ones)
    before = wrote()
    time.sleep(BUSY_S)
    return wrote() - before > BUSY_B


def shut(ask=None):
    """返回关了几个。游戏没开着的不关：可能正在更新。ask() 是身份不够的时候去请谁帮忙，见 _ask。"""
    global _done
    import psutil
    from src.kibo.game_launcher import LAUNCHER_NAME, game_exe
    # info 是全软件共用的，别的线程再扫一遍就变了：列的时候就取出来
    rows = [(one, (one.info["name"] or "").lower(), one.info["create_time"]) for one in psutil.process_iter(["name", "create_time"])]
    run, began = next(((one, at) for one, name, at in rows if game_exe(name)), (None, 0.))
    if run is None or (run.pid, began) == _done:
        return 0
    ours, gone = [], 0
    try:
        home = run.exe()
        for one, name, _at in rows:
            if name == LAUNCHER_NAME:
                with suppress(psutil.Error):
                    path = one.exe()
                    if _beside(path, home) and _is_ours(path):
                        ours.append(one)
        if ours and _busy(ours):
            return 0                            # 过一会儿再看
    except psutil.Error as error:               # 看不到游戏装在哪、启动器自己刚退：这回不关
        logger.info("没看清启动器，先不关：%s", type(error).__name__)
        return 0
    _done, denied = (run.pid, began), False
    for one in ours:
        try:
            one.terminate()
            gone += 1
        except psutil.NoSuchProcess:            # 主的那个一关，剩下几个自己就跟着退了
            pass
        except psutil.Error:                    # 它是管理员身份、软件不是
            denied = True
    if denied:
        asked = ask() if ask else None
        logger.info("启动器要管理员身份才关得掉，%s", {True: "请后台桌面的助手关了", False: "这会儿没请到助手，等下再请"}.get(asked, "留着不管"))
        if asked is False:
            _done = None
    if gone:
        logger.info("人已经在大世界里，把游戏的启动器关掉了")
    return gone
