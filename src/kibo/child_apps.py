"""子会话进程分组和关闭列表合并。"""
from dataclasses import dataclass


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
