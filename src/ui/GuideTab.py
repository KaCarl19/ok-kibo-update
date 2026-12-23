"""主窗口内的分步引导。只读取本机状态，不启动任务或改写玩家设置。"""
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QFrame, QGraphicsDropShadowEffect, QGridLayout,
                               QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from ok.ui.qt.kit.theme import theme
from src.kibo.patrol import DATA, REGIONS, VERSION
from src.kibo.patrol_mesh.apc_local import FILES


SEEN = DATA / "guide_seen"
EDITION = "tips-2026-12"
SETTINGS = (
    ("小地图", "锁定方向"),
    ("移动方向视角辅助", "关闭"),
    ("星结吸附", "开启"),
    ("星结吸附强度", "低"),
)
KEYS = (
    ("前进  /  骑乘", "W  /  长按空格"),
    ("上升  /  下降", "空格  /  Ctrl"),
    ("退出骑乘  /  坐骑轮盘", "T  /  长按 T"),
    ("切换角色", "1、2、3"),
)
STEPS = (
    ("对照测试账号设置", "在游戏里打开「设置 → 其他」。下列选项已在测试账号核实，可按需对照。", "去大地图"),
    ("确认角色位置", "进入大世界，露出完整小地图。点「回到我的位置」，核对地图、位置和朝向。", "下一步"),
    ("画一条路线", "在新芽山谷或弗利斯城邦切到平面地图，点「画路线」。左键点选或拖动画线，右键撤销。", "下一步"),
    ("存下来，或者去飞", "画完等几秒，点地图下面那一条，右边写着哪里飞不了。点「存下来」起个名字，点「飞这条」就出发。", "完成"),
)


def checks(task, manager, folder=DATA / "terrain_local" / VERSION):
    window = getattr(manager, "hwnd_window", None)
    width = getattr(window, "width", 0)
    height = getattr(window, "height", 0)
    visible = bool(getattr(window, "exists", False))
    suitable = visible and height >= 700 and abs(width / height / (16 / 9) - 1) <= .04
    child = bool(manager and manager.uses_child_session())
    selected = [region for region, name in REGIONS.items() if task and task.config.get(name) is True]
    files = [filename for region in selected for filename in FILES[region]]
    if task and task.config.get("仅预检地图手绘路线") is not True:
        files.append("apc-network.json")
    available = bool(selected) and all((folder / filename).is_file() for filename in files)
    rows = [
        (suitable, f"游戏画面 {width}×{height}，建议使用 16∶9" if visible else "没找到游戏窗口"),
        (child, "选的是在后台跑" if child else "选的是用你现在的桌面"),
    ]
    if task is None:                                        # 预检只在开发的电脑上有
        return rows
    return rows + [
        (bool(selected), "预检范围为" + "、".join(REGIONS[key] for key in selected) if selected else "请在三维路线预检中选择地图"),
        (available, f"已找到 {VERSION} 版地形文件，预检时再校验" if available else f"请检查地图选择和 {VERSION} 版地形文件"),
    ]


def install_guide(window, seen=None, near=None):
    """在框架的顶部运行栏挂载一次。无界面和没有运行栏的宿主不受影响。near 见 GuideTip。
    新首页自己带着「第一次用」那三步，叫它出来的那个按钮也没有了，就不装。"""
    existing = getattr(window, "_kibo_guide", None)
    bar = getattr(window, "run_bar", None)
    if existing is not None or not isinstance(bar, QWidget) or not isinstance(bar.layout(), QHBoxLayout):
        return existing
    if near is not None and getattr(getattr(window, "_kibo_shell", None), "start", None) is not None:
        return None
    window._kibo_guide = GuideTip(window, seen, near)
    return window._kibo_guide


