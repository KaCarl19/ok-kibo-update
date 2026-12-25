"""起后台桌面里的助手，每一步留一句，助手没起来时从日志里看得出断在哪。约定见 docs/spec/start.md「助手没起来」。

真去起助手的是一个计划任务，用的是系统自己的身份，它的话原来写在系统账号的文件夹里，玩家的日志里一个字都没有。
这里只记，不起、不结束任何程序。盘上的位置、用户名都换掉再写。软件本体和后台桌面里的 agent.py 都用它，开头只能用自带的库。
"""
import csv
import ctypes
import json
import os
import re
import time
from ctypes import wintypes

FILE = "child_session_start.txt"        # 在 logs 里，打包给作者时跟着走
MOST = 60_000                           # 记到这么大，只留后一半
# 用户名里能有单引号（O'Brien）：后面还有文件夹的，一直换到那道斜杠
_USERS = re.compile(r"""([a-z]:[\\/]+users[\\/]+)(?:[^\\/:*?"<>|\r\n]+(?=[\\/])|[^\\/:*?"'<>|\r\n]+(?:'\w+)?)""", re.IGNORECASE)
_COMPUTER = re.compile(r"client=(?:'[^']*'|\"[^\"]*\")")
_BY_ITSELF = "agent stopped", "exiting", "agent failed", "relaunched elevated", "restarting"      # 助手自己退的时候，日志最后会有其中一句


def plain(text, project):
    text, folder = " ".join(str(text).split()), str(project)
    for one in {folder, folder.replace("\\", "/"), folder.replace("\\", "\\\\")} - {""}:
        text = re.sub(re.escape(one), "软件文件夹", text, flags=re.IGNORECASE)
    return _COMPUTER.sub("client=（电脑名）", _USERS.sub(r"\1（用户）", text))


