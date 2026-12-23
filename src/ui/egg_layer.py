"""大地图上「有蛋的蛋巢」：跑图路过时认出来的，画个蛋，旁边写有几处，点「去捡蛋」就让自动跑图去捡。只读 user_data/eggs.json，不产生键鼠输入。"""
from ok.ui.qt.kit import Button
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QMessageBox

from src.kibo import consent, data_pack, egg_sightings
from src.kibo.place_text import MAPS
from src.kibo.run_index import BOTH
from src.ui import actions

ICON = "UI/Atlas/MapNode/tex_icon_mapnode_kiboegg.png"
SIZE = 30                     # 图标多大（屏幕像素）
MINUTES = .75                 # 一个蛋大约几分钟，连飞过去带捡
GO = "好，马上开始。想停就点「停止」。"
REFUSED = {                   # actions.fetch_eggs 没开始成的原因 → 说什么、带他去哪里（line_layer.DOORS）
    "risk": ("「我已了解键鼠模拟的封号风险」还没打勾，软件不会替你打。去首页看清楚，同意就自己打勾，再回来点「去捡蛋」。", "risk"),
    "hotkey": ("用你自己的桌面去捡，得先有一个能用的停止键。现在没定，或者被别的软件占了。", "hotkey"),
    "soon": ("慢一点，刚点过。", ""),
    "busy": ("软件正忙着，先停下才能去捡蛋。", ""),
    "update": ("正在更新软件，更新好会自己重开，到时候再点。", ""),
    "owner": ("别的程序正在操作 ok-kibo，先断开它才能去捡。", ""),
    "none": ("软件还没准备好，等几秒再点。", "")}
NOWHERE = ("现在还不知道哪里有蛋。\n\n先跑一趟图：路过蛋巢时，软件会认出里面有没有蛋，画在大地图上。跑完再点「去捡蛋」，它就一个一个飞过去捡。\n\n"
           "大部分蛋巢每周三凌晨 4 点换一批蛋。")
ELSEWHERE = "{here}现在没有要去捡的，{there}蛋巢有蛋。\n\n先把地图换过去，再点「去捡蛋」。"
WAIT = "游戏资料正在准备，等十来秒再点。"


class EggLayer:
    """on 关掉就不画。文件变了、换了图、过了换蛋的时候才重新读。"""

    def __init__(self, canvas):
        self.canvas, self.on, self._key, self._nests = canvas, True, None, []

    def nests(self):
        if data_pack.busy():                    # 游戏数据正在后台展开，现在去问，界面要陪着停十来秒：先照旧，下次再问
            return self._nests if self._key and self._key[0] == self.canvas.region else []
        try:
            stamp = egg_sightings.FILE.stat().st_mtime_ns
        except OSError:
            stamp = None
        key = self.canvas.region, stamp, egg_sightings.week_of(egg_sightings.now())
        if key != self._key:
            self._key, self._nests = key, egg_sightings.todo(self.canvas.region)
        return self._nests

    def paint(self, painter):
        icon = self.canvas._icon(ICON) if self.on and self.nests() else None
        if icon is None or icon.isNull():
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        size = SIZE * (.75 if self.canvas.zoom < .25 else 1.)
        for nest in self.nests():
            at = self.canvas._screen(nest.x, nest.y)
            if -size < at.x() < self.canvas.width() + size and -size < at.y() < self.canvas.height() + size:
                painter.drawPixmap(QRectF(at - QPointF(size / 2, size / 2), at + QPointF(size / 2, size / 2)), icon, QRectF(icon.rect()))


class EggToggle(Button):
    """「有蛋的 24 处」，点一下藏起来、再点一下又画上。一处都不知道时不显示。放进页面以后再 refresh，不然会单独弹成一个窗口。"""

    def __init__(self, layer):
        super().__init__("", size="small")
        self.layer = layer
        self.setCheckable(True)
        self.setChecked(True)
        self.setToolTip("跑图路过时认出来的，这些蛋巢现在有蛋，图上画着蛋。会换的那些每周三凌晨 4 点换一批。点一下就不画")
        self.toggled.connect(self._show)

    def _show(self, on):
        self.layer.on = on
        self.layer.canvas.update()

    def refresh(self):
        count = len(self.layer.nests())
        self.setText(f"有蛋的 {count} 处")
        self.setVisible(count > 0)


class EggGo(Button):
    """「去捡蛋」：把这张图上有蛋的都去捡一遍。第一次先说清楚要做什么，点了同意才去。一直看得到，哪里都没有蛋时说清楚怎么才有。"""

    def __init__(self, layer, open_door=lambda which: None):
        super().__init__("去捡蛋", size="small", variant="tonal")
        self.layer, self.open_door = layer, open_door
        self.setToolTip("自动传送、飞到每个有蛋的蛋巢，把蛋捡进背包。会动鼠标键盘；只借这一趟，平时选的路线和高度捡完原样还回去")
        self.clicked.connect(lambda: self.start([self.layer.canvas.region] if self.layer.nests() else []))

    def refresh(self):
        self.show()

    def start(self, regions):
        """去捡这几张图上的。地图上点的只捡眼前这张，首页点的两张都捡。"""
        if data_pack.busy():                    # 正在展开，有没有蛋这会儿说不准，去问的话窗口要停十来秒
            return self.tell(WAIT)
        counts = {region: len(self.layer.nests() if region == self.layer.canvas.region else egg_sightings.todo(region)) for region in regions}
        counts = {region: count for region, count in counts.items() if count}
        if not counts:
            return self.tell(self.nowhere())
        name, count = BOTH if len(counts) > 1 else MAPS.get(*counts, ""), sum(counts.values())
        says = "和".join(MAPS[region] for region in counts)
        if not consent.given(*actions.PICKING):
            if not self.ask(f"{says}有 {count} 处蛋巢有蛋，全捡一遍大约 {max(1, round(count * MINUTES))} 分钟。\n\n"
                            "软件会操作游戏：一个一个传送、飞过去，下坐骑，把蛋捡进背包。首领旁边的、从上面下不去的会跳过。\n"
                            "随时能点「停止」。\n\n以后点「去捡蛋」就直接去，不再问。在「设置」的「我同意过的事」里能收回。"):
                return
            if not consent.agree(*actions.PICKING):
                return self.tell("没存下来，这次先不去。请再点一次。")
        refused = actions.fetch_eggs(name, self.window())
        self.tell(*(REFUSED.get(refused, REFUSED["none"]) if refused else (GO, "")))

    def nowhere(self):
        """没有可捡的，为什么：资料没有、和游戏对不上；蛋在别的图上；还没看到过。"""
        data = data_pack.state()
        if data.kind != "fits":
            return data.words
        here = self.layer.canvas.region
        there = [f"{name}有 {count} 处" for region, name in MAPS.items() if region != here and (count := len(egg_sightings.todo(region)))]
        return ELSEWHERE.format(here=MAPS.get(here, "这张图"), there="、".join(there)) if there else NOWHERE

    def ask(self, text):
        return QMessageBox.question(self, "去捡蛋", text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def tell(self, text, door=""):
        """开始了不用弹窗，状态条马上就会说；没开始成才说一声，能带他去的带他去。"""
        if text == GO:
            return
        box = QMessageBox(QMessageBox.Information, "去捡蛋", text, QMessageBox.Close, self)
        from src.ui.line_layer import DOORS
        go = box.addButton(DOORS[door][0], QMessageBox.AcceptRole) if door else None
        box.exec()
        if go is not None and box.clickedButton() is go:
            self.open_door(door)
