"""盯着现在是哪个游戏号，换了号叫界面跟着换，说一声。怎么认、怎么换在 src/kibo/account.py，约定见 docs/spec/accounts.md。

只读画面。看画面在自己的线程里；挪文件、重新读排到界面线程里做，正收着定位结果、拿着各份存档的就是它。
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as TooLong
from contextlib import suppress
import logging
from threading import Event, Thread

from PySide6.QtCore import QObject, Qt, QThread, Signal
from ok.ui.qt.kit.feedback import show_toast

from src.kibo import account, map_service
from src.kibo.kibo_marks import KiboMarks
from src.kibo.sweep_store import SweepStore
from src.ui.texts import t
from src.ui.ui_state import Button as Press

logger = logging.getLogger(__name__)
FIRST_S, AGAIN_S, WAIT_S = 1., 5., 10.      # 打开软件多久以后看第一眼；出了错多久以后再看；界面忙着的时候最多等这么久
BROKEN = 5                                 # 每连着出错这么多回，就当没换号，把攒着的先放出来


class Watch(QObject):
    """一个主窗口一个，挂在 window._kibo_account。造好以后叫 start()。"""
    _call, _told = Signal(object), Signal(str, str)

    def __init__(self, window):
        super().__init__(window)
        self.window, self.book = window, account.at()
        self._eye, self._broken = None, ""
        marks, sweep = KiboMarks.shared(), SweepStore.shared()
        self.book.join(marks.reload, leave=marks.save)
        self.book.join(sweep.reload, leave=sweep.flush)
        self.book.join(self._turned)
        self._call.connect(self._work, Qt.ConnectionType.QueuedConnection)
        self._told.connect(self._say, Qt.ConnectionType.QueuedConnection)
        self.keeper = account.keep(account.Keeper(self.book, self.look, marks, sweep, run=self.run, clash=self.clash,
                                                  tell=lambda how, why="": self._told.emit(how, why)))

    def start(self, gone=None) -> None:
        """gone 是软件要退出的那个信号。"""
        self.worker = Thread(target=self._watch, args=(gone or Event(),), name="kibo-account", daemon=True)
        self.worker.start()

    def _watch(self, gone):
        pause, failed = FIRST_S, 0
        while not gone.wait(pause) and account.kept() is self.keeper:       # 换语言会重建主窗口，那边另有一条线在盯了，这条就停
            try:
                pause = self.keeper.tick(self._here(), self.working())
                failed = 0
            except Exception as error:             # 少认一次没关系，不能不盯了
                pause, failed = AGAIN_S, failed + 1
                if repr(error) != self._broken and not gone.is_set():
                    logger.exception("认游戏号出错了")
                self._broken = repr(error)
                if failed % BROKEN == 0:
                    with suppress(Exception):
                        self.keeper.let_go()

    # ---- 看 ----
    def look(self) -> str:
        """看一眼画面上写着的号。游戏没开、没截到画面、没看清都是空的。"""
        try:
            frame = self._frame()
            return account.read(frame, self.window.executor.ocr_lib("default").ocr) if frame is not None else ""
        except Exception:                          # 后台桌面没开、助手重开了，都从这里来。下一眼另连一次
            eye, self._eye = self._eye, None
            if eye is not None:
                eye.close_source()
            return ""

    def _frame(self):
        """和定位看的是同一处画面，另要一张。"""
        if map_service.uses_child_session():
            self._eye = self._eye or map_service.child_capture()
            return self._eye.read_frame()
        method = map_service.ok_capture()
        return method.get_frame(busy_wait=.25) if method is not None else None

    @staticmethod
    def _here() -> bool:
        """人在大世界里：定位认得出。"""
        service = map_service.MapService.running()
        return service is not None and service.state().located

    def working(self) -> bool:
        """正在跑图、正在做作业。AI 通道一直开着，不算在做事；开着「帮我盯着」自己玩也不算，那时正要认得出换了号。"""
        from src.kibo import swept
        from src.ui.ok_patches import _in_use
        channel = self.window.executor.get_task_by_class_name("AIControlTask")
        errand = getattr(channel, "errand", None)
        return errand is not None and errand.report is None or swept.flying() is not None or _in_use(self.window.executor, besides=channel)

    def clash(self) -> None:
        """作业做到一半，才看清是另一个号：叫它停下，不然会记到上一个号名下。停了以后这边接着就换。"""
        errand = getattr(self.window.executor.get_task_by_class_name("AIControlTask"), "errand", None)
        if errand is not None and errand.report is None and errand.halt is not True:
            logger.info("作业「%s」做到一半认出换了游戏号，先叫停", getattr(errand, "title", ""))
            errand.halt = True

    # ---- 换 ----
    def run(self, act):
        """在界面线程里做完一件事，返回它的结果。"""
        if QThread.currentThread() is self.thread():
            return act()
        job = Future()
        self._call.emit((act, job))
        try:
            return job.result(WAIT_S)
        except TooLong:
            if job.cancel():
                raise account.Busy("软件界面正忙着") from None
            return job.result()                    # 已经在做了，等它做完

    def _work(self, asked):
        act, job = asked
        if job.set_running_or_notify_cancel():
            try:
                job.set_result(act())
            except Exception as error:
                job.set_exception(error)

    def _turned(self):
        """换了号的那一下：上一个号那趟的结果撤下来；这个号今天已经有的，不当成刚发现的。"""
        state = getattr(self.window, "_kibo_state", None)
        if state is not None:
            state.tracker.old = None
            state.tracker.dismiss()
        alerts = map_service.MapService.instance().special_alerts
        if alerts is not None:
            alerts.stop()

    def _say(self, how, why):
        """提醒条上一条，右下角一句。"""
        old = how == "new" and any(self.book.claimable(one) for one in self.book.known)
        title, line = t(f"account.{how}"), t("account.new_old_line" if old else f"account.{how}_line", why=why)
        shell = getattr(self.window, "_kibo_shell", None)
        if shell is None:
            show_toast(self.window, f"{title}。{line}", duration=8000)
            return
        go = Press(t("account.go"), "see_accounts")
        shell.note("account", title, line, *([] if how == "stuck" else [go]))
        if how != "stuck":
            shell.on_notice(t(f"notify.account_{how}"), go)


def install(window) -> Watch:
    window._kibo_account = watch = Watch(window)
    watch.start(getattr(window, "exit_event", None))
    return watch
