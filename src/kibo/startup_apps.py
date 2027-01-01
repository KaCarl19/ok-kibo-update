"""登录后台桌面的那一会儿，先别让 Windows 把用户别的自启软件也开一遍；怎么断都改得回来。约定见 docs/spec/start.md。

框架原来的做法（ok.child_session.host.StartupAppsLogonGuard）：把「不理会启动项」这两条策略写成 1，15 秒以后改回来。原来是什么只记在内存里，
软件这 15 秒里被结束、崩了，就永远是 1，用户电脑上别的自启软件从此都不开；下一次又把 1 当成「原来就是 1」，再也改不回来（1.2.9 以前都这样，玩家 12-30 报的）。

现在：先把原来是什么记进注册表，再另起一个小程序等着收拾，然后才写；软件没了由小程序改回来，小程序也没了（断电）由下一次打开软件改回来。
两条都只有管理员写得进（自己账号那一条也是）。写不进的那次就不拦；软件用普通身份打开、改不回来的，照实告诉用户，他点了「恢复」再请 Windows 问他。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
import uuid

if __name__ == "__main__":                  # 小程序直接开这个文件：补上软件的根目录
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

logger = logging.getLogger(__name__)
POLICY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
MINE, EVERYONE = BOTH = "DisableCurrentUserRun", "DisableLocalMachineRun"       # 自己账号的启动项、整台电脑的启动项
OURS, NOTE = r"Software\ok-kibo", "StartupAppsWere"         # 放注册表不放软件目录：装了两份、删了重装，都还找得到
HOLD_S = 15.                                # 和框架一样
LATE_S = HOLD_S + 10.                       # 小程序等这么久才动手：平时软件自己早改好了，它什么都不做
OTHER_S = 60.                               # 记了还没这么久的，可能是另一份软件正在登录，先不当成留下来的


class Registry:
    """只碰三个值：上面两条策略，和我们自己的一条记录。"""

    @staticmethod
    def _root(name):
        import winreg
        return winreg.HKEY_LOCAL_MACHINE if name == EVERYONE else winreg.HKEY_CURRENT_USER

    @staticmethod
    def _path(name):
        return OURS if name == NOTE else POLICY

    def get(self, name: str):
        import winreg
        try:
            with winreg.OpenKey(self._root(name), self._path(name)) as key:
                return winreg.QueryValueEx(key, name)[0]
        except FileNotFoundError:
            return None

    def can(self, name: str) -> bool:
        """写不写得进。只打开看看，不写。"""
        import winreg
        try:
            with winreg.CreateKeyEx(self._root(name), self._path(name), 0, winreg.KEY_SET_VALUE):
                return True
        except OSError:
            return False

    def put(self, name: str, value) -> None:
        import winreg
        with winreg.CreateKeyEx(self._root(name), self._path(name), 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ if isinstance(value, str) else winreg.REG_DWORD, value)
            if name == NOTE:
                winreg.FlushKey(key)        # 断电也要留得住：它没写进硬盘，策略却写进去了，就又改不回来

    def drop(self, name: str) -> None:
        import winreg
        try:
            with winreg.OpenKey(self._root(name), self._path(name), 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


_lock = threading.RLock()


def _off() -> bool:
    """测试里不碰真电脑的注册表，也不起小程序。"""
    from src.kibo.guardian import NEVER
    return bool(os.environ.get(NEVER))


def _note(reg) -> dict | None:
    """我们改过、还没改回来的那一笔：id、at（几时记的）、was（哪几条、原来是什么）。没有是 None。写坏了的当成两条都「原来没有」：那是 Windows 平常的样子。"""
    text = reg.get(NOTE)
    if text is None:
        return None
    try:
        row = json.loads(text)
        was = row["was"]
        if (isinstance(row["id"], str) and type(row["at"]) in (int, float) and isinstance(was, dict) and set(was) <= set(BOTH)
                and all(value is None or type(value) is int and 0 <= value < 2 ** 32 for value in was.values())):
            return row
    except (TypeError, ValueError, KeyError):
        pass
    return {"id": "", "at": 0, "was": dict.fromkeys(BOTH)}


def _put_back(reg, was: dict) -> None:
    """本来就对的不写：普通身份写不进，可是不用写。哪条写不进，把别的先做完再说。"""
    bad = None
    for name, value in was.items():
        try:
            if reg.get(name) == value:
                continue
            reg.drop(name) if value is None else reg.put(name, value)
        except OSError as error:
            bad = error
    if bad is not None:
        raise bad


def restore(only: str = "", reg=None) -> bool:
    """改回原来的样子。only：只收拾这一笔，后来又登录过一次的不归它管。返回现在是不是没有欠着的了；没改成的账还留着，leaked() 看得见。"""
    if reg is None and _off():
        return True
    reg = reg or Registry()
    try:
        with _lock:
            row = _note(reg)
            if row is None or only and row["id"] != only:
                return True
            _put_back(reg, row["was"])
            reg.drop(NOTE)                  # 改好了才销账：中间断了，下一次再来一遍，结果一样
            return True
    except OSError as error:
        logger.error("别的软件的开机自启没能改回来，要管理员身份：%s", error)
        return False


def _hire(token: str) -> None:
    """另起一个小程序，到时候看一眼。软件被结束、崩了，它还在。"""
    from src.kibo.guard_os import Os
    from src.kibo.guardian import ROOT, _quiet_python, environ
    if _off():
        raise OSError("测试里不起小程序")
    Os().start([_quiet_python(), "-B", "-P", str(Path(__file__).resolve()), token], str(ROOT), environ())


class Guard:
    """顶替框架的 StartupAppsLogonGuard，用法一样：建好就算开始，restore() 提前结束。"""

    def __init__(self, timeout: float = HOLD_S, reg=None, hire=_hire):
        self._reg, self._id, self._timer = reg or Registry(), "", None
        if reg is None and _off():
            return
        try:
            self._begin(hire)
        except OSError as error:            # 哪一步不行就不拦了：后台桌面里多开几个软件，好过把用户的自启弄丢
            logger.warning("这次登录没有拦着别的自启软件：%s", error)
            self.restore()
            return
        if self._id and timeout > 0:
            self._timer = threading.Timer(timeout, self.restore)
            self._timer.daemon = True
            self._timer.start()

    def _begin(self, hire) -> None:
        reg = self._reg
        with _lock:
            row = _note(reg)
            was = dict(row["was"]) if row is not None else {}       # 上一笔还没改回来的，接着记它原来的样子，不能把我们写的 1 当成原来
            for name in BOTH:
                if name not in was and (now := reg.get(name)) != 1:     # 本来就是 1 的不用我们管。是不是以前留下的，leaked() 去问
                    was[name] = now if type(now) is int else None
            mine = [name for name in was if reg.can(name)]
            if not mine:
                return                      # 普通身份，一条都写不进：不记账，也不起小程序
            token = uuid.uuid4().hex
            reg.put(NOTE, json.dumps({"id": token, "at": time.time(), "was": {name: was[name] for name in was if name in mine or row is not None}}))
            self._id = token
        hire(token)                         # 它起不来就不写
        for name in mine:
            reg.put(name, 1)
        if (now := _note(reg)) is None:     # 起小程序的那一会儿，另一份软件刚好打开，把账销了：没有账就不能留着 1
            self._id = ""
            _put_back(reg, {name: was[name] for name in mine})
        elif now["id"] != token:
            self._id = ""                   # 另一份软件也在登录，归它改回来

    def restore(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        token, self._id = self._id, ""
        if token:
            restore(token, self._reg)


def leaked(reg=None) -> tuple:
    """哪几条关着、又没人正拦着。多半是以前的版本留下的，也可能是这一版断在半路、普通身份改不回来的，还可能是他或者管电脑的人设的，所以要问。"""
    if reg is None and _off():
        return ()
    reg = reg or Registry()
    try:
        with _lock:
            row = _note(reg)
            busy = row["was"] if row is not None and abs(time.time() - row["at"]) < OTHER_S else ()
            return tuple(name for name in BOTH if name not in busy and reg.get(name) == 1)
    except OSError as error:
        logger.warning("看不了开机自启开没开着：%s", error)
        return ()


def _sid() -> str:
    """现在这个软件是谁开的。请 Windows 提权时他可能填了别的管理员账号，那时候的「当前用户」就不是他了，所以要指名道姓。"""
    import win32api
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 0x0008)        # 0x0008：只问，不改（TOKEN_QUERY）
    return win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])


def _as_admin(names) -> None:
    """请 Windows 问用户一声，用系统自带的 reg 删掉那几个值，只问一回。他点了「否」抛 OSError。成没成由叫的人再看一眼。"""
    import pywintypes
    import win32event
    from win32com.shell import shell, shellcon
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    where = {MINE: f"HKU\\{_sid()}\\{POLICY}", EVERYONE: f"HKLM\\{POLICY}"}
    todo = " & ".join(f'"{system / "reg.exe"}" delete "{where[name]}" /v {name} /f' for name in names)
    try:
        done = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb="runas", nShow=0,
                                    lpFile=str(system / "cmd.exe"), lpParameters=f'/d /s /c "{todo}"')
        try:
            win32event.WaitForSingleObject(done["hProcess"], 20_000)
        finally:
            done["hProcess"].Close()
    except pywintypes.error as error:
        raise OSError(str(error)) from None


def repair(reg=None, admin=_as_admin) -> bool:
    """用户点了「恢复」：把 leaked() 说的那几条删掉，回到 Windows 平常的样子。返回是不是都好了。会等他在 Windows 的框里点，别放在界面那条线上。"""
    reg = reg or Registry()
    todo = leaked(reg)
    asks = []
    for name in todo:
        try:
            reg.drop(name)
        except OSError:
            asks.append(name)
    try:
        if asks:
            admin(asks)
        if left := leaked(reg):
            logger.warning("开机自启没能恢复：%s", "、".join(left))
            return False
        logger.info("用户点了恢复，原来写着 1、现在删掉了：%s", "、".join(todo))      # 是管电脑的人设的，照这一行写得回去
        with _lock:
            reg.drop(NOTE)                  # 断在半路留下的那笔账也销掉。原来明写着 0 的不用写回去：没有这个值和 0 一样，都是照常开
        return True
    except OSError as error:
        logger.warning("开机自启没能恢复：%s", error)
        return False


def install() -> None:
    """顶替框架那一个。框架每次登录前现取 host.StartupAppsLogonGuard，换掉这个名字就行。"""
    from ok.child_session import host
    host.StartupAppsLogonGuard = Guard


if __name__ == "__main__":
    time.sleep(LATE_S)
    for _ in range(3):
        if restore(sys.argv[1]):
            break
        time.sleep(5.)
