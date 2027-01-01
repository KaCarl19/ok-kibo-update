"""电脑重启、登录以后把软件打开，接着做没做完的单子。默认关，他勾了才有。约定见 docs/spec/unattended.md。

登记成「这个用户登录时」的计划任务，不要管理员；电脑不让登记的才退回启动项（HKCU\\…\\Run）。以前只用启动项，1-1 实机：登录 13 分钟 Windows 都没轮到我们，计划任务当场就开。
只有单子没做完的时候才在，做完、不做了就删掉。两边都只有一条，叫 NAME，别人的一个都不碰。
登录时 Windows 开的是这个文件（go），先看该不该接着做，该才打开软件：后台桌面登录的也是他这个用户，那边也会开一遍，在那边什么都不做。
停在锁屏、没人输密码的，做不到。这样打开的软件没有管理员身份。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from xml.sax.saxutils import escape, unescape

if __name__ == "__main__":              # Windows 直接开这个文件：把软件的根目录补上，不然找不到 src、apmap
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.kibo import chain_save, guardian

logger = logging.getLogger(__name__)
NAME = "ok-kibo-resume"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"        # 他在任务管理器「启动应用」里关掉的，记在这里
LONGEST = 260                           # 微软写的：启动项的命令最长这么多个字
OLD_S = 12 * 3600.                      # 断掉这么久的不接了
AGAIN_S = 60.                           # 重开得太多的，隔这么久再看一次许不许
SETTLE_S = 40.                          # 刚登录，网络、显卡驱动还没好，等一等


class Registry:
    """当前用户的注册表，只碰 NAME 这一条。"""

    def get(self, path: str):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                return winreg.QueryValueEx(key, NAME)[0]
        except FileNotFoundError:
            return None

    def put(self, text: str) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, text)

    def drop(self) -> None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, NAME)
        except FileNotFoundError:
            pass


class Tasks:
    """计划任务，只碰 NAME 这一个，用普通身份跑。"""
    _ADD_OR_CHANGE, _BY_LOGON = 6, 3            # 没有就建、有就改；用他登录着的身份，不存密码

    @staticmethod
    def _folder():
        from src.kibo.child_logon import _scheduler
        return _scheduler().GetFolder("\\")

    def get(self) -> tuple[str, bool] | None:
        """(写着什么, 开着没有)。没有是 None。"""
        import pythoncom
        try:
            task = self._folder().GetTask(NAME)
            return task.Xml, bool(task.Enabled)
        except pythoncom.com_error as error:
            if _missing(error):
                return None
            raise OSError(str(error)) from None

    def who(self) -> tuple[str, bool]:
        """(坐在电脑前登录着的是谁，软件是不是也用他的身份开的)。用别的管理员账号开的软件，两个不是一个人：登录的是前一个。"""
        import win32api
        import win32security
        from src.kibo.child_logon import _owner
        sid = lambda name: win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, name)[0])
        try:
            us = sid(win32api.GetUserNameEx(2))                 # 电脑名\用户名
            here = _owner(guardian.Os()._own())
            if not here:
                raise OSError("Windows 没说坐在电脑前的是谁")
            return sid(here), sid(here) == us
        except win32api.error as error:
            raise OSError(str(error)) from None

    def put(self, command: str, words: str, who: str) -> None:
        import pythoncom
        try:
            self._folder().RegisterTask(NAME, _task(who, command, words), self._ADD_OR_CHANGE, None, None, self._BY_LOGON, f"D:(A;;FA;;;BA)(A;;FA;;;SY)(A;;FA;;;{who})")      # 用管理员登记的，以后没有管理员也删得掉
        except pythoncom.com_error as error:
            raise OSError(str(error)) from None

    def drop(self) -> None:
        import pythoncom
        try:
            self._folder().DeleteTask(NAME, 0)
        except pythoncom.com_error as error:
            if not _missing(error):
                raise OSError(str(error)) from None


def _missing(error) -> bool:
    return -2147024894 in (error.hresult, error.excepinfo[5] if error.excepinfo else None)


def _task(who: str, command: str, words: str) -> str:
    """电池上也开、不限时、不排在别的程序后面（不写的话 Windows 给低一档，软件是它开的，会跟着低）。"""
    return f'''<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
<RegistrationInfo><Description>ok-kibo：挂机单子没做完时，登录以后接着做</Description></RegistrationInfo>
<Triggers><LogonTrigger><UserId>{escape(who)}</UserId></LogonTrigger></Triggers>
<Principals><Principal id="Author"><UserId>{escape(who)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
<Settings><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Priority>5</Priority></Settings>
<Actions Context="Author"><Exec><Command>{escape(command)}</Command><Arguments>{escape(words)}</Arguments></Exec></Actions></Task>'''


def _script(root: Path) -> str:
    return str(root / "src" / "kibo" / "boot_start.py")


def _argv(root: Path) -> list[str]:
    """-P：别把 src/kibo 当成找模块的地方。"""
    return [guardian._quiet_python(), "-B", "-P", _script(root)]


def command(root: Path = guardian.ROOT) -> str:
    """启动项写什么。路径里有空格、中文的都加引号。"""
    return subprocess.list2cmdline(_argv(root))


def _off() -> bool:
    return bool(os.environ.get(guardian.NEVER))


def ours(text, root: Path = guardian.ROOT) -> bool:
    """是不是这一份软件登记的。电脑上装着两份的，只动自己的。"""
    return isinstance(text, str) and os.path.normcase(_script(root)) in os.path.normcase(unescape(text))


def blocked(reg=None, tasks=None, root: Path = guardian.ROOT) -> bool:
    """他在 Windows 里把这一条关掉了：登记了也不会开。"""
    try:
        if (found := (tasks or Tasks()).get()) is not None:
            return not found[1]
    except OSError:
        pass
    return _marked_off(reg or Registry())


def _marked_off(reg) -> bool:
    try:
        mark = reg.get(APPROVED)
    except OSError:
        return False
    return isinstance(mark, bytes) and bool(mark) and mark[0] & 1 == 1


def arm(root: Path = guardian.ROOT, reg=None, tasks=None) -> str:
    """登记，单子开始时叫（guardian.begin 的 boot=True 会叫）。空的是登记好了；off 测试里关着，long 路径太长，denied Windows 不让写，blocked 他在 Windows 里关掉了。"""
    if _off():
        return "off"
    reg, tasks, same = reg or Registry(), tasks or Tasks(), None
    if _marked_off(reg):                                        # 他在「启动应用」里关掉过：换成计划任务也不替他打开
        return "blocked"
    try:
        (python, *words), (who, same) = _argv(root), tasks.who()
        if (found := tasks.get()) is not None and not found[1]:
            return "blocked"
        words = subprocess.list2cmdline(words)
        if found is None or not ours(found[0], root) or any(f">{escape(text)}<" not in found[0] for text in (python, words, who)):
            tasks.put(python, words, who)
    except Exception as error:                                  # 这是顺带的一件事：不管哪里不对，单子都要照样开始
        logger.warning("没登记成登录时的计划任务：%r", error)
        return _arm_run(root, reg) if same is True else "denied"        # 软件是用别的账号开的、说不准是谁的，启动项会写到那个账号名下，等于没登记
    try:
        if ours(reg.get(RUN), root):                            # 以前登记的那种，留着会开两遍
            reg.drop()
    except OSError:
        pass
    return ""


def _arm_run(root: Path, reg) -> str:
    text = command(root)
    if len(text) > LONGEST:
        logger.warning("路径太长，登记不了开机接着做")
        return "long"
    try:
        if reg.get(RUN) != text:
            reg.put(text)
    except OSError as error:
        logger.warning("没登记成开机接着做：%s", error)
        return "denied"
    return ""


def disarm(root: Path = guardian.ROOT, reg=None, tasks=None) -> bool:
    """两边的都删掉。没有的、是另一份软件登记的、他在 Windows 里关掉的，不动。返回还有没有会开的：没有了是真。"""
    if _off():
        return True
    reg, tasks, gone = reg or Registry(), tasks or Tasks(), True
    try:
        if (found := tasks.get()) is not None and found[1] and ours(found[0], root):           # 他关掉的留着：反正不会开，删了下回就不记得他关过
            tasks.drop()
    except OSError as error:
        logger.warning("登录时的计划任务没删掉：%s", error)
        gone = False
    try:
        if ours(reg.get(RUN), root):
            reg.drop()
    except OSError as error:
        logger.warning("开机接着做那一条没删掉：%s", error)
        gone = False
    return gone


def go(folder: Path | None = None, root: Path = guardian.ROOT, system=None, reg=None, wall=time.time, sleep=time.sleep, tasks=None) -> str:
    """登录以后 Windows 叫的。空的是打开了软件；别的是为什么没开。不该再接的，顺手把自己删掉。"""
    if _off():
        return "off"
    folder, system = chain_save.FOLDER if folder is None else folder, system or guardian.Os()
    if system.in_child():
        return "child"
    guardian.jot(folder, "登录了，Windows 开到了我们，看看要不要接着做", wall())
    try:
        why = _go(folder, root, system, reg, wall, sleep, tasks)
    except Exception as error:                                  # 没有窗口，不写下来就没有人知道
        guardian.jot(folder, f"开机接着做出了错：{error!r}", wall())
        raise
    guardian.jot(folder, f"不打开：{why}" if why else "打开软件，接着做", wall())
    return why


def _go(folder: Path, root: Path, system, reg, wall, sleep, tasks) -> str:
    def no() -> str:
        """不接着做：为什么。"""
        beat, saved = guardian._load(folder / guardian.BEAT), chain_save.load(folder=folder)
        if saved.why:
            return saved.why
        if beat.get("boot") is not True or not beat.get("id") or beat["id"] != saved.state["id"]:          # 这一张单子他没许：上一张登记的那条没删掉（Windows 不让）的，新单子存了盘、还没来得及记许没许就断了的，都不许开
            return "notasked"
        if (said := beat.get("state")) in guardian.FINAL and said != guardian.SHUTDOWN:         # 他自己退的、按了停止的
            return said
        until = saved.state["deadline"]
        if not 0 <= wall() - saved.at < OLD_S or until is not None and wall() >= until:
            return "late"
        return guardian.room(saved.state["id"], folder, wall())

    if _marked_off(reg or Registry()):                          # 登记的时候可能是用别的账号开的软件，看不到他自己在「启动应用」里关过没有：这里是他本人登录着，再看一遍
        return "blocked"

    def opened() -> bool:
        lock = guardian._load(folder / guardian.BEAT).get("mutex")
        return system.open_app(guardian.lock_name(str(root))) or type(lock) is str and system.open_app(lock)
    if not (why := no()):
        sleep(SETTLE_S)
        why = no()                                              # 等的这一会儿，他可能自己打开了、点了停止
    if why == "soon":                                           # 最近重开得太多（连着蓝屏）：等到许了再开，等的时候没有别人拦着电脑睡
        system.stay_up(True)
        try:
            while why == "soon" and not opened():
                sleep(AGAIN_S)
                why = no()
        finally:
            system.stay_up(False)
    if opened():
        return "open"
    if why:
        disarm(root, reg, tasks)
        return why
    if guardian.update_going(root, wall()):
        return guardian.UPDATING
    if not guardian.add_start(folder, chain_save.load(folder=folder).state["id"], "boot", wall()):
        return "ledger"
    system.start(guardian.command(root), str(root), environ())
    return ""


def environ() -> dict:
    """登录时开的，环境是用户自己的。照图标那样收拾一下：别的 Python 的设置、排在前面的别的程序的 DLL，都会让软件打不开。"""
    kept = {name: value for name, value in guardian.environ().items() if not name.upper().startswith("PYTHON")}
    base = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    path = os.pathsep.join(map(str, (base / "system32", base, base / "System32" / "Wbem", base / "System32" / "WindowsPowerShell" / "v1.0", base / "System32" / "OpenSSH")))
    return {**{name: value for name, value in kept.items() if name.upper() != "PATH"}, "PATH": path, "PYTHONNOUSERSITE": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}


if __name__ == "__main__":
    go()
