"""大地图上「有蛋的蛋巢」：跑图路过时认出来的，画个蛋，旁边写有几处，点「去捡蛋」就让自动跑图去捡。只读 user_data/eggs.json，不产生键鼠输入。"""
from ok.ui.qt.kit import Button
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QMessageBox

from src.kibo import consent, data_pack, egg_sightings, server_trial, servers, side_way
from src.kibo.game_launcher import playing
from src.kibo.place_text import MAPS
from src.kibo.run_index import BOTH
from src.ui import actions
from src.ui.texts import t

ICON = "UI/Atlas/MapNode/tex_icon_mapnode_kiboegg.png"
SIZE = 30                     # 图标多大（屏幕像素）
MINUTES = 1.2                 # 一个蛋大约几分钟，连飞过去带捡。照真跑过的：16 个 20 分钟，20 个 23 分钟
GO = "好，马上开始。想停就点「停止」。"
REFUSED = {                   # actions.fetch_eggs 没开始成的原因 → 说什么、带他去哪里（line_layer.DOORS）
    "risk": ("「我已了解键鼠模拟的封号风险」还没打勾，软件不会替你打。去首页看清楚，同意就自己打勾，再回来点「去捡蛋」。", "risk"),
    "hotkey": ("用你自己的桌面去捡，得先有一个能用的停止键。现在没定，或者被别的软件占了。", "hotkey"),
    "soon": ("慢一点，刚点过。", ""),
    "busy": ("软件正忙着，先停下才能去捡蛋。", ""),
    "update": ("正在更新软件，更新好再点。", ""),
    "owner": ("别的程序正在操作 ok-kibo，先断开它才能去捡。", ""),
    "admin": ("游戏是用管理员身份开的，软件不是，捡不了。用管理员身份重开软件，再回来点「去捡蛋」。", "admin"),
    "far": (t("toast.egg_far"), ""),
    "none": ("软件还没准备好，等几秒再点。", "")}
NOWHERE = ("现在还不知道哪里有蛋。\n\n先跑一趟图：路过蛋巢时，软件会认出里面有没有蛋，画在大地图上。跑完再点「去捡蛋」，它就一个一个飞过去捡。\n\n"
           "大部分蛋巢每周三凌晨 4 点换一批蛋。")
ELSEWHERE = "{here}现在没有要去捡的，{there}蛋巢有蛋。\n\n先把地图换过去，再点「去捡蛋」。"
NOT_KEPT = "没存下来，这次先不去。请再点一次。"
ABROAD = "你上回玩的是{server}，那边现在还不能捡蛋，要在国服捡。"
WAIT = "游戏资料正在准备，等十来秒再点。"


def first_words(where: str, count: int) -> str:
    """第一次去捡之前说清楚的那段话，「每天刷新」那一页也用。count 是 0：要先跑图，还不知道有几处。不还手的外服不说几处、几分钟：头一回只先试一个。"""
    far = t("daily.far_egg" if side_way.able() else "daily.far_egg_up")
    if not actions.fights():
        return t("daily.first_egg_do", beset=t("daily.beset_leave"), far=far)
    ahead = t("daily.first_egg", where=where, n=count, min=max(1, round(count * MINUTES))) if count else t("daily.first_egg_later")
    return ahead + "\n\n" + t("daily.first_egg_do", beset=t("daily.beset_hit"), far=far)


class EggLayer:
    """on 关掉就不画。文件变了、换了图、过了换蛋的时候、游戏数据重装过，才重新读。"""

    def __init__(self, canvas):
        self.canvas, self.on, self._key, self._nests = canvas, True, None, []

    def nests(self):
        if data_pack.busy():                    # 游戏数据正在后台展开，现在去问，界面要陪着停十来秒：先照旧，下次再问
            return self._nests if self._key and self._key[0] == self.canvas.region else []
        try:
            stamp = egg_sightings.FILE.stat().st_mtime_ns
        except OSError:
            stamp = None
        key = self.canvas.region, stamp, egg_sightings.circles(), egg_sightings.week_of(egg_sightings.now()), data_pack.changes()
        if key != self._key:
            self._key, self._nests = key, egg_sightings.there(self.canvas.region)
        return self._nests

    def paint(self, painter):
        icon = self.canvas._icon(ICON) if self.on and self.nests() else None
        if icon is None or icon.isNull():
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        size = SIZE * (.75 if self.canvas.zoom < .25 else 1.)
        for nest in self.nests():
            at = self.canvas._screen(nest.x, nest.y)
            painter.setOpacity(.5 if nest.shut else 1.)               # 软件去不了的淡一点，他可以自己去
            if -size < at.x() < self.canvas.width() + size and -size < at.y() < self.canvas.height() + size:
                painter.drawPixmap(QRectF(at - QPointF(size / 2, size / 2), at + QPointF(size / 2, size / 2)), icon, QRectF(icon.rect()))
        painter.setOpacity(1.)


