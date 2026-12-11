"""对 ok-script 界面的小修补（不改 .venv 里的框架源码）。"""


def install_theme_defaults(window_type, cfg):
    """沿用 ok 的主题切换和保存机制。只在没有主题偏好时提供深色默认值。"""
    original = window_type._system_accent
    if getattr(original, "_kibo_theme", False):
        return
    saved = cfg._read()
    if "theme" not in saved and not (saved.get("QFluentWidgets") or {}).get("ThemeMode"):
        cfg.theme_mode = "dark"  # 启动时只设内存默认值，不写玩家的配置文件

    def accent(window, color_type_name="Accent"):
        if cfg.theme_mode == "dark" and color_type_name == "Accent":
            from PySide6.QtGui import QColor
            return QColor("#38BDF8")
        return original(window, color_type_name)

    accent._kibo_theme = True
    window_type._system_accent = accent


def number_box_commits_while_typing():
    """ok 的数字框关了键盘跟踪：打完数字不按回车、直接点「开始」时新值没保存，
    任务读到的还是旧值（主人填了「从第几段开始」6，实际跑了 5）。打开键盘跟踪，边输入边保存。"""
    try:
        from ok.ui.qt.kit.inputs import NumberBox
    except ImportError:
        return
    if getattr(NumberBox, "_kibo_patched", False):
        return
    original = NumberBox.__init__

    def __init__(self, *args, **kwargs):
        original(self, *args, **kwargs)
        spin = getattr(self, "_spin", None)
        if spin is not None:
            spin.setKeyboardTracking(True)

    NumberBox.__init__ = __init__
    NumberBox._kibo_patched = True


def no_desktop_shortcut_by_default():
    """ok 默认每次启动都重建桌面快捷方式（GitHub #1：玩家不想要）。新装默认不建；
    已存过设置的玩家按自己的设置（设置 → 快捷方式 里可以关）。开始菜单快捷方式照旧。"""
    try:
        from ok.util import GlobalConfig as G
    except ImportError:
        return
    for table in ("_basic_options_default", "_shortcut_options_default"):
        defaults = getattr(G, table, None)
        if isinstance(defaults, dict) and G.CREATE_DESKTOP_SHORTCUT in defaults:
            defaults[G.CREATE_DESKTOP_SHORTCUT] = False


def apply():
    number_box_commits_while_typing()
    no_desktop_shortcut_by_default()
    from functools import wraps
    try:  # 网页版/无界面入口也会导入 src.config：没有 Qt 任务页就不打这个补丁
        from PySide6.QtWidgets import QApplication, QAbstractSpinBox
        from ok.ui.qt.tasks import tasks_page
    except Exception:
        return

    from ok.ui.qt.MainWindow import MainWindow, ui_config
    install_theme_defaults(MainWindow, ui_config)
    install_child_game_start()
    install_launcher_start()
    original = tasks_page.start_task
    if getattr(original, "_kibo_patched", False):
        return

    @wraps(original)
    def start_task(task, parent):
        widget = QApplication.focusWidget()
        while widget is not None:
            if isinstance(widget, QAbstractSpinBox):
                widget.interpretText()
                break
            widget = widget.parentWidget()
        return original(task, parent)

    start_task._kibo_patched = True
    tasks_page.start_task = start_task


_ai_keeper = None


def keep_ai_channel_open(executor):
    """主人 2026-12-10：本地端每次打开都要开着 AI 通道。勾了「程序打开时自动打开 AI 通道」和风险确认时，
    执行器空闲就打开 AI 通道；开始跑图等任务时通道自己让出，任务结束后这里再打开。"""
    global _ai_keeper
    from threading import Thread
    import time
    from src.tasks.AIControlTask import AUTO, RISK as AI_RISK
    if _ai_keeper is not None and _ai_keeper.is_alive():
        return

    def keeper():
        idle_since = None
        while not executor.exit_event.is_set():
            time.sleep(3)
            ai = executor.get_task_by_class_name("AIControlTask")
            if ai is None or ai.config.get(AUTO) is not True or ai.config.get(AI_RISK) is not True:
                continue
            busy = executor.current_task is not None or any(t.enabled for t in list(executor.onetime_tasks))
            if busy:
                idle_since = None
                continue
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since >= 5:
                ai.log_info("自动打开 AI 通道")
                ai.start()
                idle_since = None

    _ai_keeper = Thread(target=keeper, name="kibo-ai-keeper", daemon=True)
    _ai_keeper.start()


def install_child_game_start():
    from threading import Thread
    from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
    from src.kibo.game_launcher import LaunchPaused, RISK

    original = ChildSessionTab._apply_status
    if getattr(original, "_kibo_patched", False):
        return

    def apply_status(tab, status):
        original(tab, status)
        session = status.get("session")
        generation = tab._launch_generation
        key = (generation, session)
        if (not tab.view.is_connected or not tab._agent_ready or not session
                or status["agent"].get("session") != session
                or getattr(tab, "_kibo_prepared", None) == key):
            return
        manager = tab.device_manager
        executor = manager.executor
        if executor is None or executor.current_task:
            return
        task = executor.get_task_by_class_name("KiboRouteTask")
        if task is None or not task.config.get(RISK):
            return
        tab._kibo_prepared = key

        def active():
            return not tab._disposed and tab._launch_generation == generation and not executor.current_task

        def worker():
            try:
                task._prepare_game(manager, active)
                task.log_info("子会话游戏已进入大世界")
                keep_ai_channel_open(executor)
            except LaunchPaused:
                pass  # 跑图任务已记录原因
            except Exception as error:
                task.log_info(f"子会话游戏准备失败：{error}")

        Thread(target=worker, name="kibo-game-start", daemon=True).start()

    apply_status._kibo_patched = True
    ChildSessionTab._apply_status = apply_status


def install_launcher_start():
    """子会话自动开游戏：先走官方启动器（认到「启动游戏」才点），游戏窗口出现后再交给 ok 原流程。
    ok 原流程只会打开启动器（calculate_pc_exe_path），不会点按钮。Claude 2026-12-10"""
    from ok import og
    from ok.core.start_controller import StartController
    from src.kibo.game_launcher import LaunchPaused, RISK

    original = StartController._start_child_session
    if getattr(original, "_kibo_patched", False):
        return

    def start(controller, device, initial_refresh_done=False):
        manager = og.device_manager
        client = manager.child_session_client()
        executor = getattr(manager, "executor", None)
        task = executor.get_task_by_class_name("KiboRouteTask") if executor else None
        try:
            ready = client.try_call("ping") is not None
            missing = ready and not (client.try_call("window_info") or {}).get("exists")
        except Exception:
            missing = False
        if missing and task is not None and task.config.get(RISK):
            try:
                task._prepare_game(manager, lambda: True)
            except LaunchPaused:
                pass  # 原因已记在跑图日志，下面原流程会提示
            except Exception as error:
                task.log_info(f"启动器启动游戏失败：{error}")
        return original(controller, device, initial_refresh_done)

    start._kibo_patched = True
    StartController._start_child_session = start
