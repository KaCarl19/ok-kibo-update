"""挂机的时候隔一阵写一行：软件、游戏各占多少内存，硬盘还剩多少，网络延迟多少。早上看日志，就知道夜里是不是越占越多、硬盘是不是满了。

游戏的内存从 Windows 的进程名单里抄（和任务管理器看的是同一份），不打开游戏的进程。延迟是跑图时从游戏左下角读过的那个数，这里不另外去测。
"""
from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import shutil
import time

from src.kibo.game_locale import game_exe

logger = logging.getLogger(__name__)
LIST, TOO_SHORT = 5, 0xC0000004         # SystemProcessInformation；地方不够
# 名单里一条的样子（64 位）：下一条隔多远、名字多长、名字在哪、进程号、实际占着多少
NEXT, LENGTH, NAME, PID, USED = 0, 56, 64, 80, 144
OLD_S = 600.                            # 这么久以前读的延迟不算知道


def memory(pid: int | None = None) -> tuple:
    """(软件占多少字节, 游戏占多少字节)。游戏没开着是 0，问不出来的都是 None。"""
    pid = os.getpid() if pid is None else pid
    try:
        ask, size, need = ctypes.WinDLL("ntdll").NtQuerySystemInformation, 1 << 20, ctypes.c_ulong()
        for _ in range(6):
            rows = ctypes.create_string_buffer(size)
            if (said := ask(LIST, rows, size, ctypes.byref(need)) & 0xFFFFFFFF) != TOO_SHORT:
                break
            size = max(size * 2, need.value + (1 << 16))
        if said:
            return None, None
        data, at, mine, game, start = rows.raw, 0, None, 0, ctypes.addressof(rows)
        number = lambda where, size=8: int.from_bytes(data[at + where:at + where + size], "little")
        while True:
            used = number(USED)
            if number(PID) == pid:
                mine = used
            if (length := number(LENGTH, 2)) and (where := number(NAME) - start) >= 0 and game_exe(data[where:where + length].decode("utf-16-le", "replace")):
                game += used
            if not (step := number(NEXT, 4)):
                return mine, game
            at += step
    except (OSError, AttributeError, ValueError, IndexError):
        return None, None


def latency(clock=time.monotonic) -> str:
    """跑图时最近读到的延迟，「43ms」。没读过、太久以前的是空的。"""
    from ok import og
    executor = getattr(og, "executor", None)
    task = executor.get_task_by_class_name("KiboRouteTask") if executor is not None else None
    last = getattr(task, "__dict__", {}).get("_lag_last")
    return str(last[0]) if last and clock() - last[1] < OLD_S else ""


def line(root=Path(__file__).resolve().parents[2]) -> str:
    mine, game = memory()
    size = lambda n: "不知道" if n is None else f"{n / 2 ** 20:.0f} MB"
    try:
        free = f"{shutil.disk_usage(root).free / 2 ** 30:.1f} GB"
    except OSError:
        free = "不知道"
    lag = latency()
    return f"挂机中：软件内存 {size(mine)}，游戏内存 {'没开着' if game == 0 else size(game)}，硬盘还剩 {free}" + (f"，网络延迟 {lag}" if lag else "")


def note() -> None:
    """后台线程里叫。写不出来也不能碍着挂机。"""
    try:
        logger.info(line())
    except Exception:
        logger.warning("内存、硬盘没看成", exc_info=True)
