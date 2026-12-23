"""从子会话进程清单编辑 ok 的登录关闭列表。"""
import psutil
from PySide6.QtCore import Qt, QSignalBlocker, QThreadPool, Signal
from PySide6.QtGui import QBrush, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QTreeWidget, QTreeWidgetItem, QWidget,
)
from ok import og
from ok.child_session import host, win_api
from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
from ok.ui.qt.kit import Button
from ok.ui.qt.widget.CustomTab import CustomTab

from src.ui.floating import main_window
from src.ui.page_intro import Intro
from src.kibo.child_apps import ProcessRow, Program, child_sessions, group_processes, merge


def scan_processes():
    current = win_api.current_session_id()
    if not current:
        raise RuntimeError("认不出现在用的是哪个桌面")
    rows = []
    for proc in psutil.process_iter():
        session = win_api.process_session_id(proc.pid)
        if session in (None, 0, current):
            continue
        try:
            info = proc.as_dict(attrs=["name", "exe", "cmdline"], ad_value=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if info["name"]:
            rows.append(ProcessRow(session, info["name"], info["exe"] or "",
                                   tuple(info["cmdline"] or ())))
    sessions = child_sessions(rows, current)
    if len(sessions) > 1:
        raise RuntimeError("后台桌面不止一个，分不清是哪个的软件")
    if not sessions:
        return None, []
    session = sessions.pop()
    return session, [row for row in rows if row.session == session]


class ChildAppsTab(CustomTab):
    ready = Signal(object, object, str)
    _scanned = Signal(object, object, object, str)
    name = "别让这些软件跟着开"

    def __init__(self):
        super().__init__()
        self.loaded = False
        self._ticket = None
        self._can_save = False
        self._disposed = False
        self.intro = Intro("apps")
        self.add_widget(self.intro)
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.addWidget(QLabel("想改就打勾或者去掉，改完点「保存」。"), 1)
        self.refresh_button = Button("刷新")
        layout.addWidget(self.refresh_button)
        self.refresh_button.clicked.connect(self.refresh)
        self.save_button = Button("保存", variant="primary")
        self.save_button.clicked.connect(self.save)
        layout.addWidget(self.save_button)          # 放在下面的话，窗口矮的时候要滚下去才看得见
        self.add_widget(bar)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["", "软件", "开着几个", "在哪"])
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for col in range(3):
            self.tree.header().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.tree.setMinimumHeight(300)
        self.tree.itemChanged.connect(self.changed)
        self.add_widget(self.tree, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.add_widget(self.status)
        self.ready.connect(self.display, Qt.QueuedConnection)
        self._scanned.connect(self._accept, Qt.QueuedConnection)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.loaded:
            self.loaded = True
            self.refresh()

    def refresh(self):
        if self._disposed or self._ticket is not None:
            return
        self._ticket = ticket = object()
        self._can_save = False
        self.refresh_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.tree.setEnabled(False)
        self.status.setText("正在读取后台桌面里的程序…")
        QThreadPool.globalInstance().start(lambda: self.scan(ticket))

    def scan(self, ticket=None):
        try:
            session, rows = scan_processes()
            error = ""
        except Exception:
            session, rows, error = None, [], "没读出来。看看后台桌面还开着没有，再点「刷新」。"
        try:
            if ticket is None:
                self.ready.emit(session, rows, error)
            else:
                self._scanned.emit(ticket, session, rows, error)
        except RuntimeError:
            return  # 窗口已释放

    def _accept(self, ticket, session, rows, error):
        if not self._disposed and self._ticket is ticket:
            self._ticket = None
            self.display(session, rows, error)

    def dispose(self):
        self._disposed = True
        self._can_save = False
        self._ticket = None

    def display(self, session, rows, error):
        if self._disposed or self._ticket is not None:
            return
        self._scan_session = session
        self._can_save = False
        self.save_button.setEnabled(False)
        self.refresh_button.setEnabled(True)
        self.rows = rows
        self.tree.clear()
        try:
            current = merge(host.settings()["close_apps"], [], [])
        except Exception:
            self.status.setText("没读出来，点「刷新」再试一次。")
            return
        groups = group_processes(rows, current)
        running = {p.name.lower() for p in groups}
        absent = [Program(name, True) for name in current if name.lower() not in running]
        with QSignalBlocker(self.tree):
            for title, programs in [("后台桌面里正开着的", groups),
                                    ("已经不让跟着开的", absent)]:
                if not programs and session is None:
                    continue                                    # 后台桌面没开，这一组一定是空的
                section = QTreeWidgetItem(self.tree, [title])
                section.setFirstColumnSpanned(True)
                for p in programs:
                    path = p.path or p.command
                    preview = path if len(path) <= 100 else path[:99] + "…"
                    item = QTreeWidgetItem(section, ["", p.name, str(p.count) if session else "—", preview])
                    item.setData(0, Qt.UserRole, p)
                    item.setToolTip(3, "\n".join(filter(None, (p.path, p.command))))
                    item.setForeground(3, QBrush(self.palette().color(QPalette.Disabled, QPalette.Text)))
                    item.setCheckState(0, Qt.Checked if p.listed else Qt.Unchecked)
                    if p.protected and p.count:
                        item.setDisabled(True)
                        item.setToolTip(1, "系统、游戏和软件自己要用的，不能关")
                section.setExpanded(True)
        self.tree.setEnabled(True)
        self._can_save = not error
        self.save_button.setEnabled(self._can_save)
        self.status.setText(error or ("" if session else
            "后台桌面现在没开，只能看到已经打过勾的。想看它里面开着什么：先在「首页」跑起来，再回来点「刷新」。"))

    def changed(self, item, col):
        p = item.data(0, Qt.UserRole)
        if col or not p or item.checkState(0) != Qt.Checked:
            return
        if p.generic:
            example = (p.command or p.path or p.name)[:140]
            box = QMessageBox(self)
            box.setWindowTitle("同名的都会关掉")
            box.setTextFormat(Qt.PlainText)
            box.setText(f"后台桌面里叫 {p.name} 的都会关掉，包括这个：{example}。要打勾吗？")
            yes = box.addButton("打勾", QMessageBox.AcceptRole)
            cancel = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(cancel)
            box.exec()
            if box.clickedButton() == yes:
                return
        elif not p.protected:
            return
        with QSignalBlocker(self.tree):
            item.setCheckState(0, Qt.Unchecked)

    def save(self):
        if self._can_save is not True:
            return
        add, remove = [], []
        for index in range(self.tree.topLevelItemCount()):
            section = self.tree.topLevelItem(index)
            for row in range(section.childCount()):
                item = section.child(row)
                p = item.data(0, Qt.UserRole)
                checked = item.checkState(0) == Qt.Checked
                if checked and not p.listed and not p.protected:
                    add.append(p.name)
                elif p.listed and not checked:
                    remove.append(p.name)
        try:
            settings = host.settings()
            names = merge(settings["close_apps"], add, remove)
            session = win_api.child_session_id()
            if (session != self._scan_session or (session is not None and
                    (type(session) is not int or session <= 0 or session == win_api.current_session_id()))
                    or any(row.session != session for row in self.rows)):
                self._can_save = False
                self.save_button.setEnabled(False)
                self.status.setText("后台桌面刚变过，先点「刷新」再保存。")
                return
            settings["close_apps"] = names
        except Exception:
            self.status.setText("没存上，再点一次「保存」。")
            return
        try:
            host.sync_agent_config(og.config.get("windows") or {})
        except Exception:
            self.status.setText("存好了，但是没告诉后台桌面。再点一次「保存」。")
            return
        window = main_window(self)
        # 子会话页自己在外面的小窗里时，不在主窗口的控件树上，findChild 找不到，再按属性取。
        tab = window.findChild(ChildSessionTab) or getattr(window, "child_session_tab", None)
        message = "存好了。"
        if tab is None or not hasattr(tab, "close_apps_edit"):
            message += "下次打开后台桌面时生效。"
        else:
            tab.close_apps_edit.setText(", ".join(names))
        self.display(self.rows[0].session if self.rows else None, self.rows, "")
        self.status.setText(message + self.status.text())
