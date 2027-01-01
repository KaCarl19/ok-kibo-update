"""对 ok-script 界面的小修补（不改 .venv 里的框架源码）。"""

import json
import logging
import os
from pathlib import Path
import time

from src.kibo import child_apps, helper_trail, helpers_alive, kicked

bad_settings = []        # 这次打开，configs 里哪几份设置读不出来，界面上要说一声


def broken_settings_are_kept():
    """configs 里的设置坏了，框架自己读：别的编码当场打不开，写到一半的悄悄换成默认、把原来那份盖掉。
    换成：读不出来的改个名留在旁边，这次用默认的，界面上说一声。"""
    from ok.util import GlobalConfig, config

    def read(path):
        path = Path(path)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            if isinstance(data := json.loads(raw), dict):       # 给它原始字节，它自己认得出记事本存的那几种 UTF
                return data
        except ValueError:
            pass
        kept = path.with_name(f"{path.stem}.broken-{time.strftime('%Y%m%d-%H%M%S')}.json")
        logging.getLogger("ok.kibo.ok_patches").warning("设置 %s 读不出来，这次用默认的，坏的那份留作 %s", path.name, kept.name)
        bad_settings.append(path.stem)
        try:
            os.replace(path, kept)
        except OSError:
            logging.getLogger("ok.kibo.ok_patches").exception("坏的那份设置没能留下来")
        return None

    config.read_json_file = GlobalConfig.read_json_file = read


def install_theme_defaults(window_type, cfg):
    """沿用 ok 的主题切换和保存机制。只在没有主题偏好时提供深色默认值。"""
    original = window_type._system_accent
    if getattr(original, "_kibo_theme", False):
        return
    saved = cfg._read()
    if "theme" not in saved and not (saved.get("QFluentWidgets") or {}).get("ThemeMode"):
        cfg.theme_mode = "dark"  # 启动时只设内存默认值，不写玩家的配置文件

    def accent(window, color_type_name="Accent"):
        from PySide6.QtGui import QColor
        if getattr(window, "_kibo_shell", None) is not None:
            from src.ui import look               # 新外壳的主色是固定的，不跟 Windows 走：状态的颜色都是照它配的
            return QColor(look.color("accent"))
        if cfg.theme_mode == "dark" and color_type_name == "Accent":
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


KEYS_OUT_HERE = True          # 点进后台桌面那个小窗以后，组合键留在外面


def keys_stay_out_here(view_class):
    """框架连后台桌面时写着组合键都送进里面去（KeyboardHookMode 1）。平时「仅查看」开着，点不进去；关了它、点进去以后，外面占着的停止键、暂停键就收不到了。
    改成 0：和 Windows 自带的远程桌面开在窗口里时一样，普通的键照样送进去。只能在连上以前写；框架写完它那一句、去连以前，正好要叫一次 _sync_native_window。
    退回：KEYS_OUT_HERE 改成 False。"""
    sync = view_class._sync_native_window
    if getattr(sync, "_kibo_patched", False):
        return

    def _sync_native_window(self, *args, **kwargs):
        if KEYS_OUT_HERE and self._session_active and self._rdp is not None and not self.is_connected:
            try:
                self._rdp.SecuredSettings3.KeyboardHookMode = 0
            except Exception:                          # 写不进去就照旧，别耽误连
                logging.getLogger("ok.kibo.ok_patches").warning("组合键没能留在外面", exc_info=True)
        return sync(self, *args, **kwargs)

    _sync_native_window._kibo_patched = True
    view_class._sync_native_window = _sync_native_window


def no_desktop_shortcut_by_default():
    """ok 默认每次启动都重建桌面快捷方式（GitHub #1：玩家不想要）。新装默认不建；
    已存过设置的玩家按自己的设置（设置 → 快捷方式 里可以关）。什么时候建、建几次由 app_icons 管。"""
    try:
        from ok.util import GlobalConfig as G
    except ImportError:
        return
    for table in ("_basic_options_default", "_shortcut_options_default"):
        defaults = getattr(G, table, None)
        if isinstance(defaults, dict) and G.CREATE_DESKTOP_SHORTCUT in defaults:
            defaults[G.CREATE_DESKTOP_SHORTCUT] = False


def small_boxes_follow_the_theme():
    """问一句话的小弹窗：框架的样式只管字的颜色，底色还是 Windows 的。Windows 浅色、软件深色时，浅字压在浅底上，看不见（玩家 2026-12-24）。
    补在框架拼样式的那一处，凡是带样式的窗口弹出来的都有。"""
    from ok.ui.qt.kit import qss
    if getattr(qss.build_stylesheet, "_kibo_patched", False):
        return
    build = qss.build_stylesheet

    def build_stylesheet(theme):
        from src.ui import look
        ink = {name: look.color(name, theme.is_dark()) for name in ("surface", "text", "control", "control_hover", "line", "accent", "disabled")}
        return build(theme) + """
QMessageBox, QInputDialog {{ background: {surface}; }}
QMessageBox QPushButton, QInputDialog QPushButton {{ background: {control}; color: {text}; border: 1px solid {line}; border-radius: 6px;
    min-width: 72px; padding: 6px 14px; }}
QMessageBox QPushButton:hover, QInputDialog QPushButton:hover {{ background: {control_hover}; }}
QMessageBox QPushButton:default, QMessageBox QPushButton:focus, QInputDialog QPushButton:default, QInputDialog QPushButton:focus {{ border-color: {accent}; }}
QMessageBox QPushButton:disabled, QInputDialog QPushButton:disabled {{ color: {disabled}; }}
""".format(**ink)

    build_stylesheet._kibo_patched = True
    qss.build_stylesheet = build_stylesheet


BOX_S = 1.          # 识别完画的框，过了这么久就不再画到存下来的截图上


def _drop_old_boxes(ui_dict):
    now = time.time()
    for key, (_boxes, at, _color) in list(ui_dict.items()):
        if now - at > BOX_S:
            ui_dict.pop(key, None)
    return ui_dict


def old_boxes_stay_off_new_pictures():
    """存截图时会把刚识别到的字画上去。框架存图时不清旧的框，早先画面上认出的字就画到了后来的画面上，看着像认错了（GitHub #4）。
    只影响存下来的图：识别用的一直是当时那张画面。存图有两条路：任务里存的先排队，入队时筛；
    用户自己点的（截图按钮、Ctrl+Alt+S）不排队，直接拿 self.ui_dict 去画，画之前筛。"""
    from ok.core.screenshot import Screenshot
    if getattr(Screenshot.add_task, "_kibo_patched", False):
        return
    queue_it, draw_it = Screenshot.add_task, Screenshot.generate_screen_shot

    def add_task(self, *args, **kwargs):
        _drop_old_boxes(self.ui_dict)
        return queue_it(self, *args, **kwargs)

    def generate_screen_shot(self, frame, ui_dict, *args, **kwargs):
        if ui_dict is self.ui_dict:             # 排队的带的是入队时那一份，已经筛过，等了多久都不能再筛
            ui_dict = _drop_old_boxes(ui_dict.copy())
        return draw_it(self, frame, ui_dict, *args, **kwargs)

    add_task._kibo_patched = True
    Screenshot.add_task, Screenshot.generate_screen_shot = add_task, generate_screen_shot


def _guide_egg_practice(task, parent=None):
    """仅指引到原离线入口，不启用、恢复或排队任务。"""
    note = getattr(task, "egg_practice_hint", None)
    if not isinstance(note, str) or not note:
        return False
    task.log_info(note)
    if parent is not None:
        from ok.ui.qt.kit import show_toast
        show_toast(parent, note, duration=8000)
    return True


