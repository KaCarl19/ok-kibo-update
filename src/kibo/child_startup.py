"""仅按本机显式配置处理 Windows 子会话登录后延迟启动的桌面程序。"""
import json
import logging
from pathlib import Path
import time

import psutil

LOG = logging.getLogger(__name__)
# 框架按登录关闭列表处理前 180 秒。补充窗口只处理已知桌面工具。
DESKTOP = frozenset("""
quicklook.exe rainmeter.exe coodesker-x64.exe everythingtoolbar.launcher.exe
geminiapplauncher.exe geminicrashpadhandler.exe microsoft.cmdpal.ui.exe
microsoft.cmdpal.ext.powertoys.exe eartrumpet.exe snipaste.exe mspcmanager.exe
lghub_agent.exe lghub_system_tray.exe
""".split())
POLICY = Path("user_data/child_startup_local.json")


def _watch_script(argv):
    for i, arg in enumerate(argv[1:-1], 1):
        if arg.lower() in ("-command","-encodedcommand","-c"):
            return None
        if arg.lower() == "-file":
            return argv[i+1]
    return None


def eligible(name, argv, listed, scripts, main_scripts):
    if name in DESKTOP:
        return name in listed
    if name == "pythonw3.12.exe":
        return (name in listed and len(argv) >= 2 and bool(scripts.get("pet"))
                and argv[1] == scripts["pet"])
    if name == "powershell.exe":
        watch = scripts.get("watch")
        return bool(watch and watch in main_scripts and _watch_script(argv) == watch)
    return False


def cleanup_pass(info, main, now, listed, scripts, done, processes, session_of, verify):
    child = info.get("session")
    if not child or not main or child == main or not 180 <= now-info["started"] <= 600:
        return
    main_scripts = set()
    candidates = []
    for proc in processes:
        try:
            name = proc.name().lower()
            if name in done or (name not in DESKTOP and name not in ("pythonw3.12.exe","powershell.exe")):
                continue
            session = session_of(proc.pid)
            if session == main and name == "powershell.exe" and scripts.get("watch"):
                main_scripts.add(_watch_script(proc.cmdline()))
            if session != child:
                continue
            created = proc.create_time()
            if created < info["started"] or not 0 <= now-created <= 15:
                continue
            argv = [] if name in DESKTOP else proc.cmdline()
            candidates.append((proc, name, argv))
        except (psutil.Error, OSError):
            continue
    for proc,name,argv in candidates:
        if name in done or not eligible(name, argv, listed, scripts, main_scripts):
            continue
        try:
            if not verify():
                return
            if proc.is_running() and session_of(proc.pid)==child and proc.name().lower()==name:
                proc.kill()
                done.add(name)
                LOG.info("关闭子会话延迟登录项 %s",name)
        except (psutil.Error, OSError):
            continue


def follow_login(project, session):
    """在后台线程调用。相同子会话只在新登录时处理一次，不跟随代理重启延长。"""
    from ok.child_session import protocol, win_api
    main = win_api.current_session_id()
    agent_file = protocol.agent_file(project)
    info = protocol.read_json(agent_file) or {}
    if not isinstance(info,dict) or not session or not main or session == main or info.get("session") != session:
        return
    if not isinstance(info.get("started"),(int,float)) or not info.get("pid"):
        return

    def verify():
        current = protocol.read_json(agent_file) or {}
        return (win_api.child_session_id() == session and
                all(current.get(k)==info[k] for k in ("session","started","pid")))

    try:
        if not verify():
            return
        # Explorer 早已启动时，重连、热更新等不重新触发清理。
        explorers = [p.create_time() for p in psutil.process_iter(["name"])
                     if (p.info["name"] or "").lower()=="explorer.exe"
                     and win_api.process_session_id(p.pid)==session]
        if len(explorers)!=1 or abs(explorers[0]-info["started"])>90:
            return
        done = set()
        while 0 <= time.time()-info["started"] <= 600 and POLICY.is_file() and verify():
            age = time.time()-info["started"]
            if age >= 180:
                scripts = json.loads(POLICY.read_text(encoding="utf-8"))
                config = protocol.read_json(protocol.config_file(project)) or {}
                if not isinstance(scripts,dict) or scripts.get("enabled") is not True:
                    return
                listed = {v.lower() for v in config.get("close_apps",[]) if isinstance(v,str)}
                cleanup_pass(info,main,time.time(),listed,scripts,done,psutil.process_iter(),
                             win_api.process_session_id,verify)
            time.sleep(5)
    except (OSError, ValueError, TypeError, AttributeError, psutil.Error):
        LOG.warning("无法核实子会话登录状态，已停止延迟清理")
