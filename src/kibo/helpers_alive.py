"""后台桌面里的助手断没断，只在这里判断；框架的截图助手断了，也只在这里重新起。约定见 docs/spec/start.md「助手断了」。

不发键鼠，不登录、不注销后台桌面。界面没登记过后台桌面（allow）时什么都不做：离线测试、没走后台桌面都是这样。
直接当脚本跑时只做两件小事，见 main。
"""
from __future__ import annotations

import logging
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

if __package__:                         # 直接当脚本跑、单独加载的时候找不到 src，也用不着
    from src.kibo import helper_trail

logger = logging.getLogger("ok.kibo.helpers")

FINE, NONE, GONE = "好", "没有登记", "登记的进程没了"
CRASHED, REFUSES, MUTE = "崩了，还没退干净", "连不上", "接了连接不说话"

ASK_S = 3.          # 连一次、问一声，各等多久。没人听的端口，本机要 1 秒多才回「拒绝」（2026-12-22 量的 1.03 秒），不能更短
# 进程还在、可是问不到它：连着这么多次、又过了这么久才算死了。量到过的最长一次停顿是 27.6 秒（C 盘停住）。
# 连不上也要等：它停住的时候，排队的地方只有 4 个，占满了新来的就被拒绝（2026-12-22 把助手挂起来试过，第 5 条起拒绝）
STUCK, STUCK_S = 8, 45.
ABSENT = 10         # 有过登记、后来没了，连着几次才算断
TRIES = 2           # 一回最多起几次
GAP_S = 5.          # 两次中间隔开
UP_S = 25.          # 起了以后等它登记多久。平常 1 到 3 秒
SAME_S = 60.         # 一模一样的话，日志里这么久只写一次
AGAIN_S = 180.      # 刚接上没几分钟又断，算同一回：一起来就崩的，不能没完没了地起

BACK = "后台桌面的助手断了一下，已经自己接上"
FAILED = "后台桌面的助手断开了，重新起了两次都没起来。请到「后台桌面」页点「再试一次」"
REFUSED_BY_USER = "后台桌面的助手断开了。重新起它时 Windows 会弹出一个询问，要点「是」。请到「后台桌面」页点「再试一次」"
# 登录好了、助手一次都没起来过的。人在桌面里，不许说没登录进去、不许叫他填密码
UP = "后台桌面的助手起来了"
NEVER_UP = "后台桌面登录好了，软件的助手却没起来，和密码没关系。软件又起了两次也不行，请到「后台桌面」页点「再试一次」。还不行，先回首页选「用我现在的桌面」，再到「帮助」页点「打包」发给作者"
NOT_ALLOWED = "后台桌面登录好了，软件的助手还没起来，和密码没关系。起它时 Windows 会弹出一个询问，要点「是」。请到「后台桌面」页点「再试一次」"
# 不确定登录进去没有的时候起的（他看着画面点的）：不说登录好了没有
NOT_SURE = "软件的助手又试了两次，还是没起来。请到「后台桌面」页看一眼画面：停在输密码的，先填密码；已经看到桌面的，点「再试一次」"
NOT_SURE_ALLOWED = "软件的助手还没起来：刚才 Windows 问要不要允许，没点「是」。请到「后台桌面」页看一眼画面：停在输密码的，先填密码；已经看到桌面的，点「再试一次」，这回点「是」"
TOO_LONG = "后台桌面的助手断开了，一直没接上。请到「后台桌面」页看一眼"
DESK_GONE = "后台桌面断开了，里面的助手连接不上了。软件不会替你重新登录，请到「后台桌面」页点「启动」"


class HelperGone(RuntimeError):
    """助手等不回来了。这句话直接给用户看。"""


def process(info):
    """登记的那个进程。已经没了，或者号码后来给了别的程序，返回 None。"""
    try:
        proc = psutil.Process(info["pid"])
        return proc if proc.create_time() <= info.get("started", time.time()) + 2 else None     # 登记总在进程起来以后
    except psutil.NoSuchProcess:
        return None


def _crashed(proc):
    """Windows 的报错程序正拉着它：崩了，可是进程、端口、「一个会话只许一个」的名字都还占着，几分钟都不放。"""
    try:
        return any(child.name().lower() == "werfault.exe" for child in proc.children())
    except psutil.Error:
        return False


