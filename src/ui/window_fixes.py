"""框架主窗口的几处小修正：停止键只管停止，顶栏不再有第二个「启动」，首页那组排在最上面，「重置配置」先问一句，
测试开关每次启动都关掉，收垃圾只在界面线程，界面停住了记一笔，后台忙的时候也轮得到界面。只改窗口实例，不改 .venv 里的框架。换成新外壳以后由它接手。"""
from __future__ import annotations

import ctypes
import faulthandler
import gc
import os
import re
import sys
from tempfile import TemporaryFile
from threading import Event, Thread, enumerate as threads, main_thread
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from ok import Logger

logger = Logger.get_logger(__name__)

# 开着就不跑图、只做一次测试的开关。上次测完忘了关的话，下次点「开始跑图」什么都不会发生。
TEST_ONLY = ("仅校准转向", "高度标定(调试)", "前进爬升对照(调试)", "低头测高实验(调试)", "放平重复性测试(调试)", "逐只坐骑标定(调试)")
BEAT_MS, STALL_S, HUNG_S, QUIET_S = 100, .3, 30., 60.      # 界面多久报一次到；晚多久算停住；停这么久不再等；记过一条以后多久之内只记长一倍的
SETTLE_MS = 5000                        # 软件刚打开、摆页面那一顿不算，过这么久才开始看
_fine_clock = False                     # 跟 Windows 要了 1 毫秒的时钟还没还。换语言会重建窗口，所以不放在窗口上
SWEEP_MS, FULL_S = 1000, 1800.          # 多久看一眼要不要收垃圾；一直有任务在做时，最多隔这么久全收一遍


class _StopKey(QObject):
    """停止键、暂停键的信号都从顶栏自己的线程里发，这个对象住在界面线程，收到后才真正去做。"""
    pause_requested = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.pause_requested.connect(self.paused)

    @Slot()
    def pressed(self):
        from src.ui import actions, hotkeys
        names = [getattr(task, "name", "") for task in actions.stop_all()]
        logger.info("按了停止键：" + ("停止 " + "、".join(names) if names else "没有在做的事"))
        if not names:                                      # 有事在做就是真的要停。没有的，正好有个框在等他选键，就当是选它
            hotkeys.offer(hotkeys.key(hotkeys.STOP))

    @Slot()
    def paused(self):
        from src.ui import actions, hotkeys
        if hotkeys.offer(hotkeys.key(hotkeys.PAUSE)):
            return
        said, window = actions.press_pause(), self.parent()
        logger.info("按了暂停键" + (f"：{said}" if said else ""))
        if (shell := getattr(window, "_kibo_shell", None)) is not None:
            shell.pause_heard(said)
        elif said:
            from ok.ui.qt.kit.feedback import show_toast
            show_toast(window, said, duration=8000)


def stop_key(window) -> None:
    """F9（设置里能换）只管停止，主人 2026-12-22 定。以前是暂停：暂停不松开前进键，角色会自己往前飞。没在跑时按了什么都不做。
    暂停、接着跑另有一个键（主人 2026-12-29），约定见 docs/spec/hotkeys.md。"""
    bar = window.run_bar
    window._kibo_stop_key = key = _StopKey(window)
    bar.toggle_requested.disconnect(bar.toggle_executor)
    bar.toggle_requested.connect(key.pressed)
    bar._kibo_pause = key.pause_requested.emit


def calm_run_bar(window) -> None:
    """顶栏的「启动」和首页的「开始跑图」长得像、结果不一样，平时藏起来。正在开游戏时留「取消」，任务被暂停时留「继续」。"""
    from src.ui import hotkeys
    bar, refresh = window.run_bar, window.run_bar.refresh

    def calm():
        refresh()
        button, key = getattr(bar._state, "button", ""), bar.hotkey()
        resume = button == "start" and any(task.enabled for task in list(window.executor.onetime_tasks))
        bar.executor_button.setVisible(resume or button == "cancel")
        if resume:
            bar.executor_button.setText("继续")
        bar.executor_button.set_hint(hotkeys.usable(bar, hotkeys.PAUSE) if resume else "")
        bar.cancel_task_button.setToolTip(f"停止（{key}）" if key else "停止")

    for signal in (bar.timer.timeout, bar.popover.changed):
        signal.disconnect(refresh)
        signal.connect(calm)
    bar.refresh = calm
    calm()


