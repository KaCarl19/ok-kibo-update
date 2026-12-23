"""原生「AI 接入」页。只展示内存中的状态，连接发现仅出现在说明文字里。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QVBoxLayout
from ok import og
from ok.ui.qt.kit import Button, Card, Label, Pill, StatusDot
from ok.ui.qt.widget.CustomTab import CustomTab
from ok.util.GlobalConfig import ENABLE_MCP_SERVER

from src.tasks.AIControlTask import AUTO, PAID, RISK
from src.ui.floating import main_window


def _names(window: object | None) -> tuple[str, str, str]:
    """任务那一页叫什么、MCP 开关在哪、自动跑图的设置去哪找。新外壳里叫法不一样，MCP 开关还没有新家，要改得先用回旧界面。"""
    if getattr(window, "_kibo_shell", None) is None:
        return "任务", "「设置 → 开发者」", "「任务」页"
    return "任务列表", "旧界面的「设置 → 开发者」", "左栏"


def connection_instructions(tasks: str = "任务", switch: str = "「设置 → 开发者」") -> str:
    """固定提示词，只有两处叫法跟着界面走。不要在这里插入任何运行时值或连接发现结果。"""
    return f"""请作为我的本机 Agent 接入 ok-kibo，只读检查。通道运行不代表你有任务权限。

【怎么连】
1. 先由我核对「AI 接入」。仅使用 MCP 查看任务列表时，无需运行操控任务。需本地操控通道时，由我在「{tasks} → AI 操控通道」自行勾选键鼠风险确认，保持「允许操作氪金内容」关闭并运行任务。使用子会话时由我先检查连接。权限不明或允许付费时停止。
2. 仅在我已启用 MCP 时，使用本机已安装的 ok 框架调用 ok.core.mcp_server.discover_mcp_servers(当前应用目录)。只接受唯一、属于该目录、与当前应用进程 PID 和启动时间相符的本机回环 /mcp 地址。无结果、多实例、进程不符或无法确认时停止，不扫描端口。
3. 凭据只在本地进程内用于 Bearer 认证，用返回的地址建立 Streamable HTTP 会话，只调用 list_tasks。仅当我同意读取定位且已确认默认本地通道与工具属于同一实例时，才可在本机使用 tools/kibo_ctl.py 的 state。不要打印或转发发现结果、凭据、坐标、路径、截图或任务清单原文。
4. 禁止调用 run_code，它可用当前账户权限执行代码并抢占通道。不要启动或重载任务、改设置、操作游戏或付费。只汇报脱敏状态。

【怎么停】
立即停止发送请求，关闭自己的 MCP 客户端连接。超时或回执不明时不要重发。由我在「{tasks} → AI 操控通道」点「停止」。若不希望自动重开，由我取消「程序打开时自动打开 AI 通道」。MCP 独立开关位于{switch}，需要时由我关闭。"""


def _write_clipboard(text: str) -> None:
    """把脱敏说明交给 Qt 剪贴板，便于测试替换为内存写入器。"""
    clipboard = QApplication.clipboard()
    if clipboard is None:
        raise RuntimeError("Qt 剪贴板不可用")
    clipboard.setText(text)


@dataclass(frozen=True, slots=True)
class AgentStatus:
    """只含界面用的固定短语，不保存任务对象或原始配置。"""

    ai: str
    authorization: str
    child_session: str
    paid: str
    mcp: str
    guidance: str
    automatic: bool


def _read(source: object, key: str, default: object = None) -> object:
    """刷新可能恰逢框架重载或控件销毁，单项取值失败不保留旧状态。"""
    try:
        return getattr(source, key, default)
    except (AttributeError, RuntimeError, TypeError, OSError):
        return default


def _task(executor: object | None) -> object | None:
    try:
        getter = getattr(executor, "get_task_by_class_name", None)
        return getter("AIControlTask") if callable(getter) else None
    except (AttributeError, KeyError, RuntimeError, TypeError, OSError):
        return None


def _show_task(window: object | None, task: object | None) -> bool:
    """Use ok's ``MainWindow.show_task(task)`` contract without side effects."""
    if window is None or task is None:
        return False
    try:
        show_task = getattr(window, "show_task", None)
        return show_task(task) is True if callable(show_task) else False
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        return False


def _value(config: object, key: str, default: object = None) -> object:
    try:
        return config.get(key, default) if isinstance(config, Mapping) else default
    except (AttributeError, KeyError, RuntimeError, TypeError, OSError):
        return None


def _option(config: object, key: str) -> bool | None:
    value = _value(config, key)
    return value if type(value) is bool else None


