"""每一页、每一块的登记表。加一个功能就在这里加一条，左栏和台面都从这里出。

还没做新样子的旧页面：一页一块，整页搬来。old 写搬的是哪一页：页面的类名，或者它在主窗口上的属性名。
哪一页做好了新的，就把那条 _old(...) 换成 _new(...)，写上 make，旧页面记进 RETIRED；想退回去，把 _old(...) 写回来就行。
编号定了不改，改了存过的摆法就认不出来。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from src.kibo import catch_skips, modules, stats_cloud
from src.ui import newbie
from src.ui.panels.p_ai import CostPanel, DoorPanel, MinePanel, NodPanel, SentPanel
from src.ui.panels.p_auto import BootPanel, CalibPanel, HabitsPanel, RoutePanel
from src.ui.panels.p_box import BoxesPanel, CrewPanel
from src.ui.panels.p_catch import CatchPanel
from src.ui.panels.p_chain import at_home as chained, ChainHome, ChainPanel
from src.ui.panels.p_daily import DailyHome, DailyPanel
from src.ui.panels.p_found import DiskPanel, HistoryPanel, OnePanel, RunsPanel
from src.ui.panels.p_grab import GrabPanel
from src.ui.panels.p_help import CheckPanel, GuidePanel, KeysPanel, MorePanel, TroublePanel
from src.ui.panels.p_home import LastPanel, StartPanel, TodayPanel, WatchPanel
from src.ui.panels.p_hunt import HuntPanel
from src.ui.panels.p_mods import ModsPanel
from src.ui.panels.p_newbie import NewbiePanel
from src.ui.panels.p_phone import PhonePanel
from src.ui.panels.p_raise import BagPanel, PlanPanel, TeamPanel, TodoPanel, at_home, ready
from src.ui.panels.p_set import AboutPanel, ConsentPanel, HotkeyPanel, LookPanel, NotifyPanel, ServerPanel, SoftwarePanel
from src.ui.panels.p_stats import FarmPanel, SharePanel, TallyPanel
from src.ui.panels.p_tools import ChestFinder

ADVANCED = frozenset({"advanced"})
BOTH = ADVANCED | {"simple"}


@dataclass(frozen=True)
class PanelSpec:
    id: str
    name: str                              # 文字的编号，见 panels.named
    make: Callable | None = None           # 无参函数，返回内容控件（panels.Body），第一次用到才造
    old: str = ""                          # 搬来的旧页面。它们全软件只有一份，铺满整页，不画框
    modes: frozenset = BOTH
    min_w: int = 300
    min_h: int = 0                         # 能伸缩的最矮多高，不算标题
    grow: bool = False                     # True 分剩下的高度，里面必须自己能滚；False 按内容给高度
    max_h: int = 0                         # 能伸缩、但不要太高
    tall: int = 0                          # 不能伸缩的大约多高，只用来判断宽的摆法放不放得下
    single: bool = False                   # 全软件只有一份，翻页时只挪位置。重的才用，轻的每一页各造一份
    label: str = ""                        # 标题旁边的标签：look 只看不动、only 还只能看、move 会动鼠标键盘、send 会往外发
    bare: bool = False                     # 自己有大标题，平时不画小标题
    veil: bool = True                      # 调整界面时盖一层薄纱，点不到。False 是正在跑的时候不盖：「开始跑图」上的停止随时能点
    when: Callable[[], bool] = lambda: True       # 现在摆不摆这一块
    stay: Callable[[], str] = lambda: ""   # 现在不能拿出去的原因，空串就是能
    float_min: tuple = ()                  # 在小窗里能缩到多小（宽、高，含标题栏）。不写就照 min_w 和里面的字算，见 host.least
    words: str = ""                        # 「加面板」那一列里搜得到它的别的叫法，不显示出来

    @property
    def one(self) -> bool:
        return self.single or bool(self.old)

    def least(self) -> int:
        from src.ui.look import PANEL_HEAD
        return self.min_h + (0 if self.bare or self.old else PANEL_HEAD) if self.grow else self.tall


@dataclass(frozen=True)
class PageSpec:
    id: str
    name: str
    icon: str                              # look.ICONS 里的，或者框架自带的图标名
    wide: tuple                            # 又宽又高时的摆法：((栏宽比例, (面板编号, ...)), ...)
    narrow: tuple = ()                     # 放不下时的摆法；不写就把最右一栏并到左边那栏下面
    modes: frozenset = BOTH
    group: str = "main"                    # 左栏里和谁挨在一起；bottom 固定在最下面
    simple_if: Callable = lambda facts: True      # 简易里什么时候出现，facts 是 ui_state.Facts。进阶一直在
    tucked: bool = False                   # 平时用不到的，不放左栏；从「帮助」的「更多工具」点进去，走开又收起来
    mid: tuple = ()                        # 够宽、不够高时的几种摆法，比窄的多一栏，从前往后挑放得下的


def _new(page: PageSpec, *panels: PanelSpec) -> tuple:
    """做好了新样子的一页，和它用到的块。别的行里登记过的（大地图）直接写编号就行。"""
    return (*panels, page)


def _old(id: str, old: str, name: str, icon: str, group: str = "main", modes=ADVANCED, page: str = "", min_w: int = 300, min_h: int = 300, **more) -> tuple:
    """整页搬来的旧页面：一页就是一块。min_w、min_h 是和别的块挤在一栏里时最小多大，再小就让那一栏自己滚。"""
    return (PanelSpec(id, name, old=old, modes=modes, grow=True, bare=True, min_w=min_w, min_h=min_h),
            PageSpec(page or id, name, icon, ((9, (id,)),), modes=modes, group=group, **more))      # 旁边加一块的时候新开的那栏是 4，它还占大头


# 首页和自动跑图页都摆着它，一页一份。900×640 有一条提醒时只剩 456 高，底下的按钮也要露全。
START = PanelSpec("start", "start.go", StartPanel, min_w=420, min_h=456, grow=True, max_h=600, label="move", bare=True, veil=False, float_min=(320, 176))

# 首页退回旧样子：把 HOME 换成下面这一行，别处都不用动。旧首页没有「要你帮忙」那几步，外壳会自己用回状态条下面的小卡
# HOME = _old("home", "HomeTab", "nav.home", "home", modes=BOTH)
HOME = _new(
    PageSpec("home", "nav.home", "home",
             wide=((4, ("start", "chain_home", "todo", "newbie", "today", "daily_home", "last", "watch")), (9, ("map",))),
             mid=(((4, ("start", "daily_home", "last", "watch")), (3, ("chain_home", "todo", "newbie", "today")), (6, ("map",))),       # 1080p 最大化是这种，「开始跑图」下面不空一截
                  ((4, ("start",)), (3, ("chain_home", "todo", "newbie", "today", "daily_home", "last", "watch")), (6, ("map",))),
                  ((4, ("start", "last")), (3, ("chain_home", "todo", "newbie", "today", "daily_home", "watch")), (6, ("map",)))),       # 1707×830 上有「今天该刷」的人：上面那种放不下，地图就摆不出来了
             narrow=((5, ("start",)), (4, ("chain_home", "todo", "newbie", "today", "daily_home", "last", "watch")))),
    START,
    PanelSpec("today", "today.title", TodayPanel, min_h=160, grow=True),       # 再高，1280×720 有提醒的时候就要滚。没有 daily_home 的时候是 196
    PanelSpec("daily_home", "daily.title", DailyHome, tall=76 + 38, bare=True),           # 只放得下两行：再多一行，1280×720 有提醒的时候就要滚
    PanelSpec("chain_home", "chain.title", ChainHome, min_h=170, max_h=420, grow=True, label="move", veil=False, when=chained),       # 有单子在等、在做、停着、刚做完才摆
    PanelSpec("todo", "raise.todo", TodoPanel, tall=160, when=at_home),
    PanelSpec("newbie", "guide.title", NewbiePanel, tall=160, bare=True, when=newbie.at_home),       # 头一次用的人才有，什么时候摆见 shell_guide
    PanelSpec("last", "last.title", LastPanel, tall=100),
    PanelSpec("watch", "watch.title", WatchPanel, tall=94, label="look"))

# 退回：从 _ROWS 里去掉 DAILY，上面 HOME 的几种摆法和那条 PanelSpec 去掉 daily_home，today 的 min_h 改回 196。「今天的发现」里捡蛋那一行自己就回来了
DAILY = _new(
    PageSpec("daily", "nav.daily", "calendar", wide=((5, ("daily",)), (6, ("map",))), narrow=((9, ("daily",)),)),
    PanelSpec("daily", "daily.title", DailyPanel, min_w=440, min_h=420, grow=True, single=True, label="move", veil=False, float_min=(360, 460)))

# 退回：从 _ROWS 里去掉 CHAIN，上面 HOME 的几种摆法和那条 PanelSpec 去掉 chain_home
CHAIN = _new(
    PageSpec("chain", "nav.chain", "timer", wide=((9, ("chain",)),)),
    PanelSpec("chain", "chain.title", ChainPanel, min_w=440, min_h=420, grow=True, single=True, label="move", veil=False, float_min=(360, 460)))
RAISE = _new(
    PageSpec("raise", "nav_later.raise", "users", wide=((9, ("plan",)), (7, ("bag", "team"))), simple_if=ready),
    PanelSpec("plan", "raise.plan", PlanPanel, min_w=480, min_h=330, grow=True),
    PanelSpec("bag", "raise.bag", BagPanel, tall=170, label="move"),
    PanelSpec("team", "raise.team", TeamPanel, min_h=180, grow=True))
# 小东西一样一块，再加一样就在这里添一条。退回：从 _ROWS 里去掉 TOOLS，大地图上每日宝箱以外的宝箱就只剩搜得到、点得到
TOOLS = _new(
    PageSpec("tools", "nav.tools", "tools", wide=((5, ("finder",)), (4, ("grab", "phone"))),
             narrow=((5, ("grab", "finder")), (4, ("phone",)))),       # 1280×720 右边摞不下两块，「手机上看」单独一栏，三块都还看得见
    PanelSpec("finder", "chest.find", ChestFinder, min_w=360, min_h=214, grow=True, label="look"),
    PanelSpec("grab", "grab.title", GrabPanel, min_w=360, min_h=284, max_h=420, grow=True, single=True, label="move", veil=False, float_min=(360, 340)),
    PanelSpec("phone", "phone.title", PhonePanel, min_w=360, min_h=300, grow=True, label="move"))        # 手机上点得了开始。退回见 docs/spec/phone.md
BOX = _new(
    PageSpec("box", "nav_later_adv.box", "box", modes=ADVANCED, group="run", wide=((6, ("boxes",)), (4, ("homework",)))),
    PanelSpec("boxes", "box.title", BoxesPanel, modes=ADVANCED, min_w=480, min_h=330, grow=True, label="move"),
    PanelSpec("homework", "homework.title", CrewPanel, modes=ADVANCED, min_w=360, min_h=240, grow=True, label="move"))

# 自动跑图、帮助、设置退回旧样子：把 _ROWS 里的 AUTO、HELP、SETTING 去掉，换成下面三行。跑图的设置在「任务列表」里照样能改
#     _old("notify", "notification_tab", "set.notify", "bell", "look"),
#     _old("setting", "setting_tab", "nav.setting", "gear", "bottom", modes=BOTH),
#     _old("about", "about_tab", "nav.about", "info", "bottom", modes=BOTH),
# 「自动抓特殊奇波」那一块、首页「发现以后」里去抓那一项，露不露都看 catch_skips.READY。名单文件留着不碍事，反复打奇波照旧认它
CATCHING = ("catchset",) if catch_skips.READY else ()
AUTO = _new(
    PageSpec("auto", "nav_adv.auto", "play", modes=ADVANCED, group="run",
             wide=((3, ("routeset",)), (3, ("habits", "calib")), (4, ("start", *CATCHING))),
             mid=(((3, ("routeset", *CATCHING)), (3, ("habits", "calib")), (4, ("start",))),),
             narrow=((4, ("routeset", *CATCHING, "habits", "calib")), (5, ("start",)))),
    START,
    PanelSpec("routeset", "auto.routeset", RoutePanel, modes=ADVANCED, min_w=330, min_h=326, max_h=640 + 38, grow=True),       # 大屏上不拉到底，空出一大截
    PanelSpec("habits", "auto.habits", HabitsPanel, modes=ADVANCED, tall=447 + 38),
    PanelSpec("calib", "auto.calib", CalibPanel, modes=ADVANCED, tall=146 + 38, label="move"),
    *((PanelSpec("catchset", "catch.title", CatchPanel, modes=ADVANCED, min_w=380, min_h=300, max_h=640 + 38, grow=True, label="move"),) if CATCHING else ()))
# 退回旧样子：把 _ROWS 里的 AI 换成下面这一行，再从 RETIRED 里去掉 AgentPanel。「等你点头的事」就只剩通道自己管，界面上点不到
#     _old("agent", "AgentPanel", "nav_adv.ai", "chat", "back", page="ai"),
AI = _new(
    PageSpec("ai", "nav_adv.ai", "chat", modes=ADVANCED, group="back",
             wide=((5, ("myai",)), (3, ("aicost", "aisent")), (4, ("gateway", "nods"))),
             narrow=((5, ("myai", "aicost", "aisent")), (4, ("gateway", "nods")))),
    PanelSpec("myai", "ai.title", MinePanel, modes=ADVANCED, min_w=480, min_h=480, max_h=678, grow=True, label="send"),
    PanelSpec("aicost", "ai.cost", CostPanel, modes=ADVANCED, tall=160),
    PanelSpec("aisent", "ai.sent", SentPanel, modes=ADVANCED, min_w=360, min_h=210, max_h=460, grow=True),
    PanelSpec("gateway", "door.title", DoorPanel, modes=ADVANCED, min_w=420, min_h=110, max_h=368, grow=True, label="move"),
    PanelSpec("nods", "nod.title", NodPanel, modes=ADVANCED, min_h=100, max_h=298, grow=True, label="move"))
# 退回旧样子：把 _ROWS 里的 HUNT 换成下面这一行，从 RETIRED 里去掉 HabitatCycleTab，texts.py 里加回 "nav_adv.guard": "定点蹲守"
#     _old("guard", "HabitatCycleTab", "nav_adv.guard", "timer", "run", min_w=600),
HUNT = _new(
    PageSpec("hunt", "hunt.title", "refresh", modes=ADVANCED, group="run", wide=((5, ("hunt",)), (6, ("map",))), narrow=((9, ("hunt",)),)),
    PanelSpec("hunt", "hunt.title", HuntPanel, modes=ADVANCED, min_w=452, min_h=420, grow=True, single=True, label="move", veil=False, float_min=(452, 460)))
STATS = _new(
    PageSpec("stats", "stats.page", "grid", modes=ADVANCED, group="look", wide=((9, ("tally", "farm", "share")),)),
    PanelSpec("farm", "farm.title", FarmPanel, modes=ADVANCED, min_w=360, min_h=152, grow=True, max_h=260),
    PanelSpec("tally", "stats.tally", TallyPanel, modes=ADVANCED, min_w=360, min_h=250, grow=True),
    PanelSpec("share", "stats.share", SharePanel, modes=ADVANCED, min_w=360, tall=150, label="send", when=stats_cloud.opened))        # 网址空着就没有这一块
HELP = _new(
    PageSpec("help", "nav.help", "help", group="bottom", wide=((4, ("trouble", "check")), (4, ("guide", "more", "keys")))),        # 窄的时候右边并到下面：来这一页的多半是出了毛病，先看到它
    PanelSpec("guide", "help.guide", GuidePanel, tall=170 + 38),
    PanelSpec("more", "more.title", MorePanel, min_w=360, tall=687 + 38),
    PanelSpec("keys", "help_adv.keys", KeysPanel, modes=ADVANCED, tall=196 + 38),
    PanelSpec("trouble", "help.trouble", TroublePanel, min_w=360, min_h=420, grow=True),
    PanelSpec("check", "help_adv.tools", CheckPanel, modes=ADVANCED, tall=130 + 38))
SETTING = _new(
    PageSpec("setting", "nav.setting", "gear", group="bottom",
             wide=((4, ("look", "hotkey", "boot", "server", "notify")), (4, ("consent", "software")), (4, ("about",)))),       # 比例从 1 起，「窄一点」点三下就到头
    PanelSpec("look", "set.look", LookPanel, tall=157 + 38),
    PanelSpec("hotkey", "set.hotkey", HotkeyPanel, tall=158 + 38),
    PanelSpec("boot", "set.boot", BootPanel, tall=96 + 38),
    PanelSpec("server", "set.server", ServerPanel, tall=96 + 38),
    PanelSpec("notify", "set.notify", NotifyPanel, tall=112 + 38),
    PanelSpec("consent", "set.consent", ConsentPanel, min_h=86, max_h=260 + 38, grow=True),
    PanelSpec("software", "set_adv.software", SoftwarePanel, modes=ADVANCED, tall=258 + 76),
    PanelSpec("about", "set.about", AboutPanel, tall=454 + 38))

MODS = _new(
    PageSpec("mods", "mods.title", "layers", wide=((9, ("mods",)),)),
    PanelSpec("mods", "mods.title", ModsPanel, min_w=320, min_h=360, grow=True, single=True,
              bare=True, veil=False, float_min=(320, 400)))

_ROWS = (
    HOME,
    _old("map", "MapTab", "nav.map", "map", modes=BOTH, min_w=420),
    _new(PageSpec("found", "nav.found", "star", ((5, ("history",)), (4, ("one", "runs", "disk")))),
         PanelSpec("history", "found.title", HistoryPanel, min_w=480, min_h=300, grow=True),
         PanelSpec("one", "found.one", OnePanel, min_h=210, grow=True),       # 简易里这一栏只有它，撑满，截图跟着放大，下面不空一大块
         PanelSpec("runs", "found_adv.runs", RunsPanel, modes=ADVANCED, min_h=90, grow=True),
         PanelSpec("disk", "found_adv.disk", DiskPanel, modes=ADVANCED, tall=84)),
    DAILY,
    CHAIN,
    RAISE,
    TOOLS,
    *((MODS,) if modules.READY else ()),
    AUTO,
    # find、eggs、routes、gather 四页平时没有：config.custom_tabs 里不登记它们，页面没建，左栏和「加面板」里就不出现。在那边写回来，这里不用动
    _old("find", "DailyPatrolTab", "nav_adv.find", "search", "run", min_w=500),             # 这几页的 min_w 是照它们自己最窄要多宽量的
    HUNT,
    _old("eggs", "EggsTab", "nav_adv.egg", "egg", "run", page="egg", min_w=440),
    _old("routes", "RoutePlanTab", "nav_adv.route", "route", "run", page="route", min_w=640),
    _old("gather", "GatherTab", "nav_adv.gather", "search", "run", min_w=560),
    BOX,
    _old("screen", "child_session_tab", "nav.child", "monitor", "back", modes=BOTH, page="child",
         simple_if=lambda facts: facts.where == "back"),
    _old("childapps", "ChildAppsTab", "child_adv.apps_title", "layers", "back", min_w=480, tucked=True),
    AI,
    _old("tasks", "tasks_page", "nav_adv.tasks", "tasks", "look", min_w=700, tucked=True),       # 右边的任务名要和「运行任务」并排，620 宽时「自动跑图」只露前三个字
    _old("log", "log_page", "help_adv.log", "file", "look", min_w=610, tucked=True),
    _old("diagnosis", "diagnosis_page", "help_adv.check", "scan", "look", min_w=750, tucked=True),
    STATS,
    HELP,
    SETTING,
)
# 「加面板」里搜得到的别的叫法
WORDS = {"start": "跑图 停止 自动",
         "today": "特殊 异色 闪光",
         "daily": "日常 刷新 捡蛋 跑图",
         "daily_home": "日常 刷新 捡蛋",
         "last": "上次 结果",
         "chain": "定时 开始 关机 睡觉 排队 依次",
         "chain_home": "定时 关机 单子",
         "watch": "盯着 自己玩 看着",
         "newbie": "引导 教程 第一次",
         "more": "功能 去哪 捡蛋 反复打奇波",
         "mods": "安装 插件 自动战斗 锄大地 日常 活动 首领 宝箱",
         "map": "位置 传送点 画线 导入 分享码",
         "history": "以前 记录",
         "one": "截图 详细",
         "runs": "总结",
         "disk": "占地方 清理 画面",
         "tally": "概率 次数 几率",
         "farm": "群落 反复打 特殊 奇波 连续",
         "share": "上传 匿名",
         "routeset": "飞多高 补漏 坐骑",
         "habits": "障碍 月卡 按键 设置",
         "calib": "灵敏度",
         "catchset": "星结 捕捉 名单 不抓 闪光 异色 星彩",
         "finder": "宝箱 开锁 小游戏 解谜 打怪",
         "grab": "星结 捕捉 卡 特殊 闪光 异色 星彩",
         "phone": "手机 扫码 二维码 远程 遥控 网页",
         "hunt": "蹲守 群落 刷 闪光 异色 星彩",
         "routes": "画线 分享码",
         "gather": "采集 矿 材料 花"}
PANELS = {panel.id: replace(panel, words=WORDS.get(panel.id, "")) for *panels, _page in _ROWS for panel in panels}
PAGES = {page.id: page for *_panels, page in _ROWS}
# 换成新样子的旧页面，写法和 old 一样 → 现在去哪一页。旧界面还要用，所以还留着，新外壳里不露出来
RETIRED = {"HomeTab": "home", "notification_tab": "setting", "setting_tab": "setting", "about_tab": "setting", "AgentPanel": "ai",
           "HabitatCycleTab": "hunt"}
LATER = ("swept.title", "swept_adv.missing")         # 还没做好的几块叫什么，「加面板」最下面写一行。做好登记了就从这里去掉
GROUPS = ("main", "run", "back", "look", "mine", "more", "bottom")      # 左栏从上到下。mine 是用户自己建的，more 放没登记的：导入的脚本、插件、框架自己多出来的页


def loose(key: str, name: str, icon) -> tuple:
    """没登记的旧页面，整页放进左栏最后一组，只在进阶出现。old 用的是它在主窗口里的键。"""
    return _old(key, key, name, icon, "more")