def look(project, session=None):
    """看一眼截图助手，返回 (怎么样, 登记, 进程)。另开一条连接问一声：大家共用的那条，可能正占着等一张画面。"""
    from ok.child_session import protocol
    info = protocol.read_json(protocol.agent_file(str(project)))
    if (not isinstance(info, dict) or any(type(info.get(key)) is not int for key in ("pid", "port", "session"))
            or session and info["session"] != session
            or info.get("started", time.time()) < psutil.boot_time() - 5):       # 开机以前留下的。会话号每次开机从头数，会碰上一样的
        return NONE, None, None
    proc = process(info)
    if proc is None:
        return GONE, info, None
    state = REFUSES
    try:
        with socket.create_connection((protocol.HOST, info["port"]), timeout=ASK_S) as sock:
            if sock.getsockname() != sock.getpeername():     # 没人听的端口，本机偶尔会自己连上自己，说什么就回什么
                state = MUTE
                with sock.makefile("rb") as reader:
                    protocol.send_message(sock, {"cmd": "hello", "token": info.get("token"),
                                                 "version": protocol.PROTOCOL_VERSION})
                    reply, _ = protocol.read_message(reader)
                if reply.get("ok") is True and reply.get("session") == info["session"]:
                    return FINE, info, proc
    except (OSError, ValueError, AttributeError):
        pass
    return CRASHED if _crashed(proc) else state, info, proc


def _as_admin(command, folder):
    """请 Windows 用管理员身份跑一次，等它做完。返回 (成没成, 一句话)。"""
    import pywintypes
    import win32event
    import win32process
    from win32com.shell import shell, shellcon
    try:
        done = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS, lpVerb="runas", lpFile=command[0],
                                    lpParameters=subprocess.list2cmdline(command[1:]), lpDirectory=folder, nShow=0)
    except pywintypes.error as error:
        return False, "host UAC cancelled" if error.winerror == 1223 else f"提权失败 {error.winerror}"
    win32event.WaitForSingleObject(done["hProcess"], 30000)
    code = win32process.GetExitCodeProcess(done["hProcess"])
    return code == 0, f"提权后的进程返回 {code}"


def relaunch(project, session, body):
    """在后台桌面里重新起截图助手，走框架自己的办法。返回 (成没成, 一句话)。

    body 是还没退干净的那一个。不先结束它，新起的看见「已经有一个」就自己退了（2026-12-21 03:14 的助手日志）。
    """
    from ok.child_session import host, launcher, win_api
    elevate = host.settings().get("elevate", True) is not False
    if body is not None:
        try:
            body.kill()
            body.wait(5)
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as error:
            if win_api.is_elevated():
                return False, f"结束不掉崩了的助手：{type(error).__name__}"
            # 它是管理员身份，软件不是。收尸和重新起放在同一次提权里，别的电脑上只弹一次询问
            return _as_admin([host._pythonw(), str(Path(__file__).absolute()), "--bury", str(body.pid), repr(body.create_time()), "--",
                              host.agent_script(), "--launch-helper", str(session), "--project", project,
                              *(() if elevate else ("--no-elevate",))], project)
    return launcher.launch_agent_in_session(session, project, elevate=elevate)


def _lift(project):
    """计划任务起出来的比普通程序低一档，电脑一忙就取不到画面（camera_agent.raise_priority）。请新起的助手把自己调回来。"""
    from ok.child_session.client import AgentClient
    from src.kibo.camera_agent import runtime_pythonw
    agent = AgentClient(str(project))
    try:
        agent.try_call("launch", path=str(runtime_pythonw(project)), args=f'"{Path(__file__).absolute()}" --raise', cwd=str(project))
    finally:
        agent.close()


