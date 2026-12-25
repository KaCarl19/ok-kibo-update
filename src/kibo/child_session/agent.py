"""后台桌面里的截图助手从这里起：先占住一个 COM 公寓，再交给框架自己的 ok.child_session.agent，别的都照它的来。

为什么要占：框架把截图组件的入口缓存着一直用。助手里一条连接一条线程，第一次用到它的那条线程结束以后，进程里最后一个 COM 公寓
可能跟着没了，不到一秒系统就把 GraphicsCapture.dll 卸掉；下一条连接再用缓存的入口就读到空处，整个助手崩掉（_ctypes.pyd+0x79b7，
2026-12-18 到 22 有过六次，软件只看到「截不到画面」）。占住多线程公寓，它就一直不卸。每次都能重现的步骤在 tests/test_child_agent.py。
框架里改好、我们也换上那一版以后，删掉本文件和 ok_patches.use_our_agent。另外补上框架漏的一句：按真实像素看窗口（real_pixels）。

文件名和文件夹名照着框架那份起：认助手的地方看命令行结尾是不是 /child_session/agent.py（child_apps.py）。
这一份在后台桌面里单独当脚本跑，开头不能 import 项目里别的东西。
"""
import ctypes
import faulthandler
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_kept = []                      # 占着的凭据和崩溃记录的文件，放手就不算数了


def keep_com():
    """占住多线程公寓，直到进程结束。占不住也照样起，只是和以前一样偶尔会崩。"""
    cookie = ctypes.c_void_p()
    try:
        if ctypes.windll.ole32.CoIncrementMTAUsage(ctypes.byref(cookie)) >= 0:
            _kept.append(cookie)
    except (AttributeError, OSError, TypeError):
        pass


def real_pixels():
    """要系统按真实像素报窗口多大。软件本体有这一句（ok/__init__.py），框架的助手没有：显示缩放 125% 的电脑上，1920×1080 的窗口被报成 1536×864，
    截图照着裁，左右各少 192，小地图没了一大半（12-24 玩家日志）。要赶在碰任何窗口以前。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


def note_crash(project):
    """真崩了，把每条线程停在哪一行写进 logs/child_session_crash.txt。平时是空的。"""
    try:
        os.makedirs(os.path.join(project, "logs"), exist_ok=True)
        _kept.append(open(os.path.join(project, "logs", "child_session_crash.txt"), "a", encoding="utf-8"))
        faulthandler.enable(_kept[-1])
    except (OSError, ValueError):
        pass


def main():
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != HERE]      # 不然 import agent 会找到自己
    # 装好的软件里，框架放在软件自己的文件夹里（working/ok），不在 Python 的公共库里：不加上，一启动就找不到 ok，后台桌面永远停在「启动中」。
    # 开发环境两边都找得到，所以只有装好的才看得出来（12-23 验收安装包时抓到）。tools/try_package.py 会照装好的样子起一次
    sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(HERE))))
    for name in ("stdout", "stderr"):                               # pythonw 没有控制台，往上写字会出错
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    real_pixels()
    keep_com()
    project = sys.argv[sys.argv.index("--project") + 1] if "--project" in sys.argv[:-1] else ""
    if project:
        note_crash(project)
    from ok.child_session import agent, agent_server, host
    host.agent_script = lambda: os.path.abspath(__file__)           # 它去起别的助手时，起的还是这一份
    agent_server.__file__ = os.path.join(HERE, "agent_server.py")   # 它重开自己时，在自己的文件夹里找 agent.py
    try:                                                            # 每一步留一句，助手没起来时看得出断在哪。记不成照样起
        from src.kibo import child_logon, helper_trail
        from ok.child_session import launcher
        helper_trail.watch_agent(project, agent, launcher)
        child_logon.follow(project, launcher)                       # 提权后的那一步用：第一条路没成就换第二条
        child_logon.open_directly(project, agent_server.Agent)      # 后台桌面里那一个用：启动器由它直接开
    except Exception:
        return agent.main()
    code = "出错"
    try:
        code = agent.main()
        return code
    finally:                                                        # 少了这一句的，是半路被结束的
        helper_trail.note(project, f"这一步做完了，返回 {code}")


if __name__ == "__main__":
    sys.exit(main())