def _label(name):
    widget = QLabel()
    widget.setObjectName(name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


def _button(text, callback):
    widget = QPushButton(text)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(callback)
    return widget


class GuideTip(QFrame):
    def __init__(self, window, seen=None, near=None):
        """near 是新外壳给的一个控件：引导贴着它出现，不往顶栏上放按钮，也不自己弹，只等首页上那个「第一次用」来叫。"""
        super().__init__(window)
        self.hide()
        self.host, self.near = window, near
        self.seen = Path(seen) if seen is not None else SEEN
        self.index = 0
        self.reference_open = False
        try:
            self._first = not self.seen.exists()
            self._updated = not self._first and self.seen.read_bytes() != EDITION.encode()
        except OSError:
            self._first = self._updated = False
        if near is not None:
            self._first = self._updated = False
        self.setObjectName("kiboGuide")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.entry = _button("新手引导", self.start)
        self.entry.setAccessibleName("新手引导")
        if near is None:
            window.run_bar.layout().insertWidget(1, self.entry)
        self._size_entry()
        self.ring = QFrame(window)
        self.ring.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.ring.hide()
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(22)
        shadow.setOffset(0, 5)
        shadow.setColor(QColor(0, 12, 30, 65))
        self.setGraphicsEffect(shadow)
        box = QVBoxLayout(self)
        box.setContentsMargins(18, 11, 18, 14)
        box.setSpacing(11)
        head = QHBoxLayout()
        self.counter = _label("counter")
        self.counter.setWordWrap(False)
        head.addWidget(self.counter)
        head.addStretch()
        self.skip = _button("跳过", self.finish)
        self.skip.setToolTip("跳过引导（Esc），随时可从顶部重新打开" if near is None else "跳过引导（Esc），首页上随时能再打开")
        head.addWidget(self.skip)
        box.addLayout(head)
        progress = QHBoxLayout()
        progress.setSpacing(5)
        self.steps = []
        for _ in STEPS:
            part = QFrame()
            part.setFixedHeight(3)
            progress.addWidget(part, 1)
            self.steps.append(part)
        box.addLayout(progress)

        # 仅正文可以滚动，小窗口和放大字体下保留跳过、返回和继续。
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("guideBody")
        self.content = QVBoxLayout(body)
        self.content.setContentsMargins(0, 0, 0, 0)
        self.content.setSpacing(9)
        self.heading = _label("heading")
        self.copy = _label("copy")
        self.note = _label("note")
        self.content.addWidget(self.heading)
        self.content.addWidget(self.copy)
        self.table = QFrame()
        self.table.setObjectName("guideTable")
        grid = QGridLayout(self.table)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setSpacing(8)
        grid.setColumnStretch(0, 1)
        self.rows = []
        for i in range(4):
            key, value = _label("key"), _label("value")
            value.setWordWrap(False)
            grid.addWidget(key, i, 0)
            grid.addWidget(value, i, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.rows.append((key, value))
        self.content.addWidget(self.table)
        self.content.addWidget(self.note)
        self.content.addStretch()
        self.scroll.setWidget(body)
        box.addWidget(self.scroll, 1)
        foot = QHBoxLayout()
        foot.setSpacing(4)
        self.back = _button("上一步", self.previous)
        self.extra = _button("按键与建议", self.details)
        self.next_button = _button("", self.advance)
        self.next_button.setObjectName("next")
        foot.addWidget(self.back)
        foot.addWidget(self.extra)
        foot.addStretch()
        foot.addWidget(self.next_button)
        box.addLayout(foot)
        self.timer = QTimer(self)
        self.timer.setInterval(450)
        self.timer.timeout.connect(self._tick)
        self.apply_theme()
        theme.changed.connect(self.apply_theme)
        window.installEventFilter(self)
        if self._first and self.host.isVisible():
            self.timer.start()

    def _size_entry(self):
        compact = self.host.width() < 820
        label = "?" if compact else "新手引导"
        self.entry.setText(label + (" ·" if self._updated else ""))
        self.entry.setFixedSize(34 if compact else 82, 30)
        self.entry.setToolTip("新手引导已更新，查看测试账号设置" if self._updated else "重新查看新手引导")

    def apply_theme(self):
        bg, ink, sub, soft, line, accent, primary = (
            ("#1c2029", "#f3f6fb", "#b6c2d4", "#262e3c", "#3a475c", "#74d5ff", "#073447")
            if theme.is_dark() else
            ("#ffffff", "#122a41", "#465d75", "#eff6fc", "#d0e2f1", "#036999", "#ffffff"))
        self.accent = accent
        self.line = line
        self.ring.setStyleSheet(f"background:transparent; border:2px solid {accent}; border-radius:9px;")
        self.entry.setStyleSheet(f"""
            QPushButton {{color:{accent}; background:{soft}; border:1px solid {line}; border-radius:8px;
                         font-size:13px; font-weight:600; padding:0;}}
            QPushButton:hover, QPushButton:focus {{border-color:{accent};}}""")
        self.setStyleSheet(f"""
            QFrame#kiboGuide {{background:{bg}; border:1px solid {line}; border-radius:15px;}}
            QScrollArea, QWidget#guideBody, QScrollArea > QWidget {{background:transparent; border:0;}}
            QFrame#guideTable {{background:{soft}; border-radius:9px; border:0;}}
            QLabel {{background:transparent; color:{ink}; font-size:14px; border:0; padding:0;}}
            QLabel#heading {{font-size:19px; font-weight:700;}}
            QLabel#counter, QLabel#value {{color:{accent}; font-size:13px; font-weight:600;}}
            QLabel#note, QLabel#key {{color:{sub}; font-size:13px;}}
            QPushButton {{background:transparent; color:{sub}; border:1px solid transparent;
                         border-radius:7px; padding:6px 8px; font-size:13px;}}
            QPushButton:hover {{color:{accent}; background:{soft};}}
            QPushButton#next {{background:{accent}; color:{primary}; font-weight:600; padding:7px 13px;}}
            QPushButton#next:hover {{border-color:{ink};}}
            QPushButton:focus {{border-color:{accent};}}""")
        self._progress()
        if not self.isHidden():
            self.reposition()

    def _progress(self):
        for i, part in enumerate(self.steps):
            part.setStyleSheet(f"border-radius:1px; background:{self.accent if i <= self.index else self.line};")

    def _page(self, name):
        return next((p for p in getattr(self.host, "_pages", {}).values() if type(p).__name__ == name), None)

    def _patrol_pages(self):
        """兼容旧版综合页和新版分栏页。"""
        pages = getattr(self.host, "_pages", {}).values()
        names = {"PatrolTab", "DailyPatrolTab", "HabitatCycleTab", "EggsTab", "RoutePlanTab"}
        return tuple(page for page in pages if type(page).__name__ in names)

    def busy(self, *, include_channel=True):
        def active(task):
            # 常驻通道会占用 current_task。没有按键保持时允许玩家手动翻页。
            return (task is not None and (include_channel or type(task).__name__ != "AIControlTask"
                                         or bool(getattr(task, "held", None))))

        executor = getattr(self.host, "executor", None)
        return (active(getattr(executor, "current_task", None))
                or getattr(executor, "exclusive_owner", None) is not None
                or any(t.enabled and active(t) for t in list(getattr(executor, "onetime_tasks", ())))
                or any(getattr(page, "worker", None) is not None for page in self._patrol_pages())
                or any(getattr(getattr(page, "dialog", None), "worker", None) is not None
                       for page in self._patrol_pages())
                or any(getattr(getattr(page, "habitats", None), "worker", None) is not None
                       for page in self._patrol_pages()))

    def eventFilter(self, obj, event):
        kind = event.type()
        if obj is self.host:
            if kind == QEvent.Type.Resize:
                self._size_entry()
                if not self.isHidden():
                    QTimer.singleShot(0, self, self.reposition)
            elif kind == QEvent.Type.Show and self._first:
                self.timer.start()
            elif kind == QEvent.Type.Hide:
                self._dismiss()
        # 只在本窗提示可见时优先处理 Esc，不影响弹出菜单、对话框和地图原来的快捷键。
        if (kind in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress)
                and event.key() == Qt.Key.Key_Escape and self.isVisible()
                and isinstance(obj, QWidget) and obj.window() == self.host
                and not QApplication.activeModalWidget() and not QApplication.activePopupWidget()):
            event.accept()
            if kind == QEvent.Type.KeyPress:
                self.finish()
            return True
        return super().eventFilter(obj, event)

    def _tick(self):
        if self._first:
            self.offer()
        elif not self.isHidden():
            if not self._started_busy and self.busy(include_channel=False):
                self._dismiss()
            elif self.host.isActiveWindow():
                self.reposition()

    def offer(self):
        if (self._first and self.host.isVisible() and self.host.isActiveWindow()
                and not self.host.isMinimized() and not QApplication.activeModalWidget()
                and not QApplication.activePopupWidget() and not self.busy()):
            if self.seen.exists():
                self._first = False
                self.timer.stop()
            else:
                self.start()

    def start(self):
        self._first = False
        self.index = 0
        self.reference_open = False
        self._started_busy = self.busy(include_channel=False)
        self.render()
        self.show()
        QApplication.instance().installEventFilter(self)
        self.timer.start()
        self.reposition()

    def _dismiss(self):
        self.timer.stop()
        QApplication.instance().removeEventFilter(self)
        self.ring.hide()
        self.hide()

    def finish(self):
        self._first = False
        self._dismiss()
        try:
            self.seen.parent.mkdir(parents=True, exist_ok=True)
            self.seen.write_text(EDITION, encoding="utf-8")
            self._updated = False
            self._size_entry()
        except OSError:
            self.entry.setToolTip("无法保存引导状态，下次启动可能再次显示")

    def previous(self):
        self.go(max(0, self.index - 1))

    def advance(self):
        if self.index == len(STEPS) - 1:
            self.finish()
        else:
            self.go(self.index + 1)

    def go(self, index):
        self.reference_open = False
        self.index = index
        page = self._destination(index)
        if page is not None and not page.isVisible() and not self.busy(include_channel=False):
            self.host.switch_to(page)
        self.render()
        QTimer.singleShot(0, self, self.reposition)

    def _destination(self, index):
        return self._page("MapTab") if index in (1, 2, 3) else None

    def details(self):
        if self.index == 0:
            self.reference_open = not self.reference_open
        self.render()

    def status(self):
        from ok import og
        try:
            executor = getattr(self.host, "executor", None)
            task = executor.get_task_by_class_name("MeshPlanTask") if executor else None
            rows = checks(task, getattr(og, "device_manager", None))
            return [(text, "正常" if ok else "待确认") for ok, text in rows]
        except Exception:
            return [("检查暂不可用，可稍后重试", "待确认")]

    def render(self):
        i = self.index
        title, text, label = STEPS[i]
        self.counter.setText(f"新手引导     {i + 1} / {len(STEPS)}")
        self._progress()
        self.back.setVisible(i > 0)
        self.extra.setVisible(i < 2)
        self.extra.setText("重新检查" if i else "返回设置" if self.reference_open else "按键与建议")
        rows = ()
        if self.reference_open:
            title, text = "按键与建议", "按键以你自己的绑定为准。下面的建议未做实飞对照。"
            rows = KEYS
            note = ("建议关闭 HDR、野外 BOSS 登场演出和奇波对决邀请，保留战斗敌方指示器。"
                    "帧率不影响（30、60 帧都量过，一样）；镜头灵敏度软件自己会量，可保留自己的设置。\n"
                    "历史软件标定仅供参考：长按空格 1.5 秒，视角放平 1040 像素，转向 12.5 像素/度。")
        elif i == 0:
            rows = SETTINGS
            note = "测试画面 1920 × 1080（16∶9） · 在后台跑\n引导不会修改你的设置。"
        elif i == 1:
            rows = self.status()
            note = "没有连接游戏也可以画路线。"
        elif i == 2:
            note = "用「搜索与图层」查找目标，切到「立体地图」看地形。画的线会留着，下次打开还在。"
        else:
            note = "不点「飞这条」，就不会移动角色。存下来的随时能再点开看、改名、删掉。"
        if self.busy(include_channel=False) or not self._destination(i + 1):
            if label.startswith("去"):
                label = "下一步"
        self.heading.setText(title)
        self.copy.setText(text)
        for n, (key, value) in enumerate(self.rows):
            key.setVisible(n < len(rows))
            value.setVisible(n < len(rows))
            if n < len(rows):
                key.setText(rows[n][0])
                value.setText(rows[n][1])
        self.table.setVisible(bool(rows))
        self.note.setText(note)
        self.next_button.setText(label)
        self.scroll.verticalScrollBar().setValue(0)
        self._size = None
        self.reposition()

    def anchor(self):
        page = self._destination(self.index)
        if page is not None and page.isVisible() and page.window() is self.host:
            names = {1: ("follow_button",), 2: ("draw_route", "relief_button"), 3: ("line_bar", "draw_route", "relief_button")}
            for name in names[self.index]:
                widget = getattr(page, name, None)
                if widget and widget.isVisible() and not widget.visibleRegion().isEmpty():
                    if name != "draw_route" or widget.isEnabled():
                        return widget
        return self.entry if self.near is None else self.near

    def reposition(self):
        if self.isHidden():
            return
        area = self.host.rect().adjusted(10, 10, -10, -10)
        width = min(390, area.width())
        # 跟随角色时箭头在画布中央。保留箭头及周围的方向提示，不读取角色坐标。
        page = self._destination(self.index)
        canvas = getattr(page, "canvas", None) if page is not None and page.window() is self.host else None
        centre = None
        if self.index in (1, 2, 3) and canvas is not None and canvas.isVisible():
            centre = canvas.mapTo(self.host, canvas.rect().center())
            room = max(centre.x() - area.left(), area.right() - centre.x()) - 40
            width = min(width, max(300, room))
        target = self.anchor()
        rect = QRect(target.mapTo(self.host, QPoint()), target.size()).intersected(area)
        if self._size != (width, area.height()):
            self._size = width, area.height()
            self.ensurePolished()
            # 窗口由窄变宽时，原来的滚动条可能让正文多换一行，先按完整宽度重排。
            self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setFixedWidth(width)
            self.layout().activate()
            body_width = width - self.layout().contentsMargins().left() * 2 - 4
            body_height = self.content.heightForWidth(body_width)
            chrome = self.layout().sizeHint().height() - self.scroll.sizeHint().height()
            self.setFixedHeight(min(area.height(), chrome + body_height + 6))
            self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # 优先贴近控件下沿。空间不足时换到另一侧，保留控件可点击区域。
        margin = 12
        x, y = rect.left(), rect.bottom() + margin
        if y + self.height() > area.bottom():
            if rect.top() - self.height() - margin >= area.top():
                y = rect.top() - self.height() - margin
            elif rect.right() + margin + width <= area.right():
                x = rect.right() + margin
            elif rect.left() - margin - width >= area.left():
                x = rect.left() - margin - width
        x = max(area.left(), min(x, area.right() - width + 1))
        y = max(area.top(), min(y, area.bottom() - self.height() + 1))
        if centre is not None and QRect(x, y, width, self.height()).adjusted(-39, -39, 39, 39).contains(centre):
            sides = (centre.x() - width - 40, centre.x() + 40)
            choices = [p for p in sides if area.left() <= p and p + width - 1 <= area.right()]
            if choices:
                x = min(choices, key=lambda p: abs(p - x))
        self.setGeometry(x, y, width, self.height())
        self.ring.setGeometry(rect.adjusted(-3, -3, 3, 3))
        self.ring.setVisible(not self.geometry().intersects(rect))
        self.ring.raise_()
        self.raise_()