def install_egg_guard(controller_type):
    """ok 没有单任务免设备入口。关掉全局 start_exe 仍会刷新设备和调整窗口。"""
    from functools import wraps
    if getattr(controller_type.start, "_kibo_egg_guard", False):
        return

    def guard(original):
        @wraps(original)
        def guarded(self, task=None, *args, **kwargs):
            if _guide_egg_practice(self._resolve_task(task)):
                return False
            return original(self, task, *args, **kwargs)
        guarded._kibo_egg_guard = True
        return guarded

    direct = controller_type.do_start

    @wraps(direct)
    def do_start(self, task=None, exit_after=False, from_queue=False):
        # 无界面直接调用会先覆盖活动任务、清除取消信号，不能等到 _do_start 才拦。
        if not from_queue and _guide_egg_practice(self._resolve_task(task)):
            return False
        return direct(self, task, exit_after, from_queue=from_queue)

    # 编辑器和命令行可跳过任务页。入队前先挡住，执行前复查配置变化。
    # 已入队的请求保留框架 do_start 的 finally，由框架自行清掉本次排队标记。
    controller_type.start = guard(controller_type.start)
    controller_type.do_start = do_start
    controller_type._do_start = guard(controller_type._do_start)


# 连不上后台桌面时给用户看的。写法见 ui_state._spoken：怎么了。请做什么，再点开始。
_SESSION_CHANGED = "后台桌面刚才断开又重连了，先停下。请到「后台桌面」页看一眼，看到桌面了，再点开始。"
_SESSION_WAIT = "后台桌面还没登录进去。请到「后台桌面」页，看看是不是停在输密码那一步，填 Windows 的登录密码（不是 PIN），看到桌面了，再点开始。"
_SESSION_LATE = "后台桌面登录好了，是软件的助手没起来，和密码没关系。请到「后台桌面」页看一眼，软件会自己再起两次，还不行就点「再试一次」，等它起来了，再点开始。"
_SESSION_MUTE = "后台桌面登录好了，软件的助手起来过，现在不回话，和密码没关系。请到「后台桌面」页看一眼，软件会自己重新接，还不行就点「再试一次」，等它接上了，再点开始。"
_SESSION_UNSURE = "后台桌面说不准停在哪一步。请到「后台桌面」页看一眼画面，停在输密码的，填 Windows 的登录密码（不是 PIN），已经看到桌面的，点「再试一次」，再点开始。"
_SESSION_PERMISSION = "后台桌面里面的助手，权限和你设的不一样。请到「后台桌面」页点「停止」，再点「启动」，看到桌面了，再点开始。"
_SIGN_IN_S = 25.         # 平常十几秒就登录好。过了这么久还没有，多半停在输密码那一步，首页上说一声
_PASSWORD_S = 120.       # 停在输密码那一步，最多替他留着这么久不起助手
_PROBE_SLICE = 5.0


def _after_session_login(tab_type):
    """视图连通早于 Windows 登录完成，等用户环境就绪再交回原启动器。"""
    launch = getattr(tab_type, "_start_agent_launcher", None)
    if (not callable(launch) or not callable(getattr(tab_type, "_on_login_complete", None))
            or getattr(launch, "_kibo_after_login", False)):
        return

    login_complete = tab_type._on_login_complete

    def on_login_complete(tab, *args, **kwargs):
        # The launcher is allowed only from the UI-thread login signal. A
        # background status poll or a direct call cannot impersonate it.
        tab._kibo_login_signal = True
        return login_complete(tab, *args, **kwargs)

    def start(tab):
        from threading import current_thread, main_thread
        if current_thread() is not main_thread():
            return
        try:
            from PySide6.QtCore import QCoreApplication, QThread
            app = QCoreApplication.instance()
            if app is not None and QThread.currentThread() is not app.thread():
                return
        except ImportError:
            pass
        generation = getattr(tab, "_launch_generation", None)
        if getattr(tab, "_kibo_agent_generation", object()) != generation:
            tab._kibo_agent_generation = generation
            tab._kibo_agent_started = False
        status_session = getattr(tab, "_kibo_status_session", None)
        status_generation = getattr(tab, "_kibo_status_generation", None)
        status_fallback = (type(status_session) is int and status_session > 0
                           and status_generation == generation)
        if ((getattr(tab, "_kibo_login_signal", False)
             or (getattr(tab, "_logged_in", True) and not status_fallback)
             or status_fallback)
                and not tab._disposed and tab.view.is_connected
                and not getattr(tab, "_kibo_agent_started", False)):
            if status_fallback:
                try:
                    from ok.child_session import win_api
                    if (win_api.child_session_id() != status_session
                            or win_api.current_session_id() == status_session):
                        return
                except Exception:
                    return
            if getattr(tab, "_launching_agent", False) is True:     # 上一回登录起助手的还没走完：框架这时什么都不做就回来。先不算起过，等它走完，两秒一次的状态会再来
                tab._kibo_login_signal = False
                return
            tab._kibo_login_signal = False
            tab._kibo_status_session = None
            tab._kibo_status_generation = None
            tab._kibo_agent_started = True
            tab._kibo_launching = time.monotonic()          # 从这时起给它时间登记，没登记才由 helpers_alive 再起（_desk）
            return launch(tab)

    start._kibo_after_login = True
    on_login_complete._kibo_after_login = True
    tab_type._start_agent_launcher = start
    tab_type._on_login_complete = on_login_complete


def _fallback_agent_after_status(tab, status):
    """Start once from the UI status callback when RDP omitted login_complete.

    The status is produced by a background read, but this function is called from
    ``status_ready``'s UI-thread slot. It only forwards a known, currently active
    child session to ``_start_agent_launcher``. Unknown or stale sessions never
    reach the framework launcher.
    """
    if not isinstance(status, dict) or getattr(tab, "_disposed", False):
        return
    generation = getattr(tab, "_launch_generation", None)
    if getattr(tab, "_kibo_agent_generation", object()) != generation:
        tab._kibo_agent_generation = generation
        tab._kibo_agent_started = False
    if getattr(tab, "_kibo_agent_started", False) or not getattr(tab.view, "is_connected", False):
        return
    launcher = getattr(tab, "_start_agent_launcher", None)
    if not callable(launcher):
        # Test doubles and older host tabs may not expose the optional launcher.
        # Keep the status path observational for those objects instead of
        # turning a missing optional method into a polling-thread exception.
        return
    session = status.get("session")
    if type(session) is not int or session <= 0:
        return
    # 一次登录只起一回：停在输密码时就起掉，助手进不去，等他填好就没有人再起了。等久了照旧起，万一是 Windows 说错了
    if (child_apps.signed_in(child_apps.has_user(session), getattr(tab, "_logged_in", False) is True) is False
            and time.monotonic() - getattr(tab, "_kibo_began", float("-inf")) < _PASSWORD_S):
        return
    try:
        from ok.child_session import win_api
        if (win_api.child_session_id() != session
                or win_api.current_session_id() == session):
            return
    except Exception:
        return
    tab._kibo_status_session = session
    tab._kibo_status_generation = generation
    try:
        launcher()
    finally:
        tab._kibo_status_session = None
        tab._kibo_status_generation = None


def _desk(tab):
    """后台桌面现在的会话号，说给 helpers_alive 听：助手断了，它只往这里面补起。0 是正在登录、框架自己正在起；None 是没连着，绝不替用户登录。
    登录那一次照旧归上面那一层管，一次登录只起一回；这里只认它已经放行过的这一次登录。"""
    exiting = getattr(getattr(getattr(tab, "device_manager", None), "executor", None), "exit_event", None)
    if tab._disposed or exiting is not None and exiting.is_set():       # 软件正在退，后台桌面也跟着关
        return None
    if not tab.view.is_connected:
        return 0 if tab._starting else None
    now = time.monotonic()
    if tab._launching_agent:
        tab._kibo_launching = now
    if (not tab._agent_ready and now - getattr(tab, "_kibo_launching", -helpers_alive.UP_S) < helpers_alive.UP_S      # 框架刚起过，等它登记
            or not getattr(tab, "_kibo_agent_started", False) or getattr(tab, "_kibo_agent_generation", None) != tab._launch_generation):
        return 0
    from ok.child_session import win_api
    session = win_api.child_session_id()
    return session if session and session != win_api.current_session_id() else None