class EggToggle(Button):
    """「有蛋的 24 处」，点一下藏起来、再点一下又画上。一处都不知道时不显示。放进页面以后再 refresh，不然会单独弹成一个窗口。"""

    def __init__(self, layer):
        super().__init__("", size="small")
        self.layer = layer
        self.setCheckable(True)
        self.setChecked(True)
        self.setToolTip("跑图路过时认出来的，这些蛋巢现在有蛋，图上画着蛋。会换的那些每周三凌晨 4 点换一批。画得淡的软件去不了，要自己去捡。点一下就不画")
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
        self.about = "自动传送、飞到每个有蛋的蛋巢，把蛋捡进背包。会动鼠标键盘；只借这一趟，平时选的路线和高度捡完原样还回去"
        self.setToolTip(self.about)
        self.clicked.connect(lambda: self.start([self.layer.canvas.region] if self.layer.nests() else []))

    def refresh(self):
        self.setToolTip(self.about + ("。被奇波缠上时可以先帮你打掉，说明在「每天刷新」" if actions.offers_clear() else ""))
        self.show()

    def start(self, regions):
        """去捡这几张图上的。地图上点的只捡眼前这张，首页点的两张都捡。"""
        if data_pack.busy():                    # 正在展开，有没有蛋这会儿说不准，去问的话窗口要停十来秒
            return self.tell(WAIT)
        counts = {region: sum(not nest.shut for nest in self.layer.nests()) if region == self.layer.canvas.region else len(egg_sightings.todo(region)) for region in regions}
        counts = {region: count for region, count in counts.items() if count}
        if not counts:
            return self.tell(self.nowhere())
        if away := self.away():
            return self.tell(away)
        name, count = BOTH if len(counts) > 1 else MAPS.get(*counts, ""), sum(counts.values())
        says = "和".join(MAPS[region] for region in counts)
        if doubt := actions.doubt(servers.EGG):             # 先试过一个了，还没说做对没有
            ok = self.judge(doubt[0])
            if ok is None:
                return
            if not actions.judged(servers.EGG, ok, doubt[1]):
                return self.tell(NOT_KEPT)
            if not ok:
                return self.tell(t("daily.wrong", server=servers.NAMES[doubt[1]]))
        if who := actions.newcomer(servers.EGG):            # 这个外服还没人试过
            if not self.ask(actions.new_words(servers.EGG)):
                return
            if not actions.nod(*who):
                return self.tell(NOT_KEPT)
        if not consent.given(*actions.PICKING):
            if not self.ask(first_words(says, count)):
                return
            if not consent.agree(*actions.PICKING):
                return self.tell(NOT_KEPT)
            actions.fights() and consent.agree(*actions.CLEARING)    # 刚看的那段说明里写着。存不下来也照样去捡，只是被缠上不还手
        self.off(name)

    def off(self, name, ask=True):
        refused = actions.fetch_eggs(name, self.window(), ask=ask)
        if refused == "tested":
            from src.ui.line_layer import check_first
            return check_first(self, lambda: self.off(name, ask=False))
        self.tell(*((self.away() or REFUSED["none"][0], "") if refused == "abroad" else REFUSED.get(refused, REFUSED["none"]) if refused else (GO, "")))

    def away(self):
        """玩的是还不能捡蛋的外服，说一句。能捡的、国服是空的。"""
        lang = playing()
        if lang not in servers.NAMES or not actions.shut(servers.EGG):
            return ""
        return t("daily.wrong", server=servers.NAMES[lang]) if server_trial.wrong(lang, servers.EGG) else ABROAD.format(server=servers.NAMES[lang])

    def nowhere(self):
        """没有可捡的，为什么：没有资料；蛋在别的图上；还没看到过。"""
        data = data_pack.state()
        if data.kind == "none":
            return data.words
        abroad = "\n\n" + self.away() if self.away() else ""
        here = self.layer.canvas.region
        there = [f"{name}有 {count} 处" for region, name in MAPS.items() if region != here and (count := len(egg_sightings.todo(region)))]
        return (ELSEWHERE.format(here=MAPS.get(here, "这张图"), there="、".join(there)) if there else REFUSED["far"][0] if any(egg_sightings.there(region) for region in MAPS) else NOWHERE) + abroad

    def ask(self, text):
        return QMessageBox.question(self, "去捡蛋", text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def judge(self, text):
        """先试的那一个做对了没有：真、假；没答是 None。"""
        box = QMessageBox(QMessageBox.Question, "去捡蛋", text, QMessageBox.NoButton, self)
        yes, no = box.addButton(t("new.right"), QMessageBox.YesRole), box.addButton(t("new.wrong"), QMessageBox.NoRole)
        later = box.addButton(t("new.later"), QMessageBox.RejectRole)
        box.setDefaultButton(later)
        box.setEscapeButton(later)
        box.exec()
        return {yes: True, no: False}.get(box.clickedButton())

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
