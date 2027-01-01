"""游戏切人扫一次能扫多远：以人为中心的球，多少米。别处一律来问这里，不许再写死。约定见 docs/spec/scan-range.md。

不带别的依赖，哪里都能用。玩家改过的存在 configs/kibo_scan.json，只有界面线程能写。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from pathlib import Path
import threading

from apmap.bsm.fsutil import replace as replace_file

GAME_M = 100            # 现在这版游戏的数；2026-12-22 用实机画面核过。游戏改了先改这里，下面那一版也跟着改
GAME_FOR = {"zh-CN": 35614636}          # 上面那个数是在哪个服的哪一版上查的（game_version.last_seen 给的号，地图没动的小更新都算这一版）。外服没查过
LOW_M, HIGH_M = 100, 1000
PATH, SCHEMA = Path("configs") / "kibo_scan.json", 1
logger = logging.getLogger(__name__)
_lock, _mine, _read, _follow = threading.RLock(), None, False, None
_sure, _steady, _next = None, 0, None           # 准数；有几趟正在跑；跑着的时候来的新数，停下来再换


def fits(metres) -> bool:
    """这个数能不能用。"""
    return type(metres) is int and LOW_M <= metres <= HIGH_M


def _load():
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        if data["schema"] == SCHEMA and fits(data["metres"]):
            return data["metres"]
        logger.warning("扫描范围那份设置看不懂，按 %d 米算", GAME_M)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("扫描范围那份设置读不出来，按 %d 米算", GAME_M)
    return None


def chosen() -> int | None:
    """他自己改成了几米，没改过、改过又还原了是 None。"""
    global _mine, _read
    with _lock:
        if not _read:
            _mine, _read = _load(), True
        return _mine


def game() -> int:
    """游戏现在扫多远：自动认出来的（scan_auto），没有就是写这一版软件时的数。"""
    return _follow or GAME_M


def sure() -> int:
    """查过的准数，没有就是写这一版软件时的数。自己跑图看出来的不算：大家的统计传上去就收不回来，要照准数的才传。"""
    return _sure or GAME_M


def follow(metres: int | None, sure: int | None = None, now: bool = False) -> None:
    """scan_auto 算好给的。哪条线程都能叫。None 是没有比 GAME_M 更新的消息。他自己填过数的，以他的为准。正在跑图的，停下来再换。"""
    global _follow, _sure, _next
    if now:                                         # 刚开跑、段数还没数：这会儿才知道玩的是哪个服、哪一版
        with _lock:
            _next = None
    if any(one is not None and not fits(one) for one in (metres, sure)):
        raise ValueError(f"扫描范围要在 {LOW_M} 到 {HIGH_M} 米之间")
    with _lock:
        if _steady and not now:
            _next = metres, sure
        else:
            _follow, _sure = metres, sure


@contextmanager
def steady():
    """跑一趟的时候包在这里面：段数、账本开跑时都照这个数定好了，半路上网上来了新数，也等停下来再换。"""
    global _steady, _next, _follow, _sure
    with _lock:
        _steady += 1
    try:
        yield
    finally:
        with _lock:
            _steady -= 1
            if not _steady and _next is not None:
                (_follow, _sure), _next = _next, None


def metres() -> float:
    """现在按多少米算。"""
    return float(chosen() or game())


def choose(metres: int | None) -> bool:
    """只许界面线程叫。None 是跟着游戏走。返回存下来没有；没存下来的这一次照样算数。"""
    global _mine, _read
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("扫描范围只能在界面上改")
    if metres is not None and not fits(metres):
        raise ValueError(f"扫描范围要在 {LOW_M} 到 {HIGH_M} 米之间")
    with _lock:
        _mine, _read = metres, True
        try:
            if metres is None:
                PATH.unlink(missing_ok=True)
                return True
            PATH.parent.mkdir(parents=True, exist_ok=True)
            draft = PATH.with_suffix(".tmp")
            draft.write_text(json.dumps({"schema": SCHEMA, "metres": metres}), encoding="utf-8")
            replace_file(draft, PATH)
            return True
        except OSError:
            logger.warning("扫描范围没存下来，重开软件以后要再改一次", exc_info=True)
            return False


@contextmanager
def pretend(metres: float):
    """当成这么多米。离线排路线、测试用，不写文件。"""
    global _mine, _read
    with _lock:
        before, (_mine, _read) = (_mine, _read), (metres, True)
    try:
        yield
    finally:
        with _lock:
            _mine, _read = before