def _chosen(tab):
    """选的是在后台跑。换成用自己的桌面、后台还没关的，助手没起来就算了：再起会在他玩的时候弹 Windows 的询问。"""
    try:
        return tab.device_manager.uses_child_session() is not False
    except Exception:
        return True


def _inside(tab):
    """确定登录进后台桌面了。说不准的不算。"""
    from ok.child_session import win_api
    return child_apps.signed_in(child_apps.has_user(win_api.child_session_id()), getattr(tab, "_logged_in", False) is True) is True


def _note_user(tab):
    """助手没回话的时候，记下 Windows 说里面有没有人登录着，ui/desk.py 读它；停在哪一步变了，日志里留一句。在界面线程里叫。"""
    from src.ui import desk
    session = tab._status.get("session") if isinstance(tab._status, dict) else None
    if getattr(tab.view, "is_connected", False) is not True or tab._status.get("agent"):
        return
    tab._kibo_user = getattr(tab, "_launch_generation", 0), child_apps.has_user(session)
    stage, _game = desk.stage_of(tab)
    if (now := (tab._kibo_user, stage)) != getattr(tab, "_kibo_stage", None):
        tab._kibo_stage = now
        logging.getLogger("ok.kibo.ok_patches").info("后台桌面停在 %s：会话 %s（%s），Windows 说有人登录着=%s，画面控件报过登录完成=%s，助手起过=%s",
                                                     stage, session, tab._status.get("state"), tab._kibo_user[1], getattr(tab, "_logged_in", None), getattr(tab, "_kibo_agent_started", False))


def _watch_helpers(tab, asking):
    """「后台桌面」页每两秒叫一次，在界面线程里。问不到截图助手就请 helpers_alive 去看，断没断、起不起都归它。
    asking：上一次问的到现在还没有回话，这时页面上记着的还是更早的消息。"""
    keeper, now = helpers_alive.KEEPER, time.monotonic()
    if getattr(tab, "_kibo_keeper", None) is not keeper:
        tab._kibo_keeper, tab._kibo_asked = keeper, now
        keeper.allow(tab.project, lambda: _desk(tab), lambda: _inside(tab))
    if not asking:
        tab._kibo_asked = now
        if _linked(tab):
            keeper.fine(tab._status["session"])
        elif tab._status and not tab._status.get("agent") and _chosen(tab) and _desk(tab):
            keeper.doubt("「后台桌面」页连不上它")
    elif now - tab._kibo_asked > 5 and _chosen(tab):
        keeper.doubt("「后台桌面」页等了 5 秒没有回话")
    told = keeper.failed or keeper.news
    if told != getattr(tab, "_kibo_told", ""):
        tab._kibo_told = told
        if told:
            _toast(tab, told, "warning" if keeper.failed else "success")
    _helper_notice(tab)


def _toast(tab, text, tone):
    from ok.ui.qt.kit import show_toast
    from src.ui.floating import main_window
    window = main_window(tab)
    shell = getattr(window, "_kibo_shell", None)
    if shell is not None:
        shell.toast(text, tone)
    else:
        show_toast(window, text, tone=tone, duration=8000)


def _helper_notice(tab):
    """截图助手断着、没起来的时候，后台桌面页上先说这个，别的话等它接上再说。返回说没说。"""
    from src.ui import desk
    from src.ui.texts import t
    keeper = helpers_alive.KEEPER
    if keeper.broken and not keeper.never and _desk(tab):
        _child_notice(tab, keeper.failed.replace("请到「后台桌面」页", "请") or "后台桌面的助手断了，正在重新接上，不用关游戏", bool(keeper.failed))
        return True
    stage, _game = desk.stage_of(tab)
    if stage not in ("late", "unsure") or not _chosen(tab):
        return False
    helper = desk.helper_of(stage)
    if getattr(tab, "_kibo_steps", False) is True:                  # 头一次那几步摆在上面，写着同一件事，按钮也在那里
        _child_notice(tab)
    elif stage == "late" and not helper:                             # 还会自己再起，先不给按钮
        _child_notice(tab, t("child.helper_wait"), False)
    else:
        _child_notice(tab, desk.halfway(stage, helper, here=True), helper != "starting")
    return True


def _helper_not_in(tab, why):
    """登录那一次框架没把助手起起来。框架会把一整句英文弹给用户，换成人话；原话框架自己写进了日志。"""
    from src.ui.texts import t
    refused, inside = "cancelled" in why, _inside(tab)
    if refused:                                                     # Windows 问要不要允许，他点了「否」：等他自己点「再试一次」，不接着弹
        helpers_alive.KEEPER.declined()
    if not (refused and inside):                                    # 登录好了的那一种，KEEPER.failed 自己会弹出来
        _toast(tab, t("child.helper_not_in" if inside else "child.helper_outside"), "warning")


def _expected_child_elevated():
    """Read child-session permission from the user's host settings.

    ``DeviceManager.child_session_config`` is window configuration and does
    not carry the user's permission choice. A failed or malformed read keeps
    the conservative elevated-required behavior.
    """
    try:
        from ok.child_session import host
        value = host.settings().get("elevate", True)
    except Exception:
        return True
    return value if type(value) is bool else True


