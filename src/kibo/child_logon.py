"""后台桌面里要管理员身份的程序：Windows 许不许开，不许的话怎么起。约定见 docs/spec/start.md「不支持该请求」。

不带密码登录进后台桌面的，Windows 可能给那一次登录记上「不许提权」：在里面点要管理员身份的程序，连询问都不弹，直接报错误 50。
已经是管理员身份的助手不受它管，它直接开出来的程序也是管理员身份。所以启动器一律由助手开，不要人在里面自己点。

不改 Windows 的任何设置，不装服务。软件本体、提权后的那一步、后台桌面里的 agent.py 都用它，开头只能用自带的库。
"""
import ctypes
import functools
import logging
import os
import subprocess
import time
import uuid
from ctypes import wintypes
from pathlib import Path

logger = logging.getLogger("ok.kibo.child_logon")

NO_ELEVATION = 0x40000              # ntsecapi.h 的 LOGON_NO_ELEVATION：Do not allow elevation for this logon
_PEOPLE = "S-1-5-21-", "S-1-12-1-"  # 人的账号（本机和域的、Entra 的）。同一个会话里还有画桌面用的系统账号，不算

TASK = "OkKibo_ChildAgent_"         # 我们那个临时计划任务，后面跟一串随机的字。用完就删
_USE_SESSION, _INTERACTIVE, _HIGHEST, _CREATE, _HIDDEN_TOO = 4, 3, 1, 2, 1      # taskschd.h 里的 TASK_RUN_USE_SESSION_ID 这些
FIRST_S = 14.                       # 框架那一步自己要试 12 秒。提权后的整一步，框架和 helpers_alive 最多只等 30 秒，加起来不能超过
SECOND_S = 6.
GO_S = 3.


class _Text(ctypes.Structure):
    _fields_ = [("size", wintypes.USHORT), ("most", wintypes.USHORT), ("text", ctypes.c_void_p)]


class _Logon(ctypes.Structure):
    """SECURITY_LOGON_SESSION_DATA，只写到 UserFlags。"""
    _fields_ = [("Size", wintypes.ULONG), ("LogonId", wintypes.DWORD * 2), ("UserName", _Text), ("LogonDomain", _Text), ("AuthenticationPackage", _Text),
                ("LogonType", wintypes.ULONG), ("Session", wintypes.ULONG), ("Sid", ctypes.c_void_p), ("LogonTime", ctypes.c_longlong),
                ("LogonServer", _Text), ("DnsDomainName", _Text), ("Upn", _Text), ("UserFlags", wintypes.ULONG)]


def _logons():
    """看得到的每一次登录：(会话号, 账号的 SID, 标记)。不是管理员的只看得到自己的那几次。只读；名字不拿，SID 只在这里面用。"""
    lsa, shell, kernel = ctypes.WinDLL("secur32"), ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
    lsa.LsaFreeReturnBuffer.argtypes = [ctypes.c_void_p]
    shell.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    count, ids = wintypes.ULONG(), ctypes.c_void_p()
    if lsa.LsaEnumerateLogonSessions(ctypes.byref(count), ctypes.byref(ids)) != 0:
        return []
    found = []
    try:
        for at in range(count.value):
            data = ctypes.POINTER(_Logon)()
            if lsa.LsaGetLogonSessionData(ctypes.c_void_p(ids.value + at * 8), ctypes.byref(data)) != 0 or not data:
                continue
            try:
                one, sid = data.contents, ctypes.c_void_p()
                if one.Sid and shell.ConvertSidToStringSidW(one.Sid, ctypes.byref(sid)):
                    found.append((one.Session, ctypes.wstring_at(sid.value), one.UserFlags))
                    kernel.LocalFree(sid)
            finally:
                lsa.LsaFreeReturnBuffer(data)
    finally:
        lsa.LsaFreeReturnBuffer(ids)
    return found


def barred(session):
    """这一次登录，Windows 许不许在里面提权：True 不许，False 许，None 问不到。"""
    if not session:
        return None
    try:
        flags = [flag for where, sid, flag in _logons() if where == session and sid.startswith(_PEOPLE)]
    except (AttributeError, OSError, ValueError):
        return None
    return any(flag & NO_ELEVATION for flag in flags) if flags else None


def told(answer):
    """写进日志的那半句。"""
    return "Windows " + {True: "不许这一次登录提权（在里面点要管理员身份的程序，会报错误 50）", False: "没有不许这一次登录提权"}.get(answer, "许不许这一次登录提权，问不到")


