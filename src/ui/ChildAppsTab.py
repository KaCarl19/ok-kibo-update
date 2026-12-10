"""从子会话进程清单编辑 ok 的登录关闭列表。"""
import psutil
from PySide6.QtCore import Qt, QSignalBlocker, QThreadPool, Signal
from PySide6.QtGui import QBrush, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton,
    QTreeWidget, QTreeWidgetItem, QWidget,
)
from ok import og
from ok.child_session import host, win_api
from ok.ui.qt.child_session.child_session_tab import ChildSessionTab
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo.child_apps import ProcessRow, Program, child_sessions, group_processes, merge


def scan_processes():
    current = win_api.current_session_id()
    if not current:
        raise RuntimeError("无法识别主会话")
    rows = []
    for proc in psutil.process_iter():
        session = win_api.process_session_id(proc.pid)
        if session in (None, 0, current):
            continue
        try:
            info = proc.as_dict(attrs=["name", "exe", "cmdline"], ad_value=None)
        except psutil.NoSuchProcess:
            continue
        if info["name"]:
            rows.append(ProcessRow(session, info["name"], info["exe"] or "",
                                   tuple(info["cmdline"] or ())))
    sessions = child_sessions(rows, current)
    if len(sessions) > 1:
        raise RuntimeError("检测到多个候选子会话，无法确定进程所属列表。")
    if not sessions:
        return None, []
    session = sessions.pop()
    return session, [row for row in rows if row.session == session]


class ChildAppsTab(CustomTab):
    ready = Signal(object, object, str)
    name = "子会话启动项"

    def __init__(self):
        super().__init__()
        self.loaded = False
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.addWidget(QLabel("勾选下次子会话登录时要关闭的程序。"), 1)
        self.session_label = QLabel()
        layout.addWidget(self.session_label)
        self.refresh_button = QPushButton("刷新")
        layout.addWidget(self.refresh_button)
        self.refresh_button.clicked.connect(self.refresh)
        self.add_widget(bar)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["选择", "程序", "数量", "路径"])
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
        self.add_widget(QLabel("下次子会话登录时生效；现在就想关掉可以在子会话里手动关"))
        self.save_button = QPushButton("保存")
        self.save_button.clicked.connect(self.save)
        self.add_widget(self.save_button)
        self.ready.connect(self.display, Qt.QueuedConnection)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.loaded:
            self.loaded = True
            self.refresh()

    def refresh(self):
        self.refresh_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.tree.setEnabled(False)
        self.status.setText("正在读取子会话进程…")
        QThreadPool.globalInstance().start(self.scan)

    def scan(self):
        try:
            session, rows = scan_processes()
            self.ready.emit(session, rows, "")
        except Exception as error:
            self.ready.emit(None, [], str(error))

    def display(self, session, rows, error):
        self.refresh_button.setEnabled(True)
        self.session_label.setText(f"会话 {session}" if session else "")
        self.rows = rows
        self.tree.clear()
        try:
            current = merge(host.settings()["close_apps"], [], [])
        except Exception:
            self.status.setText("读取关闭列表失败，请点刷新重试。")
            return
        groups = group_processes(rows, current)
        running = {p.name.lower() for p in groups}
        absent = [Program(name, True) for name in current if name.lower() not in running]
        with QSignalBlocker(self.tree):
            for title, programs in [("子会话里正在运行的程序", groups),
                                    ("已在关闭列表、但现在没在运行" if session else "已在关闭列表", absent)]:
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
                        item.setToolTip(1, "系统、游戏或代理进程，已保护")
                section.setExpanded(True)
        self.tree.setEnabled(True)
        self.save_button.setEnabled(True)
        self.status.setText(error or ("" if session else
            "子会话没在运行：先在「子会话」页点开始，等登录完成后再点刷新"))

    def changed(self, item, col):
        p = item.data(0, Qt.UserRole)
        if col or not p or item.checkState(0) != Qt.Checked:
            return
        if p.generic:
            example = (p.command or p.path or p.name)[:140]
            box = QMessageBox(self)
            box.setWindowTitle("确认关闭同名程序")
            box.setTextFormat(Qt.PlainText)
            box.setText(f"会关掉子会话里所有同名程序（包括 {example}）。将 {p.name} 加入关闭列表？")
            yes = box.addButton("加入", QMessageBox.AcceptRole)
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
            settings["close_apps"] = names
        except Exception:
            self.status.setText("保存关闭列表失败，请重试。")
            return
        try:
            host.sync_agent_config(og.config.get("windows") or {})
        except Exception:
            self.status.setText("关闭列表已写入，代理配置同步失败，请再点保存重试。")
            return
        tab = self.window().findChild(ChildSessionTab)
        message = "已保存。"
        if tab is None or not hasattr(tab, "close_apps_edit"):
            message += "重开 ok 后子会话页文本框会显示新列表。"
        else:
            tab.close_apps_edit.setText(", ".join(names))
        self.display(self.rows[0].session if self.rows else None, self.rows, "")
        self.status.setText(message + self.status.text())