def note(project, text):
    """写一句。写不进去就算了，不能耽误起助手。"""
    try:
        path = os.path.join(project, "logs", FILE)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > MOST:
            with open(path, "rb") as old:
                old.seek(-MOST // 2, os.SEEK_END)
                kept = old.read().partition(b"\n")[2]
            with open(path, "wb") as new:
                new.write(kept)
        with open(path, "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 进程 {os.getpid()} {plain(text, project)}\n")
    except OSError:
        pass


def _last_result(run, name):
    """计划任务上一次跑成什么样：Windows 给的代码。0 成了，0x41301 还在跑，0x41303 一次都没跑过。列的先后固定，名字跟着系统语言变，照位置取。"""
    code, out = run(["/Query", "/TN", name, "/V", "/FO", "CSV", "/NH"])
    return f"0x{int(next(csv.reader([out.strip()]))[6]) & 0xFFFFFFFF:X}" if code == 0 else f"问不到（{code}）"


def follow(project, launcher):
    """框架用计划任务起助手，跟着记下每一步返回什么。框架自己只在没成的时候说一句，叫起来以后跑没跑成就没人知道了。"""
    run = launcher._run_schtasks
    if getattr(run, "_kibo_followed", False):
        return

    def followed(args, *more, **named):
        if args[0] == "/Delete":                                # 删掉以前问最后一眼
            try:
                note(project, f"计划任务跑成什么样：{_last_result(run, args[args.index('/TN') + 1])}")
            except Exception as error:
                note(project, f"计划任务跑成什么样：问不到（{type(error).__name__}）")
        code, out = run(args, *more, **named)
        note(project, f"计划任务 {args[0]} 返回 {code}" + (f"：{out}" if code else ""))
        return code, out
    followed._kibo_followed = True
    launcher._run_schtasks = followed


def _tail(project, name, count):
    try:
        with open(os.path.join(project, "logs", name), "rb") as log:
            log.seek(max(0, os.path.getsize(log.name) - 8000))
            lines = log.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    return [plain(line, project)[:220] for line in lines if line.strip()][-count:]


def _registered(project, session):
    from ok.child_session import protocol
    from src.kibo.helpers_alive import process
    info = protocol.read_json(protocol.agent_file(str(project)))
    if not isinstance(info, dict):
        return "没有登记", None
    try:
        alive = process(info) is not None
    except Exception:                                           # 登记写得不对，或者问不到
        alive = None
    old = "" if info.get("session") == session else "，是上一次登录留下的"
    when = time.strftime("%H:%M:%S", time.localtime(info["started"])) if isinstance(info.get("started"), (int, float)) else "不知道几时"
    state = {True: "进程还在", False: "进程没了", None: "进程在不在问不到"}[alive]
    return f"登记着会话 {info.get('session')}、进程 {info.get('pid')}（{when}，管理员身份：{info.get('elevated')}）{old}，{state}", alive if not old else None


_UAC = "EnableLUA", "ConsentPromptBehaviorAdmin", "PromptOnSecureDesktop", "TypeOfAdminApprovalMode"


def machine():
    """这台电脑的 Windows 版本，和要管理员身份时怎么问。只读。后台桌面里开不了要管理员身份的程序的，要靠这几项对出是哪一种电脑。
    最后一项 2 是 Windows 11 的「管理员保护」开着；没写的是系统默认。"""
    import winreg

    def values(where, names):
        found = {}
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, where) as key:
                for name in names:
                    try:
                        found[name] = winreg.QueryValueEx(key, name)[0]
                    except OSError:
                        found[name] = "没写"
        except OSError:
            found = dict.fromkeys(names, "读不到")
        return found
    build = values(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", ("CurrentBuild", "UBR", "EditionID"))
    asks = values(r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System", _UAC)
    return f"Windows {build['CurrentBuild']}.{build['UBR']} {build['EditionID']}，" + "，".join(f"{name}={value}" for name, value in asks.items())


def clues(project, session):
    """助手没起来、起来又断了，手上有的线索拼成一行：登记文件、起它的几步、它自己最后说了什么。"""
    try:
        said, alive = _registered(project, session)
        steps, own = _tail(project, FILE, 8), _tail(project, "child_session_agent.log", 3)
        from src.kibo import child_logon
        kind = {"protected": "，开着「管理员保护」", "builtin": "，用的是自带的 Administrator 账号"}.get(child_logon.account(), "")
        parts = [f"后台桌面是会话 {session}", machine() + kind, child_logon.told(child_logon.barred(session)), said, "起助手的记录：" + " | ".join(steps) if steps else "没有留下起助手的记录",
                 "助手自己最后说的：" + " | ".join(own) if own else "助手自己一句都没说过"]
        if alive is False and not (own and any(word in own[-1] for word in _BY_ITSELF)):
            parts.append("它没有自己收尾：崩了，或者被别的程序结束了")
        return "；".join(parts)
    except Exception as error:
        return f"没拼出来（{type(error).__name__}）"


def _kind(launcher, token):
    """这个登录是哪一种：完整的本来就是管理员，受限的要去拿配对的那一份，默认的没有分两份（普通账号，或者关了询问）。"""
    try:
        kind, size = wintypes.DWORD(), wintypes.DWORD()
        ok = launcher._advapi32().GetTokenInformation(token, launcher._TOKEN_ELEVATION_TYPE, ctypes.byref(kind), ctypes.sizeof(kind), ctypes.byref(size))
        return {1: "默认", 2: "完整", 3: "受限"}.get(kind.value, f"第 {kind.value} 种") if ok else f"问不到（{ctypes.get_last_error()}）"
    except Exception as error:
        return f"问不到（{type(error).__name__}）"


def watch_agent(project, agent, launcher):
    """在 agent.py 里叫：框架往别处写的那几句，这里也留一份。"""
    said = agent._boot_log

    def boot_log(message):
        said(message)
        note(project, message)
    agent._boot_log = boot_log
    start, failed, asked = launcher._create_process_as_user, set(), set()

    def start_as_user(token, session, line, folder, elevated):
        if session not in asked:                                        # 这一步是系统账号在跑，别人的登录也看得到
            asked.add(session)
            from src.kibo import child_logon
            note(project, child_logon.told(child_logon.barred(session)))
        done = start(token, session, line, folder, elevated)
        if not done[0] and (elevated, done[2]) not in failed:           # 管理员那一份没成，框架接着用普通的，这句就丢了。隔 0.4 秒试一次，一样的只记一遍
            failed.add((elevated, done[2]))
            note(project, f"用{'管理员' if elevated else '普通'}身份起没成：{done[2]}")
        return done
    launcher._create_process_as_user = start_as_user
    linked, told = launcher._try_get_linked_elevated_token, set()

    def admin_side(token):
        """后台桌面那个登录里有没有管理员那一份。没有的话，助手只能用普通身份起。"""
        found = linked(token)
        said = "有管理员那一份" if found else "没拿到管理员那一份"
        if said not in told:
            told.add(said)
            note(project, f"后台桌面的登录：{_kind(launcher, token)}，{said}")
        return found
    launcher._try_get_linked_elevated_token = admin_side
    follow(project, launcher)
