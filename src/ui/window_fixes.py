"""框架主窗口的几处小修正：停止键只管停止，顶栏不再有第二个「启动」，首页那组排在最上面，「重置配置」先问一句，
测试开关每次启动都关掉，收垃圾只在界面线程。只改窗口实例，不改 .venv 里的框架。换成新外壳以后由它接手。"""
from __future__ import annotations

import gc
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Slot

from ok import Logger

logger = Logger.get_logger(__name__)

# 开着就不跑图、只做一次测试的开关。上次测完忘了关的话，下次点「开始跑图」什么都不会发生。
TEST_ONLY = ("仅校准转向", "高度标定(调试)", "前进爬升对照(调试)", "低头测高实验(调试)", "放平重复性测试(调试)", "逐只坐骑标定(调试)")
SWEEP_MS, FULL_S = 1000, 1800.          # 多久看一眼要不要收垃圾；一直有任务在做时，最多隔这么久全收一遍


class _StopKey(QObject):
    """框架在自己的线程里发停止键的信号，这个对象住在界面线程，收到后才真正去停。"""

    @Slot()
    def pressed(self):
        from src.ui import actions
        names = [getattr(task, "name", "") for task in actions.stop_all()]
        logger.info("按了停止键：" + ("停止 " + "、".join(names) if names else "没有在做的事"))


def stop_key(window) -> None:
    """F9（设置里能换）只管停止，主人 2026-12-22 定。以前是暂停：暂停不松开前进键，角色会自己往前飞。没在跑时按了什么都不做。"""
    bar = window.run_bar
    window._kibo_stop_key = key = _StopKey(window)
    bar.toggle_requested.disconnect(bar.toggle_executor)
    bar.toggle_requested.connect(key.pressed)


def calm_run_bar(window) -> None:
    """顶栏的「启动」和首页的「开始跑图」长得像、结果不一样，平时藏起来。正在开游戏时留「取消」，任务被暂停时留「继续」。"""
    bar, refresh = window.run_bar, window.run_bar.refresh

    def calm():
        refresh()
        button, key = getattr(bar._state, "button", ""), bar.hotkey()
        resume = button == "start" and any(task.enabled for task in list(window.executor.onetime_tasks))
        bar.executor_button.setVisible(resume or button == "cancel")
        if resume:
            bar.executor_button.setText("继续")
        bar.executor_button.set_hint("")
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


def install(window) -> None:
    if getattr(window, "_kibo_fixes", False):
        return
    window._kibo_fixes = True
    for fix in (stop_key, calm_run_bar, game_pages_first, ask_before_reset, reset_test_switches, plain_check_page, sweep_here):
        try:
            fix(window)
        except Exception as error:                 # 框架换了版本也不能让窗口打不开，少一处修正而已
            logger.error(f"界面修正没装上：{error}")
