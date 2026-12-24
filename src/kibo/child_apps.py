"""子会话进程分组和关闭列表合并。"""
from dataclasses import dataclass
import time


PROTECTED = frozenset("""
csrss.exe winlogon.exe dwm.exe fontdrvhost.exe svchost.exe sihost.exe explorer.exe
taskhostw.exe rdpclip.exe ctfmon.exe runtimebroker.exe startmenuexperiencehost.exe
searchhost.exe shellexperiencehost.exe shellhost.exe textinputhost.exe dllhost.exe
conhost.exe smartscreen.exe securityhealthsystray.exe defendersessionhelper.exe
userinit.exe logonui.exe audiodg.exe wudfhost.exe applicationframehost.exe
systemsettings.exe pythonw.exe smss.exe services.exe lsass.exe wininit.exe
""".split())
GENERIC = frozenset("""
powershell.exe pwsh.exe cmd.exe python.exe pythonw.exe wscript.exe cscript.exe
node.exe java.exe javaw.exe
""".split())


refused = ""            # 上一次想打开那个功能、没开成的缘故，写法和 allow_desktop 的返回值一样。界面上一直写着，不是弹一句就没了
opened_at = None        # 我们真的把那个功能从关打开的那一刻（从 1970 年起的秒数）。ui_state 存着它，软件重开也还在


def allow_desktop():
    """让 Windows 准许开后台桌面（它自己管这叫「子会话」）。新电脑上默认是关的：不先打开，点了开始要白等两分钟，最后只说连不上。
    本来就开着的什么都不动。返回 ""：开着了；"admin"：要用管理员身份打开软件才开得了；"no"：这台电脑开不了。"""
    global refused
    refused = _allow()
    return refused


def _allow():
    from ok.child_session import win_api
    try:
        if win_api.is_enabled():
            return ""
        if not win_api.is_elevated():
            return "admin"
        if not (win_api.enable(True) and win_api.is_enabled()):
            return "no"
    except (AttributeError, OSError):       # 这个版本的 Windows 里没有这几个入口
        return "no"
    global opened_at
    opened_at = time.time()
    return ""


_USER_NAME = 5           # WTSUserName


def has_user(session):
    """Windows 说这块桌面里有没有人登录着：停在输密码那一步的没有名字。只看有没有，名字不拿、不记。问不到是 None。"""
    if session is None:
        return None
    try:
        from ok.child_session import win_api
        raw = win_api._session_info(session, _USER_NAME)
    except (ImportError, AttributeError, OSError):
        return None
    return None if raw is None else bool(raw.decode("utf-16-le", "replace").strip("\0"))


def signed_in(user, told):
    """人登录进去没有。user 是 has_user 答的；told：画面控件报过登录完成。先信 Windows：控件有时候不报。对不上、都不知道的是 None，不猜。"""
    if user:
        return True
    if user is None:
        return True if told else None
    return None if told else False


def _started():
    """电脑这次是几时开的机。"""
    import ctypes
    ticks = ctypes.windll.kernel32.GetTickCount64
    ticks.restype = ctypes.c_ulonglong
    return time.time() - ticks() / 1000


def just_opened():
    """那个功能是这次开机以后才打开的。微软写着：打开以前就登录着的 Windows，头一次连会问密码；重启一次，多半就不问了。"""
    return opened_at is not None and _started() < opened_at <= time.time()


def is_game(name):
    name = name.lower()
    return name.startswith("azurpromilia") and name.endswith(".exe")


def is_protected(name):
    return name.lower() in PROTECTED or is_game(name)


def is_generic(name):
    return name.lower() in GENERIC and not is_protected(name)


@dataclass(frozen=True)
class ProcessRow:
    session: int
    name: str
    path: str = ""
    argv: tuple = ()


def child_sessions(rows, current):
    """代理标记优先；多个候选时由界面提示，避免猜测。"""
    agents, games = set(), set()
    for row in rows:
        if row.session in (None, 0, current):
            continue
        if is_game(row.name):
            games.add(row.session)
        if row.name.lower() == "pythonw.exe" and any(
            ("/" + arg.replace("\\", "/").lower()).endswith("/child_session/agent.py")
            for arg in row.argv
        ):
            agents.add(row.session)
    return agents or games


@dataclass
class Program:
    name: str
    listed: bool
    count: int = 0
    path: str = ""
    command: str = ""

    @property
    def protected(self):
        return is_protected(self.name)

    @property
    def generic(self):
        return is_generic(self.name)


def group_processes(rows, current=()):
    import subprocess

    listed = {name.lower() for name in current}
    programs = {}
    for row in rows:
        key = row.name.lower()
        program = programs.setdefault(key, Program(row.name, key in listed))
        program.count += 1
        program.path = program.path or row.path
        if not program.command and row.argv:
            program.command = subprocess.list2cmdline(row.argv)
    return sorted(programs.values(), key=lambda p: p.name.lower())


def merge(current, add, remove):
    seen = {name.strip().lower() for name in remove}
    result = []
    for name in (*current, *add):
        name = name.strip()
        if name and name.lower() not in seen:
            result.append(name)
            seen.add(name.lower())
    return result