def _mcp_status(runtime: object, executor: object | None) -> str:
    # 与 ok 的 McpServerEditor 一致，只看是否持有服务。不开连接，不调用可能初始化配置的 getter。
    app = _read(runtime, "ok")
    missing = object()
    service = _read(app, "_mcp_server", missing)
    if service is missing:
        return "状态未知"
    if service is not None:
        return "已启用"
    # _mcp_enabled() 可能延迟创建磁盘配置，只组合两处已加载的布尔开关。
    config = _read(app, "config")
    mcp = _value(config, "mcp", {}) if isinstance(config, Mapping) else None
    explicit = _value(mcp, "enabled", False) if isinstance(mcp, Mapping) else None
    saved = _option(_read(executor, "basic_options"), ENABLE_MCP_SERVER)
    if explicit is True or saved is True:
        return "已配置，等待运行时启动"
    if saved is False and explicit is False:
        return "未启用"
    return "状态未知"


def _child_status(executor: object | None, runtime: object, page: object | None) -> str:
    manager = _read(executor, "device_manager")
    if manager is None:
        manager = _read(runtime, "device_manager")
    check = _read(manager, "uses_child_session")
    try:
        selected = check() if callable(check) else None
    except (AttributeError, RuntimeError, TypeError, OSError):
        return "状态未知"
    if selected is False:
        return "未选用"
    if selected is not True:
        return "状态未知"
    connected = _read(_read(page, "view"), "is_connected")
    if connected is True:
        return "已连接"
    return "尚未连接" if connected is False else "已选用，连接待确认"


def inspect_agent_status(executor: object | None, runtime: object | None = None,
                         child_page: object | None = None) -> AgentStatus:
    """读取任务标记和当前配置。任务在运行时也可能仍在等待通道建立。"""
    runtime = og if runtime is None else runtime
    task = _task(executor)
    config = _read(task, "config")
    risk, paid = _option(config, RISK), _option(config, PAID)
    running = _read(task, "running")
    enabled = _read(task, "enabled")
    current = _read(executor, "current_task")
    occupied = _read(executor, "exclusive_owner") is not None
    child = _child_status(executor, runtime, child_page)
    if task is None:
        ai = "未找到任务"
    elif occupied or (current is not None and current is not task):
        ai = "其他任务占用"
    elif running is True and enabled is False:
        ai = "正在停止"
    elif type(running) is not bool or type(enabled) is not bool:
        ai = "状态未知"
    elif enabled is True and _read(task, "paused") is True:
        ai = "已暂停"
    elif running is True:
        ai = "任务运行中"
    elif enabled is True:
        ai = "等待执行"
    elif enabled is False and running is False:
        ai = "未运行"
    else:
        ai = "状态未知"

    authorization = "已确认" if risk is True else "未确认" if risk is False else "状态未知"
    # 任务只在本次启动时复制付费开关。设置已改也不能把仍允许付费的进程显示为禁用。
    effective = _read(task, "allow_paid") if running is True else None
    if effective is True:
        payment = "本次允许付费"
    elif effective is False and paid is True:
        payment = "本次禁用，设置允许"
    elif paid is True:
        payment = "设置允许付费"
    elif paid is False and running is True and effective is False:
        payment = "本次已禁止"
    elif paid is False and running is False:
        payment = "设置已关闭"
    else:
        payment = "状态未知"

    if task is None:
        guidance = "未找到「AI 操控通道」。请到任务列表确认当前版本是否已加载该任务。"
    elif effective is True:
        guidance = f"本次仍允许付费。请先停止任务，确认「{PAID}」已关闭，再重新运行并复核。"
    elif paid is True:
        guidance = f"请先停止任务，由本人关闭「{PAID}」，再重新运行并复核。任务启动时会读取这项设置。"
    elif risk is None or paid is None or payment == "状态未知" or ai == "状态未知":
        guidance = "状态不完整，请到「AI 操控通道」核对授权和付费设置，确认前暂停接入。"
    elif ai in ("其他任务占用", "正在停止", "等待执行"):
        guidance = "请等待执行器空闲后再核对，不要重复启动任务。"
    elif risk is False and ai != "未运行":
        guidance = "风险确认已取消。请暂停接入并停止操控任务，重新核对授权。"
    elif risk is False:
        guidance = f"打开操控任务 → 本人阅读并勾选「{RISK}」→ 保持付费关闭 → 点「运行任务」。"
    elif ai == "未运行":
        guidance = "已确认风险。打开「AI 操控通道」，确认付费关闭后点「运行任务」。"
    elif ai == "任务运行中":
        guidance = "请让 Agent 先读状态。任务运行不代表已经连通，也不授予 Agent 执行权限。"
    else:
        guidance = "请先核对当前任务，再决定是否在「AI 操控通道」中点「继续」。"
    return AgentStatus(ai, authorization, child, payment, _mcp_status(runtime, executor),
                       guidance, _option(config, AUTO) is True)