def game_pages_first(window) -> None:
    """左栏里首页、大地图这一组排在任务页前面。"""
    from ok.ui.qt.MainWindow import SECTION_GAME
    navigation = window.navigation
    box = navigation._sections[SECTION_GAME][0]
    navigation._sections_layout.removeWidget(box)
    navigation._sections_layout.insertWidget(0, box)


def ask_before_reset(window) -> None:
    """任务页的「重置配置」以前不问就把一个任务的设置全部改回默认，也不能撤销。"""
    detail = window.tasks_page.detail
    reset = detail.reset_config

    def ask():
        from ok.ui.qt.kit import dialogs
        if detail.task is None:
            return
        dialog = dialogs.Dialog(detail, "把设置改回默认？", f"「{detail.task.name}」改过的设置都会没有，包括风险确认打的勾。改完找不回来。",
                                ok_text="改回默认", cancel_text="先不改", danger=True)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            reset()

    detail.reset_button.clicked.disconnect(reset)
    detail.reset_button.clicked.connect(ask)


def reset_test_switches(window) -> list:
    task = window.executor.get_task_by_class_name("KiboRouteTask")
    on = [key for key in TEST_ONLY if task is not None and task.config.get(key) is True]
    for key in on:
        task.config[key] = False
    if on:
        logger.info("上次没关的测试开关已关掉：" + "、".join(on))
    return on


def plain_check_page(window) -> None:
    """「截图和认字检查」那一页是框架的，按钮上写着 OCR、导出线程。前一个换成看得懂的；后一个是查软件卡死用的，调试运行时才留。"""
    page = getattr(window, "diagnosis_page", None)
    if page is None:
        return
    page.ocr_button.setText("认字")
    page.ocr_button.setToolTip("认一遍现在画面里的字，存一张把字框出来的图")
    page.dump_button.setVisible(bool(page.debug))


def sweep_here(window) -> None:
    """Python 收垃圾时，互相引用着的窗口部件就在当时那个线程里销毁；轮到后台线程来收，Qt 直接崩溃（画线那页 2026-12-22 崩过两次）。
    关掉自动的，改由界面线程定时收，门槛照 Python 原来的三档。全收一遍要停顿一下，有任务在做时先不做。"""
    limits, last = gc.get_threshold(), monotonic()
    gc.disable()

    def sweep():
        nonlocal last
        young, middle, old = gc.get_count()
        if old > limits[2] and (monotonic() - last > FULL_S or not any(task.enabled for task in list(window.executor.onetime_tasks))):
            last = monotonic()
            gc.collect()
        elif middle > limits[1]:
            gc.collect(1)
        elif young > limits[0]:
            gc.collect(0)

    window._kibo_sweeper = timer = QTimer(window)
    timer.timeout.connect(sweep)
    timer.start(SWEEP_MS)


def stacks(text: str) -> str:
    """faulthandler 写下的各线程停在哪，挑出最上面三行。只留文件名、行号、函数名：路径里有用户名。睡着等活干的线程不写。"""
    names, rows = {one.ident: one.name for one in threads()}, []
    for who, body in re.findall(r"^Thread 0x(\w+).*\n((?:  .*\n?)*)", text, re.M):
        spots = []
        for file, line, func in re.findall(r'File "(.*)", line (\S+) in (.+)', body)[:3]:
            file = re.split(r"[\\/]", file)[-1]
            spots.append(f"{file if file.endswith(('.py', '>')) else '?'}:{line} {func}")
        ident = int(who, 16)
        if ident == main_thread().ident:
            rows.insert(0, "界面 " + " < ".join(spots))
        elif spots and not spots[0].startswith(("threading.py:", "thread.py:")):      # 后一个是闲着的线程池
            rows.append(f"{names.get(ident, '?')} " + " < ".join(spots))
    return "；".join(rows)


