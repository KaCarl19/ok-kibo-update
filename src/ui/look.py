"""新界面长什么样：颜色、字号、间距、图标。别的文件不写色号，也不写字号。改了色号要跑 tests/test_ui_texts.py，它会算看不看得清。"""
from __future__ import annotations

# 名字 → (深色, 浅色)
COLORS = {
    "window": ("#121218", "#F7F7F8"),            # 主窗口底色
    "sidebar": ("#101015", "#EFEFF1"),           # 左栏、状态条、小窗顶条
    "surface": ("#17171E", "#FFFFFF"),           # 面板底色
    "soft": ("#232A36", "#F1F6FB"),              # 面板里的小卡片、没选中的大选项
    "line": ("#3A475C", "#CFE0EE"),              # 小卡片和选项的边
    "border": ("#262630", "#E3E3E7"),            # 面板的边、分隔线
    "control": ("#22222B", "#FFFFFF"),           # 普通按钮、下拉框
    "control_hover": ("#2A2A35", "#F1F1F3"),     # 鼠标放上去
    "text": ("#EDEDF2", "#18181B"),              # 正文、标题
    "text2": ("#B6C2D4", "#465D75"),             # 说明文字
    "text3": ("#8F8F9C", "#6B6B74"),             # 最小的注脚
    "disabled": ("#6E6E7A", "#A1A1AA"),          # 按不动的字
    "accent": ("#38BDF8", "#036999"),            # 主按钮、选中的边、进度条
    "accent_text": ("#74D5FF", "#036999"),       # 可以点的字、选中的字
    "on_accent": ("#062A3A", "#FFFFFF"),         # 主按钮上的字
    "stop": ("#C93B3B", "#C22F2F"),              # 停止按钮底色
    "on_stop": ("#FFFFFF", "#FFFFFF"),           # 停止按钮上的字
    "bad": ("#F87171", "#B42318"),               # 要你帮忙的图案、边和标题
    "bad_soft": ("#3B1D20", "#FBE9E7"),          # 要你帮忙的提醒条底色
    "found": ("#F5B83D", "#8F5B00"),             # 特殊奇波的星、数字
    "found_soft": ("#3A2E12", "#FFF1CC"),        # 发现提醒条底色
    "good": ("#4ADE80", "#15803D"),              # 打勾、好了
    "warn": ("#F5B83D", "#8A5A00"),              # 会动鼠标键盘、试验这类标签
    "warn_soft": ("#33290F", "#FFF4DB"),         # 标签底色
    "map_done": ("#38BDF8", "#036999"),          # 地图上飞过的线
    "map_guess": ("#F5B83D", "#C98A00"),         # 地图上推测扫过，涂色时 18% 不透明
    "map_sure": ("#4ADE80", "#15803D"),          # 地图上确认扫过，涂色时 24% 不透明
    "scene": ("#161B24", "#E7EDF2"),             # 3D 地图的背景，远处淡进这个颜色
    "scene_card": ("#17171E", "#FFFFFF"),        # 压在 3D 地图上的小块
    "higher": ("#F0705C", "#D6452F"),            # 3D 地图上比人还高的地方
}
# 飞过的线按离地高低上色，一个颜色从浅到深：(不到多少米, 颜色)。压在地形上，深色浅色界面都用这一套，线有深色的边
FLOWN = ((10, "#D9F2FF"), (20, "#9BD8FA"), (40, "#55B4EA"), (80, "#2585C7"), (float("inf"), "#12558F"))
MAP_GUESS_ALPHA, MAP_SURE_ALPHA = .18, .24      # 地图上涂色的浓淡

# 名字 → (像素, 粗细)。最小 12，不再小
FONTS = {
    "title": (24, 700),          # 首页那一块的大标题
    "title_narrow": (20, 700),   # 「开始跑图」那一块很窄时的大标题
    "percent": (40, 700),        # 百分之几
    "number": (22, 700),         # 还要多久、离地、发现几只
    "today": (30, 700),          # 今天几只
    "button": (26, 700),         # 开始跑图、停止
    "button_second": (18, 700),
    "line": (16, 400),           # 大标题下面那句
    "step": (15, 400),           # 要你帮忙的三步、第一次用的卡片
    "panel": (14, 600),          # 每块最上面的名字
    "body": (14, 400),           # 列表、开关、普通按钮
    "small": (13, 400),          # 提示、第二行
    "note": (12, 400),
}
LINE_HEIGHT = 1.45
LINE_CHARS = 38                  # 一行最长几个汉字，宽屏也不拉长
TEXT_SIZES = {"小": .9, "中": 1., "大": 1.15, "特大": 1.3}

