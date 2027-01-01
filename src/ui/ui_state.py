"""现在该说什么。首页、状态条、每个小窗、右下角图标、电脑通知，说的都是 View 里的同一份话，别处不许自己拼。

分四层，互不掺和：
    Reader    读软件和任务现在的样子，得到 Raw。碰框架的只有它，只读属性，不截图、不读盘
    Tracker   记住前后两次之间发生了什么，得到 Facts：这趟怎么结束的、停在第几段、还要几分钟
    view()    Facts → View。纯函数，全部文字从 texts 取
    UiState   定时器和信号。软件启动时 start()，一直走到退出；主窗口收起来也不停，右下角图标和通知靠它

按钮上的 do：start_run、resume_run（arg 是第几段）、fetch_eggs（arg 是哪张图）、stop_all、cancel_count 是 actions.py 里同名的函数，其余由窗口做：
    look_rest 只飞去看没看清的那几只（arg 是哪几张图），也是 actions 里的   stay_on、leave_now 接着跑，或确认结束、暂停（arg 是 stop、pause）
    look_game 去找一眼游戏窗口   see_today 去「发现」看今天的   see_guide 帮助页「新手引导」的那一页（arg 是 game）   pick_map 换一张图
    show_risk 把风险勾那一框闪两下（绝不替人打勾）   pick_where 选在哪里跑   pick_hotkey 换停止键   game_done、first_back 第一次用的下一步、上一步
    set_where 在后台跑还是用我现在的桌面（arg 是 back、desk）   watch_on 只帮我盯着
    desk_allow 打开 Windows 的后台桌面功能   desk_login 登录后台桌面（arg 是 blank：先去掉存着的密码）   desk_password 填密码再登录   desk_hands 去后台桌面，鼠标点得进去   desk_check 再看一眼自己的桌面   desk_helper 再起一次后台桌面里的助手
    desk_done 里面已经能走动了   see_desk 去「后台桌面」那一页   home_desk 用自己的桌面，回首页   go_home 回首页
    go_game 去后台桌面或切到游戏   see_found 去看这几只   quit 今天不跑了   reconnect 重连后台桌面再接着跑   restart_admin 用管理员重开
    force_server 他选的服和游戏文件不是一个，就按他选的跑（arg 是那一块的大按钮，记住以后接着按它）
    do_daily 每天刷新的几样，照当时的账接着做（arg 是 (做哪张图, 勾着的几样…)），也是 actions 里的   look_again 做完了的再来一遍，arg 后面还能带 (图, 从第几段)…（actions.order_of）   hunt_again 照上次的单子再打一次   go_again 再去刚才那一处   watch_off 不盯了   go_help 去首页那一块   see_place、ok_found、ok_pad 提醒条上的「在地图上看」「知道了」   cut_owner 断开别的程序
quit、see_found、go_game 点了以后还要叫一声 UiState.dismiss()，那一块才会翻篇。
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
from math import hypot
import re
from statistics import median
from threading import Thread
import time

from PySide6.QtCore import QObject, QTimer, Signal

from src.kibo import account, catch_skips, chest_book, child_apps, day_plan, kicked, pads, place_text, run_index, run_summary, server_trial, servers, standing, sweep_plan, tested
from src.kibo.game_launcher import ASKS, ENTER
from src.kibo.place_text import MAPS
from src.kibo.plain_words import HELP, classify, pc_kind, plain
from src.kibo.records import BEIJING
from src.kibo.run_index import BOTH, Run, RunIndex, day_of
from src.kibo.watch import Watching
from src.ui import actions, desk, hotkeys, hunting
from src.ui.desk import Desk
from src.ui.hunting import Hunting
from src.ui.texts import TEXTS, t

logger = logging.getLogger(__name__)
FULL_ORDER = ("xysg", "fls")
CHOICES = {"新芽山谷": ("xysg",), "弗利斯城邦": ("fls",), BOTH: FULL_ORDER}        # 「整图地图」的值 → 跑哪几张
FIRST_MAP, WHOLE_MAP = "新芽山谷", actions.WHOLE         # 第一次用先跑哪张；「路线来源」里跑整张图的那个值
CHEST_DONE = "捡宝箱结束："
SUMMARY = tuple(dict.fromkeys((*run_index.SUMMARY, CHEST_DONE)))         # 一趟的总结都这样开头
WHOLE_RUNS = "default", "auto", "look"          # 跑整张图的几种：默认路线、让软件规划，和只回头看没看清的那几只。停止、暂停只在这几种上先问一句
STAY_S = 180.                          # 点停止先暂停，没答就正常结束。单点「暂停」的提示仍只留 15 秒
PAUSE_HINT_S = 15.
CUT = "rest"                           # Run.why 里的一个值：图跑完了，后面接着做的那几样停在半路


@dataclass(frozen=True)
class Found:
    """确认了的一只特殊奇波。"""
    id: str
    region: str
    x: float
    y: float
    at: datetime                       # 北京时间，头一次看到的时候
    off: int = 0                       # 大约差几米
    over: bool = False                 # 不在了：抓到了、它跑了、他去了没有。不用再叫他去看

    @property
    def place(self) -> str:
        return place_text.full(self.region, self.x, self.y)

    @property
    def time(self) -> str:
        return f"{self.at:%H:%M}"


@dataclass(frozen=True)
class Chore:
    """交代给软件的一件作业：看一遍家园、换世界等级这些。照 AIControlTask.errand 抄一份。"""
    key: int                           # 又交代一件就不一样
    title: str
    said: str = ""                     # 正做到哪一步
    halt: bool = False                 # 有人叫停
    ok: bool | None = None             # 做成没有，还在做是 None
    text: str = ""                     # 做完以后给人看的那句
    quiet: bool = False                # 软件自己交代的，没人在等结果：做成了就翻篇，没做成才说


@dataclass(frozen=True)
class Facts:
    """该说什么只看这些，里面没有一句中文说明。时间都是北京时间。"""
    now: datetime
    where: str | None = None           # back 在后台跑、desk 用我现在的桌面、None 还没选
    setup: frozenset = frozenset()     # 第一次用的三步做完了哪几步：where、game、risk
    ran_before: bool = False
    risk: bool = False                 # 风险勾，每次都从任务设置读
    hotkey: str = ""                   # 停止键叫什么，没设是空的
    hotkey_ok: bool = True             # 设了、但被别的软件占着是 False
    pause_key: str = ""                # 暂停、接着跑的键。没定、被别的软件占着的都是空的，不能叫他去按
    link: str = "none"                 # 游戏：none 没连上、linking 正在连、on 连上了
    located: bool = False
    region: str | None = None
    lost_for: float = 0.               # 多少秒认不出在哪了
    fit: tuple | None = None           # 自己的桌面上，游戏画面的大小不对：(现在多大, 该改成多大, 点开始会不会替他改)，见 pc_look.misfit
    here: tuple | None = None          # (x, y)
    # ---- 这趟，或者刚结束的那趟 ----
    phase: str = "idle"                # idle、count、boot、run、pause、stopping
    count: int = 0                     # 倒数还有几秒
    step: str = "launcher"             # 正在打开游戏走到哪：launcher、window、world、locate
    out: object = None                 # 游戏把号退出来了，软件停着不自己进去，等他亲手点开始：kicked.Out
    kept: bool = False                 # ending 说的是它、一直摆着的那一屏，不是哪一趟的结局
    still: str = ""                    # 也还停着，可 out 那几句已经不合适了：back 他自己登回来在玩，other 后来换了号。这时 out 是空的
    asks: str = ""                     # 还没进到大世界，停着等他动手：登录、看完剧情、把挡住小地图的东西挪开。任务的原话
    going: str = ""                    # 「去一个地方」：正飞去哪
    doing: str = ""                    # rates 量镜头、dodge 绕开障碍、portal 传送、locate 认位置、backfill 补漏、reopen 重开游戏、rejoin 后台桌面断了等它接上、stand 停在原地等
    stand: str = ""                    # 停在原地在等什么、接下来怎么做（standing.WHY），任务写的一整句
    loading: bool = False              # 自己的桌面，任务正等游戏加载到标题页（KiboRouteTask._until_title）：这一段一共只等 5 分钟，切走、最小化的也算在里面
    nth: int = 1                       # 第几次重开
    live: str = ""                     # 任务还没退、但在等人，帮忙的编号：WAITING 里的，或者 keys 停了 10 秒还没停好
    ending: str = ""                   # done、stopped、taken 别的程序接手、left 他切出去太久、unopened 等不到他打开游戏、found 发现了就停、help:hungry 这样
    flown: str = "default"             # 这趟飞的是哪种路线，写法和 route 一样。设置可能借用过、改过，不能拿现在的设置说
    testing: bool = False              # 这趟只是量一次、测一次（window_fixes.TEST_ONLY），不跑图
    ending_text: str = ""              # 停下来那句原文
    keys_up: bool = False              # 暂停的时候任务会不会先松开按键
    hold: bool = False                 # 按了暂停，可手上这一步停不下来，进到能走动的画面才停：打开游戏、重开游戏、还排着队
    maps: tuple = ()                   # 飞过哪几张图，最后一张是现在（或停下时）在的
    seg: int | None = None
    total: int | None = None
    pct: int | None = None             # 这张图飞了百分之几
    next: str | None = None            # 跑完接着去哪张图
    egg: tuple = ()                    # 正在捡蛋，专门去的、跑完顺便去的都算：(第几个, 一共几个)
    picking: str = ""                  # 去捡蛋的那种趟：选的是哪张图，再去一趟还去那里
    chest: tuple = ()                  # 正在捡宝箱：(第几处, 一共几处)
    leftover: str = ""                 # 整图跑完了，顺便捡蛋、捡宝箱时停在半路：这趟选的是哪张图，剩下的去那里捡
    eggs: int = 0                      # 跑完整图顺便捡到几个蛋
    chests: int = 0                    # 顺便开了几个宝箱
    beside: int = 0                    # 顺便去看的宝箱里，旁边有特殊奇波、没去开的几处
    at: str = ""                       # 这趟里做到哪一样，day_plan.ALL 里的，停下以后也留着
    did: str = ""                      # 前面刚做完的是哪一样
    daily: tuple = ()                  # 从「每天刷新」开始的：(做哪张图, 勾着的几样…)，照它接着做剩下的。别处开始的空着
    again: tuple = ()                  # 这趟是「再跑一遍」「再去看看」：还要跑的 (图, 从第几段)…，捡宝箱的是还要去的图。账上今天早就做完了，接着做只能照它
    rest: str = ""                     # 照它现在还剩什么，一句话。都做完了是空的
    reason: str = ""                   # 停下来的缘故，任务写在总结括号里的那几个字
    told: str = ""                     # 去捡蛋的那种趟：任务的总结，「捡蛋结束：弗利斯城邦，用时 18 分钟，捡到 19 个（…）。」去一个地方、反复打奇波的也写在这
    hunt: Hunting | None = None        # 反复打奇波打到哪了。结束以后是最后那一眼，在等人、在收尾这几样已经抹掉
    left_low: tuple = ()               # 打奇波时换过、到现在还没调回去的世界等级：((图, 打之前是哪一档), …)。正在打的那张图不在里面，看 hunt.tier
    left: int | None = None            # 大约还要几分钟，0 是不到 1 分钟，None 是估不出来
    left_sure: bool = False            # 按以前真跑过的趟算的
    minutes: int = 0                   # 结束以后才有：这趟用了几分钟
    height: int | None = None
    height_from: str = ""              # terrain 按地形算的、guess 估的、foot 没骑坐骑，根本不量
    ride: bool = False                 # 开跑时把「不骑乘」改回了「长按空格」
    high: str = ""                     # 眼下没贴着地面飞的缘故：off、none、old、ahead、route，不骑坐骑是 foot。贴着飞是空的
    high_map: str = ""                 # 上面那句说的是哪张图。补漏、捡蛋会回到前一张，不一定是 maps 的最后一张
    found: int = 0                     # 这趟新确认了几只
    marked: int = 0                    # 里头今天的地图上还标着的几只。过了凌晨 4 点，昨天的标记就清了
    blocked: int = 0
    catching: str = ""                 # 正在去抓路上碰到的一只，做到哪一步：「正在飞过去」。没在抓是空的
    catches: tuple = ()                # 这趟去抓过的、点过名留给他的，catch_skips.Catch，先后排。和下面的 caught 不是一回事
    reached: tuple = ()                # (几段到了终点, 飞了几段)
    missed: int | None = None          # 漏了几个点，不知道是 None
    carry: int | None = None           # 接着跑从第几段开始；没有可接的是 None，只能从头
    recent: tuple = ()                 # 刚才：(几点, dodge、reopen、rejoin 或 found)
    # ---- 发现 ----
    fresh: tuple = ()                  # 没点「知道了」的，新的在前
    flash: bool = False                # 刚刚确认了一只，状态条先说这个
    caught: Found | None = None        # 让它停下来的那一只
    maybe: Found | None = None         # 刚才路过，像真的有一只，还没看清
    likely: int = 0                    # 今天像真的、还没看清的一共几只
    unsure: int = 0                    # 停下来的那一趟，总结里说可能还有几只没看清
    returns: bool = False              # 照现在的设置，路线飞完会回头去看没看清的特殊奇波
    fills: bool = True                 # 回头的时候也补漏看的地方
    back: int = 0                      # 这一趟的两步：1 正照路线飞，后面还有第二步；2 正在回头看；0 没有第二步。停下以后是停在哪一步
    unclear: tuple = ()                # 看到方向、还没看清的那几只（Found）：跑着的时候是回头要去看的，停下以后是没看成的
    leave: str = ""                    # 他点了界面上的停止、暂停，正问他是不是真要：stop、pause
    waiting_for_pause: bool = False     # 已经叫停，任务还没走到松键等候的地方
    chore: Chore | None = None         # 交代的作业，正在做，或者做完了还没翻篇
    # ---- 设置和别的 ----
    can_back: bool = True              # 这台电脑能不能在后台跑
    desk: Desk = Desk()                # 后台桌面弄到哪一步了
    desk_new: bool = False             # 选了在后台跑，头一次要做的那几步还没走完过
    on_found: str = "go"               # 发现以后：go 继续跑、catch 去抓、stop 停下来
    choice: str = ""                   # 「整图地图」选的值
    route: str = "default"             # default 默认路线、mine 自己画的、recorded 自己录的、auto 软件规划、eggs 去捡蛋、hunt 反复打奇波、trial 试验
    low: int | None = None             # 贴着地面飞的话离地几米
    month: bool = False                # 月卡画面已经交给软件自己关了
    enter: bool = True                 # 软件会不会替他打开游戏、进到大世界：设置里的「跑图前自动打开游戏」
    owner: str | None = None           # 占着软件的别的程序
    ai: str = ""                       # 让 AI 操作时它正在做的事，功能做好以后才有
    busy: str = ""                     # 正在动鼠标键盘的别的功能
    pad: str = ""                      # 在后台跑、又接着手柄，该说哪一句：on 接着、move 动过了。不用说是空的
    watch: Watching = Watching()
    last: Run | None = None
    before: Run | None = None          # 上一趟是去捡蛋的：再往前那趟跑图的，接着跑看它
    done_today: frozenset = frozenset()       # 今天从头到尾飞齐了的图，几趟拼起来也算
    flights: tuple = ()                # 今天每张图飞到哪了：((图, run_index.Flown, 一共几段，不知道是 0), …)
    stock: tuple = ()                  # 今天的宝箱：((图, chest_book.Tally), …)。还没开通是空的
    nests: tuple = ()                  # 这一轮的蛋：((图, 知道还有几处, 捡到几个), …)，都是 0 的不写
    far: tuple = ()                    # 知道有蛋、软件去不了的，不算在上面：((图, 为什么), …)，一个一行
    bare: tuple = ()                   # 哪几张图没有能用的地形，捡不了蛋和宝箱
    server: str = ""                   # 上回玩的是外服：叫什么
    wrote: tuple = ()                  # 那个外服的画面上是什么文字（game_version.text），没记过是空的
    unpacking: bool = False            # 游戏资料正在展开，哪里有蛋先别去问
    mimic: str = "leave"               # 碰到宝箱怪真按哪样办，actions.MIMICS 里的
    # ---- 新手头一趟 ----
    today: int = 0                     # 今天一共记着几只。found 只数这趟新的
    looking: bool = False              # 认位置开着
    looked: bool = False               # 点过「我打开了，看一眼」，还是没看到游戏
    key_tried: str = ""                # 试着按过、收到了的是哪个停止键。后来换了键的要重新试
    none_told: bool = False            # 「一只都没有很平常」那几句，以前说过了
    teach: bool = False                # 新手清单开着，「自己去抓一只」还没做到
    excuse: str = ""                   # 归不出是哪一种的：任务自己说过的最近一句
    spent: tuple = ()                  # 每个选项大约几分钟：((值, 分钟, 是不是量出来的), …)

    @property
    def whole(self) -> bool:
        """这趟飞的是整张图。画的线、录的路线停在第几段，和整张图的对不上，不写段号，也不能接着跑。"""
        return self.flown == "default"

    @property
    def eggs_at(self) -> str:
        """停下来以后该接着捡蛋、不该重跑的：去哪张图捡。别的趟是空的。从「每天刷新」开始的照 daily 接，不看这个。"""
        return "" if self.daily else self.picking or self.leftover

    @property
    def fetching(self) -> bool:
        """专门去捡蛋、捡宝箱的那种趟：总结是另一种写法，没有第几段。"""
        return bool(self.picking) or self.flown == "chest"


@dataclass(frozen=True)
class Button:
    text: str
    do: str
    arg: object = None
    tone: str = "primary"              # primary 主色、stop 红、plain 普通
    on: bool = True


@dataclass(frozen=True)
class Step:
    text: str
    go: Button | None = None           # 这一步后面的小按钮


@dataclass(frozen=True)
class Number:
    value: str
    name: str
    note: str = ""


@dataclass(frozen=True)
class Choice:
    value: str
    name: str
    note: str
    picked: bool


@dataclass(frozen=True)
class Option:
    """选项本身就是按钮。"""
    name: str
    note: str
    do: str
    arg: object = None
    tag: str = ""
    best: bool = False                 # 主色的那一样，只能有一样


@dataclass(frozen=True)
class Todo:
    """头一次在后台跑要做的一步。做好了自己打勾。"""
    name: str
    done: bool
    now: bool = False                  # 停在这一步
    note: str = ""                     # 停在这一步时写着怎么办
    go: Button | None = None           # 这一步按什么。只能等的时候没有


@dataclass(frozen=True)
class Stage:
    """跑图的两步里的一步。"""
    text: str
    state: str                         # done 做完了、now 正在做、next 还没到


@dataclass(frozen=True)
class DeskPage:
    """「后台桌面」那一页顶上写什么。"""
    title: str
    lines: tuple = ()
    todo: tuple = ()
    main: Button | None = None
    second: Button | None = None


@dataclass(frozen=True)
class Alert:
    kind: str                          # stay、out、help、ask、pad、apart、found、owner、tier、still、reopen 或 rejoin、maybe，先后就是这个
    title: str
    line: str
    buttons: tuple = ()


@dataclass(frozen=True)
class View:
    id: str                            # 状态编号，见 ORDER
    dot: str                           # look.DOTS 里的图案
    say: str                           # 那句话：状态条、小窗顶条、右下角图标的悬停提示
    title: str
    line: str = ""
    tone: str = "text"                 # 大标题的颜色，look.COLORS 里的名字
    main: Button | None = None
    second: Button | None = None
    small: str = ""
    step: int = 0                      # 第一次用走到第几步
    options: tuple = ()                # 一项一个大按钮：第一次用时选在哪里跑，反复打奇波停下来问的话
    ticks: tuple = ()                  # 打勾的一行：((做好了没有, 文字), …)。None 是软件看不出来，画小圆点
    go: Button | None = None           # 第一次用的第 2 步：去游戏里弄
    seen: str = ""                     # 第一次用的第 2 步：小地图现在认得出来没有
    todo: tuple = ()                   # 第一次用、选了在后台跑：先把后台桌面弄好的那几步，Todo
    steps: tuple = ()                  # 要你帮忙的三步
    extra: Button | None = None        # 三步下面多一个链接。用自己的桌面收尾时，是「马上放手」（_winding）
    then: tuple = ()                   # 一句一行、前面有号码的：点开始以后会怎样；跑完了怎么去抓
    then_title: str = ""
    try_key: str = ""                  # 试按停止键的那一行：ask 请他按、ok 按到了、busy 停止键用不了。空的不摆
    case: str = ""                     # 24 种里的哪一种
    others: bool = False               # 能不能说「不是这样，是别的原因」
    switch: str = ""                   # 多出来的小开关：以后软件自己关月卡画面
    pct: int | None = None
    stages: tuple = ()                 # 跑图的两步，Stage
    unclear: str = ""                  # 看到方向、还没看清的几只，跑完会去看
    stay: Alert | None = None          # 他点了停止、暂停：现在停会少看什么，接着跑还是结束
    numbers: tuple = ()
    high: str = ""                     # 这趟没贴着地面飞：会怎样，怎么改
    note: str = ""                     # 你可以接着用电脑，还是先别碰
    recent: str = ""
    linked: str = ""
    choices: tuple = ()                # 跑哪张图
    alerts: tuple = ()
    notify: str = ""                   # 刚变成这种状态时该弹的通知


# ---- 每种状态说什么 ----
def _unsure(f: Facts) -> int:
    """这一趟没看清的几只，照任务的总结说：以前那几趟的、跑完以后他自己路过看到的不算。现在一只都不剩了就不提。"""
    return min(f.unsure, f.likely)


def new_words(count: int, kept: bool = False, today: int | None = None, unsure: int = 0) -> str:
    """「发现 2 只」。没有新的，要看今天（today）记着几只：一只都没有才是「没遇到」，以前记过的又看到一遍，写「没遇到」就错了。说的是以前的，不知道那天的，不给 today。"""
    if count:
        return t("state.new.kept" if kept else "state.new.some", n=count) + ("，" + t("state.new.more", n=unsure) if unsure else "")
    return t("state.new.maybe", n=unsure) if unsure else t("state.new.zero" if today == 0 else "state.new.none")


def _look_go(f: Facts, key: str = "state.unclear.go") -> Button | None:
    """只飞去看没看清的那几只。一只都没有、照现在的设置去不了的是 None。"""
    maps = tuple(region for region in FULL_ORDER if any(one.region == region for one in f.unclear))
    return Button(t(key, n=len(f.unclear)), "look_rest", maps) if maps and f.returns else None


def _unclear_at(f: Facts) -> dict:
    """没看清的那几只在哪，一只一行；放不下的说还有几只。"""
    if not f.unclear:
        return {}
    shown = f.unclear if len(f.unclear) <= 5 else f.unclear[:4]
    more = (t("state.unclear.more", n=len(f.unclear) - len(shown)),) if len(shown) < len(f.unclear) else ()
    return dict(then_title=t("state.unclear.title", n=len(f.unclear)), then=(*(one.place for one in shown), *more))


def _second(f: Facts) -> str:
    """回头看那一步：还剩几只、约几分钟。估不出来的不写。"""
    n = len(f.unclear)
    if n:
        return t("state.step.look") + t("state.step.left" if f.back == 2 else "state.step.count", n=n) + t("state.step.eta", n=run_summary.look_minutes(n))
    if not f.fills:
        return t("state.step.look") + ("" if f.back == 2 else t("state.step.none"))
    return t("state.step.fill") + (t("state.step.eta", n=f.left) if f.back == 2 and f.left else "")


def _stages(f: Facts) -> tuple:
    """第一步照路线飞，第二步回头看。还没到第二步也写着有它：不写的话，路线飞完又飞回去，看着像在乱飞（主人 2026-12-30）。"""
    if not f.back or f.flown == "look" or f.phase not in ("run", "pause") or f.egg or f.chest:
        return ()
    return Stage(t("state.step.one"), "done" if f.back == 2 else "now"), Stage(t("state.step.two", what=_second(f)), "now" if f.back == 2 else "next")


def may_ask(f: Facts) -> bool:
    """点了界面上的停止、暂停，要不要先问一句：整张图还没飞完，或者还有没看清的没去看。出了错、停着等他、正在开游戏的都不问，补漏剩一点的也不问。
    用自己桌面的，点「停止」总得先切出来，那不算出错，照样问。"""
    return (f.phase == "run" and f.flown in WHOLE_RUNS and not (f.testing or f.egg or f.chest or f.hunt or f.live and not _apart(f) or f.asks or f.owner)
            and f.doing not in ("reopen", "rejoin", "stand") and not (f.doing == "locate" and f.lost_for >= LOST_LONG_S) and (f.back != 2 or bool(f.unclear)))


def _stay(f: Facts) -> Alert:
    """停止已经暂停，暂停只是提醒。只报有把握的只数或段数，算上还没飞完的当前段。"""
    n, do = len(f.unclear) if f.back else 0, t(f"state.stay.do_{f.leave}")
    eta = t("state.stay.eta", n=f.left) if f.left else ""
    line = (t("state.stay.look" if f.back == 2 else "state.stay.later", n=n, min=run_summary.look_minutes(n), do=do) if n else
            t("state.stay.parts", n=f.total - f.seg + 1, eta=eta) if f.leave == "stop" and f.seg and f.total and 1 <= f.seg <= f.total else
            t("state.stay.route", do=do, eta=eta))
    if f.leave == "stop":
        return Alert("stay", t("state.stay.held"), line + t("state.stay.until"),
                     (Button(t("state.stay.on"), "stay_on"), Button(t("state.stay.end"), "leave_now", "stop", "stop")))
    return Alert("stay", t("state.stay.title", do=t(f"state.stay.{f.leave}")), line + (t("state.stay.key", key=f.hotkey) if f.hotkey and f.hotkey_ok else ""),
                 (Button(t("state.stay.on"), "stay_on"), Button(t("state.stay.leave", do=t(f"state.stay.{f.leave}")), "leave_now", f.leave, "plain")))


def _names(maps) -> str:
    return "、".join(MAPS.get(region, region) for region in maps)


def short_stop(f: Facts, stay: Alert) -> Alert:
    """窄小窗只放得下两行，保留剩余数量、损失和时限。"""
    title = (t("state.stay.few", n=len(f.unclear)) if f.back and f.unclear else
             t("state.stay.left", n=f.total - f.seg + 1) if f.seg and f.total and 1 <= f.seg <= f.total else stay.title)
    return replace(stay, title=title, line=t("state.stay.short"))


def _stop(f: Facts) -> Button:
    return Button(t("strip.stop", key=f.hotkey) if f.hotkey and f.hotkey_ok else t("tray.stop"), "stop_all", tone="stop")


def _breather(f: Facts) -> str:
    """想歇一会儿按哪个键，跟在怎么停的后面。"""
    return t("state.run.pause", key=f.pause_key) if f.pause_key else ""


def _go(f: Facts, back="start.go_back", desk="start.go_desk", tone="plain") -> Button:
    return Button(t(desk if f.where == "desk" else back), "go_game", tone=tone)


def _reach(f: Facts) -> str:
    """叫他去后台桌面动手时跟一句。那一页是框架自带的，「仅查看」默认开着，助手一连上鼠标就点不进去。"""
    return "" if f.where == "desk" else t("state.view_only")


# ---- 每天刷新：还剩什么 ----
def why_not(f: Facts, kind: str, name: str = BOTH) -> str:
    """这一样现在为什么做不了，day_plan.barred 里的一种，空的是能做。name 是做哪张图：两张里有一张能用就算能做。"""
    return day_plan.barred(kind, ground=not set(day_plan.maps_of(name)) <= set(f.bare), lang=lang_of(f.server), ready=chest_book.READY, may=actions.gate)


def day_left(f: Facts, name: str):
    """今天还剩什么（day_plan.Left）。没有地形的那张图，上面的蛋和宝箱去不了，不算剩。"""
    fits = lambda rows: {row[0]: row[1] if len(row) == 2 else row[1:3] for row in rows if row[0] not in f.bare}
    return day_plan.left_of({region: one for region, one, _total in f.flights}, fits(f.stock), fits(f.nests), name)


def day_now(f: Facts, name: str, want):
    """照这一刻的账，勾着的这几样要做什么（day_plan.Day）。一样都不剩是 None。"""
    day = day_plan.plan(day_left(f, name), name, want, f.region, tuple(kind for kind in day_plan.ALL if not why_not(f, kind, name)))
    return day and replace(day, egg=tuple(region for region in day.egg if region not in f.bare))         # 还要跑图的两张都带着，没有地形的那张捡不了


def rest_words(f: Facts, name: str, want) -> str:
    """「跑弗利斯城邦（从第 8 段起）、捡宝箱（29 处没看）、捡蛋（6 处）」。都做完了是空的。"""
    if (day := day_now(f, name, want)) is None:
        return ""
    said = [t("daily.rest_seg", map=MAPS[region], seg=day.seg) if not i and day.seg > 1 else t("daily.rest_run", map=MAPS[region]) for i, region in enumerate(day.runs)]
    if day.chest:
        said.append(t("daily.rest_chest", n=sum(one.left for region, one in f.stock if region in day.chest)))
    if day.egg:
        known = sum(left for region, left, _took in f.nests if region in day.egg)
        said.append(t("daily.rest_egg", n=known) if known else t("daily.egg"))
    return "、".join(said)


def again_words(f: Facts) -> str:
    """「再跑一遍」「再去看看」的趟还剩什么。"""
    if day_plan.CHEST in f.daily[1:]:
        rows = [one for region, one in f.stock if region in day_plan.maps_of(f.daily[0]) and region not in f.bare]
        special = sum(one.special for one in rows)
        what = "，".join(t(key, n=n) for key, n in (("daily.rest_odd_some", sum(one.odd for one in rows) - special), ("daily.rest_special", special)) if n)
        return t("daily.rest_odd", what=what) if what else ""
    return "、".join(t("daily.rest_seg", map=MAPS[region], seg=seg) if seg > 1 else t("daily.rest_run", map=MAPS[region]) for region, seg in f.again)


def has_chests(f: Facts, name: str) -> bool:
    """有能去的宝箱位置，或者真去看过。没读到位置的一行全是零，不能当成捡完。"""
    maps = day_plan.maps_of(name)
    return any(one.reach or one.looked or one.left or one.odd or one.opened for region, one in f.stock if region in maps)


def stands(f: Facts, kind: str, name: str) -> str:
    """这一样现在没有要做的了，是因为什么：did 真做过、一处都没剩；ground 剩下的去不了；far 剩下的蛋要自己去捡；unseen 跑过图、没看到蛋；unknown 还不知道哪里有蛋；
    missing 没有宝箱位置。整样都做不了的是 why_not 说的那一种。还有要做的是空的。"""
    if why := why_not(f, kind, name):
        return why
    maps, left = day_plan.maps_of(name), day_left(f, name)
    if getattr(left, kind):
        return ""
    rows = {day_plan.CHEST: [(region, one.left, one.looked) for region, one in f.stock], day_plan.EGG: f.nests}.get(kind, ())
    if any(row[1] for row in rows if row[0] in maps):                    # day_left 不算去不了的，那些可没捡
        return "ground"
    if kind == day_plan.CHEST and not has_chests(f, name):
        return "missing"
    if kind != day_plan.EGG or any(row[2] for row in rows if row[0] in maps):
        return "did"
    return "unknown" if left.run else "far" if far_words(f, name) else "unseen"


def far_words(f: Facts, name: str) -> str:
    """知道有蛋、软件去不了的有几个、为什么。没有这样的是空的，没有地形的那张图不说。"""
    why = Counter(why.split("，")[0] for region, why in f.far if region in day_plan.maps_of(name) and region not in f.bare)
    return t("daily.egg_far", n=why.total(), why="，".join(t("daily.egg_why", n=n, why=one) for one, n in why.most_common())) if why else ""


def barred_words(f: Facts, kind: str, name: str) -> str:
    """做不了的那一样，为什么。能做的是空的；两张图里缺一张地形的，也写明是哪一张。"""
    why, bare = why_not(f, kind, name), [region for region in day_plan.maps_of(name) if region in f.bare]
    if why == "abroad" and server_trial.wrong(lang_of(f.server), kind):
        return t("daily.wrong", server=f.server)
    if why == "abroad":
        return only(lang_of(f.server))
    if kind != day_plan.RUN and bare:
        return t("daily.no_ground", map="、".join(MAPS[region] for region in bare), names=t(f"daily.{kind}"))
    if kind == day_plan.CHEST and not has_chests(f, name):
        return t("daily.wait" if f.unpacking else "daily.chest_missing")
    return ""


def nothing_words(f: Facts, name: str, want) -> str:
    """勾着的这几样没有要做的了：真做完了的说几时再来，别的写为什么。"""
    from src.kibo.egg_sightings import next_day
    how = {kind: stands(f, kind, name) for kind in day_plan.ALL if kind in want and (kind != day_plan.CHEST or chest_book.READY)}
    did = [kind for kind, one in how.items() if one == "did"]
    if "" in how.values() or not how:                                    # 按下去的那一刻账刚变，界面还没读到
        return t("daily.all_done")
    four = "和".join(t(f"daily.{kind}") for kind in did if kind != day_plan.EGG)
    return ((t("daily.all_done") if len(did) == len(how) else "") + (t("daily.done_four", names=four) if four else "") + (t("daily.done_egg", when=next_day()) if day_plan.EGG in did else "")
            + "".join(dict.fromkeys(t(f"daily.egg_{one}", when=next_day()) if one in ("unseen", "unknown") else barred_words(f, kind, name) for kind, one in how.items() if one not in ("did", "far")))
            + (far_words(f, name) if how.get(day_plan.EGG) in ("did", "far", "unknown") else ""))


def _go_on(f: Facts, fixed: bool = False) -> Button | None:
    """从「每天刷新」开始、还有剩的：不管停在哪一样，都照当时的账接着做；「再跑一遍」的从停下的那一段接。别的趟是 None。"""
    if not (f.daily and f.rest):
        return None
    runs = f.again if day_plan.RUN in f.daily[1:] else ()
    return Button(t("daily.all_fixed" if fixed else "daily.all_on"), "look_again" if f.again else "do_daily", (*f.daily, *runs))


def _over(f: Facts) -> bool:
    """从「每天刷新」开始的那一趟，停下来时已经没有剩的了：没有可接着的，不能给「接着跑」，那会照首页选着的图从头跑。"""
    return bool(f.daily) and not f.rest and not f.carry and f.flown not in ("hunt", "goto")


def _rest(f: Facts) -> str:
    return (t("daily.all_left", rest=f.rest) if f.rest else nothing_words(f, f.daily[0], f.daily[1:]) if f.ending and _over(f) else "") if f.daily else ""


def _carry_on(f: Facts, text: str) -> Button:
    """接着跑。没有可接的段就从头开始，按钮上的字不变。"""
    return Button(text, "resume_run", f.carry) if f.carry else Button(text, "start_run")


def _eggs_again(f: Facts, text: str) -> Button:
    """再去一趟。捡过的已经记下来了，只会去剩下的，不用记停在第几个。"""
    return Button(text, "fetch_eggs", f.eggs_at)


def _there_again(text: str = "") -> Button:
    """再去刚才那一处。要去哪，上次的单子上写着。"""
    return Button(text or t("state.goto.again"), "go_again")


def _also(f: Facts) -> str:
    """整图跑完，顺便捡到了什么。旁边有特殊奇波、没去开的宝箱也说一声：他多半要自己去。"""
    return "".join(t(key, n=n) for key, n in (("state.done.chests", f.chests), ("state.done.beside", f.beside), ("state.done.eggs", f.eggs)) if n)


def _left(f: Facts) -> str:
    """整图跑完了、蛋或者宝箱没捡完：两样分开说。其实都捡完了的，只说捡到几个。"""
    if _over(f):
        return t("state.stopped.line_free", min=f.minutes, new=new_words(f.found, True, f.today, _unsure(f))) + _also(f)
    return t("state.chest.left", n=f.chests) if f.at == day_plan.CHEST else t("state.egg.left", n=f.eggs, new=new_words(f.found, True, f.today, _unsure(f)))


def _egg_told(f: Facts) -> str:
    """总结里冒号后面那半句：哪张图、用了多久、捡到几个、几个没捡成。没捡完的，缘故写在括号里，游戏的原话自己就带着冒号。"""
    return f.told.partition("）：")[2] or f.told.partition("：")[2]


def _flown(f: Facts) -> str:
    return t("start.plan_default" if f.whole else f"state.flown.{f.flown}")


def no_plan(f: Facts) -> bool:
    """选着「让软件规划」，可是排不了：没选贴着地面飞，或者要跑的图都没有能用的地形。点开始飞的是默认路线。和 p_auto.cannot_plan 说的是同一件事。"""
    return f.route == "auto" and (f.low is None or set(CHOICES.get(f.choice, FULL_ORDER)) <= set(f.bare))


def left_to_see(f: Facts) -> str:
    """「弗利斯城邦、新芽山谷」：「让软件规划」要去的是哪几张图。"""
    return _names(CHOICES.get(f.choice, FULL_ORDER))


def _plan(f: Facts, seg: int | None = None) -> str:
    route = t("start.plan_fell" if no_plan(f) else "start.plan_default" if f.route == "default" else f"state.plan.{f.route}", **({"map": left_to_see(f)} if f.route == "auto" else {}))
    if f.low is not None:
        route += "，" + t("start.plan_low", n=f.low)
    return t("start.plan", route=route, start=t("start.plan_from", seg=seg) if seg else t("start.plan_start")) + t("start.mount")


OWN_FIRST = Button(t("child.go_desk_now"), "set_where", "desk", "plain")          # 后台弄不成的，随时退得回来


def desk_steps(f: Facts, here: bool = False) -> tuple:
    """头一次在后台跑要做的四步。前面一步没做好，后面的都还不算。停着的那一步写着怎么办，最多一个按钮。here：就摆在「后台桌面」页上。"""
    d, walking = f.desk, f.located and f.link == "on"
    made = d.on is not False, d.stage == "in", d.game, walking
    done = [all(made[:n]) for n in range(1, 5)]
    at = done.index(False) if False in done else 4
    note, go = "", None
    if at == 0:
        note, go = _allow(d.refused)
    elif at == 1:
        if d.stage in ("password", "saved"):                   # 没登录进去，照 Windows 给的代码说
            note, *press = desk.why_not(d)
            go = Button(*press)
        else:
            note, go = (t("child.login_fresh" if d.fresh else "child.login_new"), Button(t("child.login_go"), "desk_login")) if not d.stage else _halfway(d, here)
        if not d.stage and d.own in ("game_here", "launcher_here"):                # 早点说，别等登录完了才知道
            note += t("child.login_own")
    elif at == 2 and d.own in ("game_here", "launcher_here"):
        note, go = t(f"child.{d.own}"), Button(t("child.own_go"), "desk_check")
    elif at == 2:                                              # maybe_here 只是猜的，也许能一起开：提醒一句，照样给他打开
        note = (t("child.maybe_here") if d.own else "") + t(f"child.{'maybe' if d.own else 'game'}_{'note' if d.look_only else 'hands'}")
        note += t("child.game_barred") if d.barred else ""
        go = Button(t("child.game_go"), "desk_hands")
    elif at == 3:
        note, go = t("child.walk_note"), Button(t("child.walk_go"), "desk_done")
    return tuple(Todo(t(f"child.step_{name}"), done[i], i == at, note if i == at else "", go if i == at else None)
                 for i, name in enumerate(("on", "login", "game", "walk")))


def _halfway(d: Desk, here: bool = False) -> tuple:
    """连上了、还没弄完：(停在哪、怎么办, 按什么)。三种各说各的：没登录进去才提密码，登录好了只说助手，说不准的请他看一眼。"""
    if d.stage == "going":
        return t("child.login_going"), None
    words = desk.halfway(d.stage, d.helper, here)
    if d.helper == "starting":                                                 # 正在起，再点也没用
        return words, None if here else Button(t("child.stuck_go"), "see_desk")
    again = d.stage == "late" and d.helper or d.stage == "unsure" and here     # 说不准的，看着画面才知道该不该按
    return words, Button(t("child.helper_go"), "desk_helper") if again else Button(t("child.stuck_go"), "see_desk")


SIGNING = "登录进去", "助手没起来", "停在哪一步"                # 停下来的原话里有这几个字的，说的是还没弄好后台桌面，不是跑到一半断了


def _desk_now(f: Facts) -> tuple | None:
    """停在后台桌面上的，照它现在的样子说：(标题那半句, 怎么办, 大按钮)。停下来那一刻的原话会过时：他早就登录好了，上面还写着没登录进去、叫他填密码。
    大按钮是 None 的，还是平常那个，换个说法。"""
    d = f.desk
    if f.where != "back" or f.live or _case(f) != "desk":
        return None
    if d.stage in ("password", "saved"):
        words, *press = desk.why_not(d)
        return t("child.now_failed"), words, Button(*press)
    if d.stage in ("stuck", "unsure", "late"):
        return t(f"child.now_{d.stage}"), *_halfway(d)
    if d.stage in ("in", "going") and any(word in f.ending_text for word in SIGNING):
        return t(f"child.now_{d.stage}"), t("child.now_in_line" if d.stage == "in" else "child.login_going"), None
    if not d.stage and t("child.helper_go") in f.ending_text and any(word in f.ending_text for word in SIGNING):       # 原话叫他点的那个按钮，关着的时候没有
        return t("child.now_closed"), t("child.now_closed_line"), None
    return None


def _allow(refused: str) -> tuple:
    """Windows 的那个功能没开：(怎么办, 按什么)。"""
    return (t("child.on_admin"), Button(t("child.admin_go"), "restart_admin")) if refused == "admin" else (
        t("child.on_no" if refused else "child.on_note"), Button(t("child.on_again" if refused else "child.on_go"), "desk_allow"))


def desk_page(f: Facts) -> DeskPage | None:
    """「后台桌面」页顶上那一块。没选、选了自己桌面的，先说这一页是干什么的、现在用的是哪一种；选了后台的，头一次那几步。
    早就弄好了的老用户没有这一块。"""
    home = Button(t("child.go_desk"), "home_desk")
    if f.where != "back":
        if not f.can_back:
            return DeskPage(t("nav.child"), (t("child.what"), t("child.none")), main=home)
        lines = [t("child.what"), t("child.you_desk" if f.where == "desk" else "child.you_none")]
        second = Button(t("child.go_back"), "set_where", "back", "plain")
        if f.desk.live:
            lines.append(t("child.still"))
        elif f.desk.refused:
            lines.append(t(f"child.on_{f.desk.refused}"))
            second = Button(t("child.admin_go"), "restart_admin", tone="plain") if f.desk.refused == "admin" else second
        else:
            lines.append(t("child.cost"))
        return DeskPage(t("nav.child"), tuple(lines), main=home, second=second)
    if f.desk_new or f.desk.stage in ("password", "saved") or f.desk.stage == "stuck" and f.phase != "run" or f.desk.refused:
        steps = desk_steps(f, here=True)
        return DeskPage(t("child.left", n=sum(not one.done for one in steps)), todo=steps, second=replace(home, text=t("child.go_desk_now"), tone="plain"))
    left = [step for step in ("game", "risk") if step not in f.setup]
    if not f.ran_before and left and f.link == "on":
        return DeskPage(t("child.ready"), (t("child.ready_line", n=len(left)),), main=Button(t("child.ready_go"), "go_home"))
    return None


def _first_where(f: Facts) -> tuple:
    """第 1 步的三个选项。能马上试的在前：很多人一打开就点了标着「推荐」的后台，卡在密码、卡在里面没有游戏（2026-12-24 群里）。"""
    back = Option(t("first.where_back"), t("first.where_back_note"), "set_where", "back", t("first.where_back_tag"))
    if f.desk.refused == "admin":
        back = replace(back, note=t("child.on_admin"), do="restart_admin", arg=None, tag=t("first.where_back_admin"))
    elif f.desk.refused:
        back = replace(back, note=t("child.on_no"), tag=t("first.where_back_no"))
    return (Option(t("first.where_desk"), t("first.where_desk_note"), "set_where", "desk", t("first.where_desk_tag"), best=True),
            *((back,) if f.can_back else ()), Option(t("first.where_watch"), t("first.where_watch_note"), "watch_on"))


def _self_open(f: Facts) -> bool:
    """用自己的桌面、还没看到游戏：软件不替他开，要他自己打开。"""
    return f.where == "desk" and f.link != "on"


def _again(f: Facts) -> Button:
    """这一趟没飞成的，再来一次点什么。"""
    return _eggs_again(f, t("state.egg.again")) if f.eggs_at else _there_again() if f.flown == "goto" else _carry_on(f, t("start.go"))


def _look(f: Facts, view: View, go: Button) -> View:
    """大按钮是去找一眼游戏窗口，不是开始。看过还没看到，才多出「直接开始」（go）：软件认错窗口的人，也得有一个能点的。"""
    return replace(view, dot="ring", line=t("state.open.still") if f.looked else view.line, main=Button(t("state.open.look"), "look_game"),
                   second=replace(go, text=t("state.open.anyway"), tone="plain") if f.looked else None)


def _odd(f: Facts, key: str = "state.size.line") -> str:
    """认不出位置，是因为画面大小不对：现在多大、怎么改。不是这个缘故的是空的。"""
    if f.fit is None or f.located or f.link != "on":
        return ""
    now, to, will = f.fit
    return t(key if will else key + "_self", now="×".join(map(str, now)), to="×".join(map(str, to)))


def _open(f: Facts, view: View, go: Button) -> View:
    """准备好了那一屏，可游戏还没开、还没走到能走动的画面。go 是平时的大按钮。"""
    if _self_open(f):
        view = replace(view, say=t("state.open.say"), title=t("state.open.title"), line=t("state.open.line"), small=_plan(f),
                       ticks=((False, t("state.open.tick")), (True, t("start.tick_risk"))))
        return _look(f, view, go)
    if f.where == "desk" and _odd(f):
        say, will = t("state.size.title" if f.fit[2] else "state.size.title_self"), f.fit[2]
        return replace(view, dot="ring", say=say, title=say, line=_odd(f), main=go if will else replace(go, tone="plain"))
    if f.where == "desk" and f.looking and not f.located and f.lost_for >= LOST_S:
        return replace(view, dot="ring", say=t("state.open.world_title"), title=t("state.open.world_title"), line=t("state.open.world_line"), main=replace(go, tone="plain"))
    return view


def _then(f: Facts, view: View) -> View:
    """「点开始以后会这样」那张卡，跑过一趟就不带了：点了开始又反悔的，下次打开直接是「准备好了」，不带就再也看不到。"""
    if f.ran_before:
        return view
    works, desk = bool(f.hotkey and f.hotkey_ok), f.where == "desk"
    keys = ("desk_1", "desk_2", "rates", *(("desk_stop",) if works else ()), "desk_done") if desk else ("back_1", "rates", "back_stop" if works else "back_nokey", "back_done")
    also = t("start.then_pause", key=f.pause_key) if f.pause_key else ""
    minutes = next((n for value, n, _sure in f.spent if value == f.choice and n), None)
    again = (t("start.then_look") + (t("start.then_look_eta", n=minutes) if minutes else "") + "。") if f.returns else ""          # 不先说的话，路线飞完又飞回去，以为它在乱飞，提前就停了
    return replace(view, then_title=t("start.then"), then=tuple(again * key.endswith("done") + t(f"start.then_{key}", key=f.hotkey) + also * ("stop" in key or key == "back_nokey") for key in keys),
                   try_key=("ok" if f.key_tried == f.hotkey else "ask") if works else "busy" if desk else "")


def lang_of(server: str) -> str:
    """Facts.server 写的是叫法，换成编号。空的是国服。"""
    return next((lang for lang, name in servers.NAMES.items() if name == server), "zh-CN")


def able(lang: str) -> str:
    """这个外服现在能做哪几样：「跑图、捡蛋」。只认得一种文字的，写在后面的括号里。"""
    return "、".join(server_trial.called(lang, job) for job in servers.JOBS if actions.gate(lang, job) != servers.SHUT and (job != servers.CHEST or chest_book.READY))


def only(lang: str) -> str:
    """这个外服现在只能做哪几样，说给他听的那句。"""
    return t("daily.abroad", server=servers.NAMES.get(lang, ""), jobs=able(lang)) if lang != servers.KO else f"{servers.NOT_MADE}。"


def set_words(server: str = "", wrote: tuple = ()) -> tuple:
    """第 2 步那张单子旁边的三句：那两页在哪、坐骑那一样为什么要改、顺手还能改什么。外服写他画面上看得到的写法，和单子上的对得上；没有的那几样不提。"""
    lang = lang_of(server)
    if lang not in tested.LOCAL:
        return t("first.game_where"), t("first.game_ride_note"), t("first.game_more")
    (first, *_), (last, *_), *_ = tested.sheet(lang, wrote)
    more = [tested.written(lang, tested.home(name), wrote) for name in ("移动方向视角辅助", "野外BOSS登场演出", "奇波对决邀请")]
    return t("first.game_where_ja", first=first, last=last), t("first.game_ride_ja"), t("first.game_more_ja", tab=more[0][0], want=more[0][2], names="、".join(name for _tab, name, _want in more))


def to_set(server: str = "", wrote: tuple = ()) -> tuple:
    """第 2 步要他自己弄好的三样，一样一句。和点开始时请他对的是同一张单子（tested.sheet），外服写他画面上看得到的写法。server、wrote 同 Facts 里的。"""
    lang = lang_of(server)
    return tuple(t("tested.set_to" if want.isdigit() else "tested.set_in", tab=tab, name=name, want=want) for tab, name, want, _bad in tested.sheet(lang, wrote))


def _first(f: Facts) -> View:
    missing = [step for step in ("where", "game", "risk") if step not in f.setup]
    say, back = t("first.need_n", n=len(missing)), Button(t("first.back"), "first_back", tone="plain")
    base = View("first", "ring", say, "", step=("where", "game", "risk").index(missing[0]) + 1)
    if missing[0] == "where":                                  # 三个选项本身就是按钮
        return replace(base, title=t("first.where_title"), line=t("first.where_line"), small=t("first.where_small"), options=_first_where(f))
    if missing[0] == "game" and f.where == "back" and f.desk_new and f.link != "on" and not f.desk.game:       # 里面连游戏都没有，还谈不上改游戏里的设置
        steps = desk_steps(f)
        go = next((one.go for one in steps if one.now), None)
        return replace(base, title=t("child.first_title"), line=t("child.first_line"), todo=steps, second=OWN_FIRST,
                       main=go or Button(t("child.login_wait"), "", tone="plain", on=False))
    if missing[0] == "game":                                   # 认得出位置，小地图就是设对了的；别的软件看不出来
        seen = ((t("first.game_seen", map=MAPS[f.region]) if f.region in MAPS else t("first.game_seen_plain")) if f.located else
                _odd(f) or t("first.game_look") if f.link == "on" else t("first.game_nogame") + (t("first.game_screen") if f.where == "desk" and not f.desk.live else ""))
        return replace(base, title=t("first.game_title"), line=t("first.game_line") + t("first.game_eye"), small=_reach(f), seen=seen,
                       ticks=tuple(zip((None, f.located, None), to_set(f.server, f.wrote))),
                       go=_go(f) if f.where == "desk" else Button(t("first.game_go_back"), "desk_hands", tone="plain"), main=Button(t("first.game_done"), "game_done"), second=back)
    minutes = next((n for value, n, _sure in f.spent if value == f.choice and n), None)
    name = t("start.map_both") if f.choice == BOTH else f.choice
    return _then(f, replace(base, title=t("first.risk_title"), line=t("first.risk_line"), second=back,
                            main=Button(t("start.go"), "start_run") if f.risk else Button(t("first.risk_wait"), "show_risk", tone="plain"),
                            small=t("state.ready.risk_small", map=name, n=minutes) if minutes else ""))


def _missing(f: Facts) -> str:
    """三步都做过，现在又缺了哪一样。"""
    if not f.risk:
        return "risk"
    if f.where is None:
        return "where"
    return "hotkey" if f.where == "desk" and not (f.hotkey and f.hotkey_ok) else ""


def _need(f: Facts) -> View:
    lack = _missing(f)
    what, button, do = {"risk": ("first.risk_title", "state.need.risk_go", "show_risk"),
                        "where": ("state.need.where", "state.need.where", "pick_where"),
                        "hotkey": ("state.need.hotkey", "state.need.hotkey", "pick_hotkey")}[lack]
    small = "" if lack != "hotkey" else t("start.hotkey_need_note", key=f.hotkey) if f.hotkey else t("state.need.hotkey_none")
    return View("need", "ring", t("state.need.say", what=t(what)), t("state.need.title"), t("state.need.line", what=t(what)),
                main=Button(t(button), do, tone="plain"), small=small)


def _ready(f: Facts) -> View:
    place = ((True, t("start.tick_place", map=MAPS[f.region])) if f.located and f.region in MAPS
             else (False, _odd(f, "start.tick_size") or t("map.no_place" if f.lost_for >= LOST_LONG_S else "start.tick_noplace")))
    ticks = ((True, t("start.tick_game")) if f.link == "on" else (False, t("start.tick_nogame")), place, (True, t("start.tick_risk")))
    maps = CHOICES.get(f.choice, ()) if f.route == "default" else ()
    if maps and set(maps) <= f.done_today:
        hint = t("start.again")
    elif maps and f.now.hour == 4:
        hint = t("start.fresh")
    else:
        stop = t("state.ready.stop", key=f.hotkey) if f.hotkey and f.hotkey_ok else t("state.ready.stop_nokey")
        hint = ("" if f.link == "on" else t("state.ready.launch" if f.enter else "state.ready.by_hand")) + stop + _breather(f)
    go, on = Button(t("start.go"), "start_run"), _go_on(f)
    view = View("ready", "dot", t("start.ready_mini"), t("start.ready_mini"), ticks=ticks, main=go, small=_plan(f) + hint)
    if on:
        view = replace(view, main=on, second=replace(go, tone="plain"), small=_rest(f))
    opening = _open(f, view, on or go)
    return opening if opening is not view else _then(f, view)        # 游戏还没开好的，先说那个，还谈不上开始以后会怎样


def _worth(f: Facts, seg: int, regions, choice: str) -> bool:
    """接着跑和从头跑不一样：前面有飞完的段、飞完的图。上一回接着跑、只跑了停下的那一张的（choice），后面的选项里还有今天飞齐了的，从头跑会把它又飞一遍。"""
    return seg > 1 or len(regions) > 1 or choice != f.choice and bool(f.done_today & (set(CHOICES.get(f.choice, ())) - set(regions)))


def _resumable(f: Facts) -> bool:
    """今天最近一趟没跑完，前面真有飞完的段，选的还是那张图。停在第 1 段多半等于从头来，不用问。中间去捡过蛋的不碍事。"""
    run = f.before or f.last
    return bool(run and run.whole and run.ended_day == day_of(f.now) and run.ended != "done" and run.regions and run.seg
                and _worth(f, run.seg, run.regions, run.choice)
                and f.route == "default" and run.regions[-1] in CHOICES.get(f.choice, ()))


def _flies_on(f: Facts) -> Button | None:
    """「接着做剩下的」里头有停着的那张图，才拿它当「接着上次跑」。从那一页只去捡过蛋的，首页停着的那张图还得自己接。"""
    if not f.daily:
        return None
    day = day_now(f, f.daily[0], f.daily[1:])
    runs = dict(f.again) if f.again and day_plan.RUN in f.daily[1:] else day.runs if day is not None else ()
    return _go_on(f) if (f.before or f.last).regions[-1] in runs else None


def _go_again(f: Facts) -> Button:
    """「接着上次跑（从第几段）」。那一趟是从「每天刷新」开始的，接着做剩下的。"""
    if on := _flies_on(f):
        return on
    run = f.before or f.last
    return Button(t("state.resume.main", seg=run.seg), "resume_run", run.seg)


def _resume(f: Facts) -> View:
    run, go = f.before or f.last, _go_again(f)
    why = ""                                                   # 断电、软件崩了那种，说不出为什么就不说
    if run.ended == "stopped":
        why = t({"found": "state.resume.why_found", "taken": "state.resume.why_taken", "left": "state.resume.why_left"}.get(run.why, "state.resume.why_stop"))
    elif run.ended == "help" and run.why in HELP:
        why = t(f"case.{run.why}.short")
    fill = dict(map=MAPS.get(run.regions[-1], ""), time=run.end[11:16], n=run.seg - 1)
    line = "state.resume.line"
    if run.seg == 1 and (done := [region for region in FULL_ORDER if region in f.done_today or region in run.regions[:-1]]):       # 换图的时候停的，「前面 0 段」等于没说
        line, fill["done"] = "state.resume.next", _names(done)
    small = _rest(f) if _flies_on(f) else _plan(f, run.seg)
    view = View("resume", "dot", t("state.resume.say", seg=run.seg), t("state.resume.title", seg=run.seg),
                t(line, why=why, **fill) if why else t(f"{line}_plain", **fill),
                main=go, second=Button(t("state.resume.second"), "start_run", tone="plain"), small=small if _flies_on(f) else small + t("state.resume.small"))
    view = _open(f, view, go)
    return replace(view, small=small) if _self_open(f) else view


def _count(f: Facts) -> View:
    say = t("state.open.count_say" if _self_open(f) else "state.count.say", n=f.count)
    return View("count", "spin", say, say, t("state.open.count_line") if _self_open(f) else t("state.count.line", key=f.hotkey), main=Button(t("state.count.main"), "cancel_count", tone="stop"))


def _boot(f: Facts) -> View:
    if f.doing == "rates":                                     # 头一次量是在骑上坐骑那一下，还没报过进度
        return View("boot", "spin", t("state.self.rates"), t("state.self.rates"), t("state.self.rates_line"), main=_stop(f))
    if _self_open(f):
        return View("boot", "spin", t("state.open.boot_say"), t("state.open.boot_title"), t("state.open.boot_line" if f.enter and not f.server else "state.open.boot_line_off"), main=_stop(f))          # 关了自动启动的、外服的，软件不等也不点
    ready = f.step == "locate" or f.where == "desk"            # 游戏本来就开着，再写「正在打开游戏」人会去找哪里没开
    return View("boot", "spin", t("state.boot.say_open" if ready else "state.boot.say"), t("state.boot.title_open" if ready else "state.boot.title"),
                t("state.boot.line", step=t(f"state.boot.{f.step}")), main=_stop(f))


EVERYDAY = {"大世界": "能走动的画面", "子会话": "后台桌面"}      # 任务的原话里，用户不懂的几个词


def _everyday(text: str) -> str:
    for word, plainly in EVERYDAY.items():
        text = text.replace(word, plainly)
    return text


def _waits(f: Facts) -> View:
    """停着等他动手，弄好了软件自己看得出来，所以不给「弄好了」那种按钮。打开到一半、半路重开游戏，都会停在这里。"""
    say, ask = t("state.waits.say"), _everyday(f.asks).rstrip("。") + "。"
    return View("waits", "alert", say, t("state.waits.title"), ask, tone="bad", main=_go(f, tone="primary"),
                second=replace(_stop(f), text=t("state.pause.second"), tone="plain"), small=t("state.waits.small") + _reach(f), notify=f"{say}：{ask}")


def _numbers(f: Facts) -> tuple:
    left = (Number(t("state.egg.num", n=f.egg[0], all=f.egg[1]), t("state.egg.num_name")) if f.egg else
            Number(t("state.egg.num", n=f.chest[0], all=f.chest[1]), t("state.chest.num_name")) if f.chest else
            Number(t("start.eta_part" if f.flown == "auto" else "start.eta_first"), t("start.num_eta")) if f.left is None else
            Number(t("start.eta", n=f.left) if f.left else t("start.eta_last"), t("start.num_eta"), "" if f.left_sure else t("state.run.eta_guess")))
    source = f.height_from if f.height_from and (f.height is not None or f.height_from == "foot") else "none"
    height = Number(t(f"start.height_{source}", n=f.height), t("start.num_height"), t(f"start.height_{source}_note"))
    return (left, height, Number(t("start.found_n", n=f.found), t("start.num_found")),
            Number(t("start.block_n", n=f.blocked), t("start.num_block"), t("start.block_note") if f.blocked else ""))


def _pct(f: Facts) -> int | None:
    """捡蛋、捡宝箱时看到第几个，不看路线飞了多少。"""
    nth = f.egg or f.chest
    return 100 * (nth[0] - 1) // nth[1] if nth else f.pct


def _self_line(f: Facts, doing: str) -> str:
    """软件自己在处理什么，下面那一行。停在原地等的，任务自己写清了在等什么、接下来怎么做。"""
    if f.doing == "stand" and f.stand:
        return _everyday(f.stand)
    return t("state.self.rates_line") if f.doing == "rates" else t("state.self.line", doing=doing)


def _go_there(f: Facts) -> View:
    """去一个地方：没有第几段，也估不出还要几分钟。"""
    doing = t(f"state.self.{f.doing}", k=f.nth) if f.doing else ""
    line = _self_line(f, doing) if doing else t("state.goto.line")
    say = t("alert.found") if f.flash else doing or (t("state.goto.say", name=f.going) if f.going else t("state.goto.title"))
    return View("self" if doing else "run", "star" if f.fresh else "spin", say, t("state.goto.title"), line,
                main=_stop(f), small=t("state.run.small") + _breather(f), note=t("start.running_note_desk" if f.where == "desk" else "start.running_note_back"), numbers=_numbers(f)[1:])


def _run(f: Facts) -> View:
    if f.flown == "goto":
        return _go_there(f)
    if f.hunt:
        return _hunt(f)
    name, doing = _names(f.maps[-1:]), t("state.chest.mimic").rstrip("。") if f.doing == "mimic" else t(f"state.self.{f.doing}", k=f.nth) if f.doing else ""
    nth, what = f.egg or f.chest, "chest" if f.chest or not f.egg and f.flown == "chest" else "egg"          # 专门去捡宝箱的，后面也可能接着捡蛋
    picks = bool(nth) or f.flown in ("eggs", "chest")
    back, plain = f.back == 2 and not picks, f.doing in ("", "look", "backfill")          # 路线飞完了，正在回头看：百分之几说的是路线，一直停在 99% 会以为它卡住了
    if back:
        say = doing if not plain else _second(f)
        say = say if f.flown == "look" else t("state.step.two", what=say)
    elif f.pct is None or picks:
        say = doing or (t(f"state.{what}.say", n=nth[0], all=nth[1]) if nth else t(f"state.{what}.title") if picks else t("state.run.say_free"))
    elif doing:
        say = t("state.self.say", map=name, pct=f.pct, doing=doing)
    elif f.left is None:
        say = t("state.run.say_plain", map=name, pct=f.pct)
    else:
        say = t("state.run.say" if f.left else "state.run.say_last", map=name, pct=f.pct, eta=f.left)
    if back and plain:
        line = t("state.back.fill" if not f.unclear and f.fills else "state.back.look_fill" if f.fills else "state.back.look")
    elif doing:
        line = t("map.no_place") if f.doing == "locate" and f.lost_for >= LOST_LONG_S else _self_line(f, doing)
    elif picks:
        line = t(f"state.{what}.line", map=name) if name else t(f"state.{what}.line_first")
    elif f.seg and f.whole:
        line = t("state.run.line", map=name, seg=f.seg, total=f.total) + (t("state.run.next", next=MAPS[f.next]) if f.next in MAPS else "")
    else:
        line = t("state.run.line_free", route=_flown(f))
    if f.flash:
        say = t("alert.found") if f.pct is None or picks or back else t("state.found.say", map=name, pct=f.pct)
    if f.catching:
        say, line = t("state.run.catching"), f"{f.catching.rstrip('。')}。"
    desk = f.where == "desk"
    if f.back == 1 and f.unclear and not (doing or picks or f.flash or f.catching):
        say += t("state.run.unclear", n=len(f.unclear))
    title = say if f.catching else t(f"state.{what}.title") if picks else t("state.back.title_desk" if desk else "state.back.title_look" if f.flown == "look" else "state.back.title") if back else t("start.title_desk" if desk else "start.title_back")
    return View("self" if doing else "run", "star" if f.fresh else "spin", say, title, line, main=_stop(f), small=t("state.run.small") + _breather(f),
                pct=None if back else _pct(f), numbers=_numbers(f), note=t(f"start.running_note_{'desk' if desk else 'back'}"),
                recent=t("start.recent", time=f.recent[0], what=t(f"state.recent.{f.recent[1]}")) if f.recent else
                t("state.all.next", did=t(f"daily.{f.did}"), next=t(f"daily.{f.at}")) if f.daily and f.did else "")


# ---- 反复打一种奇波 ----
SHOWN = ("portal", "reopen", "rejoin", "stand")       # 打的时候别的都不提：站在地上，认不出位置、绕开东西是常事


def _key(f: Facts) -> str:
    """停止键叫什么。没设、被别的软件占了的是空的，不能叫他去按。"""
    return f.hotkey if f.hotkey_ok else ""


def _hunt(f: Facts) -> View:
    h, desk = f.hunt, f.where == "desk"
    now = f"state.hunting.{h.phase}" + "_desk" * (desk and h.phase == "lost")         # 用自己的桌面，掉线了软件不替他重新进
    doing = t(f"state.self.{f.doing}", k=f.nth) if f.doing in SHOWN else t(now if now in TEXTS else "state.hunting.other")
    say = t("alert.found") if f.flash else t("state.hunt.say", names=h.names, n=h.kills, doing=doing)
    line = _self_line(f, doing) if f.doing == "stand" and f.stand else t("state.hunt.line", doing=doing, k=h.at[0], all=h.at[1])
    small = t("state.hunt.small" if h.tier else "state.hunt.small_plain")
    return View("run", "star" if f.fresh else "spin", say, t("state.hunt.title_desk" if desk else "state.hunt.title"), line,
                main=_stop(f), small=(t("state.hunt.key", key=_key(f)) if desk and _key(f) else "") + _breather(f) + small, note=t(f"start.running_note_{'desk' if desk else 'back'}"), numbers=(
                    Number(t("state.hunt.kills", n=h.kills), t("state.hunt.kills_name")),
                    Number(t("state.hunt.chance", n=h.chance), t("state.hunt.chance_name")),
                    Number(h.mean or t("state.hunt.never"), t("state.hunt.mean_name"), t("state.hunt.most", time=h.most) if h.most else ""),
                    Number(t("start.found_n", n=f.found), t("start.num_found"))))


def _asked(f: Facts) -> View:
    key, text, options = f.hunt.ask
    say = t("state.hunt.ask")
    late = f.hunt.closing                                      # 已经在收尾了又问一句：这时再停一下就是马上放手，按钮上要写明白
    alarm, tone = f.hunt.alarm, "bad" if f.hunt.alarm else "text"
    up = t("state.hunt.ask_desk") if f.where == "desk" else ""         # 点完我们就把游戏切到最前面（Shell._to_game），先说一声
    if key == "yours" and not late:                            # 找到了，等他抓：不能和别的问题一个样子。以前只写「等你选一个」，最大的是红底的停止，玩家当成出错了（2026-12-24）
        say = alarm or t("state.hunt.yours")
        return View("asked", "alert" if alarm else "star", say, say, text, tone="bad" if alarm else "found", main=_go(f, "start.catch_back", "start.catch_desk", "primary"),
                    second=_stop(f), small=t("state.hunt.yours_small") + up + _reach(f), options=tuple(Option(one, "", "answer_hunt", (key, one)) for one in options), notify=f"{say}：{text}")
    say = alarm or say
    return View("asked", "star" if f.fresh or key in CATCH else "pause", say, alarm or t("state.hunt.ask_title"), text, tone=tone, **_winding(f) if late else dict(main=_stop(f)),
                second=_go(f, "start.catch_back", "start.catch_desk") if key in CATCH else None,
                small=t("state.hunt.now_small" if late and f.hunt.tier else "state.hunt.ask_small") + up + (_reach(f) if key in CATCH else ""),
                options=tuple(Option(one, "", "answer_hunt", (key, one)) for one in options), notify=f"{say}：{text}")


CATCH = ("yours", "switch", "there", "keep")                   # 流程的这几问都是有一只特殊的在那儿，等他去看、去抓


def _let_go() -> Button:
    """正在收尾，不等它了。带着「是真的」：连着点也算数，不当成是刚才那一下停止。"""
    return Button(t("state.hunt.now"), "stop_all", True, "stop")


def _winding(f: Facts) -> dict:
    """正在收尾时的大按钮。用自己的桌面，他常常是切出来冲着原来「停止」的位置点的，点下去却是放手，等级就留在低的那一档：大按钮点不动，「马上放手」换成说明下面一行小字。
    在后台跑的，停止就是在这里点的，眼看着它换成「马上放手」，照旧。"""
    return dict(main=Button(t("state.hunt.closing_title"), "", tone="stop", on=False), extra=_let_go()) if f.where == "desk" else dict(main=_let_go())


def _closing(f: Facts) -> View:
    """收尾要开大地图、调世界等级，这时候关游戏、关软件，等级就留在低的那一档了。点停止的时候它可能还在传送、在飞，那一步停稳了才开始收。"""
    line = "state.hunt.closing_line" if f.hunt.tier else "state.hunt.closing_plain"
    line = t(line if f.hunt.phase == "clean" else line.replace("closing", "still"), **({"tier": f.hunt.tier} if f.hunt.tier else {}))
    line += t("state.hunt.closing_desk") if f.where == "desk" else ""
    if f.asks or f.doing in ("reopen", "rejoin"):              # 游戏掉线了、后台桌面断了：等它接上，流程才听得见
        line = (_everyday(f.asks) if f.asks else t(f"state.self.{f.doing}", k=f.nth)).rstrip("。") + "。" + t("state.hunt.closing_wait")
    return View("closing", "spin", t("state.hunt.closing"), t("state.hunt.closing_title"), line, **_winding(f),
                small=t("state.hunt.now_small") if f.hunt.tier else "")


def _hunt_again(text: str) -> Button:
    return Button(text, "hunt_again")


def _hunted(f: Facts) -> View:
    """打完了、自己停的。流程的总结里写着为什么停、打了多久、几只、等级调回去没有，原样写；是到点了还是打不下去了，也听它的，标题不替它说。"""
    halted, low = f.ending in ("stopped", "taken"), f.hunt.tier if f.hunt else ""          # low：打之前是哪一档，还没调回去，得他自己动手
    say = t("state.hunt.left_low", tier=low) if low else t("state.stopped.say" if halted else "state.hunt.over" if f.hunt else "state.hunt.none")
    again = _hunt_again(t("state.hunt.again"))
    run = replace(_go_again(f) if _resumable(f) else Button(t("start.go"), "start_run"), tone="plain")
    view = View("stopped" if halted else "done", "alert" if low else "ring", say, say, (t("state.stopped.line_taken") if f.ending == "taken" else "") + f.told,
                tone="bad" if low else "text", main=again, second=Button(t("alert.ok"), "quit", tone="plain") if low else run,
                notify="" if halted and not low else f"{say}：{f.told}" if f.told else say)
    if f.marked:
        return replace(view, main=Button(t("state.done.main", found=f.marked), "see_found"), second=view.second if low else replace(again, tone="plain"))
    return view


def _measure(f: Facts) -> View:
    """重新校准这些。不报进度，不能写「正在跑图」；量没量成由「重新校准」那一块说，这里不当成跑完，也不当成出事。"""
    say = t("auto.c_desk_on" if f.where == "desk" else "auto.c_back_on").rstrip("。")
    return View("measure", "spin", say, say, t("auto.c_on_line"), main=_stop(f), small=t("state.run.small"))


def _pause(f: Facts) -> View:
    """框架的暂停不会松开按键。任务自己没说会松，就不能告诉人「按键都松开了」。"""
    if f.waiting_for_pause:
        word = t("state.stay.wait")
        return View("pause", "pause", word, word, "", main=_stop(f))
    if f.hunt and f.hunt.held:                                 # 不是人按的：它自己停下来，等人去游戏里看一眼
        say = t("state.hunt.held")
        return View("pause", "alert", say, t("state.hunt.held_title"), f.hunt.held, tone="bad", main=Button(t("state.hunt.held_main"), "resume_run"), small=t("state.pause.small"),
                    second=replace(_stop(f), text=t("state.pause.second"), tone="plain"), notify=f"{say}：{f.hunt.held}")
    if _shrunk(f):                                             # 不是他按的：他是最小化了游戏切出来的，多半是来点停止，那个位置不能换成「接着跑」。窗口回来软件自己接着跑
        return View("pause", "pause", t("state.pause.say") if f.keys_up else t("state.pause.title"), t("state.pause.title"), f.stand, main=_stop(f), second=_go(f, tone="primary"),
                    small=t("state.pause.load_small" if f.loading else "state.pause.small"), pct=_pct(f))
    where = t("state.pause.line", map=_names(f.maps[-1:]), seg=f.seg) if f.seg and not (f.egg or f.chest) else ""
    if f.leave == "stop":               # 小条和状态条的「停止」留在原位，继续只能由本人选择
        return View("pause", "pause", t("state.pause.say"), t("state.pause.title"), where, main=_stop(f), pct=_pct(f))
    where = f.hunt.alarm if f.hunt and f.hunt.alarm else where          # 他自己按的暂停：角色在挨打也不动手，只说一声
    return View("pause", "pause", t("state.pause.say") if f.keys_up else t("state.pause.title"), t("state.pause.title"),
                where if f.keys_up else t("state.pause.line_keys"),          # 停着之前在等什么（f.stand）不写：停着的时候软件一样都不会做
                main=Button("　".join(filter(None, (t("state.pause.main"), f.pause_key))), "resume_run"), second=replace(_stop(f), text=t("state.pause.second"), tone="plain"),
                small=t("state.pause.small"), pct=_pct(f))


def _apart(f: Facts) -> bool:
    """用自己的桌面，他自己切到别的窗口去了。不算出事，哪里都不说成「要你帮忙」。"""
    return f.where == "desk" and f.live == "covered"


def _shrunk(f: Facts) -> bool:
    """用自己的桌面，游戏被最小化了，或者有一截在屏幕外面：是框架停的，任务不写「游戏不在前台」，看门狗也不数。"""
    return f.where == "desk" and f.stand == standing.WHY["window"]


def _window_gone(f: Facts) -> bool:
    """反复打奇波收尾的时候，窗口没了。"""
    return bool(f.hunt and f.hunt.closing) and _shrunk(f)


def _away_now(f: Facts) -> bool:
    """他切走了，软件松开按键等着。正问着他、停着等他的，先说那一句：他本来就在看我们这边。
    点了停止以后不算，不然像没点上；只有反复打奇波的收尾，要他切回去才做得完。"""
    closing = bool(f.hunt and f.hunt.closing)
    return (_window_gone(f) or _apart(f) and (f.phase in ("boot", "run") or closing)) and not (f.hunt and (f.hunt.ask or f.hunt.held)) and not f.asks


def _away(f: Facts) -> View:
    """平常切走的，大按钮还是停止：他多半就是切出来点它的，换成「切到游戏」就点错了。收尾时切走的，大按钮是「切到游戏」；「马上放手」是说明下面一行小字，见 _winding。"""
    back = Button(t("start.go_desk"), "go_game")
    if f.loading:                                              # 打奇波的也还没开始打
        return View("away", "pause", t("state.away.say"), t("state.away.title"), t("state.away.load_line"), main=_stop(f), second=back,
                    small=t("state.away.small"), notify=t("state.away.load_notify"))
    if h := f.hunt:
        if _window_gone(f):
            say = t("state.away.closing" if h.tier else "state.away.closing_plain")
            return View("away", "pause", say, say, t("state.away.closing_out"), main=back, extra=_let_go(),
                        small=t("state.hunt.now_small") if h.tier else "", notify=say)
        if h.closing:                                          # 等级只能在游戏里调。「停止」再点没反应，这时候要给「马上放手」
            say = t("state.away.closing" if h.tier else "state.away.closing_plain")
            return View("away", "pause", say, say, t("state.away.closing_line", tier=h.tier) if h.tier else t("state.away.closing_plain_line"), main=back,
                        extra=_let_go(), small=t("state.hunt.now_small") if h.tier else "", notify=t("state.away.closing_notify", tier=h.tier) if h.tier else t("state.away.notify"))
        line = "state.away.hunt_aim" if h.phase == "act" else "state.away.hunt_line"       # 可能正瞄着：点一下画面就投出去一张卡
        return View("away", "pause", t("state.away.say"), t("state.away.title"), t(line), main=_stop(f), second=back,
                    small=t("state.hunt.small" if h.tier else "state.hunt.small_plain"), notify=t("state.away.notify"))
    return View("away", "pause", t("state.away.say"), t("state.away.title"), t("state.away.line"), main=_stop(f), second=back,
                small=t("state.away.small"), pct=_pct(f), notify=t("state.away.notify"))


def _open_late(f: Facts) -> View:
    """用自己的桌面，等满两分钟没看到游戏；不知道游戏在哪的，框架当场就说，没等过。没出错，不红。"""
    say, line = (t("state.open.say"), t("state.open.line")) if BY_HAND in f.ending_text else (t("state.open.late"), t("state.open.late_line"))
    return _look(f, View("unopened", "ring", say, say, line, notify=say), _again(f))


def _found_stop(f: Facts) -> View:
    line, one = "", f.caught
    if one is not None:
        line = t("state.found_stop.line_far", place=one.place, time=one.time)
        if f.here and f.region == one.region:
            metres = hypot(f.here[0] - one.x, f.here[1] - one.y) * place_text.METERS_PER_PIXEL[one.region]
            if metres < 1000:
                line = t("state.found_stop.line", place=one.place, time=one.time, n=max(10, round(metres / 10) * 10))
    say = t("state.found_stop.say")
    return View("found_stop", "star", say, say, line, tone="found", main=_go(f, "start.catch_back", "start.catch_desk", "primary"),
                second=replace(_go_on(f) or (_eggs_again(f, t("state.egg.again")) if f.eggs_at else _there_again() if f.flown == "goto" else Button(t("alert.ok"), "quit") if _over(f) else _carry_on(f, t("state.found_stop.second"))), tone="plain"),
                small=t("state.found_stop.small") + _rest(f) + _reach(f))


def _plainly(text: str) -> str:
    """任务的一句原话能不能给人看：有中文、不是总结也不是报喜的那种。能就只留头一行，太长的截短。"""
    words = next(iter(_everyday(toast(text)).splitlines()), "")[:80]
    return words if HAN.search(words) else ""


def to_change(text: str) -> str:
    """开跑前核对说的那一大段里，不改就跑不成的那几处，原样。后面「建议改」的不抄：混在一起，会以为都非改不可。"""
    lines = []
    for line in text.splitlines()[1:]:
        if not NUMBERED.match(line):
            break
        lines.append(line)
    return "\n".join(lines) if len(lines) != 1 else NUMBERED.sub("", lines[0])


WAITING = ("card", "covered")          # 软件停着手在等：4 点的画面、游戏被切到后面去了。人一弄好它自己就接着跑，不能让人再点一次开始


def _case(f: Facts) -> str:
    case = f.live or f.ending.partition(":")[2]
    return case if case in HELP else "other"


SPOKEN = re.compile(r"(.+?。)请(.+?)[，。]?后?再点(?:继续|开始)。?", re.S)


def _spoken(text: str) -> tuple:
    """停下时专门写给人看的那种话：(停在哪、怎么了, 请他做什么)。末尾都是「再点继续」，界面上没有叫这个名字的按钮，最后一步自己写。别的是软件内部的说法，空着。"""
    match = SPOKEN.fullmatch(_everyday(text.strip()))
    return (match[1], match[2]) if match else ("", "")


def _help(f: Facts) -> View:
    case, waiting, late = _case(f), f.live in WAITING, bool(f.hunt and f.hunt.closing)
    sure = f.out is not None and case == f.out.case            # 号被退出来了，是照游戏的原话认的：没有「不是这样」可说，改成别的，真缘故就没地方写了
    kind = pc_kind(f.ending_text) if case == "pc" else ""
    fill = dict(go=t("state.help.go_desk" if f.where == "desk" else "state.help.go_back"), who=f.busy, fix=t(f"case.pc.{kind}_fix") if kind else "")
    keys = [key for n in "123" if (key := f"case.{case}.{n}") in TEXTS]
    if case == "busy" and not f.busy:
        keys[0] = "case.busy.any"
    if case in (kicked.KICKED, kicked.UPKEEP) and (f.where == "desk" or not f.enter):
        keys[1:] = "case.popup.1", "case.kicked.own"           # 那个框软件不替他关，也不替他登进去
    if case == "deaf" and f.where == "desk":                   # 自己的桌面上没有「停止」「启动」那两个按钮。先看两样不用重开就好的
        keys = ["case.popup.1", "case.deaf.own", "state.help.back"]
    elif case == "deaf" and not f.enter:
        keys[1:] = "case.deaf.hand", "state.help.back"
    if waiting:
        keys[-1] = "state.help.live_closing" if late else "state.help.live"
    ends = _over(f) and not waiting                            # 都做完了：没有「弄好了回来点大按钮」那一步，后台桌面也用不着重连
    if ends:
        keys = [] if case == "desk" else keys[:-1]
    steps = tuple(Step(t(key, **fill), _go(f) if "{go}" in TEXTS[key] or key == "case.deaf.1" else None) for key in keys)
    force = not waiting and t("set.server_force") in f.ending_text          # 他选的服和开着的游戏不是一个（KiboRouteTask._wrong_server）：多给一条路。手机上只有大按钮，替不了他点
    why, ask = ("", "") if waiting or case == "deaf" else _spoken(f.ending_text)          # 不理按键的，要按的两个按钮一步说不清，也不用先关「仅查看」：照上面写好的三步
    if ask:                                                    # 停在哪、该做什么，它说得比这一类的那几句准
        steps = Step(fill["go"], _go(f)), Step(ask), Step(t("state.help.back"))
        steps = steps[:-1] if ends else steps
        steps = steps[1:] if case == "here" or force else steps         # 要关的在他自己的桌面上、要改的在软件里，别叫他去后台桌面
    on, look = _go_on(f, fixed=True), _look_go(f, f"case.{case}.main") if f.flown == "look" else None
    main = (on if on else look if look else Button(t("alert.ok"), "quit") if ends else
            _eggs_again(f, t("state.egg.fixed")) if f.eggs_at else
            _hunt_again(t("case.setting.main" if case == "setting" else "state.hunt.again")) if f.flown == "hunt" else
            _there_again(t("case.setting.main") if case == "setting" else "") if f.flown == "goto" else
            Button(t("start.go"), "start_run") if sure and not (f.carry or f.maps) else       # 那时没在跑图，没有可接着的：不能写「接着跑」
            _carry_on(f, t(f"case.{case}.main")))
    winding = _winding(f) if waiting and late else {}          # 点过停止了，它要等画面关掉才收尾。还写「停止」的话，再点多少下都没反应
    if waiting:
        main = winding.get("main") or _stop(f)
    elif case == "desk" and not ends or kind == "admin":
        main = Button(t(f"case.{case}.main"), "reconnect" if case == "desk" else "restart_admin", ("again" if f.again else "daily", *on.arg) if on else f.flown if f.flown in ("hunt", "goto") else ("look", *look.arg) if look else f.eggs_at or f.carry)
    short = told = why.rstrip("。") or t(f"case.{case}.short")
    if now := _desk_now(f):
        (short, why, press), steps = now, ()
        main = press or (replace(main, text=t("child.now_in_go")) if f.desk.stage == "in" else main)
    broke = f.told if case == "other" and f.flown == "hunt" and f.told == f.ending_text else ""          # 打奇波的流程自己出了错：现在怎样、该做什么，它那句话里都有
    kept = (t("state.hunt.now_small" if late and f.hunt.tier else "state.help.live_small") if waiting else
            _egg_told(f) if f.fetching else
            _left(f) if f.leftover else
            "" if broke else f.told.removeprefix(kicked.words(f.out) if sure else f.ending_text) if f.flown == "hunt" else             # 为什么停，上面写着了
            t("help.kept", map=_names(f.maps[-1:]), seg=f.seg, new=new_words(f.found, True, f.today, _unsure(f))) if f.seg and f.whole else
            t("state.help.kept_found", n=f.found) if f.found else "")
    if f.carry and main.arg == f.carry and main.do != "restart_admin":          # 按下去接着跑哪张图、从第几段，按之前就写清楚
        kept += t("help.carry") if f.seg == f.carry else t("help.carry_from", map=_names((f.maps or (f.before or f.last).regions)[-1:]), seg=f.carry)
    if not waiting:
        kept += _rest(f)
    line = (broke or why or t("case.other.said", why=f.reason) if broke or why or case == "other" and f.reason else
            kicked.words(f.out) if sure and case == "barred" else              # 里头有游戏的原话，是客户端有问题还是号有问题，只有它说得清
            t("case.other.raw", why=f.excuse.rstrip("。")) if case == "other" and f.excuse else
            case == "setting" and to_change(f.ending_text) or t(f"case.pc.{kind}" if kind else f"case.{case}.line"))
    return View("help", "alert", t("alert.help", short=short), t("state.help.title"), line, tone="bad", main=main,
                second=None if waiting or main.do == "quit" else Button(t("help.quit"), "quit", tone="plain"), small=kept, steps=steps, case=case,
                extra=winding.get("extra") or (Button(t("set.server_force"), "force_server", main, "plain") if force else None) or (OWN_FIRST if now and f.desk.helper == "tried" else Button(t("start.see_game"), "see_guide", "game") if f.where == "desk" and not waiting and case in ("lost", "stuck", "mount") else None), others=not (f.live or sure),
                switch=t("help.card_auto") if case == "card" and not f.month else "", notify=t("notify.help", short=told))           # 弹出来的只有停下的那一回，后来样子变了不再弹


def _stopping(f: Facts) -> View:
    return View("stopping", "spin", t("state.stopping.say"), t("state.stopping.title"), t("state.stopping.line"),
                main=Button(t("start.stopping"), "", tone="stop", on=False))


def _never_back(f: Facts) -> View:
    """游戏还在加载他就切走了，满 5 分钟没回来：这一趟没开始。他人不在，所以弹一次，也一直摆着。"""
    say, line = t("state.left.load_say"), t("state.left.load_line")
    return View("stopped", "ring", say, say, line, main=_go_on(f) or (_hunt_again(t("state.hunt.again")) if f.flown == "hunt" else _again(f)),
                second=_go(f), small=_rest(f), notify=f"{say}：{line}")


def _stopped(f: Facts) -> View:
    """先说是谁停的。自己点停的不算出事，还没起飞就取消的也一样。"""
    if f.ending == "left" and f.ending_text:
        return _never_back(f)
    if f.flown == "hunt" and f.hunt:
        return _hunted(f)
    taken = f.ending == "taken"
    who, new = t("state.stopped.line_taken") if taken else t("state.stopped.by_you"), new_words(f.found, True, f.today, max(_unsure(f), len(f.unclear)))
    if f.ending == "left":                                     # 他切出去满 3 分钟，看门狗停的
        line = t("state.left.line")
    elif f.flown == "goto":
        line = who
    elif f.fetching and f.told:
        line = who + _egg_told(f)
    elif f.leftover:
        line = who + _left(f)
    elif f.back == 2 and f.unclear and f.flown != "look":
        line = who + t("state.unclear.line", min=f.minutes, new=new)
    elif f.seg and f.whole:
        line = who + t("state.stopped.line", map=_names(f.maps[-1:]), seg=f.seg, min=f.minutes, new=new)
    elif f.maps:
        line = who + ("" if f.whole or f.flown == "look" else t("state.flown.line", route=_flown(f))) + t("state.stopped.line_free", min=f.minutes, new=new)
    else:
        line = who + t("state.stopped.line_early") if taken else ""
    say = t("state.left.say" if f.ending == "left" else "state.stopped.say" if f.maps or taken else "state.stopped.early")
    view = View("stopped", "ring", say, say, line, main=Button(t("start.once_more" if f.maps and not f.fetching and not f.daily and f.flown != "goto" else "start.go"), "start_run"),
                small=_rest(f), **_unclear_at(f))              # 从「每天刷新」跑的不写「再跑一趟」：按下去跑的是首页选着的图
    look, on = _look_go(f), _go_on(f)
    if look and f.back == 2:                                   # 路线飞完了，停在回头看那一步：没有第几段可接，只去看这几只
        return replace(view, main=look, second=replace(on or view.main, tone="plain"), small=t("state.unclear.small", min=run_summary.look_minutes(len(f.unclear))) + _rest(f))
    first = replace(look, text=t("state.unclear.first", n=len(f.unclear)), tone="plain") if look else None
    behind = first and any(one.region != f.maps[-1] for one in f.unclear if f.maps)          # 接着跑只从停下的那张图起，前面那张不再回去：上面没看清的得先去看，不然没人去
    if on:
        return replace(view, main=on, second=first if behind else replace(_go_again(f) if _resumable(f) and not _flies_on(f) else Button(t("start.go"), "start_run"), tone="plain"))
    if f.eggs_at or f.flown == "goto":
        return replace(view, main=_eggs_again(f, t("state.egg.again")) if f.eggs_at else _there_again(), second=replace(_go_again(f) if _resumable(f) else view.main, tone="plain"))
    if not f.carry:
        return replace(view, second=first) if look and f.maps else view
    return replace(view, main=Button(t("state.stopped.main", seg=f.carry), "resume_run", f.carry), small=t("state.unclear.small_behind" if behind else "state.unclear.small_route") if look else view.small,
                   second=first if behind else Button(t("state.resume.second"), "start_run", tone="plain"))


def _done(f: Facts) -> View:
    if f.flown == "goto":                                      # 到没到、停在哪、为什么没到，任务自己写得最清楚
        there = f.told.startswith(run_index.SUMMARY[0])
        say = t("state.goto.there" if there else "state.goto.short")
        line = (f"{f.reason}。" if f.reason else "") + (f.told.partition("：")[2] if f.told.startswith(run_index.SUMMARY) else f.told)
        fine, run = Button(t("alert.ok"), "quit"), _go_again(f) if _resumable(f) else Button(t("start.go"), "start_run")          # 从头跑起来的话，没跑完的那趟就接不回去了
        return View("done", "check" if there else "ring", say, say, line, main=fine if there else _there_again(),
                    second=replace(run if there else fine, tone="plain"), notify=f"{say}：{line}")
    if f.flown == "hunt":
        return _hunted(f)
    if f.fetching:
        what = "egg" if f.picking else "chest"
        say, go = t(f"state.{what}.done" if f.told.startswith(SUMMARY) else f"state.{what}.none"), _go_again(f) if _resumable(f) else Button(t("start.go"), "start_run")
        line = _egg_told(f) + (t("state.egg.done_found", n=f.found) if f.found else "")
        return View("done", "check", say, say, line, main=Button(t("state.done.main", found=f.found), "see_found") if f.found else go,
                    second=replace(go, tone="plain") if f.found else None, notify=f.told.rstrip("。") or say)
    if f.flown == "auto" and not (f.found or f.maps or _unsure(f)):          # 「让软件规划」：一段都没有要飞的，不是出了岔子
        say = t("state.done.seen")
        return View("done", "check", say, say, t("state.done.seen_line"), main=Button(t("alert.ok"), "quit"), notify=say)
    say = t("state.done.say", found=f.found) if f.found else t("state.done.maybe", n=_unsure(f)) if _unsure(f) else t("start.done_same" if f.today else "start.done_none")
    if not f.whole:
        line = t("state.flown.line", route=_flown(f)) * (f.flown != "look") + t("state.done.line_free", min=f.minutes)
    elif f.reached and f.maps:
        some, tried = f.reached
        line = (t("state.done.line", map=_names(f.maps), min=f.minutes, total=tried) if some == tried
                else t("state.done.line_part", map=_names(f.maps), min=f.minutes, k=some, rest=tried - some))
    else:
        line = t("state.done.line_free", min=f.minutes)
    if f.missed is not None:
        line += t("state.done.missed", n=f.missed) if f.missed else t("start.no_miss") + "。"
    line += _also(f)
    for key, ways in (("caught", ("caught",)), ("yours", ("spared", "left", "unsure"))):
        line += t(f"state.done.{key}", n=n) if (n := sum(one.how in ways for one in f.catches)) else ""
    if other := _other(f):
        seg = next((one.seg for region, one, _total in f.flights if region == other), 1)
        line += t("state.done.left_at", map=MAPS[other], seg=seg) if seg > 1 else t("state.done.left_out", map=MAPS[other])
    view = View("done", "check", say, say, line, notify=t("notify.done", map=_names(f.maps), new=new_words(f.found, today=f.today, unsure=_unsure(f))) if f.maps else say)
    return _next(f, view)


def _other(f: Facts) -> str:
    """跑完了一张，另一张今天还没跑过：是哪一张。第一次用，软件先替他选成了只跑一张，不说的话他当两张都跑了。"""
    if not f.whole or f.daily or len(f.maps) != 1:
        return ""
    return next((region for region in FULL_ORDER if region not in f.maps and region not in f.done_today), "")


def _next(f: Facts, view: View) -> View:
    """跑完了，下一步做什么。"""
    again = (_go_again(f) if f.flown == "look" and _resumable(f) else                          # 先去看完那几只的，停着的那一趟还等着接
             Button(t("start.go" if f.daily else "start.once_more"), "start_run"))              # 从「每天刷新」跑的，按下去跑的是首页选着的图
    plain = replace(again, tone="plain")
    side = Button(t("state.done.other", map=MAPS[other]), "pick_map", MAPS[other], "plain") if (other := _other(f)) else plain         # 同一张再跑多半还是一样，另一张还没跑过
    if f.found:                                                # 选了让软件去抓的，不教他自己去
        teach = f.teach and f.on_found != "catch"
        return replace(view, main=Button(t("state.done.main", found=f.found), "see_found"), second=side,
                       then=tuple(t(f"state.done.catch_{n}") for n in "123") if teach else (),
                       small=(t("state.done.maybe_too", n=_unsure(f)) if _unsure(f) else "") + ("" if teach else t("state.done.renew")))
    if _unsure(f):                                             # 只看到过方向，没飞到跟前：别说没遇到，也别劝他换一张图跑
        return replace(view, main=Button(t("alert.see"), "see_likely", f.maps), second=replace(look, tone="plain") if (look := _look_go(f)) else side, small=t("state.done.maybe_note"))
    if f.today:
        return replace(view, main=Button(t("state.done.same_go", n=f.today), "see_today"), second=side, small=t("state.done.same", n=f.today))
    if not f.whole or f.daily:
        return replace(view, main=again)
    maps, small = CHOICES.get(f.choice, ()) if f.route == "default" else (), t("state.done.none_short" if f.none_told else "state.done.none")
    part = t("state.done.none_part") if f.missed or f.reached and f.reached[0] != f.reached[1] else ""
    if not maps or not set(maps) <= f.done_today:
        spare = set(FULL_ORDER) - set(maps) - set(f.maps) - f.done_today          # 没有另一张可换的，不劝他换
        return replace(view, main=again, small=part + (small if spare else t("state.done.none_here")))
    if set(FULL_ORDER) <= f.done_today:
        return replace(view, main=plain, small=part + t("state.done.all"))
    other = next(name for name in FULL_ORDER if name not in f.done_today)
    return replace(view, main=Button(t("state.done.other", map=MAPS[other]), "pick_map", MAPS[other]), second=plain, small=part + small)


def _chore(f: Facts) -> View:
    say, said = t("state.chore.say", what=f.chore.title), f.chore.said.rstrip("。")
    said = "" if said == say else said                         # 有的作业第一步说的就是自己的名字，不说两遍
    return View("chore", "spin", f"{say}：{said}" if said else say, say, f"{said}。" if said else t("state.chore.start"), main=_stop(f),
                small=t("state.run.small"))


def _chored(f: Facts) -> View:
    """作业做完了。没做成也不算出事：是人交代的，照它说的写清楚就行。"""
    chore = replace(f.chore, text=_everyday(f.chore.text))
    title = t("state.chore.stopped" if chore.halt and not chore.ok else "state.chore.done" if chore.ok else "state.chore.failed", what=chore.title)
    view = View("chored", "check" if chore.ok else "ring", title if chore.halt and not chore.ok else chore.text.rstrip("。") or title, title, chore.text,
                main=Button(t("start.go"), "start_run"), second=Button(t("alert.ok"), "quit", tone="plain"))
    if not (case := _thrown_out(f)):
        return view
    say = t(f"case.{case}.short")                              # 做到一半号被退出来了。作业是在后台做的，他多半没在看：电脑右下角也说一声
    return replace(view, dot="alert", say=say, tone="bad", notify=chore.text if case == f.out.case else f"{say}。{chore.text}")       # 是同一种的，那句话开头就是它


CROSS = "右上角的 ×"                    # 他听过缘故、又点了开始，那个框还在：请他自己去关掉的那两句里都有（kicked.STILL、game_launcher.STILL_THERE）


def _thrown_out(f: Facts) -> str:
    """刚停下的作业是不是因为号被退出来：是的话返回说的是哪一种，不是是空的。请他自己去关掉那个框的，归在 popup；别的事也归在那一种，要看那句话。"""
    if f.out is None or f.chore is None or f.chore.ok is not False:
        return ""
    return f.out.case if classify(f.chore.text) == f.out.case else "popup" if CROSS in f.chore.text else ""


def blind(f: Facts) -> str:
    """帮他盯着的时候看不到游戏、认不出在哪，说的那一句。看得到是空的。"""
    return {"blind": t("state.watch.blind") if f.link == "on" else t("state.watch.no_game"), "lost": t("map.no_place")}.get(f.watch.why, "")


def _watch(f: Facts) -> View:
    trouble = blind(f)
    return View("watch", "eye", trouble.rstrip("。") or t("state.watch.say"), t("state.watch.title"), trouble or t("state.watch.line"),
                main=Button(t("state.watch.main"), "watch_off"), second=Button(t("state.watch.second"), "start_run", tone="plain"),
                small=t("state.watch.small"))


def _ai(f: Facts) -> View:
    return View("ai", "link", t("state.ai.say", doing=f.ai), t("state.ai.title"), t("state.ai.line", doing=f.ai), main=_stop(f),
                small=t("state.ai.small"))


def _who(owner: str) -> str:
    return t("state.remote.who_mcp") if owner.startswith("mcp:") else owner           # 冒号后面是一长串编号，人看不懂


def _remote(f: Facts) -> View:
    """不能还留着「准备好了，可以开始」：它正占着鼠标键盘，这时候点什么都开始不了。"""
    return View("remote", "link", t("state.remote.say", who=_who(f.owner)), t("alert.remote"), t("alert.remote_home", who=_who(f.owner)), main=_stop(f),
                small=t("alert.remote_after"))


# 同时符合几种时，取最前面的
ORDER = (
    ("remote", lambda f: bool(f.owner), _remote),
    ("away", _away_now, _away),
    ("help", lambda f: bool(f.live) and not _apart(f) or f.ending.startswith("help:"), _help),
    ("asked", lambda f: bool(f.hunt and f.hunt.ask), _asked),
    ("closing", lambda f: bool(f.hunt and f.hunt.closing), _closing),
    ("stopping", lambda f: f.phase == "stopping" or f.chore is not None and f.chore.halt and f.chore.ok is None, _stopping),
    ("count", lambda f: f.phase == "count", _count),
    ("waits", lambda f: bool(f.asks) and f.phase in ("boot", "run"), _waits),
    ("boot", lambda f: f.phase == "boot", _boot),
    ("pause", lambda f: f.phase == "pause", _pause),
    ("chore", lambda f: f.chore is not None and f.chore.ok is None, _chore),
    ("ai", lambda f: bool(f.ai), _ai),
    ("measure", lambda f: f.phase == "run" and f.testing, _measure),
    ("self", lambda f: f.phase == "run" and bool(f.doing), _run),
    ("run", lambda f: f.phase == "run", _run),
    ("chored", lambda f: f.chore is not None, _chored),
    ("found_stop", lambda f: f.ending == "found", _found_stop),
    ("watch", lambda f: f.watch.on, _watch),
    ("stopped", lambda f: f.ending in ("stopped", "taken", "left"), _stopped),
    ("unopened", lambda f: f.ending == "unopened", _open_late),
    ("done", lambda f: f.ending == "done", _done),
    ("first", lambda f: not f.ran_before and not f.setup >= {"where", "game", "risk"}, _first),
    ("need", lambda f: bool(_missing(f)), _need),
    ("resume", _resumable, _resume),
    ("ready", lambda f: True, _ready),
)


def _pick(f: Facts) -> View:
    view = next(make for _name, fits, make in ORDER if fits(f))(f)
    if f.out is None or view.id not in ("resume", "ready"):
        return view
    short, why = _why(f.out)                                   # 平常写「可以开始了」的地方。大按钮照旧：他亲手点了，就是可以再进游戏
    return replace(view, dot="alert", say=short, title=short, line=why, tone="bad")


def _why(out, words="") -> tuple:
    """号被退出来了：(标题, 说明)。说明的开头常常就是标题那半句，不说两遍。words：平常那句以外的说法。"""
    short = t(f"case.{out.case}.short")
    why = (words or kicked.words(out)).removeprefix(short).lstrip("，")
    return t("state.upkeep_then") if out.case == kicked.UPKEEP else short, why         # 过了一夜也还挂着，说不准现在还在不在维护


def _out(f: Facts) -> tuple:
    """被顶下线、被查的那一条，挂到他自己再点开始，所以没有「知道了」；正数着秒的，就是点过了。刚停下的那一趟、首页那一块自己写着的，不说两遍：
    叫他先去关掉那个框的，旁边再写一句「再点一次开始」就打架了。"""
    if f.out is None or f.phase == "count" or f.ending == f"help:{f.out.case}" or f.ending == "help:popup" and CROSS in f.ending_text:
        return ()
    view = _pick(f)
    case = _thrown_out(f) if view.id == "chored" else ""
    if not case and view.id not in ("resume", "ready"):
        return Alert("out", *_why(f.out)),
    said = (t("case.popup.short"), view.line) if case == "popup" else _why(f.out, view.line if case else "")       # 那一块上写着的
    return Alert("help", *said, (Button(t("alert.help_go"), "go_help"),)),


def _still(f: Facts) -> tuple:
    """人已经在玩了、换了号，软件却还停着：平平常常说一句，点了「知道了」就收。正数着秒的、正叫他先去关掉那个框的，不用再说。"""
    if not f.still or f.phase == "count" or f.ending == "help:popup" and CROSS in f.ending_text:
        return ()
    return Alert("still", t("alert.still"), t(f"alert.still_{f.still}"), (Button(t("alert.ok"), "ok_still", tone="plain"),)),


def alerts(f: Facts) -> tuple:
    """提醒条，要紧的在前。「说一声」那几种（换了模式、有新版本）由窗口自己加在后面。"""
    made = [*((_stay(f),) if f.leave else ()), *_out(f)]
    if f.live and not _apart(f) or f.ending.startswith("help:"):
        view, ask = _help(f), _spoken(f.ending_text)[1] if not f.live and _desk_now(f) is None else ""
        made.append(Alert("help", view.say, f"请{ask}。" if ask else view.line, (Button(t("alert.help_go"), "go_help"),)))      # 停在哪，上一行已经说了
    elif (view := _pick(f)).id == "waits":
        made.append(Alert("help", view.say, view.line, (replace(view.main, tone="plain"),)))
    if f.hunt and (f.hunt.ask or f.hunt.held):                 # 问的话常常很长，这一条放不下整句，不在这里给选项：没看全就点，点错了收不回来
        view = _asked(f) if f.hunt.ask else _pause(f)
        made.append(Alert("ask", view.say, view.line, (Button(t("state.hunt.ask_go"), "go_help"),)))
    if f.pad:                                                  # 首页只先露两条，排在这里才看得见：上面那几种最多一条，「要你帮忙」首页自己写着
        made.append(Alert("pad", t("alert.pad_move" if f.pad == "move" else "alert.pad"), t("alert.pad_move_line" if f.pad == "move" else "alert.pad_line"),
                          (Button(t("alert.ok"), "ok_pad", tone="plain"),)))
    if f.desk.apart and f.where == "back" and f.phase == "idle" and f.link == "none" and not f.owner:
        made.append(Alert("apart", t("alert.apart"), t("alert.apart_line"), (Button(t("start.where_desk"), "set_where", "desk"),)))
    if f.fresh:
        one = f.fresh[0]
        words = ("alert.found_stop_line" if f.ending == "found" else "alert.found_hunt" if f.hunt and f.hunt.caught and f.phase != "idle" and 0 < f.marked == f.found else
                 "alert.found_kept" if f.flown == "hunt" or f.phase == "idle" else "alert.found_catch" if f.catching else "alert.found_line")          # 早上跑图标的那一只，打奇波的时候还挂着：它没在等人
        line = t(words, place=one.place, time=one.time, n=one.off)
        made.append(Alert("found", t("alert.found_more", n=len(f.fresh)) if len(f.fresh) > 1 else t("alert.found"), line, (Button(t("alert.see"), "see_place", one),
                                                            Button(t("alert.ok"), "ok_found", tuple(found.id for found in f.fresh), "plain"))))
    if f.owner:
        cut = Button(t("alert.remote_cut"), "cut_owner", tone="plain")
        made.append(Alert("owner", t("alert.remote"), t("alert.remote_line", who=_who(f.owner)), (cut,)))
    told = f.hunt.region if f.hunt and f.hunt.tier and not (f.watch.on or f.owner or f.ending.startswith("help:")) else ""      # 刚停下来的那一块自己写着，不用再说一遍
    for region, tier in [row for row in f.left_low if row[0] != told][:1]:          # 两张图都低着的，点掉一张再说另一张
        made.append(Alert("tier", t("alert.tier", map=MAPS[region], tier=tier), t("alert.tier_line"), (Button(t("alert.ok"), "ok_tier", region, "plain"),)))
    made += _still(f)
    if f.phase == "run" and f.doing == "reopen":
        made.append(Alert("reopen", t("alert.reopen"), t("alert.reopen_hunt", k=f.nth) if f.flown == "hunt" else t("alert.reopen_line", k=f.nth, seg=f.seg or 1)))
    if f.phase == "run" and f.doing == "rejoin":
        made.append(Alert("rejoin", t("alert.rejoin"), t("alert.rejoin_line")))
    if f.maybe:
        made.append(Alert("maybe", t("alert.maybe", n=max(1, f.likely)), t("alert.maybe_line", map=MAPS.get(f.maybe.region, "")),
                          (Button(t("alert.see"), "see_likely", tone="plain"),)))
    return tuple(made)


def choices(f: Facts) -> tuple:
    """「跑哪张图」三个大按钮，下面写大约几分钟。选的是别的路线时一个都不亮。"""
    names = {BOTH: "start.map_both", "新芽山谷": "start.map_xysg", "弗利斯城邦": "start.map_fls"}
    part = f.route == "auto" and not no_plan(f)                                   # 「让软件规划」飞的也是选着的图，只是只飞没看过的：几分钟说不准，不写
    return tuple(Choice(value, t(names[value]), "" if part or not minutes else t("start.minutes" if sure else "start.minutes_first", n=minutes),
                        f.route in ("default", "auto") and value == f.choice) for value, minutes, sure in f.spent)


def toast(text: str) -> str:
    """任务自己弹的通知写的是坐标和内部说法，换成一句小提示。发现了、跑完了由状态机统一说，返回空串就是别弹。"""
    text = str(text or "").strip()
    if text.startswith(HUNT_SAYS):             # 流程问的、停的、总结的，那一块上都写着。只有这几句别处没有
        said = text.removeprefix(HUNT_SAYS)
        return said if said.startswith(HUNT_ALONE) else ""
    if not text or text.startswith((catch_skips.SAYS, "发现特殊奇波", run_index.FINISHED, run_index.PARTLY, *SUMMARY)) or text.isascii() or text in ASKS:
        return ""                              # 全是英文的是框架自己的「Stopped」这类。等他动手的几句，首页写着、电脑右下角也弹
    case = classify(text)
    return plain(text) if case == "other" else t(f"case.{case}.short")


def view(f: Facts) -> View:
    """事实进，文字出。同样的事实永远说同样的话。"""
    linked = t({"on": "strip.linked", "linking": "strip.linking"}.get(f.link, "strip.unlinked"))
    made = _pick(f)
    if f.ride and f.phase in ("boot", "run") and not made.recent:
        made = replace(made, recent=t("state.run.ride"))
    if f.hold and made.id == "waits":                          # 正等他登录
        made = replace(made, small=f"{made.small}{t('state.hold.line')}")
    elif f.hold and made.id in ("boot", "self", "run"):        # 不能写「暂停了」：它还在开游戏
        made = replace(made, say=f"{made.say}，{t('state.hold.say')}", small=t("state.hold.line"), second=made.second or Button(t("state.hold.undo"), "resume_run", tone="plain"))
    if steps := _stages(f):
        made = replace(made, stages=steps, unclear=t("state.step.later", n=len(f.unclear)) if f.back == 1 and f.unclear else "")
    if f.leave:
        made = replace(made, stay=_stay(f))
    if f.high and made.numbers and f.phase == "run":           # 那几个数摆着，就一直写着
        made = replace(made, high=t(f"state.high.{f.high}", map=_names((f.high_map,))))
    return replace(made, linked=linked, choices=choices(f), alerts=alerts(f))


# ---- 记住发生过什么 ----
LOST_S, LOST_LONG_S = 5., 30.          # 认不出位置满这么久才说；没在跑时满 30 秒才提小地图
DODGE_S = 8.                           # 被挡住以后这么久内都算正在绕开
HOLD_S = 2.                            # 「正在跑」和「正在绕开」来回变时，一句话至少留这么久
FLASH_S = 10.
MAYBE_S = 20.
AWAY, AWAY_S = "游戏不在前台：", 3.    # 用自己的桌面跑时切走了，任务松开按键干等。看一眼就切回来的不算
LOADING, NEVER_BACK = "还在加载", "你切到别的窗口去了，等了"          # 自己的桌面上等游戏加载时说的那几句里有这几个字；等满了、他一直没切回来的，这样开头（KiboRouteTask._until_title）
SETTLE_S = .4                          # 任务退出后等一拍再判断，最后几句通知可能还在路上
STUCK_STOP_S = 10.                     # 点了停止这么久还没停好，按键可能没松开
STOPPED_S = 30.                        # 「停好了」留多久
BACK_S = 5.                            # 号被退出来以后，又连着这么久认得出位置，才算他自己登回来了。偶尔认错一眼的不算
AWAY_TELL_S = 60.                      # 切出去满这么久弹一次电脑通知，再过 2 分钟就自己停下
RATES = re.compile("量[^。]{0,14}十来秒|十来秒量")        # 要量镜头之前写的那几句（KiboRouteTask._rates_due）。量不成、量好了的说法都不带这几个字
LOOK_BACK_S = 60.                      # 只看最后这么久说过的话，找停下来的原因
JUMP_MIN = 3.                          # 还要几分钟：差得比这多才换数，免得一直跳
HEIGHT_EVERY_S = 5.
HUNT_SAYS = "打群落："                  # 反复打奇波的流程发的通知，都带着这个开头
HUNT_ALONE = "这次不打", "谁上场打：", "打得很慢", "世界等级：", "没人答："         # 其中这样开头的，别处没写，照样弹一条小提示
KEEP_S = 86400.                        # 反复打奇波多半过夜：怎么停的、打了几只留这么久，不跟着凌晨 4 点收掉
BOOT_MAX_S = 480.                      # 标定这类任务不报进度，不能一直写「正在打开游戏」。停着等他登录的、暂停着的不算在里面


@dataclass(frozen=True)
class Raw:
    """某一刻软件和任务的样子，原样抄下来，不下判断。"""
    clock: float                       # 单调时钟，秒
    now: datetime                      # 北京时间
    enabled: bool = False              # 跑图任务
    running: bool = False
    pending: bool = False              # 排着队等游戏打开
    paused: bool = False
    whose: str = ""                    # 停着的，是谁停的：frame 框架见游戏最小化、有一截出了屏幕；him 他按的。别的是空的
    keys_up: bool = False
    status: str = ""                   # info["跑图状态"]
    ride: bool = False                 # KiboRouteTask.ride_put_back
    high: str = ""                     # KiboRouteTask.flies_high
    fell: bool = False                 # KiboRouteTask.plan_fell
    high_map: str = ""                 # KiboRouteTask.flies_over
    prepare: str = ""                  # info["游戏准备"]
    progress: str = ""                 # info["进度"]：「弗利斯城邦 第 1/5 段 · 点 3/51」
    log: str = ""                      # info["Log"]，最近一句日志
    front: bool = True                 # 游戏窗口在最前面。只有用自己的桌面才看
    ours: bool = False                 # 正看着的是 ok-kibo 自己
    looking: bool = False              # 认位置开着
    fit: tuple | None = None           # pc_look.misfit
    portal: bool = False               # 点了传送，还没落地
    out: object = None                 # kicked.held()：游戏把号退出来了，拦着不进去的那一次
    asks: str = ""                     # KiboRouteTask.asks：正停着等用户做什么
    catching: str = ""                 # KiboRouteTask.catching：正在去抓的时候做到哪一步
    glance: bool = False               # KiboRouteTask.glancing：正拐过去看一只没看清的，或者看完正飞回航线
    catches: tuple = ()                # KiboRouteTask.catches：这一趟处理过的。下一趟真开跑了才清空
    who: str = ""                      # 哪个游戏号（account.py），还不认得是空的
    enter: bool = True
    risk: bool = False                 # 下面这些是任务设置
    testing: bool = False              # 开着只做测试、不跑图的开关
    choice: str = ""
    first: int = 1
    route: str = "default"
    low: int | None = None
    fill: float = 0.                   # 飞完以后最长补漏几分钟，0 是不补
    returns: bool = False              # 飞完会回头去看没看清的特殊奇波。补漏关着也去，照录制的高度飞的不去（KiboRouteTask 的 finish）
    tried: tuple = ()                  # RunSummary.looked：专程去看过的 ((标记的编号, 飞到了没有), …)
    month: bool = False
    on_found: str = "go"
    starting: bool = False             # 框架正在开游戏
    game: bool = False                 # 游戏窗口在不在
    back: bool = False                 # 游戏在后台桌面里跑
    can_back: bool = True
    desk: Desk = Desk()
    region: str | None = None
    here: tuple | None = None          # 认出来的位置 (x, y)
    overall: str = ""                  # MapService.progress_text：「弗利斯城邦 第 4/8 段 · …」，两张图连着数
    counts: dict = field(default_factory=dict)        # 第几段 → 到了几个点，两张图连着数
    plan: tuple = ()                   # 每段几个点
    flight: str = ""
    stuck: int = 0                     # 这趟被挡住几次
    events: int = 0
    event: str = ""                    # 最近一件事
    finds: tuple = ()                  # 今天确认了的
    maybes: tuple = ()                 # 像真的、还没看清的（KiboMarks.likely）：((Found, 几秒前), …)
    chore: Chore | None = None
    daily: tuple = ()                  # 最近开始的那一趟是从「每天刷新」开始的：(做哪张图, 勾着的几样…)。下面几样是那一页要的账，照抄给 Facts
    again: tuple = ()                  # 那一趟是「再跑一遍」「再去看看」：要跑的 (图, 从第几段)…（actions.again）
    stock: tuple = ()
    nests: tuple = ()
    far: tuple = ()
    bare: tuple = ()
    server: str = ""
    wrote: tuple = ()
    unpacking: bool = False
    mimic: str = "leave"
    hotkey: str = ""
    hotkey_ok: bool = True
    pause_key: str = ""                # 按得动的暂停键，没有就是空的
    stood: bool = True                 # 说了暂停以后，真的停在那里了没有。打开游戏、重开游戏的时候任务不看暂停
    pauses: int = 0                    # 同一趟中先继续又暂停，不能沿用上一次的三分钟
    later: bool = False                # 按过暂停键，还排着队（actions.holding）
    count: int = 0
    stopped_at: float | None = None    # 最近一次有人点停止的时刻
    owner: str | None = None
    hunt: Hunting | None = None        # 反复打奇波的流程。打完了还留着最后的样子，等下一趟的流程建好才换
    hunt_on: bool = False              # 流程还在走
    busy: str = ""
    pad: str = ""                      # 接没接手柄，pads.Pads 说的：on、blind、move。不在后台跑就不看
    watch: Watching = Watching()
    setup: dict = field(default_factory=dict)         # kibo_ui.json 的 setup
    none_told: bool = False            # kibo_ui.json 的 seen.none_told
    teach: bool = False                # kibo_ui.json 的 newbie：清单开着，「自己去抓一只」还没做到
    seen_day: str = ""                 # kibo_ui.json 的 found_seen
    seen: frozenset = frozenset()


HAN = re.compile("[\u4e00-\u9fff]")
PLACE = re.compile(r"(\S+) 第 (\d+)/(\d+) 段")
EGG = re.compile(r"(\S+) 第 (\d+)/(\d+) 个蛋")
CHEST = re.compile(r"(\S+) 第 (\d+)/(\d+) 处宝箱")
MIMIC_OUT = "宝箱怪跳出来"               # 跑开的那一会儿，跑图状态里写着这几个字
FILLING = run_summary.BACK
NOT_SEEN, BY_HAND = "启动超时", "请手动打开游戏"          # 框架等满两分钟没看到游戏窗口，和从没认到过游戏、不知道去哪开它，分别这样说
NOT_GONE = "没有出发。"                 # 「去一个地方」一步都没走的，这样开头（goto_hands.begin）
NOT_HUNTED = "没打成："                # 反复打奇波的没打成，跑图状态写的是这个开头
ALSO, ALSO_CHESTS, ALSO_BESIDE = re.compile(r"顺便捡到 (\d+) 个蛋"), re.compile(r"顺便开了 (\d+) 个宝箱"), re.compile(r"(\d+) 处宝箱旁边有特殊奇波")
WHY, NO_REASON = re.compile(r"没[跑捡]完（(.+?)）："), ("中途停止了", "出错停下了")          # 总结开头括号里的缘故；这两种等于没说
IN_WORDS = {run_summary.FOUND: "state.why_found", "风险确认已取消": "state.why_risk"}       # 任务自己的说法，照抄看不懂的
NUMBERED = re.compile(r"\d+\. ")
ON_FOOT = "不量离地多高"                # 没骑坐骑的时候，导航这样写（route.Navigator）
HEIGHT = re.compile(r"离地约 (\d+) 米（(按三维地形|估)")
REOPENED = re.compile(r"自动重开游戏，之后从.*（第 (\d+) 次）")


@dataclass
class _Leg:
    """这趟里的一张图。"""
    clock: float
    offset: int                        # 这张图的第 1 段是整趟的第几段，减一
    first: int                         # 从第几段开始的
    seg: int
    total: int
    begun: float = 0.                  # 前面跳过没飞的那几段占多少
    done: float = 0.                   # 飞了多少，0 到 1，前面跳过的也算进去
    whole: bool = False                # 每一段都飞到了头
    last_ok: bool = False              # 现在这段飞到了头
    moved: float = 0.                  # 最近又到了一个点的时刻
    closed: float = 0.                 # 飞完的时刻


@dataclass
class _Trip:
    clock: float
    now: datetime
    raw: Raw                           # 开始那一刻的设置
    known: frozenset                   # 开始之前就确认了的
    began: bool = False                # 任务真的开始过，不只是排着队等游戏打开
    measuring: bool = False            # 只量不跑的那种，已经认出人在哪，开始量了
    stale: str | None = None           # 上一趟留下来的进度
    flew: float | None = None          # 起飞的时刻
    legs: dict = field(default_factory=dict)
    parts: int = 0                     # 要跑的几张图一共几段
    left: tuple = ()                   # 结束以后才有：直到最后都没起飞的 ((哪张图, 从第几段起), …)
    egg: tuple = ()                    # 在捡第几个蛋，一共几个
    chest: tuple = ()                  # 在看第几处宝箱，一共几处
    at: str = ""                       # 做到哪一样，和前面刚做完的那一样，day_plan.ALL 里的
    did: str = ""
    region: str | None = None          # 起飞以后人在哪张图
    filling: float | None = None       # 路线飞完、开始补漏的时刻，直接去捡蛋的也记在这
    picked: float | None = None        # 路线飞完，开始顺便捡蛋的时刻
    heights: list = field(default_factory=list)
    height_at: float = float("-inf")
    blocked: int = 0
    nth: int = 0
    waited: float = float("-inf")      # 最后一次停着等他动手的时刻
    away: bool = False                 # 用自己的桌面，他切出去了，到现在还没切回来
    loading: bool = False              # 见 Facts.loading
    off: float | None = None           # 任务被关掉、还没退出来的时刻
    quit: float | None = None          # 任务退出来的时刻
    # 结束以后才有
    ended: datetime | None = None
    ending: str = ""
    text: str = ""
    found: int = 0
    minutes: int = 0
    numbers: tuple | None = None
    unsure: int = 0
    caught: Found | None = None
    told: str = ""                     # 去捡蛋、反复打奇波的那两种：任务的总结
    hunt: Hunting | None = None        # 反复打奇波的流程最后一眼的样子
    hunt_off: float | None = None      # 流程完了的时刻
    hunt_from: int = 0                 # 流程刚接手的时候已经有几只：断了以后照原单子接着打的，前面那些不是这一趟的
    found_from: int = 0                # 出过的特殊奇波也一样
    marks: frozenset = frozenset()     # 这趟新确认的那几只，标记的编号
    eggs: int = 0
    chests: int = 0
    beside: int = 0
    reason: str = ""
    excuse: str = ""
    catches: tuple = ()                # 去抓过的、留给他的那几只
    stale_catches: tuple | None = None       # 上一趟留下来的，还没清
    tried: tuple = ()                  # Raw.tried，任务收尾以后那边就没了，留着最后一眼
    scan: tuple = ()                   # 起飞时照几米的扫描范围，写成一个的 (run_index.scan_now(),)。跑完再问，可能已经换成下一趟的了

    @property
    def picking(self) -> str:
        """去捡蛋的那种趟，去的是哪张图；别的空着。"""
        return self.raw.choice if self.raw.route == "eggs" else ""

    @property
    def daily(self) -> tuple:
        """从「每天刷新」开始的那种趟，做哪张图、勾着哪几样。别处开始、专门去捡宝箱的，也照那一页的样子接着做。"""
        return self.raw.daily or ((self.raw.choice, day_plan.CHEST) if self.raw.route == "chest" else ())

    @property
    def again(self) -> tuple:
        """「再跑一遍」「再去看看」的趟还剩哪几张：停着的那张从停下的那一段起，后面的从头。别的趟、跑完了的是空的。"""
        rows, leg = self.raw.again, self.leg
        if leg is None:
            return rows
        if self.left:
            return self.left if rows else ()
        if self.mapped or self.past and self.ending in ("stopped", "taken"):
            return ()
        at, names = next(reversed(self.legs)), [region for region, _seg in rows]
        return ((at, leg.seg), *rows[names.index(at) + 1:]) if at in names else rows

    @property
    def through(self) -> bool:
        """每张图、每一段都起飞过。任务真起飞了才报段号：最后一段一个点都没飞就跳过的，段号还停在前一段。"""
        return self.leg is None or not self.left and self.leg.seg == self.leg.total and len(self.legs) >= len(CHOICES.get(self.raw.choice, self.legs))

    @property
    def full(self) -> bool:
        """总结写着每一段都到了终点，一段不少。最后一个点一到，任务马上把数清了，界面半秒看一次，常常看不到它，所以只看点数会漏。"""
        return bool(self.numbers) and self.numbers[0] == self.numbers[1] == self.parts

    @property
    def past(self) -> bool:
        """路线飞过去了，在回头补漏，或者顺便捡蛋。"""
        return self.filling is not None and self.through

    @property
    def mapped(self) -> bool:
        """整张图飞完了，停在顺便捡蛋、捡宝箱的时候。最后一段没飞到头的不算：后台桌面断开、后面全跳过了，也会一路走到捡蛋。"""
        return self.picked is not None and self.through and (self.leg.last_ok or self.full)

    @property
    def leg(self) -> _Leg | None:
        return next(reversed(self.legs.values()), None)

    @property
    def maps(self) -> tuple:
        return tuple(self.legs) or ((self.region,) if self.region else ())


class Tracker:
    """只吃 Raw，不碰框架，时间也只从 Raw 里取，所以测试能把一趟快放。"""

    def __init__(self, index: RunIndex):
        self.index = index
        self.notes = deque(maxlen=20)          # (时刻, 原文)：状态文字每次变化，加上通知
        self.said = deque(maxlen=20)           # 上面那些里头，任务亲口说的（通知），不算状态文字
        self.looked = False                    # 点过「我打开了，看一眼」，还是没看到
        self._away_told = self._gone_told = False
        self.news = []                         # 该弹通知的：刚确认的那只 Found，或者号又被退出来的那一次 kicked.Out
        self.settled = []                      # 刚处理完的那几只（catch_skips.Catch），也拿去弹
        self._handled = None                   # 上一眼的 raw.catches。还没看过是 None：软件打开前就有的不弹
        self.turned = False                    # 刚刚结束了一趟，或者刚开始等人，该看看要不要弹通知
        self.trip = self.over = None           # 正在跑的，刚结束的
        self.low, self._who = {}, ""           # 哪个号 → 哪张图 → 打之前是哪一档：打奇波时换过、还没调回去的。单独记：跑一趟图、换个号、软件关了，等级可都还低着
        self.dismissed = False
        self._heard = {}
        self._skips = ""
        self.old = None                       # 软件打开前就有的发现，不当新的说
        self._ids = frozenset()
        self._flash = self._event_at = self._owner_at = self._doing_at = float("-inf")
        self._events = 0
        self._lost = self._away = None
        self._gave_up = False                  # 重开游戏没成功，状态文字却还写着「正在重开」
        self._failed_at = float("-inf")        # 框架说过游戏没开成的时刻
        self._doing, self._live, self._left, self._recent = "", "", None, ()
        self._asks = ""                        # 上一眼在等他做什么
        self._asked = self._alarm = ""         # 反复打奇波的在问什么、为什么停下来等人；等着的时候角色出了什么事
        self._cache = None, (), ()
        self._chore = self._chore_over = None  # 最近交代的那件作业，和已经翻篇的那件
        self._chore_told = None                # 做完以后看过要不要弹通知的那件
        self._out = self._folded = None        # 游戏把号退出来了、拦着的那一次，和他已经收起来的那一次
        self._known = False                    # 最近看到的那一次。False：还没看过第一眼
        self._untold = False                   # 又有一次，还没弹过通知
        self._outside, self._inside, self.back = False, None, False        # 被退出来以后：人出去过没有；又认得出位置是从几时起；算不算他自己登回来了
        self._nodded = None                    # 「软件还停着」他点过「知道了」的是哪一次
        self._pad = ""                         # 手柄那一条现在说的是哪一句
        self._pad_known = self._pad_quiet = self._pad_moved = False      # 接着手柄这件事他知道了；这一趟动了也不用再说；这一趟动过
        self._leave = "", float("-inf")        # 他点了停止还是暂停、几时点的，正问着
        self._leave_pause = None

    def ask_leave(self, what: str, clock: float, pauses=None) -> None:
        self._leave = what, clock
        self._leave_pause = pauses

    @property
    def leave_at(self) -> float:
        return self._leave[1]

    def stay_on(self) -> None:
        """接着跑，那一句收起来。"""
        self._leave = "", float("-inf")

    def leaving(self, clock: float) -> str:
        """只有单点暂停那句会自己消失。停止计时到点由 UiState 正常结束。"""
        what, at = self._leave
        return what if what == "stop" or clock - at < PAUSE_HINT_S else ""

    def asked_for(self, clock: float) -> float:
        """问了多久了。"""
        return clock - self._leave[1]

    def note(self, clock: float, text: str, failed: bool = False, status: bool = False) -> None:
        """记一句说过的话。通知也从这里进来：坐骑饿了那句状态几毫秒后就被总结盖掉，靠定时看是看不到的。failed：框架说游戏没开成。status：是状态文字，不是说给人听的。"""
        text = str(text or "").strip()
        if text and not status:
            self.said.append((clock, text))
        self._failed_at = clock if failed else self._failed_at
        if not text or self.notes and self.notes[-1][1] == text and clock - self.notes[-1][0] < 1:
            return
        self.notes.append((clock, text))
        self._gave_up = "重开游戏没成功" in text or self._gave_up and "正在重开游戏" not in text
        if self.trip and (match := REOPENED.search(text)):
            self.trip.nth = max(self.trip.nth, int(match[1]))
            self._recent = "", "reopen"
        if self.trip and text.startswith("助手接上了"):          # 跑图状态那一句。「自己接上了，等了几秒」只写进日志，这里听不到
            self._recent = "", "rejoin"

    def dismiss(self) -> None:
        """刚结束的那一趟、那件作业翻篇。"""
        self.dismissed, self._chore_over = True, self._chore

    def fold(self) -> None:
        """他自己点了「今天不跑了」「知道了」：号被退出来的那一屏也收起来。软件自己翻篇的不许叫它，那一屏要等他点。"""
        self._folded = self._out or self._folded

    def ok_still(self) -> None:
        """「软件还停着」那一句，他点过「知道了」。"""
        self._nodded = self._known

    def ok_pad(self) -> None:
        """手柄那一条，他点过「知道了」。只说过「接着」的，等它真的动了还要说一次。"""
        self._pad_known, self._pad_quiet = True, self._pad_quiet or self._pad == "move"

    def working(self, raw) -> bool:
        """有什么正在动后台的游戏：一趟（跑图、捡蛋、打奇波）、AI 操作、交代的作业、别的程序。数着秒还没开始的不算。"""
        return self.trip is not None or bool(raw.busy or raw.owner) or raw.chore is not None and raw.chore.ok is None

    def _pad_says(self, raw, where) -> str:
        """开始以前说接着手柄，断开以前点过一次就不再说；有事在做的时候，看到它动了才说，一趟说一次。
        动过就一直留着：他正在自己的桌面上玩别的，回来才看得到。动没动看不出来的，只能说接着。"""
        working = self.working(raw)
        seen = raw.pad if raw.back and (where or working) else ""
        self._pad_known = self._pad_known and bool(seen)
        self._pad_quiet = self._pad_quiet and working
        self._pad_moved = working and (seen == "move" or self._pad_moved and bool(seen))
        if self._pad_moved:
            self._pad = "" if self._pad_quiet else "move"
        else:
            told = self._pad_known or self._pad_quiet or (seen != "blind" if working else raw.watch.on)        # 只帮他盯着的，手柄就是他拿来玩的
            self._pad = "on" if seen and not told else ""
        return self._pad

    def forget_tier(self, region: str) -> None:
        """这张图的世界等级没调回去那一句，他点过「知道了」。"""
        self.low.get(self._who, {}).pop(region, None)
        if self.over is not None and self.over.hunt is not None and self.over.hunt.region == region:
            self.over.hunt = replace(self.over.hunt, tier="")

    def _keep_low(self, raw, hunt) -> None:
        """流程每一拍都说得出它那张图调回去没有。当场就记，软件半路没了也还在。这一趟没碰、账上还欠着的（owes），上回记的留着。"""
        if hunt.tier:
            self.low.setdefault(raw.who, {})[hunt.region] = hunt.tier
        elif not hunt.owes:
            self.low.get(raw.who, {}).pop(hunt.region, None)

    def pick_case(self, case: str) -> None:
        """用户说「不是这样」，换成他说的那种，哪里都跟着换。记录里那趟不改，照日志好回头改分类。"""
        if self.over is not None and self.over.ending.startswith("help:"):
            logger.info("停下来的原因，软件认的是 %s，用户说是 %s。原文：%s", self.over.ending, case, self.over.text)
            self.over.ending, self.over.text = f"help:{case}", ""

    def update(self, raw: Raw) -> Facts:
        for key in ("status", "prepare"):
            said = getattr(raw, key)
            if said and said != self._heard.get(key):
                self.note(raw.clock, said, status=True)
            self._heard[key] = said
        if raw.log.startswith("本轮跳过："):
            self._skips = raw.log
        if raw.owner:
            self._owner_at = raw.clock
        away = raw.log.startswith(AWAY) and (raw.back or not raw.front and not raw.paused)       # 自己的桌面要连窗口一起看：切回去以后任务不写日志，那一句要过好一会儿才被顶掉
        # 暂停着的不算切走：切回去它不会自己接着跑，看门狗也不数，接着跑才从头数起
        self._away = (raw.clock if self._away is None else self._away) if away else None
        self.looked = self.looked and not raw.game
        if raw.chore is not None and raw.chore.key != self._chore:
            self._chore, self.over = raw.chore.key, None       # 开始做别的了，上一趟的红条撤掉
            self._chore_over = raw.chore.key if self.old is None and raw.chore.ok is not None else None      # 窗口刚建好时早就做完的，不再说一遍
        if raw.who and raw.who != self._who and (rows := self.low.pop("", None)):          # 刚认出是哪个号：先前记的就是它的
            self.low[raw.who] = self.low.get(raw.who, {}) | rows
        self._who = raw.who
        self._finds(raw)
        had = raw.catches if self._handled is None else self._handled
        self.settled += raw.catches[len(had) if raw.catches[:len(had)] == had else 0:]          # 只往后加；对不上的是新的一趟。不照标记认：两只能共用一条标记，两句都要弹
        self._handled = raw.catches
        self._place(raw)
        active = raw.enabled or raw.running or raw.pending
        if active and (self.trip is None or self.trip.quit is not None and raw.pending):
            if self.trip is not None:
                self._finish(raw)
            self._begin(raw)
        trip = self.trip
        if trip is not None:
            self._follow(raw, trip)
            trip.off = None if raw.enabled or raw.pending else trip.off if trip.off is not None else raw.clock
            trip.quit = None if active else trip.quit if trip.quit is not None else raw.clock
            if trip.quit is not None and raw.clock - trip.quit >= SETTLE_S:
                self._finish(raw)
        facts = self._facts(raw)
        return replace(facts, rest=again_words(facts) if facts.again else rest_words(facts, facts.daily[0], facts.daily[1:])) if facts.daily else facts

    # ---- 一趟的头和尾 ----
    def _begin(self, raw):
        self.trip = _Trip(raw.clock, raw.now, raw, self._ids, stale=raw.progress, stale_catches=raw.catches)
        self.over, self.dismissed, self._left, self._recent, self._skips = None, False, None, (), ""
        self._doing, self._doing_at = "", float("-inf")
        self._events, self._chore_over = raw.events, self._chore
        self._pad_quiet = self._pad_moved = self.looked = self._away_told = False
        self.stay_on()

    @staticmethod
    def _unclear(raw, trip) -> tuple:
        """看到方向、还没看清的。跑着的时候，去过的不再算：看清了的已经是星了，没看到、没飞到的这一趟都不会再去；停了以后，没飞到的照样是没看清。
        没跑的那张图上的不算，这一趟不会去看。"""
        if trip.raw.route not in WHOLE_RUNS:
            return ()
        maps = CHOICES.get(trip.raw.choice, ()) if trip.raw.route == "look" else trip.maps
        gone = {id for id, there in trip.tried if there or trip.ended is None}
        return tuple(one for one, _ago in raw.maybes if one.region in maps and one.id not in gone)

    def _follow(self, raw, trip):
        trip.began = trip.began or raw.enabled or raw.running
        trip.tried = raw.tried or trip.tried
        trip.waited = raw.clock if raw.asks or raw.paused and raw.running else trip.waited
        if raw.fell and trip.raw.route == "auto":          # 没排成，飞的是默认路线：说的、记的都照整张图的来。要接着第几段跑，得他自己选回默认路线
            trip.raw = replace(trip.raw, route="default")
        trip.away = not raw.back and not raw.front and (trip.away or self._away is not None)
        trip.loading = not raw.back and trip.flew is None and (LOADING in raw.log or trip.loading and raw.log.startswith(standing.HEAD))         # 最小化十几秒以后，最近一句换成「停在原地等」
        if raw.catches != trip.stale_catches:
            trip.catches, trip.stale_catches = raw.catches, None
        trip.measuring = trip.measuring or trip.raw.testing and raw.enabled and raw.here is not None
        if raw.progress != trip.stale:         # 排队的时候，上一趟的进度还留着没清
            trip.stale = None
            if raw.progress and raw.enabled and trip.flew is None:
                trip.flew = raw.clock
        if raw.hunt_on and raw.enabled and trip.flew is None:
            trip.flew = raw.clock              # 反复打奇波的，流程一建好就算出发了，进度要过几秒才报
        if trip.flew is not None and not trip.scan:
            trip.scan = (run_index.scan_now(),)
        if raw.hunt_on and raw.hunt and trip.hunt is None:
            trip.hunt_from, trip.found_from = raw.hunt.kills, raw.hunt.found
        trip.hunt = raw.hunt if raw.hunt_on or trip.hunt else None               # 流程几十毫秒就收场了，总结是走完那一刻才写的，所以没了也接着看
        if trip.hunt:
            self._keep_low(raw, trip.hunt)
        if trip.hunt and (not raw.hunt_on or trip.hunt.phase == "done") and trip.hunt_off is None:
            trip.hunt_off = raw.clock
        if raw.events != self._events:
            if raw.events > self._events and raw.event in ("stuck", "escape"):
                self._event_at = raw.clock
                if raw.event == "stuck":
                    self._recent = f"{raw.now:%H:%M}", "dodge"
            self._events = raw.events
        trip.blocked = max(trip.blocked, raw.stuck if trip.flew is not None else 0)
        if self._recent and not self._recent[0]:
            self._recent = f"{raw.now:%H:%M}", self._recent[1]
        if (match := HEIGHT.search(raw.flight)) and match[2] == "按三维地形" and raw.clock - trip.height_at >= HEIGHT_EVERY_S:
            trip.heights.append(int(match[1]))                 # 估的可能差很多，不记
            trip.height_at = raw.clock
        if trip.flew is None or not raw.enabled:
            return
        trip.region = raw.region if raw.region in MAPS else trip.region
        if match := (egg := EGG.match(raw.progress)) or CHEST.match(raw.progress):
            nth, kind = (int(match[2]), int(match[3])), day_plan.EGG if egg else day_plan.CHEST
            trip.region, trip.egg, trip.chest = run_index.CODES.get(match[1], trip.region), nth if egg else (), () if egg else nth
            if kind != trip.at:
                trip.did, trip.at = trip.at or (day_plan.RUN if trip.leg else ""), kind
        if raw.progress.startswith(FILLING) or match and trip.leg:                 # 路线飞完了，回头补漏，或者顺便去捡蛋
            if trip.filling is None:
                trip.filling = raw.clock
                if trip.leg:
                    trip.leg.closed = raw.clock
            if match and trip.picked is None:
                trip.picked = raw.clock
            return
        here, overall = PLACE.match(raw.progress), PLACE.match(raw.overall)
        region = run_index.CODES.get(here[1]) if here else None
        if region is None or not overall or overall[1] != here[1]:
            return
        k, total, offset = int(here[2]), int(here[3]), int(overall[2]) - int(here[2])
        sizes, leg = raw.plan[offset:offset + total], trip.legs.get(region)
        if len(sizes) != total or not sum(sizes) or leg and leg.offset != offset:
            return                             # 两个地方的段号差了一拍，正好读在中间，下一拍再看
        if leg is None:
            if old := trip.leg:
                old.closed = raw.clock
                ok, whole = self._reached(old, raw)              # 它的最后一个点，换图以前多半没看到。只往好的改
                old.last_ok, old.whole = old.last_ok or ok, old.whole or whole
            leg = trip.legs[region] = _Leg(raw.clock, offset, k, k, total, sum(sizes[:k - 1]) / sum(sizes))
            self._left = None
        flown = [raw.counts.get(offset + i, 0) for i in range(1, total + 1)]
        done, trip.parts = min(1., leg.begun + sum(flown) / sum(sizes)), len(raw.plan)
        leg.moved = raw.clock if done > leg.done else leg.moved
        leg.seg, leg.done = k, done
        leg.last_ok, leg.whole = self._reached(leg, raw)

    @staticmethod
    def _reached(leg, raw) -> tuple:
        """现在这段飞到了头没有，是不是每一段都飞到了头。中间跳过一两个点，照样算。"""
        full = [raw.counts.get(i, 0) >= .9 * size for i, size in enumerate(raw.plan, 1)]
        return full[leg.offset + leg.seg - 1], all(full[leg.offset:leg.offset + leg.total])

    @staticmethod
    def _left_behind(trip, head) -> None:
        """任务走到了末段，总结里却写着有一张图从第几段起没飞成：停在的是那里，不是最后飞的那一段。它排最后，飞齐了的排前面；别的没飞齐的不留，免得记成飞齐了。"""
        left = run_index.left_behind(head) if trip.raw.route == "default" and trip.legs else {}
        if not left:
            return
        region, seg = next(iter(left.items()))
        total = trip.parts - sum(leg.total for name, leg in trip.legs.items() if name != region)
        leg = trip.legs.get(region) or _Leg(trip.quit, 0, 1, seg, total)
        trip.legs = {name: one for name, one in trip.legs.items() if name not in left} | {region: replace(leg, seg=seg, whole=False, last_ok=False)}
        trip.left = tuple(left.items())

    @staticmethod
    def _never_took_off(trip) -> None:
        """前一张飞到头了、后一张一段都没起飞就停了：算停在后一张的第 1 段。不然会写成「跑完了」，或者叫他从前一张的最后一段接着跑。"""
        leg, left = trip.leg, [region for region in CHOICES.get(trip.raw.choice, ()) if region not in trip.legs]
        if trip.raw.route == "default" and left and leg and leg.last_ok and leg.seg == leg.total and (more := trip.parts - leg.offset - leg.total) > 0:
            leg.closed = leg.moved or trip.quit
            trip.legs[left[0]] = _Leg(trip.quit, leg.offset + leg.total, 1, 1, more)

    def _finish(self, raw):
        trip, self.trip = self.trip, None
        trip.ended = raw.now
        lines = [text for clock, text in reversed(self.notes) if clock >= max(trip.clock, trip.quit - LOOK_BACK_S)]
        head = next((text for text in lines if text.startswith(SUMMARY)), "")
        self._never_took_off(trip)
        self._left_behind(trip, head)
        fetched = trip.raw.route in ("eggs", "chest") and head.startswith((*run_index.EGG_SUMMARY, CHEST_DONE))
        trip.unsure = run_index.unsure(head)
        trip.numbers, trip.told = run_index.head_numbers(head), head if fetched or trip.raw.route == "goto" else ""
        trip.eggs, trip.chests, trip.beside = (int(match[1]) if (match := also.search(head)) else 0 for also in (ALSO, ALSO_CHESTS, ALSO_BESIDE))
        if trip.raw.route == "hunt":           # 流程建起来以前就停了的，缘故是任务说的
            trip.told = trip.hunt and trip.hunt.said or next((text.removeprefix(NOT_HUNTED) for text in lines
                                                              if text.startswith(NOT_HUNTED) or ("群落" in text or "没有开始" in text) and classify(text) == "other"), "")
        reason = match[1] if (match := WHY.match(head)) and match[1] not in NO_REASON else ""
        trip.reason = (t(IN_WORDS[reason]) if reason in IN_WORDS else reason).rstrip("。")          # 有的原话自己带着句号，后面还要接话
        fresh = [one for one in raw.finds if one.id not in trip.known]
        trip.marks = frozenset(one.id for one in fresh)
        trip.found = max(len(fresh), trip.hunt.found - trip.found_from if trip.hunt else 0)
        trip.minutes = max(1, round((trip.quit - trip.flew) / 60)) if trip.flew is not None else 0
        trip.ending, trip.text = self._ending(raw, trip, lines, fresh)
        if trip.ending == "help:other":
            trip.excuse = next((words for clock, text in reversed(self.said) if clock >= max(trip.clock, trip.quit - LOOK_BACK_S) and (words := _plainly(text))), "")
        self.over, self._live = trip, ""
        self.turned = self.turned or not trip.raw.testing          # 只量一次的没有话要弹。量着的时候号被退出来的，_facts 里会说
        self.dismissed = not trip.ending
        if trip.flew is not None:
            self.index.append(self._record(trip))

    def _ending(self, raw, trip, lines, fresh) -> tuple:
        if trip.raw.testing:
            return "", ""                      # 量没量成由「重新校准」那一块说。它没有总结，照跑图那样认会说成出了事
        if raw.stopped_at is not None and raw.stopped_at >= trip.clock:
            return "stopped", ""
        if self._owner_at >= max(trip.clock, trip.quit - 5):
            return "taken", ""
        if not trip.began and not trip.told and self._failed_at < trip.clock and all(classify(text) == "other" for text in lines):
            return "stopped", ""               # 还排着队就没了，又没人说游戏没开成：有人点了取消
        if trip.raw.on_found == "stop" and trip.raw.route != "hunt" and fresh and self._flash >= max(trip.clock, trip.quit - LOOK_BACK_S):
            trip.caught = max(fresh, key=lambda one: one.at)
            return "found", ""
        if trip.flew is None and not raw.risk:
            return "", ""                      # 没打勾任务自己就退了，那是「差一步」，不是出了事
        leg = trip.leg
        last_ok = leg.last_ok if leg else True
        if trip.raw.route == "hunt" and trip.told:       # 它没有跑图那种总结，为什么停，流程自己写得最清楚。只有停下以后任务又说了掉线、要登录这些，才归到「要你帮忙」
            after = [text for clock, text in reversed(self.notes) if trip.hunt and clock >= (trip.hunt_off or trip.quit) - 1 and text != trip.told and not text.startswith(HUNT_SAYS)]
            text = next((text for text in after if classify(text) not in (("other", "stuck", "covered") if trip.away else ("other",))), "")        # 他切走满 3 分钟停的，看门狗那句也算没进展、不在最前面，可谁也没卡住
            from src.kibo.hunt_loop import BROKEN
            if not text and (case := classify(trip.told.partition("。")[0])) in ("mount", "hungry"):       # 坐骑的事：停之前就说了，中间调世界等级要一阵子
                return f"help:{case}", next((said for clock, said in reversed(self.notes) if clock >= trip.clock and classify(said) == case and not said.startswith(HUNT_SAYS) and said != trip.told), trip.told)
            return (f"help:{classify(text)}", text) if text else ("help:other", trip.told) if trip.told.startswith(BROKEN) else ("done", "")
        if trip.told.startswith(CHEST_DONE):
            return "done", ""                  # 看完了一遍。有几处没看清、没开成，写在它那句话里，不是要人帮忙
        word = {"eggs": "蛋", "chest": "宝箱"}.get(trip.raw.route)
        if word and trip.flew is None and not trip.told and (why := next((text for text in lines if word in text and classify(text) == "other"), "")):
            trip.told = why                    # 一个都没去：还不知道哪个蛋巢有蛋，没有这张图的地形。任务说过为什么，照着写，不算出事
            return "done", ""
        if trip.raw.route == "goto" and not trip.told and (why := next((text for text in lines if text.startswith(NOT_GONE)), "")):
            trip.told = why                    # 没说过要去哪、单子写坏了
            return "done", ""
        if self._skips and not last_ok:
            lines = [*lines, self._skips]      # 每一段都跳过的那种，原因只写在「本轮跳过」里
        ended, why = run_index.ending(lines, reached=trip.numbers and trip.numbers[0], last_reached=last_ok)
        if ended == "help" and why == "other" and leg and leg.whole and len(trip.legs) == len(CHOICES.get(trip.raw.choice, trip.legs)):
            return "done", ""                  # 没有总结可看，但每一段都飞到了头
        if ended == "help" and why == "other":       # 缘故有时只写在总结开头：「没跑完（需要手动登录）：…」
            heads = (classify(line.partition("：")[0]) for line in lines if line.startswith(SUMMARY))
            why = next((case for case in heads if case != "other"), why)
        if trip.raw.route == "goto" and trip.told and why == "other":
            return "done", ""                  # 没飞到不算出了事：停在哪、为什么，它那句话里写着
        if ended == "help" and why == "stuck" and trip.away:
            return "left", ""                  # 等他切回来等了 3 分钟，看门狗停的：角色没卡住
        if ended == "help" and why == "covered" and not raw.back and trip.flew is None and (line := next((line for line in lines if line.startswith(NEVER_BACK)), "")):
            return "left", line                # 等加载等满 5 分钟，他一直没切回来：没有谁挡住游戏
        if ended == "help" and why in ("manual", "nogame") and not trip.raw.back and trip.flew is None and (line := next((line for line in lines if NOT_SEEN in line or BY_HAND in line), "")):
            return "unopened", line
        same = [line for line in lines if classify(line) == why] if ended == "help" else []
        text = next((line for line in same if _spoken(line)[1]), same[0] if same else "")          # 总结里也裹着原话，可从里面认不出停在哪、要他做什么
        return (f"help:{why}", text) if ended == "help" else (ended, "")

    def _record(self, trip) -> Run:
        leg, fmt = trip.leg, run_index.TIME
        kind, _, why = trip.ending.partition(":")
        ended, why = {"done": ("done", ""), "help": ("help", why), "stopped": ("stopped", "")}.get(kind, ("stopped", kind))
        if trip.mapped or trip.past and ended == "stopped":
            ended, why = "done", CUT if trip.daily and ended != "done" else ""            # 路线飞完了：顺便捡蛋时怎么停的都一样，补漏时自己停的，没什么可接着跑的
        legs = list(trip.legs.items())
        sure = len(legs) > 1 or not trip.numbers or trip.numbers[0] == trip.numbers[1]           # 总结说有一段没到，就不算飞完了整张
        done = [name for i, (name, one) in enumerate(legs) if sure and one.first == 1 and (one.whole or trip.full) and (i < len(legs) - 1 or ended == "done")]
        finish = lambda one: one.closed or trip.quit
        heights = sorted(trip.heights)
        start = datetime.fromtimestamp(trip.now.timestamp() + trip.flew - trip.clock, BEIJING)
        end = datetime.fromtimestamp(trip.now.timestamp() + trip.quit - trip.clock, BEIJING)
        folder = self.index.folder_since(trip.now)
        return Run(id=folder or f"{start:%Y%m%d_%H%M%S}", day=day_of(start), start=start.strftime(fmt), end=end.strftime(fmt),
                   choice=trip.raw.choice if trip.raw.route == "default" else "", regions=trip.maps,
                   first=legs[0][1].first if legs else 1, seg=leg.seg if leg else None, total=leg.total if leg else None, ended=ended, why=why,
                   found=trip.found, missed=trip.numbers[3] if trip.numbers else None, blocked=trip.blocked, reopened=trip.nth,
                   height=(round(heights[len(heights) // 4]), round(median(heights))) if len(heights) >= 5 else (), frames=bool(folder),
                   minutes={name: round((finish(trip.legs[name]) - trip.legs[name].clock) / 60, 1) for name in done},
                   tail=round(((trip.picked or trip.quit) - finish(leg)) / 60, 1) * bool(trip.raw.fill) if ended == "done" and leg else None,      # 补漏关着，是去看没看清的特殊奇波。捡蛋用的不算补漏，以后估时间照它
                   whole=trip.raw.route == "default", daily=trip.daily, scan=trip.scan[0] if trip.scan else run_index.scan_now(),
                   route=trip.raw.route if trip.raw.route in (*run_index.ASIDE, "auto") else "", kills=max(0, trip.hunt.kills - trip.hunt_from) if trip.hunt else None)

    # ---- 随时在变的 ----
    def _finds(self, raw):
        ids = frozenset(one.id for one in raw.finds)
        if self.old is None:                  # 今天点过「知道了」的有记录，没点的接着提醒；没有今天的记录就都当看过了
            self.old = frozenset() if raw.seen_day == day_of(raw.now) else ids
        elif new := [one for one in raw.finds if one.id not in self._ids and one.id not in self.old]:
            self.news += new
            self._flash = raw.clock
            if self.trip:
                self._recent = f"{raw.now:%H:%M}", "found"
        self._ids = ids

    def _place(self, raw):
        if raw.here is not None or not raw.game:
            self._lost = None
        elif self._lost is None:
            self._lost = raw.clock

    def _lost_for(self, raw) -> float:
        return raw.clock - self._lost if self._lost is not None else 0.

    def _busy_with(self, raw, trip) -> str:
        """软件自己正在处理什么。话不能一闪而过，换之前至少留两秒。"""
        now = next((name for name, yes in (
            ("mimic", MIMIC_OUT in raw.status),
            ("reopen", "正在重开游戏" in raw.status and not self._gave_up),
            ("rejoin", "停在原地等它接上" in raw.status),
            ("rates", RATES.search(raw.log)),
            ("stand", standing.told(raw.flight)),
            ("dodge", self._event_at >= max(trip.clock, raw.clock - DODGE_S)),
            ("portal", raw.portal),
            ("locate", self._lost_for(raw) >= LOST_S),
            ("look", raw.glance or raw.progress.startswith(FILLING) and run_summary.UNCLEAR in raw.progress),
            ("backfill", raw.progress.startswith(FILLING))) if yes), "")
        if now != self._doing and (raw.clock - self._doing_at >= HOLD_S or now in ("reopen", "rejoin")):
            self._doing, self._doing_at = now, raw.clock
        return self._doing

    def _minutes_left(self, raw, trip, later) -> tuple:
        leg = trip.leg
        if leg is None or trip.raw.route == "auto":            # 「让软件规划」只飞剩下的几处，照整张图要多久去算差得远：不说
            return None, False
        minutes, sure = self.index.left(next(reversed(trip.legs)), leg.done, (raw.clock - leg.clock) / 60, begun=leg.begun, later=later,
                                        fill=trip.raw.fill, filling=None if trip.filling is None else (raw.clock - trip.filling) / 60)
        if minutes is None:
            return None, False
        if self._left is None or abs(minutes - self._left) > JUMP_MIN or minutes < 1:
            self._left = minutes
        return (0 if minutes < 1 else max(1, round(self._left))), sure

    def _today(self, raw) -> tuple:
        """每个选项大约几分钟，和今天每张图飞到哪了。索引没变、扫描范围没改、路线没重排就不重算。"""
        key = self.index.version, day_of(raw.now), raw.fill, run_index.scan_now(), sweep_plan.made()
        if key != self._cache[0]:
            total = lambda region: next((run.total for run in self.index.recent(50) if run.whole and not run.route and run.regions[-1:] == (region,) and run.total), 0)
            self._cache = (key, tuple((value, *self.index.typical(maps, fill=raw.fill)) for value, maps in CHOICES.items()),
                           tuple((region, self.index.flown(region, key[1]), total(region)) for region in FULL_ORDER))
        return self._cache[1:]

    def _so_far(self, raw, trip, flights) -> tuple:
        """今天每张图飞到哪了，把正在飞的这一趟也算上：索引要等整趟结束才记，捡蛋、捡宝箱的那一个多小时里会一直写「今天还没跑」。只给界面看，「接着跑」照旧只看索引。"""
        if trip.raw.route != "default" or not trip.legs or day_of(trip.now + timedelta(seconds=trip.flew - trip.clock)) != day_of(raw.now):
            return flights                                     # 4 点以前开始的，那几段已经换了一批
        made = []
        for region, one, total in flights:
            if (leg := trip.legs.get(region)) and not one.done:
                seg = one.seg if total in (0, leg.total) else 1                # 换过版本，分的段不一样，就接不到一起
                if leg.first <= seg or region != next(iter(trip.legs)):          # 后面那张都是从头飞的
                    ended = leg is not trip.leg or trip.past and leg.last_ok
                    one = run_index.Flown(True) if ended else run_index.Flown(False, max(seg, leg.seg))
                    total = leg.total
            made.append((region, one, total))
        return tuple(made)

    def _facts(self, raw) -> Facts:
        spent, flights = self._today(raw)
        last, trip = self.index.last(), self.trip
        before = self.index.last_map() if last is not None and last.route else None
        cuts = [run.daily for run in (last, before) if run is not None and run.daily and run.ended_day == day_of(raw.now) and (run.ended != "done" or run.why == CUT)]
        cut = next((daily for daily in cuts if day_plan.RUN in daily), cuts[0] if cuts else ())         # 三样一起做停下以后又单去捡过蛋的：接的还是三样
        chosen, chore = raw.setup.get("where"), raw.chore
        ran_before = self.index.ran_before
        if self._known is False or raw.out is not None and raw.out is not self._known:         # 又一次。点了开始没进去、又拦回来的，还是原来那一次
            self._outside, self._inside, self.back = self._known is False, None, False
            self._untold, self._known = self._known is not False, raw.out                       # 打开时就拦着的，不用弹
        moved = self._moved_on(raw)
        out = None if moved else raw.out
        if moved == "back":                    # 首页上还摆着那几句的，收掉。换了号的，换的那一下 account_watch 已经收过
            self.dismissed = self.dismissed or self.over is not None and self.over.ending == f"help:{raw.out.case}"
            self._chore_over = chore.key if chore is not None and chore.ok is False and classify(chore.text) == raw.out.case else self._chore_over
        once = raw.setup.get("desk")           # 那几步走完过没有。没记过的，跑过图、或者以前三步都点完了的，当作早就弄好了：老用户不再问
        old = ran_before or bool(raw.setup.get("game") and raw.setup.get("risk"))
        fresh = tuple(sorted((one for one in raw.finds if not one.over and one.id not in self.old and not (raw.seen_day == day_of(raw.now) and one.id in raw.seen)),
                             key=lambda one: one.at, reverse=True))
        where = ("back" if raw.back else "desk") if chosen or ran_before or trip else None
        facts = Facts(
            raw.now, where=where, pad=self._pad_says(raw, where),
            setup=frozenset(step for step in ("where", "game", "risk") if raw.setup.get(step)), ran_before=ran_before, risk=raw.risk,
            hotkey=raw.hotkey, hotkey_ok=raw.hotkey_ok, pause_key=raw.pause_key,
            link="on" if raw.game else "linking" if raw.starting or trip or chore is not None and chore.ok is None else "none",
            located=raw.here is not None, region=raw.region, lost_for=self._lost_for(raw), fit=raw.fit, here=raw.here, count=raw.count,
            today=len(raw.finds), looking=raw.looking, looked=self.looked, key_tried=str(raw.setup.get("key") or ""), none_told=raw.none_told, teach=raw.teach,
            keys_up=raw.keys_up, left_low=tuple((region, tier) for region, tier in self.low.get(raw.who, {}).items() if region in MAPS), fresh=fresh, flash=raw.clock - self._flash < FLASH_S and bool(fresh),
            maybe=next((one for one, ago in raw.maybes if ago <= MAYBE_S), None), likely=len(raw.maybes), can_back=raw.can_back,
            desk=raw.desk, desk_new=raw.back and (once is False or once is None and not old),
            returns=raw.returns, on_found=raw.on_found, choice=raw.choice, route=raw.route, low=raw.low, month=raw.month, enter=raw.enter,
            owner=raw.owner, busy=raw.busy, watch=raw.watch, out=out, still="" if raw.out is self._nodded else moved, last=last, before=before,
            done_today=frozenset(region for region, one, _total in flights if one.done), spent=spent, flights=flights, daily=cut,
            stock=raw.stock, nests=raw.nests, far=raw.far, bare=raw.bare, server=raw.server, wrote=raw.wrote, unpacking=raw.unpacking, mimic=raw.mimic)
        self._out, self._folded = out, self._folded if raw.out is not None else None           # 他又点了开始就不算拦着了；没进去成又拦上的，那一屏重新摆出来
        if trip is not None:
            return self._running(raw, trip, facts)
        if raw.count:
            return replace(facts, phase="count", daily=raw.daily, again=raw.again)
        if chore is not None and (chore.key == self._chore_over or chore.quiet and chore.ok):
            chore = None
        if chore is not None and chore.ok is not None and chore.key != self._chore_told:
            self._chore_told, self.turned = chore.key, True    # 平常的作业做完没有通知可弹，做到一半号被退出来的才有
        facts = self._ended(raw, replace(facts, chore=chore))
        if chore is None or chore.ok is not None:          # 作业还在做的，等它做完再看由谁说
            if self._untold and out is not None and not _thrown_out(facts):
                self.news.append(out)              # 外面的 AI 正操作着、只量一次的时候被退出来：没有哪一趟、哪件作业替它说，首页又可能还摆着别的，得另外弹
            self._untold = False
        if out is None or out == self._folded or _pick(facts).id not in ("resume", "ready"):
            return facts                       # 刚停下一趟、做完一件作业、还差一步没做、正帮他盯着：先说那个，缘故挂在提醒条上
        return self._shut_out(raw, facts)

    def _moved_on(self, raw) -> str:
        """软件还停着，可「在别的设备上登录了，先在那边退出」已经不合适了：other 后来换了号，back 他自己登回来在玩。
        被查、说不清的不算：换没换号、登没登回来，都得照那几句先看看账号。"""
        if raw.here is None:
            self._outside, self._inside = True, None
        elif self._outside and self._inside is None:
            self._inside = raw.clock
        if raw.out is None:                    # 他又点了开始。没进去成的从头看起：闸记的可能还是那一份，进去的路上却又被退了一次
            self.back, self._nodded = False, None
            return ""
        self.back = raw.out.case != kicked.BARRED and (self.back or self._inside is not None and raw.clock - self._inside >= BACK_S)
        return "other" if kicked.another(raw.out, raw.who) else "back" if self.back else ""

    def _shut_out(self, raw, facts) -> Facts:
        """软件停着不自己进游戏：关了再开、过了一天，也还是「要你帮忙」那一屏。大按钮接着被退出来的时候在做的那件事。"""
        run, case = facts.last, raw.out.case
        # 就是这一回停下的那一趟才接着做：以前也被顶过、后来进去过了的不算。再点一次、没进去成的不记，缘故却可能换了
        mine = run if run is not None and run.ended == "help" and run.why in (kicked.KICKED, kicked.BARRED) and _since(run, raw.out) else None
        return replace(facts, ending=f"help:{case}", ending_text=kicked.words(raw.out), kept=True, daily=facts.daily if mine is None or mine.daily else (), flown=mine.route or "default" if mine else "default",
                       picking=MAPS.get(mine.regions[-1], "") if mine and mine.route == "eggs" and mine.regions else "",
                       carry=(facts.before or run).seg if _resumable(facts) else None)

    def _running(self, raw, trip, facts) -> Facts:
        asked = raw.stopped_at is not None and raw.stopped_at >= trip.clock
        since = raw.stopped_at if asked else trip.off
        if since is not None and trip.hunt_off is not None:
            since = max(since, trip.hunt_off)                  # 反复打奇波的收尾本来就要一两分钟：流程走完那一刻起，才算在等它松键
        early = raw.paused and raw.running and raw.whose == "him" and not raw.stood             # 他按了暂停，任务手上那一步不看，还没停住：不能写「暂停了」
        reopening = False
        if asked or trip.off is not None and trip.quit is None and raw.clock - trip.off >= 1:
            phase = "stopping"
        elif trip.flew is None and not trip.measuring and (early or not (raw.paused and raw.running)) and raw.clock - max(trip.clock, trip.waited) < BOOT_MAX_S:
            phase = "boot"
        elif reopening := early and "正在重开游戏" in raw.status and not self._gave_up:
            phase = "run"
        else:
            phase = ("count" if raw.count else "pause") if raw.paused else "run"             # 接着跑之前也先数几秒
        hunt = trip.hunt if raw.hunt_on and raw.enabled else trip.hunt and replace(trip.hunt, ask=(), held="", closing=False)       # 任务关了，等级就不会再调了
        waits = hunt and (hunt.ask[1:2] or hunt.held) or ""
        self.turned, self._asked = self.turned or bool(waits) and waits != self._asked, waits
        if (waits or raw.asks) and not raw.back and self._away is not None:
            self._away = raw.clock                             # 正问着他、停着等他，他本来就在看我们这边：不算切走，答完了才数起
        alarm = hunt.alarm if hunt else ""
        self.turned, self._alarm = self.turned or alarm not in ("", self._alarm), alarm
        live = ("card" if classify(raw.flight) == "card" else "covered" if self._away is not None and raw.clock - self._away >= AWAY_S and (raw.back or phase != "stopping" or hunt and hunt.closing) else "")
        if phase == "stopping" and not (hunt and hunt.closing) and raw.clock - since >= STUCK_STOP_S:
            said = (classify(text) for clock, text in reversed(self.notes) if clock >= trip.clock)
            live = next((case for case in said if case in ("keys", "stuck")), "keys")
        shrunk = standing.WHY["window"]
        stand = shrunk if raw.whose == "frame" else standing.told(raw.flight)                # 任务隔 5 秒才写得出来，不等它
        stand = "" if raw.whose == "him" and stand == shrunk else stand                     # 他先按了暂停，再最小化的：窗口回来它不会自己接着跑
        gone = bool(hunt and hunt.closing) and not raw.back and stand == shrunk
        self.turned, self._gone_told = self.turned or gone and not (self._gone_told or raw.ours), gone
        away = live == "covered" and not raw.back                   # 他自己切出去的不算出事：停了一分钟才弹一次，正看着 ok-kibo 的不弹
        if away and not self._away_told and raw.clock - self._away >= AWAY_TELL_S:
            self._away_told, self.turned = True, self.turned or not raw.ours
        self._away_told = self._away_told and away
        self.turned, self._live = self.turned or not away and live not in ("", self._live), live
        self.turned, self._asks = self.turned or raw.asks not in ("", self._asks), raw.asks
        leg, names = trip.leg, trip.maps
        rest = tuple(name for name in FULL_ORDER if name not in names) if leg and leg.offset + leg.total < len(raw.plan or ()) else ()
        left, sure = (None, False) if trip.egg or trip.chest else self._minutes_left(raw, trip, rest)          # 捡蛋不报还要几分钟，报第几个
        looks = trip.raw.route == "look"
        back, unclear = 0 if not (looks or trip.raw.returns and trip.raw.route in WHOLE_RUNS) else 2 if looks or trip.filling is not None and trip.picked is None else 1, self._unclear(raw, trip)
        if back == 2 and unclear and (least := run_summary.look_minutes(len(unclear))) > (left or 0):          # 补漏那一份时间是照以前的趟估的，没算这一趟还剩几只
            left, sure = least, False
        height = HEIGHT.search(raw.flight)
        step = "locate" if raw.game and (raw.here or "定位" in raw.log) else "world" if raw.game else "window" if "启动" in raw.log else "launcher"
        made = replace(facts, returns=trip.raw.returns, fills=trip.raw.fill > 0, back=back, unclear=unclear, phase=phase, hold=phase == "boot" and (early or raw.later) or reopening, testing=trip.raw.testing, live=live, step=step, asks=raw.asks, stand=stand, loading=trip.loading,
                       catching=raw.catching, catches=trip.catches, going=raw.progress.removeprefix("去").partition("，")[0] if trip.raw.route == "goto" and trip.stale is None else "",
                       doing=self._busy_with(raw, trip) if phase == "run" or hunt and hunt.closing else "rates" if phase == "boot" and RATES.search(raw.log) else "", nth=max(1, trip.nth), flown=trip.raw.route,
                       daily=trip.daily, again=trip.raw.again, flights=self._so_far(raw, trip, facts.flights),
                       chest=trip.chest, at=trip.at or {"default": day_plan.RUN, "eggs": day_plan.EGG, "chest": day_plan.CHEST}.get(trip.raw.route, ""), did=trip.did,
                       maps=(trip.region,) if (trip.egg or trip.chest) and trip.region else names,
                       seg=leg and leg.seg, total=leg and leg.total, pct=leg and int(100 * leg.done + 1e-6), egg=trip.egg, picking=trip.picking,
                       next=rest[0] if rest else None, left=left, left_sure=sure,
                       height=int(height[1]) if height else None, height_from={"按三维地形": "terrain", "估": "guess"}[height[2]] if height else "foot" if ON_FOOT in raw.flight else "",
                       ride=raw.ride, high=raw.high, high_map=raw.high_map,
                       found=max(marked := len(self._ids - trip.known), trip.hunt.found - trip.found_from if trip.hunt else 0), marked=marked,
                       blocked=trip.blocked, recent=self._recent, hunt=hunt,
                       left_low=tuple(row for row in facts.left_low if not hunt or hunt.owes or row[0] != hunt.region))           # 又在这张图打了，打完它自己会调回去；这一趟不碰等级的不会，照旧提醒
        asking = self.leaving(raw.clock)
        if asking == "stop":
            if (phase == "pause" or reopening) and raw.enabled and raw.whose == "him" and self._leave_pause in (None, raw.pauses):
                # 地图暂时没有整趟的计数时，任务报的本图段号仍可用。这一眼不改进度账和续跑起点。
                if not leg and trip.stale is None and (here := PLACE.match(raw.progress)) and here[1] in run_index.CODES:
                    made = replace(made, maps=(run_index.CODES[here[1]],), seg=int(here[2]), total=int(here[3]))
                return replace(made, waiting_for_pause=True) if early else replace(made, leave="stop")
        elif asking and may_ask(made):
            return replace(made, leave=asking)
        self.stay_on()                         # 已经在停了、这时出了别的事：不留着
        return made

    def _ended(self, raw, facts) -> Facts:
        over = self.over
        if over is None or self.dismissed:
            return facts
        if over.ending == "unopened" and raw.game:
            self.dismissed = True              # 看到游戏了，那一屏翻篇
            return facts
        late = (over.ending in ("stopped", "taken", "left") and not over.text and raw.clock - over.quit > STOPPED_S or        # 有原文的是等加载时没切回来的（_never_back）
                (raw.clock - over.quit > KEEP_S if over.raw.route == "hunt" else day_of(over.ended) != day_of(raw.now)))
        unclear = self._unclear(raw, over) if day_of(over.ended) == day_of(raw.now) else ()
        looks = over.raw.route == "look"       # 本来就是去看那几只的：还没起飞就停了，也还是没看完
        if late and not (over.hunt and over.hunt.tier or unclear and (over.maps or looks)):          # 世界等级没调回去的，一直留着等他点「知道了」：人多半没盯着。还有没看清的，这一天里都留着「接着去看」
            return facts
        leg, names = over.leg, over.maps
        # 没飞起来的，今天得有一趟接得上的才给段号：没有的话 resume_run 不收，按钮点了没反应。从第 1 段接着跑的只有借成只跑第二张那一种
        going_on = over.flew is None and (over.raw.first > 1 or over.raw.choice != raw.choice) and _resumable(facts)
        carry = (leg.seg if _worth(facts, leg.seg, names, over.raw.choice) else None) if leg else over.raw.first if going_on else None
        same = over.raw.route == raw.route == "default" and (not names or names[-1] in CHOICES.get(raw.choice, names))
        flown = over.mapped or over.past and over.ending in ("stopped", "taken", "left")       # 补漏时出了事，还得从最后一段接着
        carry = carry if same and not flown else None                # 停下以后换了图、换了路线，段号就对不上了
        return replace(facts, ending=over.ending, ending_text=over.text, flown=over.raw.route, maps=names, seg=leg and leg.seg,
                       total=leg and leg.total, found=over.found, marked=len(self._ids & over.marks), minutes=over.minutes, blocked=over.blocked, reached=over.numbers[:2] if over.numbers else (),
                       unclear=unclear, back=2 if looks or over.past and over.picked is None else 1,
                       missed=over.numbers[3] if over.numbers else None, unsure=over.unsure, carry=carry, caught=over.caught,
                       catches=over.catches, picking=over.picking, leftover=over.raw.choice if over.mapped else "", eggs=over.eggs, chests=over.chests, beside=over.beside, at=over.at, daily=over.daily, again=over.again, reason=over.reason, told=over.told, excuse=over.excuse, none_told=over.raw.none_told,
                       hunt=over.hunt and replace(over.hunt, ask=(), held="", closing=False))


# ---- 从软件里读 ----
RISK, SOURCE, MAP, FIRST = actions.RISK, actions.SOURCE, actions.MAP, actions.FIRST
ON_FOUND, FILL, MONTH = actions.ON_FOUND, "跑完后补飞(分钟)", "自动关掉每日月卡和奖励画面"
FOLLOW, CLEARANCE, HILLS, LIFT = "贴地 30 米（试验）", "贴地离地高度(米)", "贴地时绕开山体", "地形提前爬升"
FOUND = {"go": "记录并继续", "catch": actions.CATCH, "stop": "记录并停止"}        # 「发现后」的三个值
ROUTES = {WHOLE_MAP: "default", "路线文件": "mine", "回放我的录制": "recorded", "自动规划未扫奇波": "auto", actions.EGGS: "eggs",
          actions.GOTO: "goto", actions.HUNT: "hunt", actions.CHESTS: "chest"}        # 其余的都是试验
INPUT_TASKS = {"AIControlTask": "agent.title"}         # 也会动鼠标键盘的任务，和它叫什么
QUIET = ("world",)                                     # 软件打开时自己交代的作业：回到大世界


def can_run_in_back(manager) -> bool:
    """这台电脑能不能另开一块后台桌面。问不出来就当能，点了再说。"""
    methods = getattr(manager, "available_capture_methods", None)
    return not callable(methods) or actions.BACK in methods({"device": "windows"})


def _fit(og, manager):
    """游戏画面的大小对不对（pc_look.misfit）。问不出来就当对，别的照说。"""
    from src.kibo.pc_look import misfit
    try:
        options = og.global_config.get_config("Basic Options")
        return misfit(manager.hwnd_window, og.config["supported_resolution"], options.get("Auto Resize Game Window", True) is True)
    except Exception:
        logger.debug("画面大小问不出来", exc_info=True)
        return None


class _Memory:
    """没有 kibo_ui.json 可用时（旧界面、测试）的替身，只记在内存里。"""

    def __init__(self):
        self.data = {}

    def put(self, **values) -> None:
        self.data.update(values)


class Reader:
    """读软件和任务现在的样子。以后改从总规划的观测层取，只换这一个类。prefs 是 mode.Prefs，用到 data 和 put()。"""

    def __init__(self, window=None, prefs=None):
        self.window, self.prefs = window, _Memory() if prefs is None else prefs
        self._marks = None, (), ()
        self.pads = pads.Pads()
        self._loop, self._hunted, self._odd = None, None, ""       # 反复打奇波的流程，和上次读出来的样子；读不出来的缘故，只记一次

    def __call__(self) -> Raw:
        from ok import og
        from PySide6.QtWidgets import QApplication
        from src.kibo import watch
        from src.kibo.map_service import MapService
        from src.ui.window_fixes import TEST_ONLY
        executor, manager = getattr(og, "executor", None), getattr(og, "device_manager", None)
        controller = getattr(getattr(og, "app", None), "start_controller", None)
        task = executor.get_task_by_class_name("KiboRouteTask") if executor is not None else None
        info, config = getattr(task, "info", None) or {}, getattr(task, "config", None) or {}
        bar = getattr(self.window or getattr(og, "main_window", None), "run_bar", None)
        setup, found, seen, newbie = (value if isinstance(value := self.prefs.data.get(key), dict) else {} for key in ("setup", "found_seen", "seen", "newbie"))
        got = newbie.get("got")
        others = [one for one in list(getattr(executor, "onetime_tasks", ())) if one is not task and one.enabled]
        owner = getattr(executor, "exclusive_owner", None)
        said = lambda key: str(info.get(key) or "")
        catches = getattr(task, "catches", ())
        follow = config.get(FOLLOW) is True
        returns = bool(follow and config.get(HILLS, True) and config.get(LIFT, True))
        paused = getattr(task, "paused", False) or getattr(executor, "paused", False)
        ours = getattr(task, "running", False) and getattr(task, "_child", None) is None and getattr(task, "_frame_paused", None) is not None and getattr(executor, "paused", False)
        back = manager is not None and manager.uses_child_session() is True
        books = getattr(getattr(self.window, "_kibo_shell", None), "day_books", None)          # 「每天刷新」要的几本账，外壳存着，文件没变不重读
        return Raw(
            time.monotonic(), datetime.now(BEIJING), enabled=bool(getattr(task, "enabled", False)), running=bool(getattr(task, "running", False)),
            pending=task is not None and actions.waiting(task), paused=bool(paused), whose="him" if getattr(task, "paused", False) else "frame" if ours else "",
            keys_up=getattr(task, "KEYS_UP_ON_PAUSE", False) is True, status=said("跑图状态"), ride=getattr(task, "ride_put_back", False) is True, fell=getattr(task, "plan_fell", False) is True, high=str(getattr(task, "flies_high", "") or ""), high_map=str(getattr(task, "flies_over", "") or ""), prepare=said("游戏准备"), progress=said("进度"),
            log=said("Log"), portal=getattr(task, "_transfer_pending", False) is True, asks=str(getattr(task, "asks", "") or ""), out=kicked.held(),
            catching=str(getattr(task, "catching", "") or ""), glance=getattr(task, "glancing", False) is True, catches=catches if isinstance(catches, tuple) else (), who=str(account.at().now or ""), risk=config.get(RISK) is True,
            testing=any(config.get(key) is True for key in TEST_ONLY), choice=str(config.get(MAP) or ""), first=max(1, int(config.get(FIRST) or 1)),
            route="look" if config.get(actions.LOOKS) is True else "auto" if config.get(actions.LEFT) is True else ROUTES.get(config.get(SOURCE) or WHOLE_MAP, "trial"),          # 「让软件规划」跑的时候借的是整图
            low=round(config.get(CLEARANCE) or 0) if follow and config.get(LIFT, True) else None, month=config.get(MONTH) is True, enter=config.get(ENTER, True) is True,
            fill=float(config.get(FILL) or 0) if returns else 0., returns=returns, tried=tuple(dict(getattr(getattr(task, "_run_summary", None), "looked", None) or {}).items()),
            on_found=next((key for key, value in FOUND.items() if value == config.get(ON_FOUND) and (key != "catch" or catch_skips.READY)), "go"), starting=getattr(controller, "starting", False) is True,
            game=actions.game_open(manager), front=back or getattr(getattr(manager, "hwnd_window", None), "visible", True) is not False,
            fit=None if back else _fit(og, manager), ours=QApplication.activeWindow() is not None, looking=MapService.running() is not None,
            none_told=seen.get("none_told") is True, teach=newbie.get("list") is True and "mark" not in (got if isinstance(got, list) else ()),
            back=back, pad=self.pads(time.monotonic()) if back else "", can_back=can_run_in_back(manager),
            desk=desk.read(getattr(self.window or getattr(og, "main_window", None), "child_session_tab", None)),
            hotkey=bar.hotkey() if bar is not None else "",
            hotkey_ok=getattr(bar, "_kibo_hotkey_ok", True) is not False, pause_key=hotkeys.usable(bar, hotkeys.PAUSE), stood=self._stood(task), pauses=getattr(task, "_pauses", 0), later=actions.holding(), count=actions.counting(),
            stopped_at=actions.stopped_at(), owner=str(owner) if owner is not None else None,
            chore=self._errand(executor), watch=watch.shared().state(), hunt=self._hunt(getattr(task, "hunt", None)),
            hunt_on=getattr(task, "hunt", None) is not None,
            busy=next((t(INPUT_TASKS[name]) for one in others if (name := type(one).__name__) in INPUT_TASKS), ""),
            setup=dict(setup), seen_day=str(found.get("day") or ""), seen=frozenset(map(str, found.get("ids") or ())),
            daily=actions.daily(), again=actions.again(), **(books() if callable(books) else {}), **self._map())

    @staticmethod
    def _stood(task) -> bool:
        """说了暂停以后，任务是不是真停在那里等了。反复打奇波的、去抓奇波的自己等，别的都等在 KiboRouteTask._wait_front 里。"""
        if (loop := getattr(task, "hunt", None)) is not None:
            return getattr(loop, "waiting", True) is not False
        return getattr(task, "_waits_itself", False) is True or getattr(task, "_fronting", True) is not False

    def _hunt(self, loop) -> Hunting | None:
        """反复打奇波打到哪了。流程走完，任务那边马上就丢开了，这里还拿着它：总结是最后一步才写上去的。
        它在任务线程里走着，万一哪一眼读不全，就用上一眼的，别的状态照常说。"""
        self._loop = loop or self._loop
        if self._loop is not None:
            try:
                self._hunted = hunting.read(self._loop)
            except Exception as error:
                if repr(error) != self._odd:
                    logger.exception("反复打奇波打到哪了，读不出来")
                self._odd = repr(error)
        return self._hunted

    def _errand(self, executor) -> Chore | None:
        """交代给通道的那件作业：看一遍家园、换世界等级这些。"""
        channel = executor.get_task_by_class_name("AIControlTask") if executor is not None else None
        errand = getattr(channel, "errand", None)
        if errand is None:
            return None
        chore, done = Chore(id(errand), errand.title, str(errand.said or ""), errand.halt is True, quiet=errand.name in QUIET), errand.report
        return chore if done is None else replace(chore, ok=bool(done.ok), text=str(done.text))

    def _map(self) -> dict:
        """大地图那条线知道的：人在哪、飞到第几段、今天确认了哪几只。"""
        from src.kibo.map_service import MapService
        service = MapService.instance()
        finds, maybes = self._finds(service)
        got = dict(finds=finds, maybes=maybes)
        if MapService.running() is None:
            return got
        state = service.state()
        with service._lock:
            events = service.route_events
            got |= dict(overall=service.progress_text, counts=dict(service.segment_counts), plan=tuple(service.plan_counts or ()),
                        flight=service.flight_status, stuck=sum(one[0] == "stuck" for one in events), events=len(events),
                        event=events[-1][0] if events else "")
        return got | dict(region=state.region or service.region, here=(state.x, state.y) if state.fix else None)

    def _finds(self, service) -> tuple:
        """今天的标记。没变过就用上次抄的，不每次都整份复制。"""
        from src.kibo.kibo_marks import is_confirmed, is_over
        from src.ui.swept_layer import spot
        store = service.kibo_marks
        store.ensure_day()
        if store.version != self._marks[0]:
            version, sure, maybe = store.version, [], []
            for mark in [*store.marks(), *store.likely()]:         # 只闪过一两眼的不提，几乎都是看错
                one = Found(mark["id"], mark["region"], *spot(mark), datetime.fromtimestamp(mark.get("first") or store.clock(), BEIJING),
                            max(1, round(mark.get("radius") or 0)), is_over(mark))
                (sure if is_confirmed(mark) else maybe).append((one, mark.get("last") or 0))
            self._marks = version, tuple(one for one, _last in sure), tuple(sorted(maybe, key=lambda pair: -pair[1]))
        now = store.clock()
        return self._marks[1], tuple((one, now - last) for one, last in self._marks[2])


def _since(run, out) -> bool:
    """这一趟是不是那一回停下以后才结束的。两边记时的钟不是同一个，跑一夜能差出一两秒，放宽一分钟；没写时刻的当是。"""
    try:
        return datetime.strptime(run.end, run_index.TIME) >= datetime.strptime(out.since, run_index.TIME) - timedelta(minutes=1)
    except ValueError:
        return True


def _rows(saved) -> dict:
    """kibo_ui.json 里的 low_tiers：哪个号 → 哪张图 → 哪一档。写坏了的不要，空了的号不留。另抄一份，存进去的不会跟着变。"""
    made = {who: {region: tier for region, tier in rows.items() if region in MAPS and tier and isinstance(tier, str)}
            for who, rows in (saved.items() if isinstance(saved, dict) else ()) if isinstance(rows, dict)}
    return {who: rows for who, rows in made.items() if rows}


class UiState(QObject):
    """窗口建好以后造一个，叫 start()，挂在 window._kibo_state 上。界面只听 changed，不自己去读任务。"""
    changed = Signal(object)                           # View，变了才发
    notice = Signal(str)                               # 该弹的电脑通知，一句话。同一句 60 秒内只弹一次
    RUN_MS, IDLE_MS = 500, 1000
    SAME_S, PAUSE_S = 60., 1800.
    AGAIN_S = 300., 900., 1800.                        # 停下来问他，这么久没答就再提醒一回：右下角那一条只弹几秒，走开的人看不到

    def __init__(self, window=None, *, prefs=None, index=None, read=None, parent=None):
        """不给 prefs 就用窗口上的那份（window._kibo_mode.prefs）。"""
        super().__init__(parent)
        self.prefs = prefs or getattr(getattr(window, "_kibo_mode", None), "prefs", None) or _Memory()
        self.index = RunIndex() if index is None else index
        self.tracker = Tracker(self.index)
        self.tracker.low = _rows(self.prefs.data.get("low_tiers"))
        self._low = repr(self.tracker.low)
        self.read = Reader(window, self.prefs) if read is None else read
        self.facts = self.view = None
        self._told, self._paused, self._broken = {}, None, ""
        self._waits = "", 0., 0                        # 反复打奇波在等他答的那一句、几时开始等的、又提醒过几回
        self.for_him = lambda: False                   # 挂机单子上选了「停下来等我」、眼前正有一只特殊奇波：暂停多久都不自己停。外壳接上
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)

    def start(self) -> None:
        from ok.core.events import communicate
        communicate.notification.connect(self._on_notification)
        communicate.starting_emulator.connect(self._on_starting)
        actions.restore_map()
        self.old_hands()
        if isinstance(at := self.prefs.data.get("desk_opened"), (int, float)):
            child_apps.opened_at = child_apps.opened_at or at
        Thread(target=self.index.fill, args=(.005,), name="KiboRunIndex", daemon=True).start()       # 第一次要翻两百来趟，别卡着界面
        self.tick()
        self.timer.start(self.IDLE_MS)

    def old_hands(self) -> None:
        """装上这一版以前就跑过图的：「一只都没有很平常」那几句当作看过了。newbie 在，就是装上以后才开始跑的。"""
        seen = old if isinstance(old := self.prefs.data.get("seen"), dict) else {}
        if self.index.ran_before and "newbie" not in self.prefs.data and "none_told" not in seen:
            self.prefs.put(seen={**seen, "none_told": True})

    def stop(self) -> None:
        from ok.core.events import communicate
        self.timer.stop()
        communicate.notification.disconnect(self._on_notification)
        communicate.starting_emulator.disconnect(self._on_starting)

    def tick(self) -> None:
        """看一眼，变了才说。按钮按下去以后也可以马上叫一声，不等下一拍。"""
        try:
            actions.take_back_unused()
            raw = self.read()
            facts = self.tracker.update(raw)
            if (facts.leave == "stop" or facts.waiting_for_pause) and (
                    self.tracker.asked_for(raw.clock) >= STAY_S or not raw.game or not raw.risk or raw.out or not raw.keys_up
                    or "正在重开游戏" in raw.status or "停在原地等它接上" in raw.status):
                # 不是普通暂停半小时无人回来。与点「就停在这里」一样结束，而且只结束这一次。
                actions.press_stop()
                self.tracker.stay_on()
                facts = replace(facts, phase="stopping", leave="", waiting_for_pause=False)
            made = view(facts)
        except Exception as error:                     # 界面少说一句没关系，不能让定时器停下
            if repr(error) != self._broken:
                logger.exception("状态没算出来")
            self._broken = repr(error)
            return
        self._broken = ""
        if facts.pad and facts.pad != (self.facts.pad if self.facts else ""):
            pads.logger.info("%s。%s", t("alert.pad_move" if facts.pad == "move" else "alert.pad"), "正在做事" if self.tracker.working(raw) else "还没开始")
        before, self.facts, self.view = self.view, facts, made
        if (low := repr(self.tracker.low)) != self._low:
            self._low = low
            self.prefs.put(low_tiers=_rows(self.tracker.low))
        if made.id == "done" and t("state.done.none") in made.small and not raw.none_told:
            self.prefs.put(seen={**(old if isinstance(old := self.prefs.data.get("seen"), dict) else {}), "none_told": True})        # 这一屏还写着长的那几句，下一趟起才说短的
        if child_apps.opened_at and child_apps.opened_at != self.prefs.data.get("desk_opened"):
            self.prefs.put(desk_opened=child_apps.opened_at)          # 软件重开也记得：电脑重启过没有，照它比
        if self.tracker.back:
            kicked.came_back(raw.out)
        while self.tracker.news:                       # 号被退出来的那一句，和跑图停下时弹的一字不差，不会弹两遍
            one = self.tracker.news.pop(0)
            self._tell(raw.clock, t("notify.help", short=t(f"case.{one.case}.short")) if isinstance(one, kicked.Out) else t("notify.found", place=one.place))
        while self.tracker.settled:
            self._tell(raw.clock, self.tracker.settled.pop(0).text)
        if self.tracker.turned:
            self.tracker.turned = False
            if words := _pick(replace(facts, owner=None)).notify:
                self._tell(raw.clock, words)
        self._remind(raw.clock, facts)
        self._paused = (self._paused if self._paused is not None else raw.clock) if facts.phase == "pause" else None
        if self._paused is not None and raw.clock - self._paused >= self.PAUSE_S and not self.for_him():
            self._paused = None
            actions.stop_all(**({"why": t("state.hunt.nobody", min=round(self.PAUSE_S / 60))} if facts.flown == "hunt" else {}))          # 说好了「暂停 30 分钟没动静就自己停下」
            actions.nobody_came()
        busy = self.tracker.trip is not None or raw.count or raw.chore is not None and raw.chore.ok is None
        self.timer.setInterval(self.RUN_MS if busy else self.IDLE_MS)
        if made != before:
            self.changed.emit(made)

    def note(self, text: str) -> None:
        """任务和框架说过的话，原文。停下来的原因常常只在这里出现过。"""
        self.tracker.note(time.monotonic(), text)

    def dismiss(self) -> None:
        """用户点过刚结束那一趟的按钮了，那一块翻篇。"""
        self.tracker.dismiss()
        self.tick()

    def looked(self) -> None:
        """点了「我打开了，看一眼」，框架看完了。"""
        self.tracker.looked = True              # 看到了的，下一眼自己就抹掉
        self.tick()

    def ok_still(self) -> None:
        self.tracker.ok_still()
        self.tick()

    def hold(self, what: str) -> bool:
        """只有界面上点的才问。停止先叫原来的暂停，停不下来或再点一次就直接结束。"""
        clock = time.monotonic()
        asking = self.tracker.leaving(clock)
        if asking == what == "pause" and self.tracker.asked_for(clock) < actions.FLICK_S:
            return True
        self.tracker.stay_on()
        if asking or self.facts is None or not may_ask(self.facts):
            return False
        pauses = None
        if what == "stop":
            try:
                actions.pause_run()
            except Exception:
                logger.exception("暂停没成功，直接停止")
                return False
            if not actions.on_hold():
                return False
            pauses = getattr(actions._task(), "_pauses", 0)
        self.tracker.ask_leave(what, clock, pauses)
        self.tick()
        return True

    def resume_held(self) -> str:
        """本人点了接着跑。重新看一眼，过期、已收尾、别处已继续的，都不能靠旧按钮再开。"""
        self.tick()
        f, clock = self.facts, time.monotonic()
        if (f is None or f.leave != "stop" or f.phase != "pause" or not f.risk or f.out or not f.keys_up
                or self.tracker.leaving(clock) != "stop" or self.tracker.asked_for(clock) >= STAY_S or not actions.on_hold()):
            return "changed"
        why = actions.resume_run()
        if not why:
            self.tracker.stay_on()
        return why

    def ok_pad(self) -> None:
        self.tracker.ok_pad()
        self.tick()

    def forget_tier(self, region: str) -> None:
        self.tracker.forget_tier(region)
        self.tick()

    def pick_case(self, case: str) -> None:
        """「不是这样？看看别的原因」，用户点了其中一种。"""
        self.tracker.pick_case(case)
        self.tick()

    def ok_found(self, ids) -> None:
        """「知道了」。记下来，重开软件也不再提醒这几只。"""
        day = day_of(datetime.now(BEIJING))
        have = self.prefs.data.get("found_seen") or {}
        known = set(have.get("ids") or ()) if have.get("day") == day else set(self.tracker.old or ())
        self.prefs.put(found_seen={"day": day, "ids": sorted(known | set(ids))})
        self.tick()

    def while_away(self, since: datetime) -> str:
        """「你不在的时候：跑完了几趟……」。这期间一趟都没结束过就是空的。窗口多久没在前台由窗口自己记。"""
        runs = [run for run in self.index.recent(50) if run.end >= since.astimezone(BEIJING).strftime(run_index.TIME)]
        total = lambda key: sum(getattr(run, key) or 0 for run in runs)
        return t("away.line", n=sum(run.ended == "done" for run in runs), new=new_words(total("found")), k=total("reopened")) if runs else ""

    def _remind(self, clock, facts) -> None:
        asked = facts.hunt.ask[1] if facts.hunt and facts.hunt.ask else ""
        was, since, times = self._waits
        if asked != was:
            self._waits = asked, clock, 0
        elif asked and times < len(self.AGAIN_S) and clock - since >= self.AGAIN_S[times]:
            self._waits = asked, since, times + 1
            self._tell(clock, t("state.hunt.nag", min=round(self.AGAIN_S[times] / 60), say=_asked(facts).say))

    def _tell(self, clock, text) -> None:
        if clock - self._told.get(text, float("-inf")) >= self.SAME_S:
            self._told[text] = clock
            self.notice.emit(text)

    def _on_notification(self, message=None, *_args, **_kwargs) -> None:
        self.note(message)

    def _on_starting(self, _done=False, error=None, *_args, **_kwargs) -> None:
        if error:
            self.tracker.note(time.monotonic(), error, failed=True)
