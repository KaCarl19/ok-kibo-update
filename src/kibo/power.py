"""电脑这一头的三件事：先别睡、请游戏自己关掉、关机。约定见 docs/spec/chain.md「做完关机」。

全软件只有 shut_down() 会关机，tests/test_power.py 搜着全部源码。叫它的只有挂机单子（src/ui/chain_run.py），而且先倒数过 120 秒、他没点取消。
"""
from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import subprocess

logger = logging.getLogger(__name__)
NEVER = "KIBO_NEVER_SHUT_DOWN"          # 环境变量，有值就绝不关机。测试都开着
KEEP, SYSTEM = 0x80000000, 0x00000001   # Windows：一直这样，直到再说一次；系统别睡。屏幕没提，可以关
WM_CLOSE = 0x0010


# ---- 先别睡 ----
def _state(flags: int) -> None:
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


def stay_up(on: bool) -> None:
    """等着、做着的时候不让电脑自己睡，用完放开。只认叫它的这个线程（界面线程），跑图的线程自己另管一份（KiboRouteTask._awake）。
    拦得住的只有自动睡：他自己合盖子、点睡眠的拦不住。"""
    try:
        _state(KEEP | SYSTEM if on else KEEP)
    except Exception:
        logger.warning("没能告诉 Windows 先别睡", exc_info=True)


# ---- 关游戏 ----
def _back(manager) -> bool:
    return manager.uses_child_session() is True


def _window(manager) -> int:
    """游戏窗口，没开着是 0。"""
    window = getattr(manager, "hwnd_window", None)
    return int(getattr(window, "hwnd", 0) or 0) if getattr(window, "exists", False) else 0


def _ask_to_close(hwnd: int) -> None:
    ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, 0, 0)


def _there(hwnd: int) -> bool:
    return bool(ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)))


def _session():
    from ok.child_session import win_api
    return win_api.child_session_id()


def close_game(manager) -> None:
    """照平时退出的办法关游戏，不结束进程。在后台跑的，注销后台桌面，框架退出时做的就是这一下；用自己的桌面的，只向游戏窗口发一个「关闭」，和点右上角的 × 一样。"""
    if manager is None:
        return
    try:
        if _back(manager):
            manager.end_child_session()
            manager._child_session_ended = False               # 框架只肯注销一次。万一他这时候点了「别关机」、又开起来用，退出软件时还得再注销一回
        elif hwnd := _window(manager):
            _ask_to_close(hwnd)
    except Exception:
        logger.warning("请游戏关掉的时候出了错", exc_info=True)


def game_gone(manager) -> bool:
    """游戏退干净了没有。问不出来当退了：外面另有个时限，不为它一直等。"""
    if manager is None:
        return True
    try:
        if _back(manager):
            return _session() is None
        hwnd = int(getattr(getattr(manager, "hwnd_window", None), "hwnd", 0) or 0)
        return not hwnd or not _there(hwnd)
    except Exception:
        logger.warning("问不出游戏关没关", exc_info=True)
        return True


# ---- 关机 ----
def shut_down() -> str:
    """关机。成了是空串，不然是为什么。全软件唯一的出口。
    不带 /f；秒数只能是 0：大于 0 的，Windows 会当成带了 /f，强制关掉别的程序。有没存盘的文档时 Windows 自己会停下来问他。"""
    if os.environ.get(NEVER):
        logger.warning("%s 有值，不关机", NEVER)
        return f"{NEVER} 有值"
    command = [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "shutdown.exe"), "/s", "/t", "0"]
    logger.info("关机")
    try:
        done = subprocess.run(command, capture_output=True, timeout=20, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError) as error:
        logger.exception("没关成机")
        return str(error) or type(error).__name__
    if done.returncode:
        logger.error("没关成机，Windows 给的代码是 %s", done.returncode)
        return f"Windows 给的代码是 {done.returncode}"
    return ""
