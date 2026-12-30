"""从「ok-kibo」图标打开的，也查得到新版。约定见 docs/release.md「安装版怎么查新版」。

安装版查新版、换新版都是请启动器做。启动器是几版，pyappify 只从启动器开软件时给的环境变量里拿；图标直接开软件，没有人给，
它找得到启动器，却说「不支持的版本 None」，一次都没查成过。这里去看启动器那个 exe 自己写的版本号。
"""
from __future__ import annotations

import logging
import os

import psutil
from win32api import GetFileVersionInfo

logger = logging.getLogger(__name__)
# 从图标打开的，点了「更新」直接请启动器换。2026-12-25 05:49 另装一份真试过：软件关掉，50 秒换好，停在启动器上，不会自己重开软件，所以先说清楚。
# 关掉（False）就只告诉他怎么换。
SWITCH = True
by_icon = False                         # 这回是不是从图标打开的


def by_launcher() -> bool:
    """从图标打开的，又要请启动器换：换的时候软件会先没了，停在启动器上。填了 Mirror酱 CDK 的在软件里自己换（mirror_git）。"""
    from src.kibo import mirror
    return by_icon and not mirror.in_app()


def reopen_first() -> bool:
    """这一份换不了自己，要先退出，再从启动器打开。"""
    return by_launcher() and _stuck()


def _stuck() -> bool:
    return by_icon and (not SWITCH or _launcher_open())


def words() -> str:
    """有新版可以换的时候说哪一句（texts.py 里的编号）。"""
    return "alert.update_icon" if reopen_first() else "alert.update_switch" if by_launcher() else "alert.update_line"


def _launcher_open() -> bool:
    """启动器自己开着的时候不请它换：2026-12-10 05:33 就是这样，结束了软件又说「还在运行」，没换成，哪里都没说。看不出来的当开着。"""
    try:
        import pyappify
        mine = os.path.normcase(os.path.abspath(pyappify.pyappify_executable))
        name = os.path.basename(mine)
        return any(os.path.normcase(p.info["exe"] or mine) == mine
                   for p in psutil.process_iter(["name", "exe", "ppid"])
                   if (p.info["name"] or "").lower() == name and p.info.get("ppid") != os.getpid())          # 查新版时自己刚起的那个，回了话还没退：不算他开着
    except Exception as error:
        logger.warning("看不出启动器开没开着：%s", type(error).__name__)
        return True


def _guarded(usual):
    """旧界面「关于」页上的「更新」不经过外壳，直接叫 pyappify。从 Mirror酱 没换成、回头来请启动器的也走这里。"""
    def update_to_version(version, **more):
        if _stuck():
            from src.ui.texts import t
            raise RuntimeError(t("alert.update_icon", ver=version))
        return usual(version, **more)
    return update_to_version


def fill() -> None:
    """打开软件时叫一次，要赶在窗口起来查更新以前。只读那个文件，不起它。"""
    global by_icon
    try:
        import pyappify
        from pyappify.versions import is_supported_pyappify_version
        exe = pyappify.pyappify_executable
        if not exe or pyappify.pyappify_version:        # 便携版没有启动器；从启动器打开的，它自己说过了
            return
        info = GetFileVersionInfo(exe, "\\")
        high, low = info["FileVersionMS"], info["FileVersionLS"]
        version = f"{high >> 16}.{high & 0xFFFF}.{low >> 16}"
        if not is_supported_pyappify_version(version):  # 太老的启动器不会替软件查，填上也是白问
            logger.warning("启动器是 %s 版，不会替软件查新版", version)
            return
        pyappify.update_to_version, by_icon = _guarded(pyappify.update_to_version), True
        pyappify.pyappify_version = version             # pyappify_upgradeable 不动：那是让软件去换启动器自己，没试过
    except Exception as error:
        logger.warning("看不出启动器是几版：%s", type(error).__name__)
