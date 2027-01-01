"""后台桌面里开游戏以前，把游戏的「显示模式」换成全屏，游戏关了再还回去（主人 2026-12-26）。约定见 docs/spec/start.md。

平常开窗口玩的人，后台桌面里开出来也是个带边框的小窗口：画面不是 16:9，或者小得认不准。换成全屏，它自己跟着后台桌面的大小走。
游戏把这一样存在注册表里（Unity 自己的那几项），不分是哪个号，自己的桌面和后台桌面共用一份。它开着的时候改了没用，退出时还会写回去，
所以只在游戏没开着的时候改。屏幕不是 16:9 的人在自己的桌面上只能用窗口，所以一定要还。
只有软件自己去开游戏以前才改，外服软件不开，所以碰不着。台服和国服的开发商、产品名写得一样，存的是同一格；日服在 YostarJP\\AzurPromiliaJP。
"""
from __future__ import annotations

import atexit
import json
import logging
from pathlib import Path
import re
from threading import Lock
import time

from src.kibo.json_file import replace_json

logger = logging.getLogger("ok.kibo.game_screen")
KEY = r"Software\manjuu\AzurPromilia"
FILE = Path(__file__).resolve().parents[2] / "user_data" / "game_screen.json"          # 换以前是什么样：{注册表里的名字: 值}
MODE, NATIVE = "Screenmanager Fullscreen mode", "Screenmanager Resolution Use Native"        # 后面还跟着 _h 和一串数字
SIZES = tuple(f"Screenmanager Resolution {one}" for one in ("Width", "Height", "Window Width", "Window Height"))          # 不改，只记：在全屏里待过，游戏会写成桌面那么大
FULL, WINDOWS = 1, (2, 3)              # 1 是游戏里说的「全屏」，其实是无边框；3 是「窗口」，2 是拉满的窗口。0 是独占全屏，本来就是全屏，不动
ON = False                             # 真打开了软件才动注册表，跑测试的时候不碰
LEAVE_S = 8.                           # 退出软件时最多等这么久，等后台桌面里的游戏关完
_lock = Lock()


def arm():
    global ON
    ON = True
    atexit.register(_leave)


def _leave():
    """退出软件，后台桌面里的游戏也跟着关（2026-12-26 实机：软件先走，没人还）。窗口已经收起来了，等它关完，还了再走。"""
    until = time.monotonic() + LEAVE_S
    while FILE.exists() and not back() and time.monotonic() < until:
        time.sleep(.5)


def _change(how, what) -> bool:
    """打开注册表那一格，交给 how(winreg, key, {不带尾巴的名字: (全名, 值)})。游戏开着、没装过、改不了的都不动，返回假。"""
    if not ON:
        return False
    import winreg
    from src.kibo.game_launcher import game_open
    try:
        with _lock:
            if game_open():
                return False
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                return how(lambda name, value: winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value), _names(winreg, key))
    except FileNotFoundError:                   # 这台电脑还没开过国服的游戏，头一次开出来就是全屏
        return False
    except Exception:
        logger.warning(what, exc_info=True)
        return False


def _names(winreg, key):
    names = {}
    for i in range(winreg.QueryInfoKey(key)[1]):
        name, value, kind = winreg.EnumValue(key, i)
        if kind == winreg.REG_DWORD and (plain := re.sub(r"_h\d+$", "", name)) in (MODE, NATIVE, *SIZES):
            names[plain] = name, value
    return names


def mind() -> bool:
    """游戏开着的时候隔一阵看一眼，只读。显示模式每个号还各存一份：存着窗口的，一登录游戏自己又换回窗口去。那就不用还了，记着的作废：
    他后来在游戏里换成全屏的，关了照他的，不再改回窗口（2026-12-30 实机）。"""
    if not ON or not FILE.exists():
        return False
    import winreg
    try:
        with _lock, winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ) as key:
            if _names(winreg, key).get(MODE, ("", FULL))[1] not in WINDOWS:
                return False
            FILE.unlink(missing_ok=True)
        logger.info("游戏登录以后自己换回了窗口：这个号存的就是窗口")
        return True
    except Exception:
        logger.warning("没看成现在的显示模式，下回再看", exc_info=True)
        return False


def fill() -> bool:
    """现在是窗口的换成全屏，换了返回真。"""
    def how(write, names):
        if names.get(MODE, ("", FULL))[1] not in WINDOWS:
            return False
        FILE.parent.mkdir(parents=True, exist_ok=True)
        replace_json(FILE, dict(names.values()))          # 记不下来的就不换，免得还不回去
        if NATIVE in names:                 # 跟着桌面的大小走。先写这一样：写到一半断了，下回看到的还是窗口，会再来一遍
            write(names[NATIVE][0], 1)
        write(names[MODE][0], FULL)
        logger.info("后台桌面里开游戏以前，把显示模式从窗口换成了全屏，游戏关了再换回去")
        return True
    return _change(how, "没能把游戏换成全屏，照原来的开")


def back() -> bool:
    """游戏关了，换过的还给他。他自己在游戏里又动过显示模式的不动。"""
    if not ON or not FILE.exists():
        return False

    def how(write, names):
        kept = json.loads(FILE.read_text(encoding="utf-8"))
        ours = names.get(MODE, ("", None))[1] == FULL
        if ours:
            known = {name for name, _ in names.values()}
            for name, value in sorted(kept.items(), key=lambda row: row[0].startswith(MODE)):          # 显示模式最后写，断在半路的下回还会再还
                if name in known and type(value) is int:
                    write(name, value)
            logger.info("游戏关了，把显示模式换回他原来的窗口")
        FILE.unlink(missing_ok=True)
        return ours
    return _change(how, "没能把显示模式换回原来的，下回再试")