def _tone(text: str) -> str:
    if text in ("已确认", "已连接", "本次已禁止", "任务运行中", "已启用"):
        return "success"
    if "允许付费" in text or text == "本次禁用，设置允许":
        return "danger"
    if text in ("未运行", "未启用", "设置已关闭", "未选用"):
        return "neutral"
    return "warning"


class AgentPanel(CustomTab):
    """可直接登记在原生侧栏的只读接入页。"""

    icon = "terminal"
    name = "AI 接入（进阶）"

    def __init__(self) -> None:
        super().__init__()
        self.vBoxLayout.setContentsMargins(22, 18, 22, 18)
        self.vBoxLayout.setSpacing(12)
        self._last: AgentStatus | None = None
        self._runtime: object = og
        self._clipboard_writer: Callable[[str], None] = _write_clipboard
        self._top_row: QHBoxLayout | QVBoxLayout
        self._section_rows: list[QHBoxLayout] = []
        self._metric_rows: list[QHBoxLayout] = []
        top = QHBoxLayout()
        self._top_row = top
        top.addWidget(Label(self.name, "display"), 1)
        self.refresh_button = Button("刷新状态", "refresh", "subtle")
        self.copy_button = Button("复制接入说明", "link", "primary")
        self.refresh_button.clicked.connect(self._manual_refresh)
        self.copy_button.clicked.connect(self.copy_instructions)
        top.addWidget(self.refresh_button)
        top.addWidget(self.copy_button)
        self.addLayout(top)
        self.status = Label("给会用 AI 编程助手的人看的状态页，普通玩家可以忽略。打开这页不会授权任何东西，也不会发送命令。"
                            "要接入时：先看下面的状态，再由你本人确认风险，最后运行任务。",
                            "secondary", word_wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.add_widget(self.status)

        self.task_button = Button("打开操控任务", "tasks")
        self.task_button.clicked.connect(self.open_task)
        local, self.ai = self._section("本地 AI 操控通道", self.task_button)
        self.route_button = Button("打开自动跑图", "tasks")
        self.route_button.clicked.connect(self.open_route_task)
        route_card, self.route_status = self._section("自动跑图", self.route_button)
        self.route_status.setText("仅打开设置")
        route_help = Label("这里只打开任务设置，不运行任务。预览和演练留在寻踪页。", "secondary", word_wrap=True)
        route_card.addWidget(route_help)
        self.guidance = Label("", word_wrap=True)
        local.addWidget(self.guidance)
        checks = QHBoxLayout()
        checks.setSpacing(12)
        self._metric_rows.append(checks)
        self.authorization = self._metric(checks, "键鼠风险确认")
        self.paid = self._metric(checks, "付费操作")
        local.addLayout(checks)

        self.child_button = Button("打开子会话", "monitor")
        self.child_button.clicked.connect(self.open_child_session)
        child, self.child = self._section("子会话", self.child_button)
        self.child_help = Label("", "secondary", word_wrap=True)
        child.addWidget(self.child_help)

        mcp, self.mcp = self._section("MCP 开发服务")
        self.mcp_help = Label("", word_wrap=True)
        mcp.addWidget(self.mcp_help)
        mcp.addWidget(Label("run_code 可用你的账户权限执行代码，并会抢占 AI 通道。仅连接可信 Agent，勿分享凭据。",
                            "secondary", word_wrap=True))

        self.add_widget(Label("怎么停", "subtitle"))
        self.stop_help = Label("", "secondary", word_wrap=True)
        self.add_widget(self.stop_help)
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.refresh)

    def _section(self, title: str, button: Button | None = None) -> tuple[QVBoxLayout, Pill]:
        card = Card()
        body = QVBoxLayout(card)
        body.setContentsMargins(18, 14, 18, 16)
        body.setSpacing(10)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(Label(title, "subtitle"))
        pill = Pill("状态未知")
        row.addWidget(pill)
        row.addStretch()
        if button is not None:
            row.addWidget(button)
        body.addLayout(row)
        self._section_rows.append(row)
        self.add_widget(card)
        return body, pill

    @staticmethod
    def _metric(layout: QHBoxLayout, caption: str) -> tuple[StatusDot, Label]:
        box = Card(look="inset")
        row = QHBoxLayout(box)
        row.setContentsMargins(12, 10, 12, 10)
        dot, value = StatusDot(), Label("", "strong")
        row.addWidget(Label(caption, "secondary"), 1)
        row.addWidget(dot)
        row.addWidget(value)
        layout.addWidget(box, 1)
        return dot, value

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh()
        self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _manual_refresh(self) -> None:
        self.refresh()
        self.status.setText("已刷新本机状态。没有连接服务或发送命令。")

    def resizeEvent(self, event: QResizeEvent) -> None:
        """Stack action rows before their labels become clipped on narrow pages."""
        compact = self.viewport().width() < 700
        direction = QVBoxLayout.Direction.TopToBottom if compact else QVBoxLayout.Direction.LeftToRight
        self._top_row.setDirection(direction)
        for row in self._section_rows:
            row.setDirection(direction)
        for row in self._metric_rows:
            row.setDirection(QVBoxLayout.Direction.TopToBottom if self.viewport().width() < 520
                             else QVBoxLayout.Direction.LeftToRight)
        super().resizeEvent(event)

    def refresh(self) -> None:
        child = getattr(main_window(self), "child_session_tab", None)
        state = inspect_agent_status(self.executor, self._runtime, child)
        if state == self._last:
            return
        self._last = state
        for pill, text in ((self.ai, state.ai), (self.child, state.child_session), (self.mcp, state.mcp)):
            pill.setText(text)
            pill.set_tone(_tone(text))
        for (dot, label), text in ((self.authorization, state.authorization), (self.paid, state.paid)):
            dot.set_tone(_tone(text))
            label.setText(text)
        self.guidance.setText(state.guidance)
        self.child_help.setText({
            "未选用": "需要独立桌面时，先把截图方式选为 ChildSession，再到子会话页检查连接。",
            "已连接": "子会话桌面已连接。游戏是否就绪、任务是否获准仍需单独核对。",
            "尚未连接": "已选用子会话。请在子会话页确认登录状态，需要时由本人点击「开始」。",
        }.get(state.child_session, "请在子会话页核对连接。登录信息仅由本人填写，不交给 Agent。"))
        tasks, switch, _route = _names(main_window(self))
        self.mcp_help.setText({
            "已启用": "复制说明给本机 Agent。核对唯一实例后，先用 list_tasks 查看任务，勿外发原始结果。",
            "未启用": f"如需接入，请本人在{switch}查看 MCP 开关，阅读权限说明后再决定是否启用。",
        }.get(state.mcp, f"暂时无法确认服务。请在{switch}核对 MCP 开关，勿猜测端口。"))
        auto = "若不希望自动重开，请取消「程序打开时自动打开 AI 通道」。" if state.automatic else ""
        self.stop_help.setText(f"请让 Agent 断开连接，在「{tasks} → AI 操控通道」点「停止」。{auto}MCP 需在{switch}单独关闭。")

    def open_task(self) -> None:
        window = main_window(self)
        task = _task(self.executor)
        if _show_task(window, task):
            return
        self.status.setText(f"未能打开操控任务，请在「{_names(window)[0]}」页查找「AI 操控通道」。")

    def open_route_task(self) -> None:
        """只打开自动跑图设置，不启动任务、不改变风险或付费配置。"""
        window = main_window(self)
        try:
            getter = getattr(self.executor, "get_task_by_class_name", None)
            task = getter("KiboRouteTask") if callable(getter) else None
            if _show_task(window, task):
                message = "已打开自动跑图设置。这里只改设置，不会自动运行。请本人核对风险后再点运行。"
                self.status.setText(message)
                self.route_status.setText("设置页已打开")
                return
        except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
            pass
        message = f"未能打开自动跑图设置。请在{_names(window)[2]}查找「自动跑图」，不要重复运行。"
        self.status.setText(message)
        self.route_status.setText("打开失败")

    def open_child_session(self) -> None:
        window = main_window(self)
        page, shell = getattr(window, "child_session_tab", None), getattr(window, "_kibo_shell", None)
        try:
            if shell is not None:
                window.switch_to(page)
                if shell.showing(page):
                    return
            pages = getattr(window, "_kibo_pages", None)
            outside = pages is not None and pages.is_out(page)
            if page is not None and (outside or window.stack.indexOf(page) >= 0):
                window.switch_to(page)
                if outside or window.stack.currentWidget() is page:
                    return
        except (AttributeError, RuntimeError, TypeError, OSError):
            pass
        name = "子会话" if shell is None else "后台桌面"
        self.status.setText(f"未能打开{name}页，请检查侧栏中是否有「{name}」。")

    def copy_instructions(self) -> None:
        try:
            self._clipboard_writer(connection_instructions(*_names(main_window(self))[:2]))
        except (AttributeError, RuntimeError, TypeError, OSError):
            self.status.setText("复制失败，请检查系统剪贴板后重试。")
            return
        self.status.setText("已复制「怎么连」和「怎么停」。可粘贴给可信的本机 Agent，不含凭据或个人路径。")