@functools.cache
def account():
    """这台电脑、这个账号有没有特别的地方："protected" 开着 Windows 11 的「管理员保护」，"builtin" 用的是自带的 Administrator，别的是空的。
    只说有没有，不等于就是它的错。只读。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System") as key:
            if winreg.QueryValueEx(key, "TypeOfAdminApprovalMode")[0] == 2:
                return "protected"
    except OSError:                                                 # 没写的是系统默认，没开
        pass
    try:
        import win32api
        import win32security
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
        sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        return "builtin" if sid.startswith("S-1-5-21-") and sid.endswith("-500") else ""
    except Exception:
        return ""


# ---- 后台桌面里的助手，开程序的时候 ----

def open_exe(path, args="", folder=None):
    """直接开，不经过资源管理器那一套：不问兼容设置、不去请 Windows 提权。开出来的和助手自己是同一种身份。"""
    subprocess.Popen(f'"{path}" {args}'.strip(), cwd=folder or os.path.dirname(path) or None)


def open_directly(project, kind):
    """kind 是框架的 agent_server.Agent。助手是管理员身份的，exe 直接开；没开成的，照框架原来的办法再开。
    另外在 window_info 里带上 barred，界面照它说话。"""
    handle, window_info = kind.handle, kind.window_info
    if getattr(handle, "_kibo_direct", False):
        return

    def our_handle(agent, cmd, req):
        if cmd == "launch" and agent.elevated and str(req.get("path", "")).lower().endswith(".exe"):
            try:
                open_exe(req["path"], req.get("args") or "", req.get("cwd"))
                agent.log(f"launched {req['path']} {req.get('args') or ''} (direct)")
                return {"ok": True}, None
            except OSError as error:                                # 没开成就是一个都没开，再开一次不会变成两个
                agent.log(f"direct launch failed ({error.winerror}), trying the shell")
        return handle(agent, cmd, req)

    def our_window_info(agent):
        if not hasattr(agent, "_kibo_barred"):
            agent._kibo_barred = barred(agent.session)
            from src.kibo import helper_trail
            helper_trail.note(project, f"助手进来了，管理员身份：{agent.elevated}，{told(agent._kibo_barred)}")
        return dict(window_info(agent), barred=agent._kibo_barred)
    our_handle._kibo_direct = True
    kind.handle, kind.window_info = our_handle, our_window_info


# ---- 起助手的第二条路 ----

def _owner(session):
    """登录在那个会话里的是谁，写成「电脑名\\用户名」。只交给计划任务，不写日志。"""
    from ok.child_session import win_api
    name, home = ((win_api._session_info(session, what) or b"").decode("utf-16-le", "replace").strip("\0") for what in (5, 7))      # WTSUserName、WTSDomainName
    return f"{home}\\{name}" if name and home else name


def _scheduler():
    import pythoncom
    from win32com.client import dynamic
    pythoncom.CoInitialize()                                        # 起助手的是另一条线
    service = dynamic.Dispatch("Schedule.Service")
    service.Connect()
    return service


def _sweep(folder):
    """上一次还没删就被结束的，这时删掉：留着一个用最高权限跑的任务，别的程序也能拿去叫。只删我们自己起的名字。"""
    for name in [task.Name for task in folder.GetTasks(_HIDDEN_TOO)]:
        if name.startswith(TASK):
            _drop(folder, name)


def _drop(folder, name):
    try:
        folder.DeleteTask(name, 0)
        return ""
    except Exception as error:                                      # 删不掉不耽误起助手，下一次起的时候再删
        return f"，任务没删掉：{type(error).__name__} {error}"


def run_task(session, command, args, project, wait, scheduler=_scheduler):
    """建一个用登录在那个会话里的人自己的身份、最高权限跑的计划任务，指定跑在那个会话里，跑起来以后删掉。要管理员身份才建得成。
    不存密码，不用系统账号。wait() 看它起没起来，它回来以后才删任务：删任务不会结束已经跑起来的程序。返回 (wait() 的结果, 一句话)。"""
    if not (user := _owner(session)):
        return "", "那个会话里没有人登录着"
    service = scheduler()
    folder, plan = service.GetFolder("\\"), service.NewTask(0)
    _sweep(folder)
    plan.RegistrationInfo.Description = "起后台桌面里的助手，用完就删"
    plan.Principal.UserId, plan.Principal.LogonType, plan.Principal.RunLevel = user, _INTERACTIVE, _HIGHEST
    settings = plan.Settings
    settings.Hidden, settings.AllowDemandStart, settings.StartWhenAvailable = True, True, False
    settings.DisallowStartIfOnBatteries = settings.StopIfGoingOnBatteries = False
    settings.ExecutionTimeLimit = "PT0S"                            # 不限时。默认三天，到了会把助手结束掉
    settings.Priority = 5                                           # 默认是 7，比普通程序低一档（camera_agent.raise_priority）
    action = plan.Actions.Create(0)
    action.Path, action.Arguments, action.WorkingDirectory = command, args, project
    name = TASK + uuid.uuid4().hex
    task, came, said = folder.RegisterTaskDefinition(name, plan, _CREATE, None, None, _INTERACTIVE), "", ""
    try:
        task.RunEx(None, _USE_SESSION, session, "")
        came = wait()
        said = f"任务跑成什么样：0x{task.LastTaskResult & 0xFFFFFFFF:X}"
    except Exception as error:                                      # COM 的错误里有数字，留着
        said = f"{type(error).__name__} {error}"
    finally:
        said += _drop(folder, name)
    return came, said


def _here(project, session):
    """助手登记了没有："admin"、"plain"（没有管理员身份），还没有是空的。上一次登录的、已经没了的不算。"""
    from ok.child_session import protocol
    from src.kibo.helpers_alive import process
    info = protocol.read_json(protocol.agent_file(str(project)))
    try:
        if info["session"] != session or process(info) is None:
            return ""
        return "admin" if info["elevated"] is True else "plain"
    except Exception:                                               # 没有登记、写得不对、问不到
        return ""


def _until(project, session, seconds, sleep, clock):
    end = clock() + seconds
    while not (came := _here(project, session)) and clock() < end:
        sleep(.3)
    return came


def _send_away(project, session, sleep, clock):
    """请没有管理员身份的那个助手自己退：它占着「只许一个」的名字，新的进不来。"""
    from ok.child_session.client import AgentClient
    agent = AgentClient(str(project))
    try:
        agent.try_call("quit")
    finally:
        agent.close()
    end = clock() + GO_S
    while _here(project, session) and clock() < end:
        sleep(.2)
    sleep(.5)                                                       # 登记先删，名字晚一点才放


def follow(project, launcher, sleep=time.sleep, clock=time.monotonic):
    """框架用计划任务起助手，走完只说「叫过了」，起没起成、是不是管理员身份都不知道。包一层：等一眼，没起来、或者没有管理员身份的，换 run_task 再起。
    起成了的什么都不多做。设置里关掉「以管理员运行」的（elevate=False）不管。"""
    first = launcher.launch_via_system_task
    if getattr(first, "_kibo_second", False):
        return

    def launch(session, folder, elevate=True):
        done, said = first(session, folder, elevate=elevate)
        if not elevate or (came := _until(project, session, FIRST_S if done else 0, sleep, clock)) == "admin":
            return done, said
        from ok.child_session import host
        from src.kibo import helper_trail
        helper_trail.note(project, f"第一条路{'起来的没有管理员身份' if came else '没把助手起起来'}（{said}），{told(barred(session))}。换第二条路")
        if came:
            _send_away(project, session, sleep, clock)
        try:
            again, why = run_task(session, host._pythonw(), launcher._agent_launch_args(folder), folder, lambda: _until(project, session, SECOND_S, sleep, clock))
        except Exception as error:                                  # 连任务都没建成
            again, why = "", f"{type(error).__name__} {error}"
        helper_trail.note(project, f"第二条路：{ {'admin': '起来了，有管理员身份', 'plain': '起来了，还是没有管理员身份'}.get(again, '没起来') }（{why}）")
        if again:
            return True, f"started by our own task ({again})"
        return first(session, folder, elevate=elevate) if came else (done, said)      # 本来有一个能用一半的，第二条路没成，还给他
    launch._kibo_second = True
    launcher.launch_via_system_task = launch


# ---- 界面上「我来打开」 ----

def open_launcher(manager):
    """请后台桌面里的助手把官方启动器打开，不登录、不点里面的任何东西。返回 "opened" 开了，"already" 里面的游戏已经开着，"unknown" 不知道启动器在哪，"failed" 没开成。"""
    from ok.child_session import win_api
    from ok.child_session.protocol import AgentError
    from src.kibo import game_launcher as launch, game_screen, helper_trail
    session = win_api.child_session_id()
    if any(launch.game_exe(name) for where, _pid, name in launch._processes() if where == session):
        return "already"
    try:
        path = launch.launcher_path(launch.game_path(manager))
    except launch.LaunchPaused:                                     # WeGame 版、外服、没找到
        path = None
    if path is None:
        return "unknown"
    game_screen.fill()
    try:
        manager.child_session_client().call("launch", path=str(path), cwd=str(Path(path).parent))
    except AgentError as error:
        logger.warning("替他开启动器没开成，助手说：%s", helper_trail.plain(error, ""))
        return "failed"
    logger.info("替他在后台桌面里打开了启动器")
    return "opened"
