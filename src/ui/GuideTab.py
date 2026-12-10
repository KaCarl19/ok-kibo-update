"""新手教程：第一次打开时引导玩家把游戏和软件设成跟开发测试时一样（主人 2026-12-10）。

只读状态和改本软件自己的设置，不向游戏发送任何键鼠输入。风险确认必须玩家自己勾。"""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from ok import Icon
from ok.ui.qt.widget.CustomTab import CustomTab

ROOT = Path(__file__).resolve().parents[2]
SEEN = ROOT / "user_data" / "guide_seen"
SIZES = {(1280, 720), (1600, 900), (1920, 1080), (2560, 1440)}
RISK = "我已了解键鼠模拟的封号风险"

STEPS = [
    ("① 游戏", "进入《蓝色星原：旅谣》大世界，站在<b>新芽山谷</b>或<b>弗利斯城邦</b>，小地图完整可见。"
             "游戏画面（客户区）设为 16:9：1920×1080 或 2560×1440（开发测试用的这两档）。关闭 HDR。"
             "传送点解锁越多越顺。"),
    ("② 坐骑", "骑乘轮盘里放一只<b>能跑能飞</b>的坐骑：头像右上角<b>同时有绿色（陆地）和橙色（飞行）图标</b>。"
             "「使用坐骑格」保持「自动」，软件只挑绿+橙都有的坐骑；只有橙色的（只能飞）暂不支持，会被跳过。"
             "背包里备好坐骑食物。骑乘方式保持游戏默认「长按空格」。"),
    ("③ 运行方式", "推荐用 ok 的「子会话」：游戏在后台的独立会话里跑，<b>不占用你的鼠标键盘</b>，开发测试全程用的就是它。"
               "在左侧「子会话」页按提示设置一次，之后游戏由软件通过官方启动器打开。"
               "不用子会话也能跑，但跑图期间游戏必须在前台，不能动鼠标键盘。"),
    ("④ 软件设置", "点下面的「恢复开发测试配置」，把跑图设置换成开发测试时的稳定值（两图都跑、整图全覆盖、巡航高度等）。"
               "然后到「任务」页打开「自动跑图记录特殊奇波」，<b>自己勾选</b>「我已了解键鼠模拟的封号风险」。"),
    ("⑤ 开跑", "在<b>开阔平地</b>（远离建筑和悬崖、不在战斗中）点开始。第一次会先试骑一次标定坐骑，然后自动传送、分段跑完。"
             "新芽山谷约 35 分钟、弗利斯城邦约 52 分钟。发现特殊奇波会记下坐标和截图，跑完自己去抓。"),
    ("⑥ 出问题", "把安装目录 logs 文件夹里的 ok-script.log 和 screenshots 里的截图发到 QQ 群或 B站私信。"
               "检查更新失败（国内连不上 GitHub）时，用网盘完整安装包重新安装。"),
]


def stable_config():
    """开发测试时的稳定跑图配置；风险确认不在其中，必须玩家自己勾。"""
    from src.kibo import mounts
    from src.tasks.KiboRouteTask import BOTH_MAPS, FULL_MAP
    return {"路线来源": FULL_MAP, "整图地图": BOTH_MAPS, "从第几段开始": 1, "巡航离地高度(米)": 50.,
            "长按空格时长(秒)": 1.5, "中途传送最少省时(秒)": 20, "视角放平(像素)": 1040,
            "地势提示(试验)": True, "高度标定(调试)": False, "前进爬升对照(调试)": False,
            mounts.BATCH: False, mounts.USE: mounts.AUTOMATIC, mounts.METHOD: mounts.CLICK,
            "跑图录像(供分析)": True, "骑乘方式": "长按空格"}


def checks(task, manager):
    """返回 [(是否通过, 文字)]，只读。"""
    rows = []
    window = getattr(manager, "hwnd_window", None) if manager else None
    size = (getattr(window, "width", 0), getattr(window, "height", 0)) if window is not None else (0, 0)
    if window is None or not getattr(window, "exists", False):
        rows.append((False, "没找到游戏窗口：先打开游戏进入大世界（子会话模式下由软件打开）"))
    elif size in SIZES:
        rows.append((True, f"游戏画面 {size[0]}×{size[1]}，支持"))
    elif size[1] >= 700 and abs(size[0] / size[1] / (16 / 9) - 1) <= .04:
        # 窗口化带标题栏时会少几十像素高（GitHub 反馈 1920×1051），可以用
        rows.append((True, f"游戏画面 {size[0]}×{size[1]}，接近 16:9，可以使用（无边框或全屏更稳）"))
    else:
        rows.append((False, f"游戏画面 {size[0]}×{size[1]}：请改成 1920×1080 或 2560×1440"))
    child = bool(manager and getattr(manager, "uses_child_session", lambda: False)())
    rows.append((child, "运行方式：子会话（和开发测试相同）" if child
                 else "运行方式：前台（跑图时会占用鼠标键盘，推荐改用子会话）"))
    if task is None:
        rows.append((False, "没找到跑图任务"))
        return rows
    config = task.config
    rows.append((bool(config.get(RISK)), "已勾选风险确认" if config.get(RISK)
                 else "还没勾选「我已了解键鼠模拟的封号风险」（需要你自己勾）"))
    stable = stable_config()
    differ = [k for k, v in stable.items() if config.get(k) != v]
    rows.append((not differ, "跑图设置和开发测试一致" if not differ
                 else "和开发测试不同的设置：" + "、".join(differ)))
    return rows


class GuideTab(CustomTab):
    icon = Icon.APPLICATION

    def __init__(self):
        super().__init__()
        title = QLabel("<h2>新手教程</h2>第一次使用照着做一遍，就和开发测试时的运行条件一样。")
        title.setWordWrap(True)
        self.add_widget(title)
        for head, text in STEPS:
            label = QLabel(f"<b>{head}</b>　{text}")
            label.setWordWrap(True)
            label.setTextFormat(Qt.RichText)
            self.add_widget(label)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.RichText)
        self.add_widget(self.status)
        bar = QWidget()
        row = QHBoxLayout(bar)
        check = QPushButton("重新检查")
        check.clicked.connect(self.refresh)
        apply = QPushButton("恢复开发测试配置")
        apply.clicked.connect(self.apply_stable)
        row.addWidget(check)
        row.addWidget(apply)
        row.addStretch(1)
        self.add_widget(bar)
        if not SEEN.exists():
            # 第一次打开：主窗口建好后自动切到教程页（不弹窗、不抢焦点）。
            from PySide6.QtCore import QTimer
            QTimer.singleShot(1500, self._open_first_time)

    def _open_first_time(self):
        from ok import og
        window = getattr(og, "main_window", None)
        if window is not None and not SEEN.exists():
            window.switch_to(self)

    @property
    def name(self):
        return "新手教程"

    @property
    def add_after_default_tabs(self):
        return True

    def _task(self):
        executor = self.executor
        return executor.get_task_by_class_name("KiboRouteTask") if executor else None

    def refresh(self):
        from ok import og
        try:
            rows = checks(self._task(), og.device_manager)
        except Exception as error:  # 检查失败不影响使用
            rows = [(False, f"检查出错：{error}")]
        self.status.setText("<b>当前检查</b><br>" + "<br>".join(
            f"{'✅' if ok else '⚠️'} {text}" for ok, text in rows))

    def apply_stable(self):
        task = self._task()
        if task is not None:
            for key, value in stable_config().items():
                task.config[key] = value
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        SEEN.parent.mkdir(parents=True, exist_ok=True)
        SEEN.write_text("ok", encoding="utf-8")
        self.refresh()
