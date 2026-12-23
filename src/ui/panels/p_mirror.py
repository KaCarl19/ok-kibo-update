"""「更新和关于」里填 Mirror酱 CDK 的那一处。怎么问、怎么存在 src/kibo/mirror.py。"""
from __future__ import annotations

from datetime import datetime
from threading import Thread

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QVBoxLayout, QWidget

from src.kibo import mirror, secret_store
from src.kibo.records import BEIJING
from src.ui import look
from src.ui.panels import Text
from src.ui.texts import t


class MirrorBlock(QWidget):
    looked = Signal()               # 问到有新版，便携版的更新归框架那张卡，请它再查一次
    _back = Signal(int, object)     # 第几回问的, mirror.Answer

    def __init__(self, small, version):
        """small 是设置页的小按钮；version 问现在是哪一版。"""
        super().__init__()
        self.version, self.turn, self.busy, self.asked, self.way = version, 0, False, "", mirror.way()
        self.about, self.sent = Text(t("mirror.about_setup" if self.way == mirror.SETUP else "mirror.about"), "small", "text2"), Text(t("mirror.sent"), "note", "text3")
        self.cdk = QLineEdit()
        self.cdk.setEchoMode(QLineEdit.EchoMode.Password)
        self.cdk.setPlaceholderText(t("mirror.paste"))
        self.cdk.setAccessibleName(t("mirror.paste"))
        self.cdk.setMaxLength(400)
        self.cdk.returnPressed.connect(self._save)
        self.save, self.buy = small(t("mirror.save"), self._save, "primary"), small(t("mirror.buy"), lambda: self._open(mirror.SITE))
        self.have = Text(face="small")
        self.fetch, self.drop = small(t("mirror.fetch"), self._fetch, "primary"), small(t("mirror.drop"), self._drop)
        self.said = Text(face="small", ink="text2")
        self.entry, self.kept = QWidget(), QWidget()
        for row, widgets in ((self.entry, (self.cdk, self.save, self.buy)), (self.kept, (self.have, self.fetch, self.drop))):
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(8)
            for i, widget in enumerate(widgets):
                line.addWidget(widget, int(i == 0))
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(look.ROW_GAP)
        for widget in (Text(t("mirror.title"), "panel"), self.about, self.entry, self.kept, self.said, self.sent):
            box.addWidget(widget)
        self._back.connect(self._told)
        self.said.hide()

    def sync(self) -> None:
        self.setVisible(self.way != mirror.NONE)
        tail = secret_store.last4(mirror.NAME) if secret_store.load(mirror.NAME) is not None else None
        self.entry.setVisible(tail is None)
        self.kept.setVisible(tail is not None)
        self.have.say(t("mirror.have", tail=tail) if tail else t("mirror.have_short"))
        self.fetch.setVisible(self.way == mirror.SETUP)         # 便携版点上面的「检查更新」就行
        for widget in (self.cdk, self.save, self.fetch, self.drop):
            widget.setEnabled(not self.busy)

    # ---- 按下去 ----
    def _save(self) -> None:
        try:
            cdk = mirror.tidy(self.cdk.text())
        except ValueError as error:
            return self._say(str(error), "warn")
        self._ask("save", cdk)

    def _fetch(self) -> None:
        cdk = secret_store.load(mirror.NAME)
        self._ask("fetch", cdk) if cdk is not None else self.sync()

    def _drop(self) -> None:
        gone = mirror.drop()
        self._say(t("mirror.dropped") if gone else t("mirror.stuck"), "text2" if gone else "warn")
        self.sync()

    def _ask(self, what: str, cdk: str) -> None:
        if self.busy:
            return
        self.turn, self.busy, self.asked = self.turn + 1, True, what
        self._cdk = cdk if what == "save" else ""
        self._say(t("mirror.asking"))
        self.sync()
        turn, now, package = self.turn, "v" + self.version().lstrip("v"), self.way == mirror.PACKAGE

        def work():
            answer = mirror.ask(cdk, now, package=package)
            try:
                self._back.emit(turn, answer)
            except RuntimeError:                                # 等的时候软件关了
                pass
        Thread(target=work, name="kibo-mirror", daemon=True).start()

    def _told(self, turn: int, answer) -> None:
        if turn != self.turn or not self.busy:
            return
        self.busy, cdk, self._cdk = False, self._cdk, ""
        if self.asked == "save":
            self._saved(cdk, answer)
        elif not answer.good:
            gone = not answer.keep and mirror.drop()
            self._say(answer.text + (t("mirror.taken_out") if gone else ""), "warn")
        elif not answer.newer:
            self._say(t("mirror.newest"), "good")
        elif not answer.url:
            self._say(t("mirror.no_url"), "warn")
        elif self._open(answer.url):
            self._say(t("mirror.opened", ver=answer.version.lstrip("v")), "good")
        else:
            self._say(t("mirror.not_opened"), "warn")
        self.sync()

    def _saved(self, cdk: str, answer) -> None:
        if not answer.keep:
            return self._say(answer.text, "warn")               # 留在框里，改一个字就能再试
        if not mirror.keep(cdk):
            return self._say(t("mirror.unsaved"), "warn")
        self.cdk.clear()
        if not answer.good:
            return self._say(t("mirror.kept_unsure", why=answer.text), "warn")
        until = t("mirror.until", day=self._day(answer.until)) if answer.until else ""
        news = t("mirror.new", ver=answer.version.lstrip("v")) if answer.newer else t("mirror.newest")
        package = self.way == mirror.PACKAGE
        how = ("mirror.how_package" if answer.newer else "mirror.how_later") if package else "mirror.how_setup" if answer.newer else "mirror.how_setup_later"
        self._say(until + news + t(how), "good")
        if package and answer.newer:
            self.looked.emit()

    @staticmethod
    def _day(stamp: float) -> str:
        day = datetime.fromtimestamp(stamp, BEIJING)
        return f"{day.year} 年 {day.month} 月 {day.day} 日"

    def _say(self, text: str, ink: str = "text2") -> None:
        self.said.say(text)
        self.said.dress(ink=ink)
        self.said.setVisible(bool(text))

    @staticmethod
    def _open(url: str) -> bool:
        return QDesktopServices.openUrl(QUrl(url))
