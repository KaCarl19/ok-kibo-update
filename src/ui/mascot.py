"""大地图状态挂件，只读取任务快照。"""
import logging
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget
from ok.ui.qt.kit import Button, Pill

from src.ui.floating import main_window


ART = Path(__file__).resolve().parents[2] / "assets/ui"
STATES = {
    "idle": ("01_idle", "待机", "#38BDF8"),
    "running": ("02_running", "跑图中", "#00E5FF"),
    "scanning": ("07_scanning", "识别中", "#A78BFA"),
    "error": ("04_error", "需要你处理", "#F87171"),
    "success": ("03_success", "已跑完", "#34D399"),
    "afk_sleep": ("08_afk_sleep", "休息中", "#94A3B8"),
}
FINISHED = ("整图已跑到末段", "全部跑完")
ATTENTION = ("暂停", "被困", "出错", "跑图停止", "需要你处理", "请点一下关闭")


def mascot_state(task_running, info: dict, last_event: str, idle_seconds):
    """返回素材的状态名。停止后的结果保留到下次开跑或休息。"""
    if not task_running and idle_seconds > 600:
        return "afk_sleep"
    if info.get("错误") or info.get("Error") or info.get("游戏准备"):
        return "error"
    status = str(info.get("跑图状态", ""))
    if any(word in status or word in last_event for word in ATTENTION):
        return "error"
    if any(word in last_event for word in FINISHED):
        return "success"
    if not task_running:
        return "idle"
    scanning = ("识别", "扫描", "下探", "传送", "认不出", "定位恢复", "恢复定位", "正在自动定位", "还没定位上")
    if any(word in status for word in scanning):
        return "scanning"
    if any(word in last_event for word in ("直接飞", "全程飞行", "沿原路线飞行", "确认骑乘耗时",
                                          "按当前同区定位继续", "下探已触地", "下探中止")):
        return "running"
    if any(word in last_event for word in scanning):
        return "scanning"
    return "running"


def _pixmap(path):
    return QPixmap(str(path)) if path.is_file() else QPixmap()


def decorate_button(button, name, root=ART):
    pix = _pixmap(root / "icons" / f"icon_{name}.png")
    if not pix.isNull():
        button.setIcon(QIcon(pix))
    return button


class MapButton(Button):
    """用原按钮的左右留白容纳图标。文字和计数更新时仍保持原尺寸。"""
    def __init__(self, text, name):
        self._art_margins = None
        super().__init__(text)
        width = self.sizeHint().width()
        pix = _pixmap(ART / "icons" / f"icon_{name}.png")
        if pix.isNull():
            return
        self.setIcon(QIcon(pix))
        layout = self.layout()
        layout.setSpacing(2)
        extra = max(0, self.sizeHint().width() - width)
        m = layout.contentsMargins()
        m.setLeft(max(0, m.left() - extra // 2))
        m.setRight(max(0, m.right() - (extra + 1) // 2))
        self._art_margins = m
        layout.setContentsMargins(m)

    def setText(self, text):
        super().setText(text)
        if self._art_margins is not None:
            self.layout().setContentsMargins(self._art_margins)


class _RouteResult(logging.Handler):
    """整图 finally 立即覆盖 info['Log']。只留下结果关键词和产生时间，不保留日志。"""

    def __init__(self):
        super().__init__(logging.INFO)
        self.latest = (0, "")

    def emit(self, record):
        msg = record.msg
        if isinstance(msg, str) and msg.startswith("KiboRouteTask:"):
            # 清理摘要可能再次提到被困或传送，不用它判断最终结果。
            msg = msg.removeprefix("KiboRouteTask:")
            if msg.startswith("本轮跳过"):
                return
            for word in (*FINISHED, "暂停跑图", "跑图停止"):
                if word in msg:
                    self.latest = (record.created, word)
                    break


class _RouteActivity(QObject):
    """两个状态视图共用的只读任务状态。"""
    changed = Signal(str)

    def __init__(self, view, tab):
        super().__init__(view)
        self.tab = tab
        self._active_at = time.monotonic()
        self._last_activity = None
        self._result = _RouteResult()
        logger = logging.getLogger("ok")
        logger.addHandler(self._result)
        self.destroyed.connect(lambda *_, handler=self._result: logger.removeHandler(handler))

        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.timer.start(1000)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind in (QEvent.MouseButtonPress, QEvent.KeyPress, QEvent.Wheel, QEvent.TouchBegin):
            if isinstance(obj, QWidget) and main_window(obj) is main_window(self.parent()):
                self._active_at = time.monotonic()
        return False

    def poll(self):
        executor = self.tab.executor
        task = executor.get_task_by_class_name("KiboRouteTask") if executor else None
        running = bool(task and task.running)
        now = time.monotonic()
        info = task.info.copy() if task else {}
        event = str(info.get("Log", ""))
        stamp, result = self._result.latest
        activity = (task.start_time if task else 0, stamp, event)
        if running or (executor and executor.current_task) or activity != self._last_activity:
            self._active_at = now
        self._last_activity = activity
        if task and result and stamp >= task.start_time:
            event = result
        if running:
            snapshot = self.tab.service.route_snapshot(self.tab.service.route_region)
            if task.paused or executor.paused or snapshot["pause_notice"]:
                info["跑图状态"] = "暂停"
            elif time.time() - snapshot["last_scan_t"] < 1.5 and not info.get("跑图状态"):
                info["跑图状态"] = "扫描"
        self.changed.emit(mascot_state(running, info, event, now - self._active_at))


class RouteStatePill(Pill):
    def __init__(self, tab):
        super().__init__("待机")
        self.activity = _RouteActivity(self, tab)
        self.activity.changed.connect(self.set_state)

    def set_state(self, state):
        title = STATES[state][1]
        if self.text() != title:
            self.setText(title)
            tone = {"running": "accent", "scanning": "accent", "error": "danger", "success": "success"}
            self.set_tone(tone.get(state, "neutral"))


class Mascot(QWidget):
    def __init__(self, canvas, tab, root=ART):
        super().__init__(canvas)
        self.root = root
        self._state = None
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self.picture = QLabel()
        self.caption = QLabel()
        layout = QVBoxLayout(self)
        layout.setSpacing(2)
        layout.setContentsMargins(0, 0, 0, 0)
        for label in (self.picture, self.caption):
            label.setAlignment(Qt.AlignCenter)
            layout.addWidget(label, 0, Qt.AlignHCenter)
        canvas.installEventFilter(self)
        self.activity = _RouteActivity(self, tab)
        self.activity.changed.connect(self.set_state)
        self.set_state("idle")

    def poll(self):
        self.activity.poll()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize and obj is self.parentWidget():
            self._place()
        return False

    def _place(self):
        canvas = self.parentWidget()
        self.move(max(0, canvas.width() - self.width() - 12),
                  max(0, canvas.height() - self.height() - 12))

    def set_state(self, state):
        if state == self._state:
            return
        self._state = state
        filename, title, color = STATES[state]
        pix = _pixmap(self.root / "mascot" / f"{filename}.png")
        if pix.isNull():
            self.hide()
            return
        self.picture.setPixmap(pix.scaledToHeight(104, Qt.SmoothTransformation))
        self.caption.setText(title)
        self.caption.setStyleSheet(f"color: {color}; background: #0A0F22;"
                                   "border-radius: 8px; padding: 2px 9px; font-weight: 600;")
        self.adjustSize()
        self._place()
        self.show()
