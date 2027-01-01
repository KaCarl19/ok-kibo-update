"""功能包只管安装。没有从文件打开、启用或试运行的入口。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout

from src.kibo import module_sign as sign, modules as m
from src.ui import look, mods
from src.ui.floating import glyph
from src.ui.panels import Body, Text
from src.ui.panels.p_set import Ask, flip, put, small
from src.ui.texts import t

ICONS = {"battle": "star", "explore": "map", "daily": "route", "events": "eye"}


def size(n):
    if n < 1024:
        return t("mods.bytes", n=n)
    if n < 1 << 20:
        return t("mods.kb", n=round(n/1024, 1))
    return t("mods.mb", n=round(n/(1 << 20), 1))


def fits(row):
    """这一版现在的软件装不装得上。"""
    return m._version(row["min_app"]) <= m._version(m.APP_VERSION) and row["API"] == m.API


def newer(row):
    """有新的，可是现在的软件装不上，差在哪。"""
    if m._version(row["min_app"]) > m._version(m.APP_VERSION):
        return t("mods.newer", new=row["version"], app=row["min_app"])
    return t("mods.unfit")


class Card(QFrame):
    def __init__(self, name, desk):
        super().__init__()
        self.setObjectName("pack")
        self.name, self.desk = name, desk
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 16, 18, 16)
        box.setSpacing(8)
        head = QHBoxLayout()
        self.icon = QLabel()
        self.icon.setFixedSize(24, 24)
        self.badge = Text(face="panel", ink="text2")
        self.badge.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.icon)
        head.addWidget(Text(t(f"mods.{name}"), "button_second", wrap=False))
        head.addWidget(self.badge, 1)
        box.addLayout(head)
        box.addWidget(Text(t(f"mods.{name}_help")))
        self.info, self.notes, self.told = (Text(face="small", ink=ink) for ink in ("text2", "text2", "text"))
        for line in (self.info, self.notes, self.told):
            box.addWidget(line)
        box.addStretch(1)
        self.actions = QWidget()
        row = FlowLayout(self.actions, spacing=8)
        self.take = small(t("mods.install"), lambda: desk.start("install", name), "primary")
        self.ok = small(t("mods.ok"), lambda: desk.acknowledge(name))
        self.cancel = small(t("mods.cancel"), desk.cancel)
        self.back = small(t("mods.back"), lambda: self.confirm("back"))
        self.remove = small(t("mods.remove"), lambda: self.confirm("remove"))
        for button in (self.take, self.ok, self.cancel, self.back, self.remove):
            row.addWidget(button)
        self.ask = Ask()
        box.addWidget(self.actions)
        box.addWidget(self.ask)

    def confirm(self, action):
        old = self.desk.view.installed[self.name]
        note = (t("mods.back_ask", old=old["previous"]) if action == "back"
                else t("mods.remove_ask", name=t(f"mods.{self.name}")))
        self.ask.ask(note, t(f"mods.{action}"), t("mods.no"),
                     lambda: self.desk.start(action, self.name) if old == self.desk.view.installed[self.name] else None,
                     back=getattr(self, action))

    def draw(self, enabled):
        desk = self.desk
        item = desk.view.installed.get(self.name, {})
        row = desk.view.offers.get(self.name, {})
        ver, new = item.get("version"), row.get("version")
        later = row.get("later")
        info = t("mods.info", ver=ver, size=size(item["size"]), date=item["installed_at"][:10]) if "size" in item else ""
        downloading = desk.action == "install" and desk.name == self.name
        fit = bool(new) and fits(row)
        button, notes, ink = "", "", "text2"
        if downloading:
            badge = (t("mods.placing") if desk.amount < 0 else
                     t("mods.fetching", done=size(desk.amount), size=size(row["size"])))
            ink = "accent_text"
        elif item.get("failed"):
            badge, ink = t("mods.fallback"), "found"
            notes = t("mods.back_info", new=item["failed"], ver=ver)
        elif item.get("disabled"):
            badge, notes, ink = t("mods.disabled"), item["disabled"], "bad"
            if fit:
                button = t("mods.repair" if ver == new else "mods.update")
        elif new and not fit and not ver:
            badge, ink = t("mods.later"), "found"
            notes = (t("mods.requires", app=row["min_app"]) if m._version(row["min_app"]) > m._version(m.APP_VERSION)
                     else t("mods.unfit"))
        elif fit and ver != new:
            ink, notes = "accent_text", row["notes"]
            if ver:
                badge, button = t("mods.new"), t("mods.update")
                info = t("mods.new_info", ver=ver, new=new, size=size(row["size"]))
            else:
                badge, button = t("mods.ready"), t("mods.install")
                info = t("mods.details", ver=new, size=size(row["size"]), date=row["date"])
        elif ver:
            badge, ink = t("mods.installed"), "good"
            if new and not fit:                 # 他装着的照样能用，只是新的那版还装不了
                later = row
        elif desk.view.known or not sign.available() and not sign.problem():
            badge = t("mods.soon")
        else:
            badge = t("mods.reading") if desk.action else ""
        if later and not downloading:
            notes = "\n".join(filter(None, (notes, newer(later))))
        self.badge.dress(ink=ink)
        self.badge.say(badge)
        self.info.say(info)
        self.notes.say(notes)
        self.told.say("" if downloading else desk.told.get(self.name, ""))
        self.take.setText(button)
        for one in (self.take, self.back, self.remove):     # 四张卡上的字一样，听读屏的人分不出是哪一张
            one.setAccessibleName(t("mods.whose", do=one.text(), name=t(f"mods.{self.name}")))
        self.take.setVisible(bool(button))
        self.ok.setVisible(bool(item.get("failed")) and not downloading)
        self.cancel.setVisible(downloading and desk.amount >= 0)
        self.back.setVisible(bool(item.get("previous")) and not downloading)
        self.remove.setVisible(bool(ver) and not downloading)
        self.actions.setVisible(any(not b.isHidden() for b in (self.take, self.ok, self.cancel, self.back, self.remove)))
        for button in (self.take, self.back, self.remove):
            button.setEnabled(enabled)
        if not enabled and not self.ask.isHidden():
            self.ask.drop()


class ModsPanel(Body):
    def __init__(self):
        super().__init__()
        self.desk = mods.desk()
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(self.area)
        paper = QWidget()
        paper.setObjectName("packs")
        column = QVBoxLayout(paper)
        column.setContentsMargins(20, 18, 20, 18)
        column.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(16)
        top.addWidget(Text(t("mods.title"), "title", wrap=False))
        self.check = small(t("mods.check"), lambda: self.desk.start("check"), icon="refresh")
        top.addWidget(self.check)                   # 跟着标题，不放最右：那里是「拿出去」，叠上了会点错
        top.addStretch(1)
        column.addLayout(top)
        self.note, self.how = Text(), Text(face="small", ink="text2")
        column.addWidget(self.note)
        column.addWidget(self.how)
        self.line = Text(face="small", ink="text2")
        column.addWidget(self.line)
        self.grid = QGridLayout()
        self.grid.setSpacing(look.PANEL_GAP)
        self.cards = {name: Card(name, self.desk) for name in m.NAMES}
        column.addLayout(self.grid)
        self.controls = QWidget()               # 不常动的放最下面，头一眼看到的是那四样
        controls = QHBoxLayout(self.controls)
        controls.setContentsMargins(0, 6, 0, 0)
        self.auto = flip(lambda on: self.desk.start("auto_on" if on else "auto_off"))
        self.auto.setAccessibleName(t("mods.auto"))
        controls.addWidget(self.auto)
        description = QVBoxLayout()
        description.setSpacing(2)
        description.addWidget(Text(t("mods.auto")))
        description.addWidget(Text(t("mods.only"), face="small", ink="text2"))
        controls.addLayout(description, 1)
        column.addWidget(self.controls)
        column.addStretch(1)
        self.columns = 0
        self.arrange()
        self.area.setWidget(paper)
        self.desk.changed.connect(self.draw)
        self.paint_style()
        self.draw()

    def css(self):
        for name, card in self.cards.items():
            card.icon.setPixmap(glyph(ICONS[name], look.color("accent_text"), 22).pixmap(22, 22))
        return f"""
            QWidget#packs {{background:{look.color('surface')};}}
            QFrame#pack {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:12px;}}
        """

    def arrange(self):
        count = 2 if self.width() >= 736 else 1
        if count == self.columns:
            return
        self.columns = count
        for i, card in enumerate(self.cards.values()):
            self.grid.removeWidget(card)
            self.grid.addWidget(card, i//count, i%count)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, count-1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()

    def showEvent(self, event):
        super().showEvent(event)
        self.desk.start("read")

    def feed(self, feed):
        pass  # 外壳统一在 mods.beat 处理，只有变化时才重画。

    def draw(self):
        desk = self.desk
        enabled = sign.available() and m.CONFIGURED and not desk.action and not desk.worker.busy and not desk.task
        online = sign.available()
        some = online and desk.view.any
        if sign.problem() or online and not desk.view.known:      # 查不了、还没看过本机装了哪些，先不说有没有
            note, how = "", ""
        elif some and not any(desk.view.installed.values()) and not any(map(fits, desk.view.offers.values())):
            note, how = t("mods.app_first"), ""
        elif some:
            note, how = t("mods.note"), "" if m.usable() else t("mods.not_yet")
        else:
            note, how = t("mods.coming"), t("mods.coming_how")
        self.note.say(note)
        self.how.say(how)
        for part in (self.check, self.controls):        # 还没有地方可查的时候，不摆按不动的
            part.setVisible(online)
        self.check.setEnabled(enabled)
        self.auto.setEnabled(enabled)
        put(self.auto, desk.auto)
        self.line.say(sign.problem() or (t("mods.busy") if online and desk.task else desk.notice or desk.view.line))
        for card in self.cards.values():
            card.draw(enabled)
