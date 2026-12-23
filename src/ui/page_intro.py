"""每个功能页顶部的说明条：这页是干嘛的、会不会操作游戏、和别的页有什么不同。只显示文字。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

from ok.ui.qt.kit.theme import theme

SAFE = "只看不动"
ACTS = "会操作游戏"
PAGES = {
    "map": ("大地图", "看你现在在哪、今天发现的特殊奇波在哪。还能在图上画自己的路线。",
            SAFE, "这页只是看游戏画面，不会替你按键。", "想自动跑图请回「首页」。"),
    "habitat": ("奇波栖息地", "想找某一种奇波？这里列出每种奇波住在哪、从哪走过去最近。",
                ACTS, "「核对现场」只看不动。「试走往返」会真的按键，让角色走一小段再走回来；不点它就不会移动角色。",
                "「首页」是整张图自动飞一遍；这页是按奇波种类查具体位置。"),
    "cycle": ("定点蹲守", "选一种普通奇波和它的一处栖息地，计划每 10 分钟回来看一次。",
              SAFE, "现在只能选目标、在电脑里模拟一遍，不会真的击杀或捕捉。",
              "「奇波栖息地」是查位置；这页是反复蹲同一处。"),
    "eggs": ("捡蛋点", "查找两张地图上的奇波蛋，或切到「双图采集」按物品规划路线。",
             SAFE, "计算和模拟不会自动拾取。点位是否刷新，请在游戏中确认。",
             "可以在大地图预览每一段路线。"),
    "gather": ("野外材料", "想采某一种材料？选好名字，这里写它在哪、从哪个传送点出发、按什么顺序去。",
               SAFE, "连的是直线，中间有没有山、能不能走没有查过。软件不会替你去采。", ""),
    "routes": ("自定义路线", "不想用随包路线？在这里管理你自己画的路线，并检查路线会不会撞山、落水。",
               SAFE, "检查只在电脑里算，不会移动角色。一般玩家用不到这页。",
               "「首页」用的是作者录好的整图路线，不需要来这里。"),
    "agent": ("AI 接入（进阶）", "给会用 AI 编程助手的人看的状态页：本机调试通道开没开、风险确认勾没勾。",
              SAFE, "打开这页不会授权任何东西，也不会发送命令。普通玩家可以忽略。", ""),
    "apps": ("别让这些软件跟着开", "游戏在后台桌面里跑的时候，开机自己打开的软件（QQ、微信这些）会在那边也开一份。打上勾的就不会。",
             SAFE, "下次打开后台桌面时生效，不影响你平时用的桌面。不勾也能正常用。", ""),
}


class Intro(QFrame):
    """标题、一句话用途、是否操作游戏的标签，以及与其他页的区别。"""

    def __init__(self, key: str, *, compact: bool = False):
        super().__init__()
        self.title_text, self.what_text, self.kind, self.effect_text, self.other_text = PAGES[key]
        self.setObjectName("pageIntro")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 12, 16, 12)
        box.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.title = QLabel(self.title_text)
        self.title.setObjectName("introTitle")
        self.title.setAccessibleName("功能页标题")
        self.badge = QLabel(self.kind)
        self.badge.setObjectName("introBadge")
        self.badge.setProperty("acts", self.kind == ACTS)
        self.badge.setAccessibleName("是否操作游戏")
        self.badge.setToolTip(self.effect_text)
        head.addWidget(self.title)
        head.addWidget(self.badge)
        head.addStretch(1)
        box.addLayout(head)
        self.what = QLabel(self.what_text)
        self.what.setObjectName("introWhat")
        self.what.setAccessibleName("功能页说明")
        self.effect = QLabel(self.effect_text)
        self.effect.setObjectName("introNote")
        self.other = QLabel(self.other_text)
        self.other.setObjectName("introNote")
        for label in (self.what, self.effect, self.other):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            box.addWidget(label)
        self.other.setVisible(bool(self.other_text) and not compact)
        self.effect.setVisible(not compact)
        if compact:
            self.what.setText(f"{self.what_text}{self.effect_text}")
        self.apply_theme()
        theme.changed.connect(self.apply_theme)

    def apply_theme(self) -> None:
        ink, sub, soft, line, good, warn = (
            ("#f3f6fb", "#b6c2d4", "#1f2632", "#33405a", "#4ade80", "#fbbf24") if theme.is_dark() else
            ("#122a41", "#465d75", "#f1f6fb", "#cfe0ee", "#15803d", "#b45309"))
        self.setStyleSheet(f"""
            QFrame#pageIntro {{background:{soft}; border:1px solid {line}; border-radius:12px;}}
            QLabel {{background:transparent; border:0; color:{sub}; font-size:13px;}}
            QLabel#introTitle {{color:{ink}; font-size:21px; font-weight:700;}}
            QLabel#introWhat {{color:{ink}; font-size:15px;}}
            QLabel#introBadge {{color:{good}; border:1px solid {good}; border-radius:9px; padding:1px 8px;
                               font-size:12px; font-weight:600;}}
            QLabel#introBadge[acts="true"] {{color:{warn}; border-color:{warn};}}""")