def note_stalls(window) -> None:
    """界面停住 0.3 秒以上，记下停了多久、在哪一页、当时各线程在做什么。玩家说卡，只有这样才知道是谁占着。
    不用 sys._current_frames：它会攥住界面函数里的窗口部件，等到在后台线程里才放手，Qt 就崩了（见 sweep_here）。"""
    stop, leaving = Event(), getattr(window, "exit_event", None) or Event()

    def beat():
        nonlocal pulse
        shell = getattr(window, "_kibo_shell", None)
        pulse = monotonic(), shell.bench.current if shell else ""

    def watch():                                    # 不能碰 window：线程最后一个放手的话，窗口就在这里销毁了
        quiet = took = 0.
        with TemporaryFile(buffering=0) as file:
            while not stop.wait(BEAT_MS / 1000) and not leaving.is_set():
                seen = pulse
                limit = took * 2 if seen[0] < quiet else STALL_S          # 小顿不能把后面的大顿挡掉
                if not limit < monotonic() - seen[0] - BEAT_MS / 1000 < HUNG_S:      # 头一眼就晚了这么多，是电脑睡过一觉
                    continue
                file.seek(0)
                file.truncate()
                faulthandler.dump_traceback(file, all_threads=True)
                while pulse is seen and monotonic() - seen[0] < HUNG_S and not stop.wait(.05):
                    pass
                now, quiet = pulse, monotonic() + QUIET_S
                took = (monotonic() if now is seen else now[0]) - seen[0]
                if took < HUNG_S + 1 and not leaving.is_set():
                    file.seek(0)
                    where = seen[1] if now[1] == seen[1] else f"{seen[1]} → {now[1]}"
                    logger.info(f"界面停了 {took:.1f} 秒{'，还没好' if now is seen else ''}，在 {where or '旧界面'}：{stacks(file.read().decode('ascii', 'replace'))}")

    pulse = None
    beat()
    window._kibo_beat = timer = QTimer(window)
    timer.timeout.connect(beat)
    timer.start(BEAT_MS)
    window.destroyed.connect(lambda *_: stop.set())
    Thread(target=watch, name="kibo-ui-stalls", daemon=True).start()


def fair_turns(window) -> None:
    """后台线程一直在算的时候，界面每要一次 Python 的锁最多等 5 毫秒，Windows 平时的时钟又把它拖成 15 毫秒，点一页要等几百次。
    锁改成 1 毫秒换一次手；有任务在做时再跟 Windows 要 1 毫秒的时钟，停了就还（软件关掉，Windows 自己会收回）。只改一样几乎没用。
    窗口被游戏挡住、收起来时，Windows 11 会不理要过的时钟，所以先声明别不理。老系统没有这一项，声明不成就算了。"""
    sys.setswitchinterval(.001)
    clock, told = ctypes.WinDLL("winmm"), False
    ctypes.WinDLL("kernel32").SetProcessInformation(ctypes.c_void_p(-1), 4, (ctypes.c_ulong * 3)(1, 4, 0), 12)     # 本进程、省电那一项；第 1 版、只管时钟、不许忽略

    def look():
        global _fine_clock
        nonlocal told
        busy = any(task.enabled for task in list(window.executor.onetime_tasks))
        if busy != _fine_clock and (clock.timeBeginPeriod if busy else clock.timeEndPeriod)(1) == 0:
            _fine_clock = busy
        way = getattr(getattr(window.executor, "device_manager", None), "capture_method", None)
        size = getattr(way, "_size", (0, 0))                    # 不问 width：它会当场去截一张
        if busy and not told and size[0]:
            import psutil
            logger.info(f"开跑：{os.cpu_count()} 个逻辑核心，内存 {psutil.virtual_memory().total / 2 ** 30:.0f} GB，画面 {size[0]}×{size[1]}，截图方法 {way.get_name()}")
        told = busy and (told or bool(size[0]))

    window._kibo_turns = timer = QTimer(window)
    timer.timeout.connect(look)
    timer.start(1000)


def install(window) -> None:
    if getattr(window, "_kibo_fixes", False):
        return
    window._kibo_fixes = True
    for fix in (stop_key, calm_run_bar, game_pages_first, ask_before_reset, reset_test_switches, plain_check_page, sweep_here, fair_turns,
                lambda one: QTimer.singleShot(SETTLE_MS, one, lambda: note_stalls(one))):
        try:
            fix(window)
        except Exception as error:                 # 框架换了版本也不能让窗口打不开，少一处修正而已
            logger.error(f"界面修正没装上：{error}")
