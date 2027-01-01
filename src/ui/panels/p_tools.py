"""「小工具」一页：不是天天用、想用的时候要找得到的小东西，一样一块。这里是「找宝箱」，约定见 docs/spec/world-chests.md；「抓眼前这一只」在 p_grab.py，「手机上看」在 p_phone.py。

加一样：在这里写一块（Setting），registry.TOOLS 里添一条 PanelSpec，摆法里写上它的编号。"""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from src.kibo import chest_book, susu, world_chests
from src.kibo.place_text import MAPS
from src.ui import look
from src.ui.chest_layer import ICON, _badge, kind
from src.ui.panels import Text
from src.ui.panels.p_set import Setting, small
from src.ui.texts import t
from src.ui.ui_state import Button as Press

ORDER = "lock", "game", "puzzle", "fight", "follow", "gate", "walk"       # 要玩小游戏的在前（主人点名要的），走过去就能开的最后
WIDE = 760                             # 再宽，左边的字和右边的按钮就对不上是哪一行了


def face(group, ratio: float) -> QPixmap:
    """宝箱图标加右下角的小圆，和地图上的一样。"""
    pix = QPixmap(round(34 * ratio), round(34 * ratio))
    pix.setDevicePixelRatio(ratio)
    pix.fill(Qt.GlobalColor.transparent)
    with QPainter(pix) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        icon, dot = QPixmap(str(susu.icon_file(ICON))), _badge(group)
        if not icon.isNull():
            icon = icon.scaledToHeight(round(28 * ratio), Qt.TransformationMode.SmoothTransformation)       # 一下缩一半以上，画的时候再缩会全是毛边
            painter.drawPixmap(QRectF(0, 0, icon.width() / ratio, 28), icon, QRectF(icon.rect()))
        painter.drawPixmap(QRectF(17, 17, 17, 17), dot, QRectF(dot.rect()))
    return pix


class Kind(QWidget):
    """一种宝箱：叫什么、怎么开、三张图还剩几处、在地图上看。"""

    def __init__(self, group: str, act):
        super().__init__()
        self.group, self.icon = group, QLabel()
        self.icon.setFixedSize(34, 34)
        self.name, self.how, self.left = Text(kind(group), "panel"), Text(t(f"tools.how_{group}"), "small", "text2"), Text(face="small")
        self.go = small(t("tools.see"), act, name=f"{t('tools.see')}：{kind(group)}")
        words, row = QVBoxLayout(), QHBoxLayout(self)
        words.setSpacing(2)
        for text in (self.name, self.how, self.left):
            words.addWidget(text)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(words, 1)
        row.addWidget(self.go, 0, Qt.AlignmentFlag.AlignVCenter)

    def show_left(self, left: dict) -> None:
        """left：这一种在哪几张图上有、各还剩几处。"""
        self.icon.setPixmap(face(self.group, self.devicePixelRatioF()))
        self.left.say(t("tools.left", where="，".join(t("tools.left_at", map=MAPS[region], n=n) for region, n in left.items())) if any(left.values()) else t("tools.none_left"))


class ChestFinder(Setting):
    """每日宝箱以外的宝箱：七种各怎么开、还剩几处，带他去大地图上看。只数，不标；标开过的在大地图那一页。"""

    def __init__(self):
        super().__init__()
        self._stamp, self._opened, self._drawn = (), frozenset(), None
        self.about, self.total = Text(face="small", ink="text2"), Text(face="body")
        self.every = small(t("tools.every"), lambda: self._see(world_chests.GROUPS), "tonal")
        self.rows = {group: Kind(group, lambda group=group: self._see((group,))) for group in ORDER}
        column, top = self.roll(), QHBoxLayout()
        column.parentWidget().setMaximumWidth(WIDE)
        top.addWidget(self.total, 1)
        top.addWidget(self.every)
        column.addWidget(self.about)
        column.addLayout(top)
        self.lines = []
        for row in self.rows.values():
            line = QFrame()
            line.setObjectName("rule")
            line.setFixedHeight(1)
            self.lines.append(line)
            column.addWidget(line)
            column.addWidget(row)
        column.addStretch(1)
        self.paint_style()

    def css(self) -> str:
        return super().css() + f"QFrame#rule {{background:{look.color('border')}; border:0;}}"

    @property
    def area(self):
        return self.box.itemAt(0).widget()

    def sync(self) -> None:
        """文件没变就不重读。一时读不出来的先照旧，下一拍再读。"""
        try:
            seen = world_chests.FILE.stat()
            stamp = seen.st_mtime_ns, seen.st_size
        except OSError:
            stamp = None
        if stamp != self._stamp:
            try:
                self._opened, self._stamp = frozenset(world_chests.opened()), stamp
            except OSError:
                pass
        now = self._opened, chest_book.READY, look.color("text"), self.devicePixelRatioF()
        if now != self._drawn:
            self._drawn = now
            self._draw()

    def _draw(self) -> None:
        every = [place for region in MAPS for place in world_chests.places(region)]
        opened = sum(place.id in self._opened for place in every)
        self.about.say(t("tools.about") + (t("tools.about_daily") if chest_book.READY else ""))
        self.total.say(t("chest.broken") if not every else t("tools.total", n=len(every), done=opened) if opened else t("tools.total_new", n=len(every)))
        for widget in (self.every, *self.lines, *self.rows.values()):
            widget.setVisible(bool(every))
        for group, row in self.rows.items():
            row.show_left({region: left for region, (left, total) in self._left((group,)).items() if total})

    def _left(self, groups) -> dict:
        """{图: (还剩几处, 一共几处)}。"""
        found = {}
        for region in MAPS:
            mine = [place.id for place in world_chests.places(region) if place.group in groups]
            found[region] = len(set(mine) - self._opened), len(mine)
        return found

    def _see(self, groups) -> None:
        """开剩得最多的那张图。都开过了的开本来最多的那张：标错了，要去那里改回来。"""
        left = self._left(groups)
        self.ask(Press("", "see_chests", (max(left, key=left.get), tuple(groups))))
