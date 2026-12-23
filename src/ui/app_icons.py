"""软件自己在开始菜单、桌面上放的图标。约定见 docs/spec/ui-settings.md「图标」。

框架每次打开软件都重建一遍：用户删了又冒出来（GitHub #1）；从源码打开一次，正式版的图标就被改指到源码那边。install() 把那一步换成这里的：
从源码开的一概不碰；安装版头一次建一个，以后只管还在的那个，不在了就是用户不想要，把设置里的开关也关上；便携版只在用户打开开关时才建。
启动器（ok-kibo 启动器）自己也会往开始菜单里放，那是打包工具的事，这里管不着。
"""
from __future__ import annotations

import ctypes
from functools import cache
import logging
from pathlib import Path
import threading

from PySide6.QtCore import QStandardPaths

from ok.util.GlobalConfig import CREATE_DESKTOP_SHORTCUT as DESK, CREATE_START_MENU_SHORTCUT as MENU
from src.ui.layout_store import JsonFile

ROOT = Path(__file__).resolve().parents[2]
PATH = "configs/app_icons.json"                     # 建过哪几个：{"made": [设置项的名字]}
WHERE = {MENU: QStandardPaths.ApplicationsLocation, DESK: QStandardPaths.DesktopLocation}
logger = logging.getLogger("ok.kibo.app_icons")
_lock = threading.Lock()


def look(root: Path) -> str:
    """这一份是哪来的：setup 安装程序装的，portable 便携包，空的是从源码开的。"""
    app = root.parent                               # 打好的都在 某处/data/apps/ok-kibo/working 里，旁边有自带的 Python
    if root.name != "working" or app.parent.name != "apps" or not (app / "python").is_dir():
        return ""
    return "setup" if (app.parents[2] / f"{app.name}.exe").is_file() else "portable"        # 便携包最外面只有 ok-kibo.cmd


@cache
def kind() -> str:
    return look(ROOT)


def folder(key: str) -> Path:
    return Path(QStandardPaths.writableLocation(WHERE[key]))


def _admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _create(where: Path) -> list:
    import pyappify
    return pyappify.create_shortcut(directories=[str(where)])


def _say(paths: list) -> None:
    from ok.util.shortcut import notify_shortcuts_changed
    notify_shortcuts_changed(paths)


def _later(job, *args) -> None:
    threading.Thread(target=job, args=args, name="AppIcons", daemon=True).start()


def _note(add=(), drop=()) -> set:
    """记一笔建过哪几个，返回现在记着的。"""
    with _lock:
        file = JsonFile(PATH, 1)
        old = file.load().get("made")
        old = set(old) if isinstance(old, list) else set()
        made = (old | set(add)) - set(drop)
        if made != old:
            file.save({"made": sorted(made)})
        return made


def _build(keys: list) -> None:
    """建好才记，没建成的下次再试，不会当成用户删的。"""
    for key in keys:
        try:
            paths = _create(folder(key))
        except Exception as error:                  # 杀毒软件拦 PowerShell、桌面在断开的网盘上，都不该影响打开软件
            logger.warning("图标没建成：%s", error)
            continue
        _note(add=[key])
        if paths:
            _say(paths)


def at_start(config=None) -> None:
    """顶替框架的 create_app_shortcut，每次打开软件叫一次。config 是框架的「基本设置」。"""
    way = kind()
    if not way or config is None:
        return
    made, todo = _note(), []
    names = [f"{ROOT.parent.name}.lnk", f"{ROOT.parent.name} (Admin).lnk"]        # 用管理员身份开的，pyappify 起后面那个名字
    for key in WHERE:
        if config.get(key) is not True:
            _note(drop=[key])                       # 自己关的。以后再打开，还能建一次
            continue
        there = [name for name in names if (folder(key) / name).is_file()]
        if there:
            _note(add=[key])
            if way == "setup" and names[_admin()] in there:
                todo.append(key)                    # 软件换过地方的，让它跟过来；没变的 pyappify 不写
        elif way == "setup" and key not in made:
            todo.append(key)
        else:
            _note(drop=[key])
            config[key] = False
    if todo:
        _later(_build, todo)


def put(key: str) -> None:
    """用户在设置里打开了开关，当场就建。"""
    if kind():
        _later(_build, [key])


def install() -> None:
    from ok.ui.qt import MainWindow
    from ok.util import shortcut
    MainWindow.create_app_shortcut = shortcut.create_app_shortcut = at_start
