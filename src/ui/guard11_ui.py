"""只在玩家自己操作软件时问。后台的单子不弹窗，也不能代他确认。"""
from src.kibo import guard11
from src.ui.texts import t


def _ask(parent, text, button, title=None):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QVBoxLayout, QWidget
    from shiboken6 import isValid
    if not isinstance(parent, QWidget) or not isValid(parent):
        return False
    active = QApplication.activeWindow()
    if parent.isActiveWindow():
        owner = active if active is not None and active.isAncestorOf(parent) else parent
    else:
        from src.ui.floating import FloatingWindow
        if not isinstance(active, FloatingWindow):
            return False
        owner = active
    dialog = QDialog(owner)
    dialog.setWindowTitle(title or t("guard11.title"))
    box = QVBoxLayout(dialog)
    note = QLabel(text)
    note.setTextFormat(Qt.TextFormat.PlainText)
    note.setWordWrap(True)
    note.setMinimumWidth(320)
    box.addWidget(note)
    yes = QPushButton(button)
    yes.setAutoDefault(False)
    yes.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    yes.clicked.connect(dialog.accept)
    box.addWidget(yes)
    from src.ui import actions
    stopped = actions.stopped_at()
    try:
        answer = dialog.exec()
        return (isValid(parent) and isValid(dialog) and answer == QDialog.DialogCode.Accepted
                and actions.stopped_at() == stopped)
    finally:
        if isValid(dialog):
            dialog.deleteLater()


def permit(parent, *features):
    from src.kibo import kicked, pause_notice
    if parent is None or kicked.unattended():
        return guard11.allowed(*features)
    risky = guard11.RISKY.intersection(features)
    if risky and not guard11.agreed(guard11.current()):
        from PySide6.QtWidgets import QWidget
        if isinstance(parent, QWidget):
            from ok import og
            from src.kibo.game_launcher import look_once
            try:
                look_once(og.device_manager)     # 游戏开着时不会读安装目录
            except (OSError, AttributeError, RuntimeError):
                pass
    row = pause_notice.active(*features) if features else None
    if row:
        if not _ask(parent, row["message"], t("guard11.override"), t("guard11.pause_title")) or not pause_notice.override(row):
            return False
    if not risky or guard11.agreed(version := guard11.current()):
        return not pause_notice.blocked(*features)
    asked = guard11.question(version[0])
    title = guard11.for_server(t("guard11.title" if version[1] else "guard11.unknown_title"), version[0])
    text = t("guard11.ask", version=version[1]) if version[1] else t("guard11.unknown_ask")
    return bool(_ask(parent, text, t("guard11.yes"), title)
                and guard11.remember(version, asked) and not pause_notice.blocked(*features))
