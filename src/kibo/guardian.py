"""单子做着的时候，旁边另起一个小程序看着软件：崩了、卡死了，就关干净、重新打开，从断的那一样接着做。约定见 docs/spec/unattended.md。

上半截是软件这边叫的：begin 开始看着，beat 每一拍报一次平安，over / stopped / kicked / updating 说一声不用看了，fresh_start 自己要求重开。
下半截是那个小程序：python -m src.kibo.guardian 文件夹。它不带界面、不认字、不碰游戏，只看软件写的那个小文件（beat.json）。

哪几种时候绝不重开：他自己退的软件（从任务管理器结束的也算）、按了停止、单子做完了、软件正在换新版、Windows 正在关机、号被退出来过。
关后台桌面走的是退出软件时原来那一下，只关软件自己连过的那一个；结束进程只结束我们自己的软件，三样都对得上才动手（guard_os.Os.end）。游戏和反作弊一下都不碰。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
from threading import RLock, Thread
import time

from apmap.bsm.fsutil import RETRIES, discard, replace
from src.kibo import chain_save
from src.kibo.guard_os import Os

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
FLAG = "--resume"                       # 打开软件时带着它：接着做没做完的单子
NEVER = "KIBO_NO_GUARDIAN"              # 环境变量，有值就不起小程序、不登记开机。测试用
BEAT, GUARD, STARTS, LOCK, LOG = "beat.json", "guard.json", "starts.json", "guard.lock", "guardian.log"
FINAL = OVER, STOPPED, QUIT, SHUTDOWN, UPDATING, KICKED = "over", "stopped", "quit", "windows_down", "updating", "kicked"        # 软件说了这几样，就不用看了
ON, AGAIN = "on", "again"               # 正做着；软件自己要求重开
BY_HIM = 0, 1                           # 软件没了、又什么都没说过，退出代码是这两个的是他自己关的：正常退出（框架的看门狗收场也是）、从任务管理器结束。崩溃的是 0xC 开头那种
CRASH, ASKED = "guard", "asked"         # 账上写的哪一种：崩了、卡死了重开的；软件自己要求的。开机以后开的写 boot，和头一种一起数
# 重开的不是启动器开的。留着旧的进程号，软件退出时会去结束一个不相干的程序（和 mirror_git.hand_over 同一个缘故）
DROP = "PYAPPIFY_PID", "PYAPPIFY_VERSION"

# ---- 软件这边 ----
BEAT_S, KEEP_S, LISTEN_S = 5., 20., 2.  # 几秒写一次平安；几秒看一次小程序还在不在；几秒看一次它有没有话
HIRES = 5                               # 小程序没了最多再起几回
QUICK = 2                               # 平安写不下来（被杀毒、同步盘占着）试几下：在界面线程里，不能等久
# ---- 小程序那边 ----
POLL_S = 2.
ASLEEP_S = 30.                          # 两眼隔了这么久，是整台电脑睡过、停过，不是软件卡住
STALE_S = 180.                          # 软件这么久没报平安，当它卡死了。和跑图看门狗（stall_watch）一样长
TASK_S, TASK_SURE_S = 600., 30.         # 界面好好的，可是做事的那条线程这么久没动静，又连着看了这么久都是：看门狗 3 分钟就叫停了，还退不出来，只有重开
BOOT_S = 420.                           # 刚重开的要装地图、认字引擎，慢电脑几分钟，多等一会儿
QUIT_S, ASK_S, END_S = 60., 40., 20.    # 自己说要重开的，等它退这么久；请它退，再等这么久；结束了以后等这么久
AWAY_S, NAG_S = 900., 60.               # 等后台桌面、游戏退干净最多这么久；还在的，隔这么久再请一次
REST_S = 8.                             # 退干净以后再歇这么久。4 秒内会接到正在注销的旧桌面（PROGRESS）
HELLO_S = 180.                          # 打开以后这么久还没出声，当没开起来
OPENED_S = 600.                         # 他自己打开了软件：等这么久看单子接不接着做
WINDOW_S, IN_WINDOW, PER_LIST, SLOW_S = 6 * 3600., 3, 6, 2 * 3600.        # 崩了的：6 小时最多重开几回；一张单子满几回以后，隔这么久才再开一回
DAY_S = 86400.
ASK_FEW, ASK_MOST = 2, 3                # 软件自己要求的另外数：6 小时最多几回，一张单子一天最多几回（循环好几天的，第二天接着有）。断网一夜用光的是这几回，真崩了照样马上开
NO_ROOM_S = 30.                         # 硬盘写不进去的，隔这么久再看
FRESH_S = 1800.                         # 更新程序的活儿放着没动这么久，是上回剩下的


def _load(path: Path) -> dict:
    try:
        row = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return row if type(row) is dict else {}


def _dump(path: Path, row, tries: int = RETRIES) -> bool:
    """旁边写好再换过去。不等它落到盘上：几秒一次，断了电也用不着这一份。"""
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps(row, ensure_ascii=False), "utf-8")
        replace(part, path, tries)
        return True
    except OSError:
        return False
    finally:
        discard(part)


# ---- 重开过几回 ----
def _starts(folder: Path) -> list:
    rows = _load(folder / STARTS).get("starts")
    return [one for one in rows if type(one) is list and len(one) == 3 and type(one[0]) in (int, float)] if type(rows) is list else []


def add_start(folder: Path, list_id: str, kind: str, wall: float) -> bool:
    """记一笔。kind：guard 小程序重开的，asked 软件自己要求的，boot 电脑重启以后开的。记不下来的不许开：不然数不清，会一直开下去。"""
    kept = [one for one in _starts(folder) if one[1] == list_id or wall - one[0] < WINDOW_S]
    return _dump(folder / STARTS, {"starts": [*kept, [wall, list_id, kind]]})


def room(list_id: str, folder: Path | None = None, wall: float | None = None, asked: bool = False) -> str:
    """还许不许重开。空的是许；soon 最近开得太多，过一阵才许；often 这张单子一天里自己要求的次数用完了（只有 asked 会这样：崩了的到单子的时间用完为止，都还会再开）。
    asked：软件自己要求的，和崩了的分开数。时钟往回拨过的也数上。"""
    folder, wall = chain_save.FOLDER if folder is None else folder, time.time() if wall is None else wall
    starts = [one for one in _starts(folder) if (one[2] == ASKED) == asked]
    mine = [one[0] for one in starts if one[1] == list_id]
    if asked and sum(wall - at < DAY_S for at in mine) >= ASK_MOST:
        return "often"
    if not asked and len(mine) >= PER_LIST and wall - max(mine) < SLOW_S:
        return "soon"
    return "soon" if sum(wall - one[0] < WINDOW_S for one in starts) >= (ASK_FEW if asked else IN_WINDOW) else ""


def command(root: Path = ROOT) -> list:
    """怎么把这一份软件重新打开：用现在这个 Python 直接开 main.py。安装版从图标打开、软件自己换完新版重开都是这样；
    不走启动器 ok-kibo.exe：它带不了「接着做」，还会先去换新版，停在它自己的窗口上等人点。"""
    return [sys.executable, *(["-B"] if sys.dont_write_bytecode else []), str(root / "main.py"), FLAG]


def lock_name(cwd: str) -> str:
    """框架「只开一份」那把锁叫什么（ok.util.process.check_mutex），测试对着它的源码。"""
    return hashlib.md5(cwd.encode()).hexdigest()


def environ() -> dict:
    return {name: value for name, value in os.environ.items() if name not in DROP}


def _quiet_python() -> str:
    quiet = Path(sys.executable).with_name("pythonw.exe")
    return str(quiet if quiet.is_file() else sys.executable)


def _leave_app() -> None:
    """请软件退出，哪条线程都能叫。界面卡死了也退得掉：框架自己的看门狗过几秒会收场。"""
    from ok import og
    from ok.util.process import start_exit_watchdog
    start_exit_watchdog(grace_period=15.)
    og.app.quit()


def _exiting():
    """框架的 exit_event：每条退出的路都先设它，再去关画面、注销后台桌面。框架还没起来是 None。"""
    return getattr(getattr(getattr(sys.modules.get("ok"), "og", None), "app", None), "exit_event", None)


class Link:
    """软件这边。全软件一份，用下面那几个函数叫。"""

    def __init__(self, folder: Path | None = None, system=None, clock=time.monotonic, argv=None, leave=_leave_app, exiting=_exiting):
        self.folder, self.os, self.clock, self.leave_app, self.exiting = chain_save.FOLDER if folder is None else Path(folder), system or Os(), clock, leave, exiting
        self.argv = argv
        self.row, self.resume, self.armed = None, False, ""          # armed：开机那一条登记成没有（boot_start.arm 给的编号）
        self._wrote = self._kept = float("-inf")
        self._hires, self._hooked, self._listening = 0, False, False
        self._lock = RLock()

    # ---- 写 ----
    def _me(self) -> dict:
        pid, cwd = os.getpid(), os.getcwd()
        born, name = self.os.who(pid)
        return {"pid": pid, "born": born, "exe": name, "cwd": cwd, "argv": self.argv or command(), "mutex": lock_name(cwd)}

    def _put(self, tries: int = RETRIES) -> bool:
        with self._lock:
            self.row["n"] += 1
            self._wrote = self.clock()
            return _dump(self.folder / BEAT, self.row, tries)

    def _final(self, state: str, why: str) -> None:
        """不用看了。写不下来的话，小程序会当软件崩了：直接把它收掉。"""
        with self._lock:
            if self.row is None or self.row["state"] in FINAL:
                return
            self.row.update(state=state, why=why)
            if not self._put():
                logger.warning("没能告诉看着软件的小程序不用看了，直接把它收掉")
                guard = _load(self.folder / GUARD)
                self.os.end(guard.get("pid"), guard.get("born"), str(guard.get("exe") or ""))
        if state != SHUTDOWN:                                   # Windows 自己要重启的，登录以后还要接着做
            _boot().disarm()

    # ---- 叫的人用的 ----
    def begin(self, list_id: str, back: bool, boot: bool = False) -> bool:
        """单子开始了，或者接着做了。back：在后台桌面里跑，重开以前要先注销那个桌面。boot：他勾了「电脑重启以后也接着做」。
        返回小程序起来没有（起好要一两秒，刚叫完 there() 可能还是假的）。"""
        if os.environ.get(NEVER):
            return False
        with self._lock:
            self.resume, self._hires, self._kept = False, 0, self.clock()
            self.row = {**self._me(), "id": list_id, "n": self.row["n"] if self.row else 0, "state": ON, "why": "", "back": bool(back), "boot": boot is True, "desk": self.row.get("desk") if self.row else None, "starting": False}
            if not self.row["born"] or not self._put():
                self.row = None
                return False
        self.armed = _boot().arm() if boot else ""
        if not boot:
            _boot().disarm()
        self._hook()
        return self.there() or self._hire()

    def beat(self, task: tuple | None = None, desk: bool = False) -> None:
        """界面每一拍叫一次，自己会隔几秒才写。一定要在界面那条线程里叫：界面卡死了，就该没有人报平安。
        task 是做事的那条线程：(还在不在, 几秒没动静了)。没在做事、暂停着的是 None。desk：软件这会儿正连着后台桌面，记下是几号，小程序以后只注销这一个。"""
        with self._lock:
            if self.row is None or self.row["state"] in FINAL or self.clock() - self._wrote < BEAT_S:
                return
            self.row["task"] = {"alive": bool(task[0]), "quiet": int(task[1])} if task is not None else None
            if desk and (session := self.os.child()) is not None:
                self.row["desk"] = session
            self._put(QUICK)
            if self.clock() - self._kept >= KEEP_S:
                self._kept = self.clock()
                if self.row["state"] == ON and self._hires < HIRES and not self.there():          # 被他从任务管理器里结束了，或者自己崩了
                    self._hire()

    def over(self, why: str = "done") -> None:
        """做完了、不做了、接不上了。"""
        self._final(OVER, why)

    def stopped(self) -> None:
        """他自己按了停止。正要重开的也算数：说了以后就不会再打开。"""
        self._final(STOPPED, "")

    def kicked(self, why: str = "kicked") -> None:
        """号被退出来了：单子上也记死，软件重开、电脑重启都不接着做。"""
        chain_save.mark_kicked(why, self.folder)
        self._final(KICKED, why)

    def updating(self) -> None:
        """要换新版了：由更新程序重开，我们不插手。"""
        self._final(UPDATING, "")

    def leave(self) -> None:
        """软件正常退出。没说过要重开的，就是他自己退的；Windows 要关机、重启的另算。"""
        with self._lock:                                        # 界面线程、听着的那条线程都会叫：别盖掉刚说的「要重开」
            if self.row is not None and self.row["state"] == ON:
                self._final(SHUTDOWN if self.os.going_down() else QUIT, "")

    @property
    def watching(self) -> bool:
        """正看着、没说过不用看了。自己要求重开、正在退的也算。"""
        return self.row is not None and self.row["state"] not in FINAL

    def there(self) -> bool:
        guard = _load(self.folder / GUARD)
        return guard.get("doing") != "ended" and self.os.alive(guard.get("pid"), guard.get("born") or 0)

    def fresh_start(self, reason: str, state: dict | None = None, account: str = "", leave=None) -> bool:
        """关干净、重新打开、接着做。state 是要存的单子（chain_save.save），不给就用已经存着的。leave：怎么退出，默认请框架退。
        返回真就是正在退了；返回假什么都没动：小程序不在、次数用完了、单子没存成、号被退出来过。"""
        with self._lock:
            if self.row is None or self.row["state"] != ON or not self.there():
                return False
            if state is not None and not chain_save.save(state, account, self.folder):
                return False
            if chain_save.load(folder=self.folder).why or room(self.row["id"], self.folder, asked=True):
                return False
            self.row.update(state=AGAIN, why=reason)
            if not self._put():
                self.row.update(state=ON, why="")
                return False
        logger.warning("关掉重新打开：%s", reason)
        try:
            (leave or self.leave_app)()
        except Exception:                                       # 退不掉也不要紧：小程序等一会儿会来请，再不行替它收场
            logger.exception("重开以前没退成")
        return True

    # ---- 打开软件时 ----
    def hello(self) -> bool:
        """带着 --resume 打开的，main.py 头一件事就叫：告诉小程序打开了、是哪个进程。返回真，等着接单子的人叫 begin。
        接不上的（换了号、他点了算了）也一定要说一声 over，不然过几分钟会被当成卡死。"""
        old, saved = _load(self.folder / BEAT), chain_save.load(folder=self.folder)
        if os.environ.get(NEVER) or saved.why or old.get("state") in (OVER, STOPPED, QUIT, KICKED):
            return False
        with self._lock:
            number = old.get("n")
            self.row = {**self._me(), "id": saved.state["id"], "n": number if type(number) is int else 0, "state": ON, "why": "", "back": old.get("back") is True, "desk": None, "starting": True,
                        "boot": old.get("boot") is True and old.get("id") == saved.state["id"]}          # 接着做还没开始就又重启一次的，他许过的还算；别的单子的不算
            self.resume = bool(self.row["born"]) and self._put()
            if not self.resume:
                self.row = None
        self._listen()
        return self.resume

    # ---- 里面 ----
    def _hire(self) -> bool:
        self._hires += 1
        try:
            self.os.start([_quiet_python(), "-B", "-m", "src.kibo.guardian", str(self.folder.resolve())], str(ROOT), environ())
            return True
        except OSError as error:
            logger.warning("看着软件的小程序没起来：%s", error)
            return False

    def _hook(self) -> None:
        """软件一退就说一声。没有界面的（测试）不接。"""
        self._listen()
        core = sys.modules.get("PySide6.QtCore")
        app = core.QCoreApplication.instance() if core is not None else None
        if app is not None and not self._hooked:
            self._hooked = True
            app.aboutToQuit.connect(self.leave)

    def _listen(self) -> None:
        """界面卡死的时候，靠这条线程听小程序的话、自己退出，不用等它来结束。软件正在退出，也靠它马上说一声：界面那边要先关画面、注销后台桌面，卡住了就轮不到说。"""
        if not self._listening:
            self._listening = True
            Thread(target=self._hear, name="KiboGuardLink", daemon=True).start()

    def _hear(self) -> None:
        while not self.listen():
            leaving = self.exiting()
            leaving.wait(LISTEN_S) if leaving is not None else time.sleep(LISTEN_S)

    def listen(self) -> bool:
        """听一回。真是用不着再听了。刚打开、还没接上单子就退的多半是出了错，不当成他退的。"""
        leaving = self.exiting()
        if leaving is None or not leaving.is_set():
            return self.asked()
        if self.row is not None and not self.row["starting"]:
            self.leave()
        return True

    def asked(self) -> bool:
        """小程序请软件退出了没有。请了就照办。"""
        guard, row = _load(self.folder / GUARD), self.row
        if row is None or guard.get("doing") != "quit" or guard.get("for") != [row["pid"], row["born"]]:
            return False
        with self._lock:
            if self.row is not row or row["state"] in FINAL:
                return False
            row.update(state=AGAIN)                             # 不写的话，退出时会当成他自己退的
            self._put()
        logger.warning("软件很久没有动静，关掉重新打开")
        try:
            self.leave_app()
        except Exception:
            logger.exception("请软件退出的时候出了错")
        return True


def _boot():
    from src.kibo import boot_start
    return boot_start


_link: Link | None = None


def link() -> Link:
    global _link
    if _link is None:
        _link = Link()
    return _link


# 给别处叫的就这几个，都见 Link 里同名的
def begin(list_id: str, back: bool, boot: bool = False) -> bool: return link().begin(list_id, back, boot)
def beat(task: tuple | None = None, desk: bool = False) -> None: link().beat(task, desk)
def over(why: str = "done") -> None: link().over(why)
def stopped() -> None: link().stopped()
def kicked(why: str = "kicked") -> None: link().kicked(why)
def updating() -> None: link().updating()
def there() -> bool: return link().there()
def fresh_start(reason: str, state: dict | None = None, account: str = "", leave=None) -> bool: return link().fresh_start(reason, state, account, leave)
def hello() -> bool: return link().hello()


def resuming() -> bool:
    """这一次是带着「接着做」打开的，还没有人接。叫过 begin 或者 over 就不是了。"""
    one = link()
    return one.resume and one.row is not None and one.row["state"] == ON


# ==== 小程序 ====
def update_going(root: Path, wall: float) -> bool:
    """软件正在换新版：安装版、便携版、从源码开的，更新程序的活儿各放一处。放了很久没动的是上回剩下的。"""
    for job in (root.parent / "pyappify-update" / "update-job.json", root.parent / "pyappify-update" / "swap.json", root.parent / ".update" / "package-job.json", root / ".git" / "pyappify" / "update-job.json"):
        try:
            if wall - job.stat().st_mtime < FRESH_S:
                return True
        except OSError:
            pass
    app = root.parent / "app.json"                              # 启动器自己在换
    try:
        return wall - app.stat().st_mtime < FRESH_S and _load(app).get("update_state") not in (None, "", "idle")
    except OSError:
        return False


class Guardian:
    def __init__(self, folder: Path, system, clock=time.monotonic, sleep=time.sleep, wall=time.time, root: Path = ROOT):
        self.folder, self.os, self.clock, self.sleep, self.wall, self.root = Path(folder), system, clock, sleep, wall, root
        self.me = os.getpid(), *system.who(os.getpid())
        self.row, self.away, self.took = {}, set(), None        # away：注销过的后台桌面，不再碰第二回；took：正替它收场、重开的那一个，它的退出代码是我们弄出来的，不看

    # ---- 看 ----
    def read(self) -> dict:
        """软件写的那一份。读不出来的（正写着、坏了）照上一眼的算。"""
        row = _load(self.folder / BEAT)
        plain = {"pid": int, "born": int, "n": int, "id": str, "state": str, "exe": str, "cwd": str, "mutex": str, "argv": list, "back": bool}
        if all(type(row.get(key)) is kind for key, kind in plain.items()) and row["argv"] and all(type(one) is str for one in row["argv"]):
            self.row = row
        return self.row

    @staticmethod
    def same(one: dict, two: dict) -> bool:
        """是不是同一次打开的软件。"""
        return (one["pid"], one["born"]) == (two["pid"], two["born"])

    def alive(self, row: dict) -> bool:
        return self.os.alive(row["pid"], row["born"])

    @staticmethod
    def frozen(row: dict) -> int:
        """做事的那条线程几秒没动静了。好好的、没在做事的是 0。"""
        task = row.get("task")
        quiet = task.get("quiet") if type(task) is dict else 0
        return quiet if type(quiet) is int and quiet >= TASK_S else 0

    def off(self, row: dict) -> str:
        """不用看了：为什么。每一步动手以前都先问它，他按了停止马上算数。"""
        if row["state"] in FINAL:
            return row["state"]
        return KICKED if chain_save.out(self.folder) else SHUTDOWN if self.os.going_down() else ""

    def no(self, row: dict) -> str:
        """不许重开：为什么。"""
        if why := self.off(row):
            return why
        saved = chain_save.load(folder=self.folder)
        if saved.why:
            return KICKED if saved.why == "kicked" else saved.why
        if update_going(self.root, self.wall()):
            return UPDATING
        until = saved.state["deadline"]
        return "late" if until is not None and self.wall() >= until else ""

    def run(self) -> str:
        """看到不用看了为止，返回为什么。"""
        row, last, began = self.read(), None, self.clock()
        while not row:
            if self.clock() - began > ASK_S:
                return self.end("nothing")
            self.sleep(POLL_S)
            row = self.read()
        self.log(f"看着软件：进程 {row['pid']}")
        self.say("watch")
        fresh, stuck = self.clock(), None
        before = fresh
        while True:
            row, now = self.read(), self.clock()
            if now - before > ASLEEP_S:
                fresh, stuck = now, None
            before = now
            self.os.hold(row["pid"], row["born"])               # 拿着它，没了以后才问得出退出代码
            stuck = (now if stuck is None else stuck) if self.frozen(row) else None          # 电脑刚睡醒的那一眼，数会虚高一下
            if why := self.off(row):
                return self.end(why)
            mark = row["pid"], row["born"], row["n"]
            if mark != last:
                last, fresh = mark, now
            quiet = now - fresh
            if row["state"] == ON and not row.get("starting") and (row["pid"], row["born"]) != self.took and not self.alive(row) and (code := self.os.code(row["pid"], row["born"])) in BY_HIM:
                self.log("软件正常退出了，没来得及说" if code == 0 else "软件被人从任务管理器结束了")
                return self.end(self.closed(row))
            said = "软件没了" if not self.alive(row) else f"软件说要重开：{row.get('why')}" if row["state"] == AGAIN else f"软件 {quiet:.0f} 秒没有动静" if quiet >= (BOOT_S if row.get("starting") else STALE_S) else ""
            if not said and stuck is not None and now - stuck >= TASK_SURE_S:
                said = f"界面还好，做事的那条线程 {self.frozen(row)} 秒没有动静"
            if said:
                self.log(said)
                if why := self.rescue(row):
                    return self.end(why)
                self.say("watch")
                last, stuck, before = None, None, self.clock()
            self.sleep(POLL_S)

    # ---- 关掉重开 ----
    def rescue(self, row: dict) -> str:
        """空的是接着看；别的是到此为止，为什么。软件没了，拦着电脑不让睡的也没了，这一段由小程序拦着。"""
        self.os.stay_up(True)
        try:
            why = self.again(row)
        finally:
            self.os.stay_up(False)
        return "" if why == "back" else why

    def closed(self, row: dict) -> str:
        """他自己关的，软件没来得及说：替它写上，电脑重启以后也照它认。没人管的后台桌面收掉。"""
        why = self.put_away(row, QUIT)
        if self.same(self.read(), row):
            _dump(self.folder / BEAT, {**row, "state": QUIT})
            _boot().disarm()
        return why

    def his(self, row: dict) -> bool:
        """软件没了以后，他自己又打开了一份。再开一份的话，框架会把他那份结束掉。"""
        return not self.alive(row) and self.os.open_app(row["mutex"])

    def again(self, row: dict) -> str:
        if why := self.no(row):
            return self.put_away(row, why) if why == "late" else why
        asked = row["state"] == AGAIN and not room(row["id"], self.folder, self.wall(), True)
        if not asked and (why := self.hold(row)):
            return self.put_away(row, why) if why == "late" else why
        if self.alive(row) and not _dump(self.folder / STARTS, {"starts": _starts(self.folder)}):          # 写不进去：没报平安多半也是因为这个。关了它，账又记不下来，就再也不开了
            self.log("写不进去，先不动它")
            return self.pause(row, NO_ROOM_S) or "back"
        if why := self.close(row):
            return why
        self.took = row["pid"], row["born"]
        if self.his(row):
            return self.opened(row)
        if why := row["back"] and self.sign_off(row) or self.pause(row, REST_S):
            return why
        while True:
            new = self.read()
            if self.his(new):
                return self.opened(new)
            if why := self.no(new):
                return why
            if add_start(self.folder, new["id"], ASKED if asked else CRASH, self.wall()):
                break
            if why := self.pause(new, NO_ROOM_S):               # 账记不下来的不开，等写得下来
                return why
        self.say("start")
        try:
            self.os.start(new["argv"], new["cwd"], environ())
        except OSError as error:
            self.log(f"打不开软件：{error}")
            return "gone"
        self.log("重新打开了软件")
        why = self.pause(new, HELLO_S)
        if not why:                                             # 接着看：原来那个早没了，下一眼就会再来一遍，次数照数
            self.log("打开以后没有动静")
        return why

    def pause(self, row: dict, seconds: float, till=lambda: False) -> str:
        """等着，边等边看：不用看了的是为什么；换了一个新开的软件在报平安，是 back；时候到了、till 成了，是空的。"""
        until = self.clock() + seconds
        while True:
            new = self.read()
            if why := self.off(new):
                return why
            if not self.same(new, row) and self.alive(new):
                return "back"
            if till() or self.clock() >= until:
                return ""
            self.sleep(min(POLL_S, max(.05, until - self.clock())))

    def hold(self, row: dict) -> str:
        """最近重开得太多，等到许了为止。软件没了的，后台桌面先收掉，别让游戏一直开在那里。"""
        put = False
        while room(row["id"], self.folder, self.wall()):
            if not put:
                self.log("最近重开得太多，过一阵再开")
                self.say("hold")
            if self.his(row):
                return self.opened(row)
            if row["back"] and not put and not self.alive(row) and (why := self.sign_off(row)):
                return why
            put, number = True, row["n"]
            if why := self.pause(row, 30.) or self.no(row):
                return why
            if self.alive(row) and self.read()["n"] != number and not self.frozen(self.read()):  # 自己又活过来了
                return "back"
        return ""

    def close(self, row: dict) -> str:
        """让软件退干净：先等它自己退，再请它退，都不行才结束它。"""
        dead = lambda: not self.alive(row)
        if row["state"] == AGAIN and (why := self.pause(row, QUIT_S, dead)):
            return why
        if not dead():
            self.log("请软件退出")
            self.say("quit", **{"for": [row["pid"], row["born"]]})
            if why := self.pause(row, ASK_S, dead):
                return why
        if not dead():
            self.log("软件自己退不掉，结束它")
            self.os.end(row["pid"], row["born"], row["exe"])
            if why := self.pause(row, END_S, dead):
                return why
        if dead():
            return ""
        self.log("软件结束不掉")
        return "stuck"

    def sign_off(self, row: dict) -> str:
        """注销软件自己连过的那个后台桌面，等它和里面的游戏都退干净。游戏由 Windows 关，我们不结束它。别的软件开的、他后来自己开的，编号对不上，不碰。"""
        session = row.get("desk")
        gone = lambda: self.os.child() != session and self.os.empty(session)
        if type(session) is not int or session in self.away or gone():
            return ""
        self.say("away")
        until = self.clock() + AWAY_S
        # 软件正常退出时自己注销过，先等它一会儿；崩了的没有人注销，马上来
        if why := self.pause(row, 0. if row["state"] != AGAIN else 20., gone):
            return why
        while not gone():
            if self.clock() >= until:
                self.log("后台桌面一直没退干净，不敢再开")
                return "session"
            if self.his(row):                                   # 他正要用它
                return self.opened(row)
            if self.os.child() == session:
                self.log("注销后台桌面")
                self.os.sign_off(session)
            if why := self.pause(row, NAG_S, gone):
                return why
        self.away.add(session)
        return ""

    def put_away(self, row: dict, why: str) -> str:
        """不再开了，软件又已经没了：后台桌面收掉，不留一个没人管的游戏。"""
        return row["back"] and not self.alive(row) and self.sign_off(row) or why

    def opened(self, row: dict) -> str:
        """他自己打开了软件。接着做单子的，接着看；不接的，就没我们的事了。"""
        self.log("软件已经有人打开了")
        return self.pause(row, OPENED_S) or "opened"

    # ---- 说 ----
    def say(self, doing: str, **more) -> None:
        _dump(self.folder / GUARD, {"pid": self.me[0], "born": self.me[1], "exe": self.me[2], "doing": doing, **more})

    def end(self, why: str) -> str:
        self.log(f"不看了：{why}")
        if why == KICKED:                                       # 软件记下来以后当场就没了的，单子上还没写：替它记死，那个小文件以后没了也不许接
            chain_save.mark_kicked(folder=self.folder)
        self.say("ended", why=why)
        return why

    def log(self, text: str) -> None:
        jot(self.folder, text, self.wall())


def jot(folder: Path, text: str, now: float) -> None:
    """往 guardian.log 里添一行，北京时间。开机接着做（boot_start.py）也写这一份。写不进去就算了。"""
    when = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
    path = folder / LOG
    try:
        if path.exists() and path.stat().st_size > 200_000:
            replace(path, path.with_name(LOG + ".1"))
        with path.open("a", encoding="utf-8") as out:
            out.write(f"{when:%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def main(argv=None) -> int:
    import msvcrt
    folder = Path((sys.argv[1:] if argv is None else argv)[0]).resolve()
    os.chdir(folder.anchor)                                     # 别占着软件的文件夹
    with open(folder / LOCK, "a+b") as lock:
        try:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return 0                                            # 已经有一个在看着
        watching = Guardian(folder, Os())
        for _ in range(HIRES):                                  # 自己出了错也得有人看着：记一笔，从头再看
            try:
                watching.run()
                break
            except Exception as error:
                watching.log(f"出了错：{error!r}")
                time.sleep(10.)
    return 0


if __name__ == "__main__":
    sys.exit(main())