BENCH_EDGE = 16                  # 台面四边
PANEL_GAP = 12                   # 面板之间
PANEL_PAD = (14, 0, 14, 14)      # 面板里面：左、上、右、下。上面是标题那一行
CARD_PAD = (12, 10, 12, 12)      # 面板里的普通卡片，标题和正文一起留边
START_PAD = (22, 18, 22, 16)     # 「开始跑图」自己有大标题
ROW_GAP, START_ROW_GAP = 8, 10
PANEL_HEAD = 38
RADIUS = {"big": 16, "card": 12, "panel": 10, "control": 8, "tag": 6}
BORDER, BORDER_PICKED = 1, 2
BIG_BUTTON, BIG_BUTTON_SHORT, BIG_BUTTON_MINI = 72, 64, 40      # 平时、那一块很矮时、跑图小条里
BUTTON, BUTTON_SMALL = 36, 30    # 能点的东西最小 30×30
STATUS_H, ALERT_H, EDIT_H, FLOAT_BAR_H = 52, 56, 46, 40
FOCUS_WIDTH, FOCUS_GAP = 2, 2    # 键盘焦点那一圈，不许去掉
ALERT_MS, SHIFT_MS, FLASH_MS = 160, 140, 900     # 只有提醒条、挪面板、闪边框和转圈会动
SPIN_FRAMES, SPIN_MS = 4, 250

# 状态的 9 种图案 → 颜色。状态条的圆点和右下角图标用同一个
DOTS = {
    "ring": "text3",             # 空心圆：没准备好、停好了
    "dot": "good",               # 实心圆：准备好了
    "check": "good",             # 打勾：跑完了
    "spin": "accent",            # 转圈：正在做
    "eye": "accent",             # 眼睛：正在帮你盯着
    "star": "found",             # 星：发现了
    "alert": "bad",              # 感叹号：要你帮忙
    "pause": "warn",             # 两竖：暂停
    "link": "warn",              # 链条：别的程序或 AI 在操作
}

# 自己画的图标，24×24，描边 1.75，圆头。框架自带的（play、stop、search、gear 等）直接用名字
ICONS = {
    "home": '<path d="M4 11l8-7 8 7v8.5a.5.5 0 0 1-.5.5H14v-6h-4v6H4.5a.5.5 0 0 1-.5-.5z"/>',
    "map": '<path d="M9 4.5 3.5 7v12.5L9 17l6 2.5 5.5-2.5V4.5L15 7zM9 4.5V17M15 7v12.5"/>',
    "star": '<path d="M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1.1 5.9-5.3-2.9-5.3 2.9 1.1-5.9-4.3-4.1 5.9-.8z"/>',
    "egg": '<path d="M12 3c3.6 0 6.5 5.6 6.5 10.2A6.6 6.6 0 0 1 12 20.5a6.6 6.6 0 0 1-6.5-7.3C5.5 8.6 8.4 3 12 3zM8.5 13.5l2 1.6 3-2.4 2 1.6"/>',
    "route": '<circle cx="6" cy="18.5" r="2"/><circle cx="18" cy="5.5" r="2"/><path d="M8 18.5h7a3.25 3.25 0 0 0 0-6.5H9a3.25 3.25 0 0 1 0-6.5h7"/>',
    "box": '<path d="M3.5 7.5 12 3.5l8.5 4v9l-8.5 4-8.5-4zM3.5 7.5l8.5 4 8.5-4M12 11.5v9"/>',
    "tools": '<rect x="3.5" y="8" width="17" height="11.5" rx="1.5"/><path d="M9 8V5.5h6V8M3.5 13h17M12 11.5v3"/>',
    "eye": '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
    "height": '<path d="M12 4v12M8.5 7.5 12 4l3.5 3.5M8.5 12.5 12 16l3.5-3.5M4 20h16"/>',
    "me": '<path d="M12 4l6.5 15.5L12 16l-6.5 3.5z"/>',
    "portal": '<path d="M12 3.5 19 12l-7 8.5L5 12z"/>',
    "help-hand": '<circle cx="12" cy="12" r="9"/><path d="M12 7v6M12 16.5h.01"/>',
    "corner": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M13 12h5v5h-5z"/>',
    "lock": '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "unlock": '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 7.7-1.5"/>',
    "pin": '<path d="M12 16v5M8 3h8l-1 6 3 4v3H6v-3l3-4z"/>',
    "out": '<path d="M13 4h7v7M20 4l-9 9M10 5H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-5"/>',
    "in": '<path d="M12 6v6h6M12 12l8-8M10 5H5a1 1 0 0 0-1 1v13a1 1 0 0 0 1 1h13a1 1 0 0 0 1-1v-5"/>',
    "fade": '<circle cx="12" cy="12" r="8"/><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/>',
    "grip": '<path d="M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01" stroke-width="3"/>',
}


def color(name: str, dark: bool | None = None) -> str:
    """色号。不说深浅就跟着现在的主题。"""
    if dark is None:
        from ok.ui.qt.kit.theme import theme
        dark = theme.is_dark()
    return COLORS[name][0 if dark else 1]