class Keeper:
    """整个软件只有一个（KEEPER）。broken 是现成的值，跑图每看一眼都读它，不多一次往返；真去看、去接的是自己的一条线。"""

    def __init__(self, relaunch=relaunch, sleep=time.sleep, clock=time.monotonic):
        self.broken = self.busy = False
        self.never = False              # 这次登录里一次都没起来过：broken 也不是断了，照人停在哪一步说（ui/desk.py）
        self.mending = False            # 正在重新起
        self.denied = False             # 这次登录里 Windows 问要不要允许，他点了「否」：不再自己弹，等他点「再试一次」
        self.breaks = 0                 # 一共断过几次：等人来看的时候可能早就接好了，照它才知道断过
        self.failed = ""                # 起了两次都没起来：给用户看的那句话。不空就是在等他点「再试一次」
        self.news = ""                  # 刚接上：界面说一次就清掉
        self.project = self._desk = self._known = self._lost = None      # 哪一次登录有过它；哪一次登录里断的
        self._inside, self._asked = lambda: False, None                  # 人登录进去没有；他刚点了「再试一次」，每点一下换一个新的
        self._blind = False             # failed 是在不确定登录进去没有的时候记下的
        self._relaunch, self._sleep, self._clock = relaunch, sleep, clock
        self._tries, self._back, self._looked = 0, -AGAIN_S, 0.
        self._lock, self._told = threading.Lock(), {}

    @property
    def watching(self):
        """界面登记过后台桌面，断了会有人去接。"""
        return self._desk is not None

    @property
    def starting(self):
        """正在再起一次，或者他刚点了、还没轮到。界面照它写「正在起」，不让他点了没反应。"""
        return self.mending or self._asked is not None

    def allow(self, project, desk, inside=lambda: False):
        """界面登记后台桌面。desk() 随时说得出现在的会话号；0 是正在登录、框架自己正在起；None 是没连着，这时绝不起。
        inside()：确定登录进去了。只有这时，一次都没登记过的才算没起来，要替它起；还停在输密码的起了也没用。"""
        self.project, self._desk, self._inside = project, desk, inside

    def login(self):
        """又去登录了：上一次登录里起没起成、点没点「否」都不算了。broken 留着，等这一次的助手回了话才清：没有助手，定位照旧不用重启。"""
        with self._lock:
            self.failed, self.denied, self._blind, self._asked, self._tries, self.never = "", False, False, None, 0, True

    def fine(self, session):
        """界面刚收到它的回话。记住这一次登录有过它：以后连登记都没了，是断了，不是还没起来。"""
        self._known = session
        if not self.busy:
            self.broken, self.failed, self.denied = False, "", False

    def doubt(self, why, now=False):
        """有人连不上它、等不到它：去看一眼。哪条线都能叫，叫多少次都行，只有一条线在看。返回是不是正在看。now：刚看过也再看。"""
        with self._lock:
            if self.failed and self._blind and not self.busy and self._inside():       # 那时说不准，现在确定登录进去了：重新来过
                self.failed, self._blind, self._tries = "", False, 0
            if self.busy or self._desk is None or self.failed or not now and self._clock() - self._looked < 2:
                return self.busy
            self.busy = True
        threading.Thread(target=self._tend, args=(why,), daemon=True, name="kibo-helper-keeper").start()
        return True

    def again(self):
        """用户点了「再试一次」。说不准登没登录进去的，也照他的：画面他看得见。"""
        self._tries, self.failed, self.denied, self._asked = 0, "", False, object() if self._desk is not None else None
        self.doubt("用户点了再试一次", now=True)

    def declined(self):
        """登录那一次框架去起助手，Windows 问要不要允许，他点了「否」。不再自己弹，等他点「再试一次」。
        还停在输密码、说不准的先只记着：等确定登录进去了，_tend 再说是助手没起来。"""
        self.denied = True
        if self._inside():
            self.never = True
            self._stop(self._desk() if self._desk is not None else None)

    def _stop(self, session):
        """不自己起了，等他点「再试一次」。登录好了、和密码没关系，只在确定登录进去了才说。"""
        self._blind = self.never and not self._inside()
        words = (NOT_SURE, NOT_SURE_ALLOWED) if self._blind else (NEVER_UP, NOT_ALLOWED) if self.never else (FAILED, REFUSED_BY_USER)
        self.broken, self._lost, self.failed = True, session, words[self.denied]

    def wait(self, check=lambda: None, sleep=time.sleep, limit=60.):
        """看清楚它好好的才回来，返回等没等过。等不回来抛 HelperGone。check() 每一轮都叫，不该再等时由它抛错。"""
        until, waited = self._clock() + limit, False
        self.doubt("用它的人在等", now=True)
        while self.busy or self.broken:
            check()
            if self.broken:
                waited = True
                if self._desk() is None:
                    raise HelperGone(DESK_GONE)
            if self._clock() >= until:
                raise HelperGone(self.failed or TOO_LONG)
            self.doubt("用它的人在等")
            sleep(.3)
        return waited

    def _tend(self, why):
        asked = None
        try:
            session = self._desk()
            for _ in range(120):                    # 正在登录、框架自己正在起的，让它先起完
                if session != 0:
                    break
                self._sleep(.5)
                session = self._desk()
            count, since, first = 0, self._clock(), session
            while session in (first, None) and session != 0 and not self.failed:        # 换了一次登录的，那一次归框架起；等着的时候他点了「否」的，不再起
                asked = self._asked or asked
                seen = state, info, _ = look(self.project, session)
                if state == FINE:
                    self.fine_again(session)
                    return
                self.never = never = state == NONE and bool(session) and session != self._known      # 没连着时记下的「断了」，不算在这一次登录头上
                if never and not asked:
                    if not self._inside():
                        return                      # 还没登记过，也不知道登没登录进去：是还没起来，不是断了
                    if self.denied:
                        self._stop(session)
                        return
                count += 1
                if (state == CRASHED or state == GONE and (not session or count > 1)      # 隔一秒再看：也许是整个后台桌面正在关
                        or state == NONE and (not session or asked or count >= ABSENT)
                        or count >= STUCK and self._clock() - since >= STUCK_S):
                    said, now = f"后台桌面的截图助手{'没起来：登录好了，一直' if never else '断了：'}{state}（进程 {(info or {}).get('pid')}）。起因：{why}", self._clock()
                    self._told = {text: at for text, at in self._told.items() if now - at < SAME_S}      # 后台桌面没登录的时候，隔几秒就有人来问一回
                    if said not in self._told:
                        self._told[said] = now
                        logger.warning(said)
                        if session:
                            logger.warning("助手的线索：%s", helper_trail.clues(self.project, session))
                    if not self.failed:
                        self._mend(session, seen)
                    return
                self._sleep(1.)
                session = self._desk()
        except Exception:
            logger.exception("看截图助手时出错")
        finally:
            with self._lock:
                self.busy, self.mending, self._looked = False, False, self._clock()
                if self._asked is asked:            # 看完了又点的那一下不能丢，留给下一次
                    self._asked = None

    def _mend(self, session, seen):
        self.mending = bool(session)
        if session != self._lost or not self.broken and self._clock() - self._back > AGAIN_S:
            self._tries = 0
        self.breaks += not self.broken
        self.broken, self.news, self._lost = True, "", session
        while session and self._desk() == session:
            state, info, body = seen or look(self.project, session)
            seen = None
            if state == FINE:
                self.fine_again(session)
                return
            if self._tries >= TRIES:
                logger.warning("起了 %d 次都没接上，等用户点「再试一次」。助手的线索：%s", self._tries, helper_trail.clues(self.project, session))
                self._stop(session)
                return
            self._tries += 1
            logger.warning("重新起截图助手，第 %d 次（原来的进程 %s：%s）", self._tries, (info or {}).get("pid"), state)
            try:
                done, said = self._relaunch(self.project, session, body)
            except Exception as error:                  # 起不来也算一次，不能没完没了地试
                done, said = False, f"{type(error).__name__}：{error}"
            logger.warning("第 %d 次%s：%s", self._tries, "叫起来了，等它登记" if done else "没叫起来", said)
            if self._desk() != session:                     # 起着的时候又去登录了，这一回的结果不算那一次的
                return
            if "cancelled" in said:
                self.denied = True
                self._stop(session)
                return
            until = self._clock() + UP_S if done else 0
            while self._clock() < until and self._desk() == session:
                if look(self.project, session)[0] == FINE:
                    _lift(self.project)
                    self.fine_again(session)
                    return
                self._sleep(.5)
            self._sleep(GAP_S)

    def fine_again(self, session):
        if self.broken and session and session == self._lost:      # 用户自己重新登录好的，不用说「自己接上了」
            self._back, self.news = self._clock(), UP if self.never else BACK
            logger.warning("后台桌面的截图助手接上了（起了 %d 次）", self._tries)
        self._known, self.broken, self.failed, self.denied = session or self._known, False, "", False


KEEPER = Keeper()


def main(argv):
    """--bury 进程号 创建时间 -- 后面的命令：用管理员身份结束崩了的助手，后面还有命令就接着跑。
    --raise：由截图助手在后台桌面里叫起来，把它和自己调高一档。"""
    if argv[0] == "--raise":
        sys.path.insert(0, str(Path(__file__).absolute().parents[2]))
        from src.kibo.camera_agent import raise_priority
        raise_priority()
        return 0
    _, pid, born, _, *command = argv
    try:
        proc = psutil.Process(int(pid))
        if abs(proc.create_time() - float(born)) < .01 and proc.name().lower().startswith("python"):    # 号码可能已经给了别的程序
            for child in proc.children():
                if child.name().lower() == "werfault.exe":        # 报错程序的提示框会挡在游戏前面
                    child.kill()
            proc.kill()
            proc.wait(5)
    except psutil.Error:
        pass
    return subprocess.call([sys.executable, *command], creationflags=0x08000000) if command else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