def _wait_route_agent(controller, manager, cancelled, tell=lambda text: None):
    """Observe one child-session agent without mutating the shared client. tell(一句话)：请用户去看看登录停在哪，不用看了就是空的。"""
    from src.kibo.game_launcher import DESK_LATE, DESK_SIGN_IN, DESK_UNSURE
    from src.ui import desk
    from ok import og
    from ok.child_session import win_api
    from ok.core.events import communicate

    started = time.monotonic()
    login_timeout = getattr(controller, "start_timeout", 60)
    if not isinstance(login_timeout, (int, float)) or login_timeout <= 0:
        login_timeout = 60
    registration_timeout = getattr(controller, "registration_timeout", 30)
    if not isinstance(registration_timeout, (int, float)) or registration_timeout <= 0:
        registration_timeout = 30
    login_deadline = started + login_timeout
    client = manager.child_session_client()
    exit_event = getattr(controller, "exit_event", None)
    expected_elevated = _expected_child_elevated()
    requested = False
    session = None
    registration_deadline = None
    reason, inside_at = _SESSION_WAIT, None
    log = logging.getLogger("ok.kibo.ok_patches")

    def reject(message):
        log.warning(
            "\u8dd1\u56fe\u542f\u52a8\u4e2d\u6b62\uff0c\u7b49\u5f85 %.1f \u79d2\uff0c%s", time.monotonic() - started, message)
        if message in (_SESSION_LATE, _SESSION_MUTE, _SESSION_PERMISSION):
            log.warning("助手的线索：%s", helper_trail.clues(getattr(client, "project_dir", ""), session))
        communicate.starting_emulator.emit(True, message, 0)
        return False

    def standing(now):
        """助手还没来的时候，人停在哪：(等着的时候说什么, 等不到了说什么)。没登录进去才提密码。"""
        nonlocal inside_at
        tab = getattr(getattr(og, "main_window", None), "child_session_tab", None)
        if requested and tab is not None and (away := desk.turned_away(tab)):        # 还没去连的那一眼，记着的是上一次的代码
            return away, away
        if session is None:
            return DESK_SIGN_IN, _SESSION_WAIT
        inside = child_apps.signed_in(child_apps.has_user(session), getattr(tab, "_logged_in", False) is True)
        inside_at = None if not inside else now if inside_at is None else inside_at
        if inside:                                      # 刚填好密码的，助手进去也要一会儿
            return "" if now - inside_at < helpers_alive.UP_S else DESK_LATE, _SESSION_LATE
        return (DESK_SIGN_IN, _SESSION_WAIT) if inside is False else (DESK_UNSURE, _SESSION_UNSURE)

    def active():
        return not cancelled() and not (exit_event is not None and exit_event.is_set())

    def bound(registration):
        current_id = win_api.child_session_id()
        return (type(current_id) is int and current_id == session
                and manager is og.device_manager
                and client is manager.child_session_client()
                and isinstance(registration, dict)
                and registration.get("session") == session
                and registration.get("elevated") is expected_elevated)

    def probe(deadline):
        """Use a fresh client and discard any result from an expired probe."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        project_dir = getattr(client, "project_dir", None)
        client_type = type(client)
        if not isinstance(project_dir, str) or not project_dir:
            # The framework AgentClient always exposes project_dir. This branch
            # exists only for old test doubles and never for production clients.
            if client_type.__module__ != "unittest.mock":
                return None
            probe_client = client
        else:
            try:
                probe_client = client_type(project_dir)
            except (TypeError, ValueError, OSError):
                return None
        generation = object()
        result = []

        def call():
            try:
                value = probe_client.try_call("ping")
            except Exception:
                value = None
            result.append((generation, value))

        if probe_client is client:
            # Test doubles have no shared socket or lock. Production never uses
            # this path because AgentClient.project_dir is always a string.
            return probe_client.try_call("ping")
        from threading import Thread
        worker = Thread(target=call, name="kibo-agent-probe", daemon=True)
        worker.start()
        # 助手接了连接却不回话时，一次探活最多占 _PROBE_SLICE 秒，下一轮换新连接再试。
        worker.join(min(_PROBE_SLICE, max(0.0, remaining)))
        if worker.is_alive() or not result:
            return None
        token, value = result[0]
        return value if token is generation else None

    while active():
        now = time.monotonic()
        if registration_deadline is None and now >= login_deadline:
            return reject(reason)
        if registration_deadline is not None and now >= registration_deadline:
            return reject(reason)
        current = win_api.child_session_id()
        if (manager is not og.device_manager
                or client is not manager.child_session_client()
                or (current is not None and (type(current) is not int or current <= 0
                                             or current == win_api.current_session_id()))):
            return reject(_SESSION_CHANGED)
        if current != session:
            # 刚停掉子会话就开始时，系统会先报告正在注销的旧会话，再换成新会话。
            # 这里只换等待对象。下面的接受条件仍然全部对着刚锁定的会话核对。
            if session is not None:
                if now >= login_deadline:
                    return reject(_SESSION_CHANGED)
                log.info("子会话由 %s 变为 %s，已等待 %.1f 秒，重新等待助手登记", session, current, now - started)
            session, registration_deadline = current, None
        info = client.agent_info() if session is not None else None
        here = isinstance(info, dict) and info.get("session") == session          # 上一次登录留下的登记不算
        ask, reason = ("", reason) if here else standing(now)
        tell("" if now - started < _SIGN_IN_S and ask in (DESK_SIGN_IN, DESK_LATE, DESK_UNSURE) else ask)      # Windows 已经说了不让进的，马上说
        if info is not None:
            if (type(info) is not dict or type(info.get("session")) is not int
                    or type(info.get("pid")) is not int or info["pid"] <= 0):
                return reject(_SESSION_CHANGED)
            if info["session"] == session:
                # 只有当前子会话的登记才算进入登记阶段。上一次会话留下的登记不计时，也不联系。
                if registration_deadline is None:
                    registration_deadline = max(login_deadline, now + registration_timeout)
                reason = (_SESSION_MUTE if info.get("elevated") is expected_elevated
                          else _SESSION_PERMISSION)
            if info["session"] == session and bound(info):
                deadline = registration_deadline or login_deadline
                reply = probe(deadline)
                if not active():
                    return False
                if time.monotonic() >= deadline:
                    return reject(reason)
                if reply is not None:
                    if (type(reply) is not dict or reply.get("ok") is not True
                            or type(reply.get("session")) is not int
                            or reply["session"] != session
                            or reply.get("elevated") is not expected_elevated
                            or not bound(info)):
                        return reject(_SESSION_CHANGED)
                    if not active():
                        return False
                    manager.do_refresh(True)
                    if not active():
                        return False
                    refreshed = client.agent_info()
                    if not isinstance(refreshed, dict) or not bound(refreshed):
                        return reject(_SESSION_CHANGED)
                    if time.monotonic() >= deadline:
                        return reject(reason)
                    log.info("子会话助手就绪，会话 %s，等待 %.1f 秒", session, time.monotonic() - started)
                    return True
        if not requested:
            if not active():
                return False
            requested = True
            communicate.child_session_connect.emit()
            communicate.starting_emulator.emit(False, None, int(login_timeout))
        deadline = registration_deadline or login_deadline
        delay = min(0.5, max(0, deadline - time.monotonic()))
        if exit_event is None:
            time.sleep(delay)
        elif exit_event.wait(delay):
            return False
    return False


def install_route_self_launch(controller_type):
    """后台桌面里还没开游戏时，由我们自己点启动器的「启动游戏」和标题页的「开始旅程」（camera.enter_world，约定见 docs/spec/start.md）。

    框架原流程只运行 launcher.exe 然后等游戏窗口，没人点「启动游戏」就会超时（主人 12-20、12-21 实测）。
    哪些归我们管看 _opens_game。助手离线时限时等待，超时停止。
    """
    original = getattr(controller_type, "_start_child_session", None)
    if not callable(original) or getattr(original, "_kibo_patched", False):
        return

    def start_child_session(self, device, initial_refresh_done=False):
        task = self.__dict__.get("_active_task")
        if _opens_game(task):
            from ok import og
            from ok.core.events import communicate
            from src.kibo.game_launcher import HERE, here_first
            manager = og.device_manager
            if task is not None and (code := here_first(manager)):          # 软件一打开自己来的那一回，他没点过开始，缘故由后台桌面页写
                logging.getLogger("ok.kibo.ok_patches").info("后台开不了游戏：原因=%s", code)
                communicate.starting_emulator.emit(True, HERE[code], 0)
                return False

            def tell(text):
                if hasattr(task, "asks"):                    # 跑图：首页照着它说（KiboRouteTask.asks）
                    task.asks = text

            def cancelled():
                return (self.__dict__.get("_active_task") is not task or task is not None and not _opens_game(task)
                        or getattr(self, "_cancelled", lambda: False)())

            try:
                if not _wait_route_agent(self, manager, cancelled, tell):
                    return False
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logging.getLogger("ok.kibo.ok_patches").warning("助手状态读取失败，%s", type(exc).__name__)
                communicate.starting_emulator.emit(True, _SESSION_UNSURE, 0)          # 没读成，不知道停在哪
                return False
            finally:
                tell("")
            window = manager.hwnd_window
            closed = window is None or window.exists is not None and not window.exists         # 自己桌面上的窗口回的是 1 和 0，不是真和假
            if closed:
                logging.getLogger("ok.kibo.ok_patches").info("游戏还没开，交给%s自己点启动器和进入游戏",
                                                             "跑图任务" if route_task_owns_child_wait(task) else "「回到大世界」")
            if closed or task is None:                      # 正点着启动器时，看上去也像「窗口在」
                if first := getattr(task, "world_first", None):
                    first()
                communicate.starting_emulator.emit(True, None, 0)
                return True
            if not window.exists:
                communicate.starting_emulator.emit(True, _SESSION_CHANGED, 0)
                return False
        return original(self, device, initial_refresh_done)

    start_child_session._kibo_patched = True
    controller_type._start_child_session = start_child_session


def _opens_game(task):
    """这一次归不归我们自己开游戏。task 是 None：没有指明任务，比如设置里开了「自动开游戏」，软件一打开框架就来开。
    勾了自动打开 AI 通道时，那也归我们，由后台桌面页交代（_world_first）：两边一起开，会抢着看同一个启动器。"""
    if task is None:
        from ok import og
        from src.kibo.camera import auto_session_enabled
        executor = getattr(og, "executor", None)
        return executor is not None and auto_session_enabled(executor.get_task_by_class_name("AIControlTask"))
    if type(task).__name__ == "AIControlTask":
        return task.config.get("我已了解键鼠模拟的封号风险") is True
    return route_task_owns_child_wait(task)


def route_launches_itself(task):
    """Whether the route owns child-session game preparation.

    Task wrappers and test/application subclasses are valid route tasks too.
    Older saved configurations do not contain the new opt-out key, so the
    automatic path stays enabled for them.
    """
    route_type = type(task)
    is_route = any(cls.__name__ == "KiboRouteTask" for cls in route_type.__mro__)
    config = getattr(task, "config", None) or {}
    return (is_route and config.get("我已了解键鼠模拟的封号风险") is True
            and config.get("自动启动并进入大世界", True) is True)


def route_task_owns_child_wait(task):
    """Whether the route task must own the child-session startup wait.

    The opt-out setting disables automatic clicks, but it must not hand the
    session back to the framework. The framework would launch the game
    executable directly and wait without the route task's fail-closed title
    checks. A risk-acknowledged route task therefore keeps ownership in both
    modes, while ``route_launches_itself`` continues to describe the click
    permission used by callers and tests.
    """
    route_type = type(task)
    is_route = any(cls.__name__ == "KiboRouteTask" for cls in route_type.__mro__)
    config = getattr(task, "config", None) or {}
    return is_route and config.get("我已了解键鼠模拟的封号风险") is True


def our_errors_reach_the_log():
    """框架只把名叫 ok 的日志写进文件。我们的模块按模块名记（src.…），不接过去的话，出了错一个字都留不下来
    （2026-12-22 实测：给 AI 的通道没开起来，日志里什么都没有）。"""
    ours = logging.getLogger("src")
    ours.parent = logging.getLogger("ok")
    ours.setLevel(logging.INFO)


def chinese_by_default():
    """没选过界面语言、电脑又不是中文系统的，框架自带的几页（后台桌面、设置）会是英文，和我们写的中文说明对不上。
    没选过的一律先用中文；选过的（写在 configs/ui_config.json 里）照他选的，设置里随时能换。"""
    try:
        from PySide6.QtCore import QLocale
        from ok.ui.qt.common.config import Language, cfg
    except ImportError:                     # 没有界面的入口
        return
    saved = cfg._read()
    if QLocale().language() != QLocale.Language.Chinese and not saved.get("language") and not (saved.get("MainWindow") or {}).get("Language"):
        cfg.language = Language.CHINESE_SIMPLIFIED


def chinese_buttons():
    """确认框、输入框右键里 Qt 自带的字换成中文（qt_words.py）。框架每换一次语言都重装它那一份，跟着它再装一回，排在它前面。"""
    try:
        from ok.ui.qt.util import app as framework
        from src.ui import qt_words
    except ImportError:                     # 没有界面的入口
        return
    original = framework.install_translator
    if getattr(original, "_kibo_patched", False):
        return

    def install_translator(app):
        locale = original(app)
        qt_words.install(app)
        return locale
    install_translator._kibo_patched = True
    framework.install_translator = install_translator


def use_our_agent():
    """后台桌面里的截图助手换成 src/kibo/child_session/agent.py 去起：框架那份会在换连接以后崩掉，缘故写在那个文件开头。"""
    from pathlib import Path
    from ok.child_session import host
    ours = str((Path(__file__).resolve().parents[1] / "kibo" / "child_session" / "agent.py").resolve())
    host.agent_script = lambda: ours
    from ok.child_session import launcher
    from src.kibo import child_logon
    helper_trail.follow(host.project_dir(), launcher)
    child_logon.follow(host.project_dir(), launcher)


def ocr_threads(cores=None):
    """识字用几个线程：4 个；逻辑核不到 8 个的取一半，给游戏留着。"""
    cores = cores or os.cpu_count() or 8
    return 4 if cores >= 8 else max(1, cores // 2)


def ocr_on_few_threads():
    """识字引擎编译的时候告诉它只用几个线程。不说的话它按大核的个数来，每个线程都要自己一块内存。
    只管 onnxocr 编的那两个模型（认得出是它：只有它写这一项），别的用 openvino 的不碰。"""
    from functools import wraps
    import openvino
    original = openvino.Core.compile_model
    if getattr(original, "_kibo_patched", False):
        return

    @wraps(original)
    def compile_model(self, model, device_name=None, config=None, **more):
        if device_name == "CPU" and "CPU_RUNTIME_CACHE_CAPACITY" in (config or {}):
            config = {"INFERENCE_NUM_THREADS": ocr_threads(), **config}
        return original(self, model, device_name, config, **more)
    compile_model._kibo_patched = True
    openvino.Core.compile_model = compile_model


def ocr_gives_memory_back():
    """识字引擎歇下来以后把内存还给系统（ocr_rest）。"""
    from functools import wraps
    from ok.task.TaskExecutor import TaskExecutor
    from src.kibo import ocr_rest
    original = TaskExecutor._create_ocr_lib
    if getattr(original, "_kibo_patched", False):
        return

    @wraps(original)
    def create(self, name):
        try:                                # 在这里才改：早了会替所有人把识字引擎先装进来
            ocr_on_few_threads()
        except Exception:                   # 少省一点内存，不能影响认字
            logging.getLogger("ok.kibo.ocr").warning("识字的线程数没改成", exc_info=True)
        return ocr_rest.watch(original(self, name))
    create._kibo_patched = True
    TaskExecutor._create_ocr_lib = create


def bitblt_lets_others_run():
    """BitBlt 截图时把整屏搬出来那一句（pywin32 的 GetBitmapBits）一直攥着 Python 的锁，4K 一张要让整个软件停十几毫秒。
    换成 ctypes 叫同一个系统函数，它会放锁，搬出来的逐字节一样。别的照框架原来的做，约定见 docs/spec/ui-shell.md「不让界面卡」。"""
    import ctypes
    import numpy as np
    from ok.device.capture_methods import bitblt, bitblt_utils as utils
    win32gui, win32ui = utils.win32gui, utils.win32ui
    gdi = ctypes.WinDLL("gdi32")
    gdi.GetBitmapBits.argtypes = ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p

    def capture_by_bitblt(context, hwnd, width, height, x, y, render_full_content):
        if min(hwnd, width, height) <= 0:
            utils.logger.error(f"截图的窗口或大小不对：hwnd={hwnd}, w={width}, h={height}")
            return None
        try:
            if (context.last_hwnd, context.last_width, context.last_height) != (hwnd, width, height):
                if context.last_hwnd > 0:
                    utils.clean_up_bitblt(context)
                context.last_hwnd = hwnd                        # 先记下，中途出错才还得掉 window_dc
                context.window_dc = win32gui.GetWindowDC(hwnd)
                context.dc_object = win32ui.CreateDCFromHandle(context.window_dc)
                context.compatible_dc = context.dc_object.CreateCompatibleDC()
                context.bitmap = win32ui.CreateBitmap()
                context.bitmap.CreateCompatibleBitmap(context.dc_object, width, height)
                context.last_width, context.last_height = width, height
            if render_full_content:
                ctypes.windll.user32.PrintWindow(hwnd, context.dc_object.GetSafeHdc(), utils.PW_RENDERFULLCONTENT)
            context.compatible_dc.SelectObject(context.bitmap)
            context.compatible_dc.BitBlt((0, 0), (width, height), context.dc_object, (x, y), utils.win32con.SRCCOPY)
            image = np.empty((height, width, utils.BGRA_CHANNEL_COUNT), np.uint8)       # 每张新开：上一张可能还有人在看
            if gdi.GetBitmapBits(int(context.bitmap.GetHandle()), image.nbytes, image.ctypes.data) != image.nbytes:
                raise OSError("画面没取全")
            return image
        except Exception as error:
            utils.logger.warning(f"BitBlt 截图出错：{error}")
            utils.clean_up_bitblt(context)
            return None

    bitblt.capture_by_bitblt = utils.capture_by_bitblt = capture_by_bitblt


def touch_guards_sleep():
    """框架给每个能用手指滑的页面装一个管整个软件的过滤器，滑完那一下不当成点击。它是 Python 写的，每个控件的每个事件都要过一遍，后台一忙，点一页就要等几百回锁。
    只有手指在滑的时候才用得上：开始滑时装上，松了手、停稳了就卸下。"""
    from PySide6.QtWidgets import QApplication, QScroller
    from shiboken6 import isValid
    from ok.ui.qt.util import touch_scroll
    guard = touch_scroll._TouchScrollClickGuard
    moved, sift = guard._on_state_changed, guard.eventFilter

    def _on_state_changed(self, state):
        moved(self, state)
        if self.dragged:
            QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        eaten = sift(self, obj, event)
        if not self.dragged and isValid(self.scroller) and self.scroller.state() == QScroller.State.Inactive:
            QApplication.instance().removeEventFilter(self)
        return eaten

    guard._on_state_changed, guard.eventFilter = _on_state_changed, eventFilter


def mica_waits_for_the_drag():
    """默认背景（亚克力）的底子是照着桌面壁纸画的，框架每挪一步就把它整个重画一遍。改成停手 0.15 秒再画一次。"""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QWidget
    from ok.ui.qt.kit.window import KitWindow

    def _mica_redraw(self):
        self.update(self._mica_region())

    def moveEvent(self, event):
        QWidget.moveEvent(self, event)
        if self._draws_mica():
            if getattr(self, "_mica_timer", None) is None:
                self._mica_timer = QTimer(self, singleShot=True, interval=150)      # 窗口没了它跟着没
                self._mica_timer.timeout.connect(self._mica_redraw)
            self._mica_timer.start()

    KitWindow._mica_redraw, KitWindow.moveEvent = _mica_redraw, moveEvent


def window_never_waits_for_the_helper():
    """后台桌面里的游戏开没开、多大，框架每次都现问那边的助手：没连上一问干等两秒，助手卡住了最多十五秒。界面线程每半秒看一次，
    后台桌面刚连上的十几秒里窗口就一直动不了（2026-12-26 实机量到，一卡 1 到 4 秒）。界面线程只拿上回问到的，过期了叫别的线程去问；别的线程照旧现问。"""
    from threading import Thread, current_thread, main_thread
    from ok.device.capture_methods import child_session
    Window = child_session.ChildSessionWindow
    ask = Window.info
    if getattr(ask, "_kibo_patched", False):
        return

    def info(self, refresh=False):
        if current_thread() is not main_thread():
            return ask(self, refresh)
        if (refresh or time.monotonic() - self._info_time > child_session.INFO_TTL) and not self.__dict__.get("_kibo_asking"):
            self._kibo_asking = True

            def go():
                try:
                    ask(self, True)
                finally:
                    self._kibo_asking = False
            try:
                Thread(target=go, name="kibo-ask-helper", daemon=True).start()
            except RuntimeError:                # 软件正在退
                self._kibo_asking = False
        return self._info

    info._kibo_patched = True
    Window.info = info


def apply():
    window_never_waits_for_the_helper()
    our_errors_reach_the_log()
    ocr_gives_memory_back()
    broken_settings_are_kept()
    use_our_agent()
    from ok.core.start_controller import StartController
    install_egg_guard(StartController)
    install_route_self_launch(StartController)
    chinese_by_default()
    chinese_buttons()
    number_box_commits_while_typing()
    no_desktop_shortcut_by_default()
    old_boxes_stay_off_new_pictures()
    bitblt_lets_others_run()
    from functools import wraps
    try:  # 网页版/无界面入口也会导入 src.config：没有 Qt 任务页就不打这个补丁
        from PySide6.QtWidgets import QApplication, QAbstractSpinBox
        from ok.ui.qt.tasks import tasks_page
    except Exception:
        return

    from ok.ui.qt.MainWindow import MainWindow, ui_config
    from ok.ui.qt.shell import run_bar
    from src.ui import app_icons, hotkeys
    app_icons.install()
    small_boxes_follow_the_theme()
    touch_guards_sleep()
    mica_waits_for_the_drag()
    hotkeys.install(run_bar)
    install_theme_defaults(MainWindow, ui_config)
    install_start_page(MainWindow)
    install_child_login_items()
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
        if _guide_egg_practice(task, parent):
            return
        # 号被退出来以后，用户自己点的开始才放行（kicked.py）。外面的 AI 也走到这里，它来的时候 ai_door 先问过拦没拦着。
        # 暂停以后接着跑的不算：那一趟停在哪、怎么停，由它自己说。头一次跑要先看一段说明的，他点了取消也不算
        enters = getattr(task, "ENTERS_GAME", False)                    # 三维路线预检这类不进游戏的，点了不算
        asks = getattr(task, "first_run_alert", None) and not task.config.get("_first_run_alert")

        def going():                            # 放行只管这一次：在等游戏打开，或者已经在做。没开成、停了、做完了，都不算了
            return task.enabled or tasks_page.start_pending(task) or ""
        if enters and not asks and not (getattr(task, "enabled", False) and getattr(task, "paused", False)):
            kicked.go_on(going)
        _plan_the_new_way(task)
        done = original(task, parent)
        if enters and asks and task.config.get("_first_run_alert"):
            kicked.go_on(going)
        return done

    start_task._kibo_patched = True
    tasks_page.start_task = start_task


def _plan_the_new_way(task):
    """从任务列表那一页点开始的，不经过 actions：选着「让软件规划」的，也照首页那样借成整图、只飞没看过的。不借的话跑的是停用了的老规划。
    只量不跑的、暂停着接着跑的不借。没开成的，那边自己会还（actions._tick）。"""
    from src.ui import actions
    from src.ui.window_fixes import TEST_ONLY
    if (type(task).__name__ == "KiboRouteTask" and task is actions._task() and not (task.enabled and task.paused)
            and not any(task.config.get(key) is True for key in TEST_ONLY) and (route := actions.planned())):
        actions._borrow(task, {**route, actions.FIRST: 1})          # 上回「接着第几段」留下的段号不能带进来：现排的几段是另一套


_ai_keeper = None
_ai_hold = False         # 按过停止：AI 通道先不自己打开，等人手动打开过一次


def hold_ai_channel():
    global _ai_hold
    _ai_hold = True


def _ai_held(task):
    """还要不要拦着 AI 通道自己打开。停止以后几秒它又自己打开、接着操作，就等于没停。"""
    global _ai_hold
    if _ai_hold and task.enabled:
        _ai_hold = False
    return _ai_hold


def _child_notice(tab, text="", again=False):
    """后台桌面页上的一行字。again：旁边放一个「再试一次」。只在界面线程里叫。"""
    row = getattr(tab, "_kibo_notice", None)
    if row is None and text and hasattr(tab, "info_label"):
        from PySide6.QtWidgets import QHBoxLayout, QWidget
        from ok.ui.qt.kit.buttons import Button
        from ok.ui.qt.kit.labels import Label
        row = tab._kibo_notice = QWidget(tab)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        row.note = Label("", "body", row, word_wrap=True)
        row.retry = Button("再试一次", size="small", parent=row)
        row.retry.setToolTip("把刚才没做成的那一步再做一次。登录、更新、付费的地方都不会替你点。")
        row.retry.clicked.connect(lambda: _try_again(tab))
        layout.addWidget(row.note, 1)
        layout.addWidget(row.retry)
        tab.layout().insertWidget(tab.layout().indexOf(tab.info_label)+1, row)
    if row is not None:
        row.note.setText(text)
        row.retry.setEnabled(again)
        row.retry.setVisible(again)
        row.setVisible(bool(text))


def _linked(tab):
    """后台桌面连着，助手也在里面。"""
    session = tab._status.get("session")
    return (type(session) is int and session > 0 and not tab._disposed and tab._agent_ready and tab.view.is_connected
            and (tab._status.get("agent") or {}).get("session") == session)


def _world_first(tab):
    """软件打开时先把游戏带进大世界，再打开 AI 通道（docs/spec/start.md）。后台桌面页每报一次状态看一眼，每连上一次最多带一回。
    有人先用了游戏、他点过停止，这一回就不去碰游戏了，通道照旧等空下来再开。没做成的，把缘故写在这一页上等他点「再试一次」。"""
    from src.kibo.camera import auto_session_enabled
    from src.ui.actions import stopped_at
    if _helper_notice(tab):
        return
    manager, generation = tab.device_manager, tab._launch_generation
    executor = manager.executor
    task = executor.get_task_by_class_name("AIControlTask") if executor is not None else None

    def bound():
        return (_linked(tab) and tab._launch_generation == generation and manager.executor is executor
                and not executor.exit_event.is_set() and manager.uses_child_session())

    if not auto_session_enabled(task) or not bound():
        return _child_notice(tab)
    if kicked.held() is not None:               # 号被退出来了：不碰游戏，也不开通道，等他自己点
        from src.kibo.game_launcher import SignedOut, try_again
        busy = _in_use(executor)                # 停下来的那一趟还在收尾，或者开着别的任务：这时点了不算数，先不给按钮
        return _child_notice(tab, try_again(SignedOut(kicked.told())) + "还有任务没停下来，等它停好再点。" * busy, not busy)
    # stop：连上那一刻，最近一次停止是什么时候（第一次连上按软件打开时算）。errand：None 还没交代，False 这一回不做了
    seen, stop, errand = getattr(tab, "_kibo_world", (None, None, None))
    if seen != generation:
        seen, stop, errand = generation, stopped_at() if hasattr(tab, "_kibo_world") else None, None
    undone = not errand or errand.report is not None and not errand.report.ok
    if undone and _in_use(executor, besides=task if errand else None) or not errand and stopped_at() != stop:
        errand = False
    if errand is None and not _busy(executor) and not _ai_held(task) and not task.offer_errand("world"):
        errand = task.errand
    tab._kibo_world = seen, stop, errand
    report = errand.report if errand else None
    if errand and report is None:
        _child_notice(tab, "。".join(filter(None, ("正在把游戏带进大世界", errand.said))))
    elif report is not None and not report.ok and not task.enabled:          # 任务还在收尾的，等它收完再说
        _child_notice(tab, report.text, True)
    else:
        _child_notice(tab)
    if errand is False or report is not None and report.ok:
        keep_ai_channel_open(executor, bound)


def _try_again(tab):
    """用户点了「再试一次」。之前按过停止的，也不再拦着。"""
    global _ai_hold
    from src.ui import desk
    if helpers_alive.KEEPER.failed or desk.stage_of(tab)[0] in ("late", "unsure"):
        helpers_alive.KEEPER.again()
        _helper_notice(tab)
        return
    from src.ui.actions import stopped_at
    _ai_hold, tab._kibo_world, asked, stop = False, (None, None, None), time.monotonic(), stopped_at()

    def going():                                # 放行只管这一回：还没交代出去（一直连不上的，过几分钟就不算了；又点了停止的也不算），或者正在做
        errand = tab._kibo_world[2]
        if not errand:
            return errand is None and stopped_at() == stop and time.monotonic() - asked < kicked.FRESH_S
        return errand.report is None or errand.report.text
    kicked.go_on(going)
    _world_first(tab)


START_PAGES_MS = 700  # 等框架第一次显示后的那一轮（500 毫秒）忙完，再摆出上次开着的小窗
DOOR_MS = 4000           # 窗口出来这么久以后，才去开给 AI 的通道


def dress(window):
    """主窗口建好以后穿上外壳。新外壳没装上会自己还原，这次就用旧界面。哪一样出错都不能让窗口打不开。"""
    from PySide6.QtCore import QTimer

    def safely(what, call):
        try:
            return call()
        except Exception:
            logging.getLogger("ok.kibo.ok_patches").exception("%s没装上", what)

    def new_shell():
        from src.ui.panels.shell import install
        return install(window)

    def guide(near=None):
        from src.ui.GuideTab import install_guide
        install_guide(window, near=near)

    def door():
        from src.ui.ai_door import Door
        window._kibo_door = Door(window)
        window._kibo_door.start(getattr(window, "exit_event", None))

    def who():
        from src.ui.account_watch import install as install_account
        return install_account(window)

    def version():
        from threading import Event, Thread
        from ok import og
        from src.kibo.game_launcher import watch_version
        from src.tasks.AIControlTask import rest_digits
        Thread(target=watch_version, args=(lambda: og.device_manager, getattr(window, "exit_event", None) or Event(), rest_digits), name="kibo-game-version", daemon=True).start()

    from src.ui.mode import install as install_mode
    from src.ui.window_fixes import install as install_fixes
    safely("界面修正", lambda: install_fixes(window))
    def reach():
        from src.kibo import scan_auto
        scan_auto.start()

    safely("扫描范围", reach)
    safely("认游戏号", who)               # 赶在开始定位之前：没认准是哪个号的时候，看到的奇波先攒着
    QTimer.singleShot(DOOR_MS, window, lambda: safely("给 AI 的通道", door))      # 等窗口画出来再说，不拖慢打开
    QTimer.singleShot(DOOR_MS, window, lambda: safely("看游戏是哪一版", version))
    mode = install_mode(window)
    if mode is not None and not mode.old:
        shell = safely("新外壳", new_shell)
        if shell is not None:
            safely("新手引导", lambda: guide(shell.strip.say))
            QTimer.singleShot(START_PAGES_MS, window, shell.arrange)
            return
        mode.fell_back()
    safely("新手引导", guide)
    if mode is None or safely("「简易｜进阶」", mode.dress_old):
        from src.ui.floating import start as start_pages
        QTimer.singleShot(START_PAGES_MS, window, lambda: start_pages(window))


def install_start_page(window_type):
    original = getattr(window_type, "startup_task_tab", None)
    if not callable(original) or getattr(original, "_kibo_patched", False):
        return

    def start_page(window):
        if getattr(window, "run_bar", None) is not None and not getattr(window, "_kibo_dressed", False):
            # 框架此时已构造导航和工具栏。等主窗口初始化结束后再穿外壳。
            from PySide6.QtCore import QTimer
            window._kibo_dressed = True
            QTimer.singleShot(0, window, lambda: dress(window))
        if window.config.get("kibo_start_page") and not getattr(window, "_kibo_start_shown", False):
            window._kibo_start_shown = True
            for page in window._pages.values():
                if type(page).__name__ == "HomeTab":
                    return page
            from src.ui.PatrolTab import PatrolTab
            for page in window._pages.values():
                if isinstance(page, PatrolTab):
                    return page
            for page in window._pages.values():
                if type(page).__name__ == "DailyPatrolTab":
                    return page
        return original(window)

    start_page._kibo_patched = True
    window_type.startup_task_tab = start_page


def _in_use(executor, besides=None):
    """有任务在做，或者点了开始、还在等游戏打开。besides：不算这一个。"""
    from ok import og
    pending = getattr(getattr(getattr(og, "app", None), "start_controller", None), "is_task_pending", lambda task: False)
    return any(item is not besides and (item.enabled or pending(item) is True) for item in list(executor.onetime_tasks))


def _busy(executor):
    return executor.current_task is not None or getattr(executor, "exclusive_owner", None) is not None or _in_use(executor)


def _ai_waits(executor, ai):
    """现在还不该自己打开 AI 通道：有事在做，按过停止还没人亲手打开过，或者号被退出来、用户还没再点开始。"""
    return _ai_held(ai) or kicked.held() is not None or _busy(executor)       # 先看打开过没有：通道开着就算在忙，倒过来就永远问不到


def keep_ai_channel_open(executor, bound):
    """主人 2026-12-10：本地端每次打开都要开着 AI 通道。勾了「程序打开时自动打开 AI 通道」和风险确认时，
    执行器空闲就打开 AI 通道；开始跑图等任务时通道自己让出，任务结束后这里再打开。已经有一条线看着就不再开。"""
    global _ai_keeper
    from threading import Thread
    import time
    from src.kibo.camera import auto_session_enabled
    if not bound() or _ai_keeper is not None and _ai_keeper.is_alive():
        return

    def keeper():
        from src.kibo.map_service import MapService
        idle_since = None
        while bound() and _ai_keeper is thread:
            time.sleep(3)
            if not bound() or _ai_keeper is not thread:
                return
            ai = executor.get_task_by_class_name("AIControlTask")
            if not auto_session_enabled(ai):
                return
            if _ai_waits(executor, ai):
                idle_since = None
                continue
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since >= 5:
                MapService.ensure_running()         # 通道要读定位。等大地图页开起来最多 10 秒，等完再核对一遍
                ai.log_info("自动打开 AI 通道")
                if bound() and _ai_keeper is thread and not _busy(executor) and auto_session_enabled(ai):
                    ai.start()
                idle_since = None

    thread = Thread(target=keeper, name="kibo-ai-keeper", daemon=True)
    _ai_keeper = thread
    thread.start()


def _why_not_in(tab):
    """后台桌面登录没进去：人在别的页上，也看得到为什么、下一步按什么。首页那几步摆在眼前的，外壳会收掉它。"""
    from ok.ui.qt.kit import show_toast
    from src.ui import desk
    words, button, do, arg = desk.why_not(desk.read(tab))

    def go():
        if do == "desk_login" and arg != "blank":
            return tab.start_session()
        if arg == "blank" or tab._kibo_signin == "saved":            # 存着的那个进不去，先忘掉，不然又拿它去试
            tab.forget_password()
        tab.start_session(ask_password=do == "desk_password")
    tab._clear_error_toast()
    tab._error_toast = show_toast(tab, words, tone="warning", duration=0, action=(button, go))


def install_child_login_items():
    from threading import Thread
    from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
    from ok.ui.qt.child_session.rdp_view import RdpView
    from src.ui.desk import remember

    from src.kibo import startup_apps
    startup_apps.install()
    keys_stay_out_here(RdpView)
    _after_session_login(ChildSessionTab)
    original = ChildSessionTab._apply_status
    if getattr(original, "_kibo_patched", False):
        return

    def apply_status(tab, status):
        original(tab, status)
        remember(tab)
        _note_user(tab)
        _fallback_agent_after_status(tab, status)
        key = tab._launch_generation, status.get("session")
        if _linked(tab) and getattr(tab, "_late_startup_checked", None) != key:
            tab._late_startup_checked = key
            from src.kibo.child_startup import POLICY, follow_login
            if POLICY.is_file():
                from ok.child_session import host
                Thread(target=follow_login, args=(host.project_dir(), key[1]),
                       name="kibo-child-startup", daemon=True).start()
        _world_first(tab)

    apply_status._kibo_patched = True
    ChildSessionTab._apply_status = apply_status

    def tab_live(tab):
        return getattr(tab, "_starting", False) is True or getattr(getattr(tab, "view", None), "is_connected", False) is True

    if (begin := getattr(ChildSessionTab, "start_session", None)) is not None:
        def start_session(tab, *args, **more):
            """登录之前先让 Windows 准许开。点「启动」、点开始跑图、软件自己连，都从这一处过。开不了的，框架自己会说。"""
            from src.kibo.child_apps import allow_desktop
            if why := allow_desktop():
                logging.getLogger("ok.kibo.ok_patches").warning("Windows 的子会话没有打开，开不了后台桌面：%s", {"admin": "不是管理员"}.get(why, "Windows 不让"))
            idle = not tab_live(tab)
            done = begin(tab, *args, **more)
            if idle and tab_live(tab):                      # 真的去登录了。密码那个框点了取消的不算，还停在原来那一步
                tab._kibo_began, tab._kibo_signin, tab._kibo_code = time.monotonic(), "", 0
                helpers_alive.KEEPER.login()
            return done
        ChildSessionTab.start_session = start_session
    if (dropped := getattr(ChildSessionTab, "_on_disconnected", None)) is not None:
        def on_disconnected(tab, reason):
            """登录没进去的，记下拿没拿密码去试、Windows 给的代码（ui/desk.py 读它）。框架不管哪一种都弹一句「填密码」，换成照代码说的那句。"""
            asked = tab._starting and not tab._logged_in
            why = "saved" if asked and tab._used_saved_password else "password" if asked and tab._tried_passwordless else ""
            dropped(tab, reason)
            tab._kibo_signin, tab._kibo_code = why, int(reason)
            if why:
                _why_not_in(tab)
        ChildSessionTab._on_disconnected = on_disconnected
    if hasattr(ChildSessionTab, "_on_agent_launch_failed"):
        def on_agent_launch_failed(tab, why):
            if not tab._disposed:
                _helper_not_in(tab, why)
        ChildSessionTab._on_agent_launch_failed = on_agent_launch_failed
    if (opened := getattr(ChildSessionTab, "_maybe_auto_start", None)) is not None:
        def maybe_auto_start(tab):
            """软件打开时自己连后台桌面，只给选了在后台跑的人。按过「上一步」、又退回「还没选」的，这一次打开就不再自己连：
            等他选了后台再连，就成了没点「登录」自己去登录。跑过图的不拦，首页认他在哪跑，照的也是这一条（ui_state 的 Facts.where）。"""
            from src.ui import actions, mode
            if not getattr(tab, "_auto_start_checked", True):
                setup = (mode._prefs or mode.Prefs(mode.PATH)).data.get("setup")
                if isinstance(setup, dict) and "where" in setup and not setup["where"] and not actions.run_index().ran_before:
                    tab._auto_start_checked = True
            opened(tab)
        ChildSessionTab._maybe_auto_start = maybe_auto_start
    if (ask := getattr(ChildSessionTab, "refresh", None)) is None:
        return

    def refresh(tab):
        asking = tab._refreshing
        ask(tab)
        try:
            _watch_helpers(tab, asking)
        except Exception:                          # 这里出错不能让页面停住不刷新
            logging.getLogger("ok.kibo.ok_patches").exception("看助手时出错")

    ChildSessionTab.refresh = refresh
