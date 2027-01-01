"""测过的样子：哪一样、实机测过哪些值、几趟、哪天；玩家那边不一样时怎么办。只有这一份，别处都从这里取。

不看画面、不碰 Qt、不发键鼠，也不导入要看图的模块：首页每一拍都要用。约定见 docs/spec/tested.md。
以后测过新的值，在那一行的 tried 里加一格，提醒自己就没了。
"""
from __future__ import annotations

from collections.abc import Callable
import json
import logging
import math
import os
from pathlib import Path
import re
from threading import RLock
import time
from typing import NamedTuple

from apmap.bsm.fsutil import discard, replace as replace_file
from src.kibo.flight_motion import FIXED, HANG
from src.kibo.servers import CN, JA, MADE, NAMES, TW

logger = logging.getLogger(__name__)
FILE = Path(__file__).resolve().parents[2] / "user_data" / "tested.json"
RUN, EGGS, HUNT, CHEST = JOBS = "跑图", "捡蛋", "打群落", "捡宝箱"
CATCH = "自动星结"                       # 打群落里自己抓特殊奇波。不是单独的一件事，不进 JOBS
CONTROL, KEYPAD, PICTURE, OTHER = TABS = "控制", "按键", "图像", "其他"       # 游戏设置页里要看的四页
ON, OFF = "开启", "关闭"
GAME, SOFT, PC, PLACE = "game", "soft", "pc", "place"          # 游戏里的设置、软件自己的设置、这台电脑、在哪跑
ADAPT, STOP, ASK, WARN, NOTE = "adapt", "stop", "ask", "warn", "note"      # 自己适应、拦下来、先问一句、提醒、只记下来
LIVE, PLAYER, OFFLINE, CODE, GUESS = "实机", "玩家", "离线", "代码", "推的"        # 不一样会跑坏，凭什么说的
UNSURE = "说不准"                        # 最近一趟是哪天查不到
SERVERS = {CN: "国服", **{lang: NAMES[lang] for lang in MADE}}
BACK, DESKTOP = "后台桌面", "自己的桌面"
DESK = False                            # 用自己的桌面跑时，软件会不会也去翻游戏的设置页。2026-12-25 实机四页全读对，打开过；12-26 玩家说翻完以后键盘走不动，要重开游戏，没查清以前关着

LEFT = "只飞今天没看过的"                                       # 同 KiboRouteTask.LEFT_ONLY
FULL, MINE, MY_REPLAY, AUTO = "整图全覆盖", "路线文件", "回放我的录制", "自动规划未扫奇波"      # 「路线来源」的几个值
LENT = "去捡蛋", "反复打一种奇波", "去一个地方"                      # 这几件事的路线是软件自己借好的，不是用户选的
FOLLOW, LIFT, LOW = "贴地 30 米（试验）", "地形提前爬升", "贴地离地高度(米)"
SLOT, STAY, SLOT_AUTO, BATCH = "使用坐骑格", "不切换", "自动", "逐只坐骑标定(调试)"
SCAN, EVERY, SWAPS, AHEAD = "跑图时循环扫描", "切人间隔(秒)", "切人键", "前进键"
RECORDED, ROUGHLY, FEW, NO_GAP, NO_KEY_CHANGED, WHOLE = "照录制的高度飞", "按大约的高度飞", "不够两个", "间隔是 0 秒或更短", "都是默认的键", "一样大"
DODGE = ("启用避障", "画面预判撞墙", "地势提示(试验)", "智能三维落点校验", "智能三维脱困选路", "贴地时绕开山体")
# 只能在旧任务列表里改的数：改了哪个说哪个。「地形提前爬升」归「飞多高」那一行，免得一件事说两遍
TUNING = ("受阻灵敏度", "到点半径(米)", "纠偏间隔(秒)", "中途传送最少省时(秒)", "传送点距航点(米)", "爬升速度(米/秒)", "下降速度(米/秒)", "长按空格时长(秒)", "双击起飞间隔(秒)",
          "按传送点分块跑", "按需点地校准高度", "前进效率受阻判定(试验)", "受阻禁区绕行(试验)", "俯仰漂移看门狗(试验)", "自动传送到起点")


# ---- 一样长什么样 ----

class Span(NamedTuple):
    low: float
    high: float


class Tried(NamedTuple):
    value: object                   # 测过的值；一段范围写 Span(低, 高)
    runs: int | None                # 几趟，数不出来是 None
    last: str                       # 最近一趟，北京日期。查不到写 UNSURE
    jobs: tuple = JOBS              # 哪几件事在这个值下测过。「捡宝箱」两张图各走完过一遍，算在里面是免得每一样都说没测过
    note: str = ""


class Item(NamedTuple):
    id: str                         # 存「知道了」用，定了就不改
    place: str
    keys: tuple                     # 游戏设置页上的名字、软件设置里的键名，或者 pc_look.KEYS 里的几样。要算出来的空着
    name: str                       # 给用户看的名字
    tried: tuple
    act: str                        # 不一样时怎么办
    proof: str                      # act 是 STOP、ASK 的，不许是 GUESS
    why: str                        # 会怎样，一句，末尾不写句号
    fix: str = ""                   # 怎么改，一句。软件能替他改的空着；游戏里的不用写，照 tab 说
    jobs: tuple = JOBS              # 做哪几件事才要紧
    fine: tuple = ()                # 没测过、但说得清没关系的值，不提
    odd: dict = {}                  # 某几个值单独一种办法：{值: (act, proof, why)}，后面还能带一份 put
    put: dict = {}                  # 点「换成测过的」写回去的 {键: 值}
    tab: str = ""                   # 在游戏设置的哪一页
    maybe: bool = False             # 接了手柄才有这一行
    show: Callable = str            # 这个值怎么写给用户看


class Row(NamedTuple):
    """比出来不一样的一样。"""
    id: str
    name: str
    now: str
    tested: str
    act: str
    say: str                        # 会怎样
    fix: str                        # 怎么改
    put: dict                       # 点「换成测过的」写回去的 {键: 值}，空的就是软件改不了


class Verdict(NamedTuple):
    act: str
    proof: str
    why: str
    put: dict = {}


def _size(value):
    return "×".join(map(str, value))


def _m(value):
    return f"{value:g} 米"


def _choice(names, other="{}"):
    return lambda value: names.get(value, other.format(value))


# ---- 清单 ----
# 趟数是从记录和设置的备份里数的，到 2026-12-24。132 是认得出的趟数，不是都跑完了；同一个值下跑完过整趟，这一点是真的。
# 测过：至少有一趟从头到尾没出错。跑图跑完一张图，捡蛋走完一轮，打群落打满 10 分钟。

D30, D25, D24, D23 = "2026-12-30", "2026-12-25", "2026-12-24", "2026-12-23"


def _game(id, tab, name, tried, act, proof, why, **more):
    return Item(id, GAME, (name,), name, tried, act, proof, why, tab=tab, **more)


def _soft(id, key, name, tried, act, proof, why, **more):
    return Item(id, SOFT, key if isinstance(key, tuple) else (key,), name, tried, act, proof, why, **more)


COLOURS = "软件靠颜色认图标和小地图，可能会认错"
UNTRIED = "别的数没有试过"
LOW_AGAIN = {FOLLOW: True, LIFT: True, LOW: 15.}
FOUGHT = dict(jobs=(HUNT,))
ITEMS = (
    # ---- 游戏里的设置。开跑前核对用的 game_settings.RULES 是从这里生成的 ----
    # 选项表里的默认值是「连续跳跃」：从没改过设置的玩家都在这里
    _game("g.mount", CONTROL, "空中骑乘快捷操作", (Tried("长按跳跃", 132, D24),), STOP, PLAYER, "软件是按住空格召唤坐骑的，现在这样召不出来"),
    # 弗利斯真底图取 20 处：小地图转 3 度认对 17 处，转 6 度只剩 1 处，转 10 度以上一处都认不出
    _game("g.minimap", OTHER, "小地图锁定模式", (Tried("锁定方向", 132, D24),), STOP, OFFLINE, "小地图会跟着镜头转，软件认不出你在哪"),
    _game("g.smooth", CONTROL, "柔和镜头", (Tried(0, 132, D24),), WARN, GUESS, "镜头慢半拍才跟上，转向可能不准"),        # 实机调到 4 真跑坏了，改回 STOP、LIVE
    _game("g.hints", CONTROL, "隐藏HUD右侧按键提示", (Tried(OFF, None, UNSURE, note="没接过手柄，设置页上没有这一行"),), STOP, CODE,
          "软件要看右边的按键提示，才知道落没落地、能不能捡", maybe=True),
    _game("g.aim", CONTROL, "镜头灵敏度", (Tried(5, 132, D24),), ADAPT, LIVE, "软件会自己重新量镜头转多快"),
    _game("g.assist", OTHER, "移动方向视角辅助", (Tried(OFF, 132, D24),), WARN, GUESS, "落地以后那几步可能走偏"),
    _game("g.show", OTHER, "野外BOSS登场演出", (Tried(OFF, 132, D24),), WARN, GUESS, "飞近首领可能会放一段演出，把跑图打断"),
    _game("g.duel", OTHER, "奇波对决邀请", (Tried(OFF, 132, D24),), WARN, GUESS, "别的玩家发来邀请，可能会挡住画面"),
    *(_game(f"g.light.{name}", PICTURE, name, (Tried(50, 132, D24),), WARN, GUESS, COLOURS) for name in ("亮度", "饱和度", "对比度")),
    _game("g.aimat", CONTROL, "索敌方式", (Tried("镜头方向优先", 22, D23, (HUNT,)),), WARN, GUESS, "软件是先把镜头转过去再打的，可能会打到旁边那只", **FOUGHT),
    *(_game(f"g.flip.{name}", CONTROL, name, (Tried(OFF, None, UNSURE, note="没接过手柄，设置页上没有这一行"),), WARN, GUESS, "软件转镜头可能会转反", maybe=True)
      for name in ("镜头水平反转", "镜头垂直反转")),
    _game("g.digits", PICTURE, "伤害跳字", (Tried("中", 22, D23, (HUNT,)),), NOTE, GUESS, "", odd={"大": (WARN, GUESS, "数字太大，可能会盖住血条")}, **FOUGHT),
    _game("g.snap.on", OTHER, "星结瞄准模式准心吸附", (Tried(ON, 3, UNSURE, (CATCH,), "主号，自动抓的 3 次"),), WARN, GUESS, "卡可能会投偏", jobs=(CATCH,)),
    _game("g.snap.how", OTHER, "准心吸附强度", (Tried("低", 3, UNSURE, (CATCH,), "主号，自动抓的 3 次"),), WARN, GUESS, "卡可能会投偏", jobs=(CATCH,)),
    _game("g.recenter", CONTROL, "战斗镜头自动回正", (), NOTE, GUESS, ""),        # 游戏默认是开启（选项表默认值 2）。12-24 起的记录都是关着的；12-25 20:42 开着打了一圈，和关着一样快
    _game("g.mode", PICTURE, "显示模式", (Tried("全屏", 132, D24, note="都是在后台桌面里"),), NOTE, LIVE, ""),     # 有事由画面比例、大小那两行说
    _game("g.quality", PICTURE, "画质", tuple(Tried(value, None, UNSURE) for value in ("极致", "平衡", "性能")), NOTE, LIVE, ""),
    _game("g.fps", PICTURE, "帧数", tuple(Tried(value, None, UNSURE) for value in ("60帧", "30帧")), NOTE, LIVE, ""),      # 30 帧、60 帧量到的转速只差 0.14%
    _game("g.sync", PICTURE, "垂直同步", tuple(Tried(value, None, UNSURE) for value in (ON, OFF)), NOTE, LIVE, ""),
    # 这两样看的是 game_settings.KEYS，不从这里生成
    Item("g.keys", GAME, (), "要用的按键", (Tried(NO_KEY_CHANGED, 132, D24),), STOP, CODE, "软件按的不是这个键", tab=KEYPAD),
    Item("g.link", GAME, ("星结奇波",), "星结奇波的键", (Tried("g", 3, UNSURE, (CATCH,), "主号，自动抓的 3 次"),), STOP, CODE, "软件抓的时候按的不是这个键", tab=KEYPAD,
         jobs=(CATCH,), show=lambda key: key.capitalize() if len(key) > 1 else key.upper()),

    # ---- 软件自己的设置。值是 soft() 算出来的 ----
    _soft("s.ride", "骑乘方式", "骑乘方式", (Tried("长按空格", 132, D24),), ADAPT, PLAYER, "软件会改回「长按空格」", put={"骑乘方式": "长按空格"}),
    # 画的线飞过多趟，都是短的，没飞完过一张图。让软件规划：20261230_111656 新芽 8/8，26 分钟，一次没撞
    _soft("s.route", "路线来源", "路线", (Tried(FULL, 132, D24), Tried(AUTO, 1, D30, (RUN,))), WARN, GUESS, "作者没这样从头到尾跑完过一趟", jobs=(RUN,), fine=LENT, put={"路线来源": FULL},
          show=_choice({FULL: "默认路线", MINE: "我画的", MY_REPLAY: "我录的", AUTO: "让软件规划"} | dict.fromkeys(LENT, "软件排好的"), "试验路线")),
    _soft("s.mount", (SLOT,), "用哪只坐骑", (Tried(STAY, 132, D24),), WARN, GUESS, "软件自己换坐骑，没有从头到尾跑完过一趟", put={SLOT: STAY},
          odd={SLOT_AUTO: (WARN, LIVE, "软件自己选坐骑试过 6 趟，都没选成，有 2 趟还换上了别的")},
          show=_choice({STAY: "不换", SLOT_AUTO: "软件自己选"}, "「{}」那一格")),
    # 骑在背上的（龙、鹰、鳐）停稳了升降 5.5 米一秒，吊挂的 8 米（实机标定）：照录制的按那么久，高度对不上
    # 整张图飞完过两趟：20261225_141611 骑龙，新芽 9/9；143914 骑鹰，弗利斯 11/11。慢多少由 slower 说
    _soft("s.kind", (), "坐骑", (Tried(HANG, 132, D24), Tried(FIXED, 2, D25, (RUN,))), WARN, GUESS, "跑整张图跑得完，就是慢；做别的还没骑它试过", fix="有蝴蝶坐骑的，换成它。",
          odd={f"{FIXED}，{RECORDED}": (ASK, LIVE, "这种坐骑升降慢，照录制的按键飞，高度会对不上", LOW_AGAIN)},
          show=_choice({HANG: "吊挂的，比如蝴蝶", FIXED: "骑在背上的", f"{FIXED}，{RECORDED}": f"骑在背上的，{RECORDED}"})),
    _soft("s.height", (FOLLOW, LIFT, LOW), "飞多高", (Tried(15., 91, D24),), WARN, GUESS, UNTRIED, fine=(Span(15., 30.),), put=LOW_AGAIN,
          odd={Span(30., math.inf): (WARN, GUESS, "飞得高，路上的奇波可能看不清"), Span(-math.inf, 15.): (WARN, GUESS, "飞得低，容易擦到树和房子"),
               RECORDED: (WARN, GUESS, "这是以前的飞法，新版里几乎没试过"), ROUGHLY: (WARN, GUESS, "不看地形，山多的地方会飞很高")},
          show=lambda value: value if isinstance(value, str) else f"贴着地面 {_m(value)}"),
    _soft("s.dodge", DODGE, "自动躲开障碍", (Tried("全都开着", 132, D24),), WARN, GUESS, "少躲一样，就容易撞上、卡住", put=dict.fromkeys(DODGE, True)),
    _soft("s.scan", (SCAN, EVERY), "跑图时轮流换角色", (Tried(4., 132, D24),), WARN, GUESS, "路上的奇波可能会漏", put={SCAN: True, EVERY: 4.}, fine=(Span(2., 6.),),
          odd={NO_GAP: (STOP, CODE, "换角色的间隔要大于 0 秒，不然跑不起来"), Span(-math.inf, 2.): (WARN, GUESS, "换得太快，游戏可能不让换")},
          show=lambda value: value if isinstance(value, str) else f"每 {value:g} 秒换一次"),
    _soft("s.keys", (SWAPS,), "换角色的键", (Tried("1、2、3", 132, D24),), NOTE, CODE, "", put={SWAPS: "1,2,3"},
          odd={FEW: (STOP, CODE, "路上要轮流换角色才看得到奇波，至少要两个键")}),
    _soft("s.go", AHEAD, "往前走的键", (Tried("W", 132, D24),), STOP, CODE, "打奇波的时候，软件只会按 W 往前走", jobs=(HUNT,), put={AHEAD: "w"}),
    _soft("s.cruise", "巡航离地高度(米)", "离地大约多高", (Tried(50, 132, D24),), ADAPT, CODE, "软件会换成能用的高度", show=_m),
    _soft("s.first", "从第几段开始", "从第几段开始", (Tried(1, None, UNSURE),), ADAPT, CODE, "超过段数的，软件从头开始"),
    _soft("s.prior", "传送先验重定位", "传送后先核对落点", (Tried(True, 93, D23), Tried(False, 2, UNSURE, note="两趟都是跑整张图")), NOTE, LIVE, ""),        # 开着快
    # 值是 {键: (现在, 默认)}，一个一行。默认就是测过的，取自任务的 default_config，不在这里另抄。单独测过别的值，tried 里加 Tried((键, 值), …)
    _soft("s.tuning", TUNING, "旧任务列表里的数", (Tried("都是默认", 132, D24),), WARN, GUESS, UNTRIED),
    _soft("s.after.fill", "跑完后补飞(分钟)", "跑完回头补漏", (Tried(20, 132, D24, (RUN,)),), WARN, LIVE, "没看清的地方不会回头再看，会漏", jobs=(RUN,),
          fine=(Span(.1, math.inf),), put={"跑完后补飞(分钟)": 20}, show=lambda value: f"最多 {value:g} 分钟" if value else "关着"),
    _soft("s.after.eggs", "跑完顺便捡蛋", "跑完顺便捡蛋", (Tried(False, 132, D24, (RUN, EGGS)),), WARN, LIVE, "跑完接着捡蛋，没有从头到尾跑通过", jobs=(RUN, EGGS),
          put={"跑完顺便捡蛋": False}, show=lambda value: "开着" if value else "关着"),
    _soft("s.check", "开跑前核对游戏设置", "开跑前核对游戏设置", (Tried(True, None, UNSURE, note="12-22 起一直开着"),), WARN, CODE, "游戏里有哪一样不对，没人告诉你",
          put={"开跑前核对游戏设置": True}, show=lambda value: "开着" if value else "关着"),

    # ---- 这台电脑、在哪跑。值是 pc() 从 pc_look.look() 算出来的 ----
    # 21:9、16:10 的战斗和星结画面 44 张，一张都认不出；大地图上点的位置照 16:9 写死
    Item("p.shape", PC, ("frame", "screen"), "画面比例", (Tried("16:9", None, D24, note="每一趟都是，没单独数"),), STOP, OFFLINE, "软件是照 16:9 的画面认的，别的比例认不准"),
    Item("p.size", PC, ("frame", "screen"), "画面大小", (Tried((1920, 1080), 283, D24),), WARN, OFFLINE, "作者没用这么大的画面跑完过", show=_size),
    # 显示缩放没算对时只截到一角，125% 正好少两成
    Item("p.cut", PC, ("frame", "window"), "截到的画面", (Tried(WHOLE, None, UNSURE),), STOP, PLAYER, "软件只看得到游戏画面的一角",
         "把游戏关掉重开。还不行，把 Windows 的显示缩放改成 100%。"),
    Item("p.admin", PC, ("higher",), "管理员身份", (Tried("够", None, D24, note="软件每一趟都是管理员身份，没单独数"),), STOP, LIVE, "游戏是用管理员身份开的，软件不是，动不了它",
         "用管理员身份重开软件。", show=_choice({"不够": "软件没有", "够": "软件有"})),
    Item("p.scale", PC, ("scale",), "显示缩放", (Tried(100, None, D24, note="每一趟都是，没单独数"),), NOTE, LIVE, "", show="{}%".format),     # 125% 实机过一次；真出错由 p.cut 拦
    # 自己的桌面：12-10、12-11 有 9 趟共 58 分钟，12-23 有 8 分钟，都没跑完，不算。跑完一整趟就加一格，首页那张卡的小字也就去掉了
    Item("p.where", PLACE, ("child",), "在哪里跑", (Tried(BACK, 132, D24),), NOTE, LIVE, ""),
    Item("p.server", PLACE, (), "哪个服", (Tried("zh-CN", None, D24, note="每一趟都是，没单独数"),), WARN, LIVE, "作者没在这个服跑过", show=_choice(SERVERS)),
    Item("p.hdr", PC, ("hdr",), "Windows 的自动 HDR", (Tried(False, None, D24, note="每一趟都是，没单独数"),), WARN, GUESS, "颜色会变，软件可能认错",
         "打开 Windows 设置，到「系统、屏幕、HDR」里把自动 HDR 关掉。", show=lambda value: "设置里开着" if value else "关着"),
    Item("p.swap", PC, ("swap",), "鼠标左右键", (Tried(False, None, UNSURE),), WARN, GUESS, "软件点左键，游戏里可能变成右键", "在 Windows 的鼠标设置里换回来。",
         show=lambda value: "对调过" if value else "没对调"),
    Item("p.accel", PC, ("accel",), "提高指针精确度", (Tried(False, None, UNSURE),), NOTE, GUESS, "", show=lambda value: "开着" if value else "关着"),
    Item("p.sleep", PC, (), "电脑会不会自己睡", (Tried("不睡", None, UNSURE),), ADAPT, CODE, "跑的时候软件不让它睡"),
)


# ---- 比 ----

def _hit(want, now) -> bool:
    if isinstance(want, Span):
        return isinstance(now, (int, float)) and want.low <= now <= want.high
    return now == want


def verdict(item, now, jobs) -> Verdict | None:
    """做这几件事，这一样现在是这个值，该怎么办。测过的、没关系的、和这几件事不相干的是 None。"""
    need = set(jobs) & set(item.jobs)
    tried = {job for one in item.tried if _hit(one.value, now) for job in one.jobs}
    if need <= tried or any(_hit(one, now) for one in item.fine):
        return None
    odd = next((found for value, found in item.odd.items() if _hit(value, now)), None)
    return Verdict(*odd[:3], *(odd[3:] or (item.put,))) if odd else Verdict(item.act, item.proof, item.why, item.put)


def ran(id, value, jobs=(RUN,)) -> bool:
    """这一样在这个值下，这几件事是不是都从头到尾跑完过。"""
    item = next(item for item in ITEMS if item.id == id)
    return set(jobs) <= {job for one in item.tried if _hit(one.value, value) for job in one.jobs}


def _tested(item, jobs) -> str:
    return "、".join(dict.fromkeys(item.show(one.value) for one in item.tried if set(jobs) & set(one.jobs) and not isinstance(one.value, Span)))


def compare(seen, jobs) -> tuple[Row, ...]:
    """和测过的不一样的，一样一行，要拦的、要先问的排前面。seen 是 {id: 值}，没看到的不写，也就不说。
    jobs 是要做哪几件事，一定要给：漏写的话，打群落才要紧的几样会算到跑图头上。软件自己会处理的、只记下来的不在里面。"""
    rows = []
    for item in ITEMS:
        if item.id not in seen or not set(jobs) & set(item.jobs):
            continue
        now = seen[item.id]
        if item.id == "s.tuning":
            rows += _tuned(item, now)
        elif (found := verdict(item, now, jobs)) and found.act not in (ADAPT, NOTE):
            say, fix = found.why + "。", item.fix or (f"在游戏的 设置 → {item.tab} 里改。" if item.tab else "")
            if item.id in ("p.size", "p.shape"):
                say, fix = _picture(item, now, seen.get("p.screen"), say)
            rows.append(Row(item.id, item.name, item.show(now), _tested(item, jobs), found.act, say, fix, dict(found.put)))
    return tuple(sorted(rows, key=lambda row: (STOP, ASK, WARN).index(row.act)))


def _tuned(item, changed):
    for key, (now, old) in changed.items():
        if (key, now) not in [one.value for one in item.tried]:
            name, unit = re.fullmatch(r"(.+?)(?:\((.+)\))?", key).groups()
            unit = f" {unit}" if unit and unit != "试验" else ""
            now, was = ((("开" if value else "关") if isinstance(value, bool) else f"{value}{unit}" if isinstance(value, str) else f"{value:g}{unit}") for value in (now, old))
            yield Row(f"{item.id}.{key}", name, now, was, item.act, item.why + "。", "", {key: old})


def wide(w, h) -> bool:
    """是不是 16:9，差 1% 以内都算（1366×768 就不是正好）。"""
    return w > 0 and h > 0 and abs(w / h * 9 / 16 - 1) <= .01


BIGGER, FULLER = "「分辨率」选成 1920×1080", "把「显示模式」选成「全屏」"


def _picture(item, now, screen, say):
    """画面大小、比例那两行：照他的屏幕说。叫他选一个屏幕放不下的，只会来回打转。"""
    where = "在游戏的 设置 → 图像 里，"
    if item.id == "p.shape":
        return say, where + _shape_fix(tuple(map(int, now.split("×"))), screen) + "。"
    w, h = now
    small = "字小，偶尔会读错离地多高。" if h < 1080 else say
    if not screen or h >= screen[1] or screen[1] > 1080:             # 屏幕多大没问到，或者放得下
        fits = not screen or min(screen[0] / 1920, screen[1] / 1080) >= 1
        return small, f"{where}把{BIGGER}。" if fits else ""
    fuller = wide(*screen)                                         # 屏幕自己不是 16:9 的，全屏了比例就不对，又要叫他换回来
    if screen[0] < 1920 or screen[1] < 1080:
        return small, f"{where}{FULLER}，会大一点。" if fuller else ""
    return "屏幕放不下带边框的 1920×1080，软件缩小了。" + small, f"{where}{FULLER}，{BIGGER}。" if fuller else ""


def _shape_fix(frame, screen):
    if screen and not wide(*screen):                                # 屏幕自己就不是 16:9：全屏一定不对，开成窗口才缩得成
        return "把「显示模式」换成不是「全屏」的" if tuple(frame) == tuple(screen) else f"把{BIGGER}"
    return f"{FULLER}，{BIGGER}"


# ---- 现在是什么 ----

def _number(value):
    try:
        return float(value) if math.isfinite(float(value)) else None
    except (TypeError, ValueError):
        return None


def route_of(get) -> str | None:
    """这趟跑哪种路线。选了「路线文件」又没选文件的，任务会当成跑整张图。"""
    source = get("路线来源")
    if get(LEFT) is True:                                       # 「让软件规划」跑的时候借的是整图：记下来的、开跑前核对的都照他选的那一种
        return AUTO
    return FULL if source == MINE and not str(get("路线文件") or "").strip() else source


def soft(get, default, kind="") -> dict:
    """软件自己的设置 → {id: 值}，给 compare 用，也写进每一趟的记录，所以不带路径、令牌。

    get(键) 是用户现在的设置，default(键) 是默认值；kind 是上次骑的哪一类坐骑（Notes.kind），没飞过的不写。"""
    route, seen = route_of(get), {}
    if route is None:                                               # 跑图任务还没准备好
        return seen

    def note(id, key, make=lambda value: value):
        if (value := get(key)) is not None and (value := make(value)) is not None:
            seen[id] = value
    note("s.ride", "骑乘方式")
    seen["s.route"] = route
    # 跑整张图不换坐骑，「让软件规划」走的也是跑整图那一套；回放自己录的、捡蛋捡宝箱、打奇波、去一个地方，「自动」也不换：当「不切换」（KiboRouteTask._prepare_mounts）
    note("s.mount", SLOT, lambda slot: STAY if get(BATCH) is not True and (route in (FULL, AUTO) or slot == SLOT_AUTO and route in (MY_REPLAY, "去捡宝箱", *LENT)) else slot)
    follows = get(FOLLOW) is True and get(LIFT) is not False
    height = _number(get(LOW)) if follows else ROUGHLY if route == MINE else RECORDED
    if height is not None:
        seen["s.height"] = height
    if kind:
        seen["s.kind"] = f"{kind}，{RECORDED}" if kind == FIXED and height == RECORDED else kind
    off = sum(get(key) is False for key in DODGE)
    seen["s.dodge"] = f"关着 {off} 样" if off else "全都开着"
    scans, every = bool(get(SCAN)), _number(get(EVERY))
    if every is not None:
        seen["s.scan"] = "关着" if not scans else every if every > 0 else NO_GAP       # 0 秒的，一开跑就报错（scan.ScanCycler）
    note("s.keys", SWAPS, lambda text: _swaps(text, scans))
    note("s.go", AHEAD, lambda key: str(key).upper())
    note("s.cruise", "巡航离地高度(米)", _number)
    note("s.first", "从第几段开始", _number)
    note("s.prior", "传送先验重定位")
    unused = {"自动传送到起点"} if route in (FULL, AUTO, MY_REPLAY, *LENT) else ()             # 这几种路线总会先传送
    seen["s.tuning"] = {key: (now, old) for key in TUNING if key not in unused and None not in (now := get(key), old := default(key)) and now != old}
    note("s.after.fill", "跑完后补飞(分钟)", _number)
    note("s.after.eggs", "跑完顺便捡蛋")
    note("s.check", "开跑前核对游戏设置")
    return seen


def _swaps(text, scans):
    """换角色的几个键。要轮流换、又不够两个的（重复的不算），一开跑就报错（scan.ScanCycler）。"""
    keys = list(dict.fromkeys(key.strip().upper() for key in str(text).split(",") if key.strip()))
    return FEW if scans and len(keys) < 2 else "、".join(keys)


def pc(look, server="") -> dict:
    """这台电脑（pc_look.look 问来的）和在哪个服 → {id: 值}。server 是认出来的服，不知道的空着，也就不说。
    p.screen 不是清单里的一样：画面大小、比例那两行怎么改，要照屏幕多大说。"""
    seen, desk = {}, look.get("child") is False
    if "child" in look:
        seen["p.where"] = DESKTOP if desk else BACK
    frame, window, screen = (look.get(key) for key in ("frame", "window", "screen"))
    if frame:
        if window:
            cut = all(have <= .9 * whole for have, whole in zip(frame, window))        # 差几个像素的是标题栏、边框
            seen["p.cut"] = f"{_size(frame)}，游戏是 {_size(window)}" if cut else WHOLE
        if seen.get("p.cut", WHOLE) == WHOLE:                       # 只有一角的时候，比例、大小都说明不了什么
            seen["p.shape"] = "16:9" if wide(*frame) else _size(frame)
            if wide(*frame):
                seen["p.size"] = tuple(frame)
    if screen:
        seen["p.screen"] = tuple(screen)
    if desk:                                                       # 后台桌面里有自己的助手，画面也不是照这块屏幕显示的
        if "higher" in look:
            seen["p.admin"] = "不够" if look["higher"] else "够"
        if "hdr" in look:
            seen["p.hdr"] = look["hdr"]
    seen |= {f"p.{key}": look[key] for key in ("scale", "swap", "accel") if key in look}
    return seen | ({"p.server": server} if server else {})


# ---- 骑得慢的，多花几分钟 ----

BUTTERFLY = 10.24                       # 蝴蝶加速到头以后的平飞速度（米/秒）
SLOW = .1                               # 比它慢这么多才说。龙 9.33 慢不到一成，不说
# 一张图里有多少秒的快慢跟着坐骑走。照真跑完的几趟配的：弗利斯骑蝴蝶 26.3、29.0 分钟，蝙蝠（8.04）32.8，鹰（7.57）31.4；新芽骑蝴蝶 19.6、20.8 分钟，龙 21.3
FLY_S = {"xysg": ("新芽山谷", 520.), "fls": ("弗利斯城邦", 870.)}


def later(speed, region) -> float:
    """平飞每秒 speed 米的，跑这张图比蝴蝶大约多几分钟。"""
    return FLY_S[region][1] * (BUTTERFLY / speed - 1) / 60


def slower(speed, regions) -> str:
    """上次骑的那只比蝴蝶慢得多的，说一句。没飞过（0）、差不多快的是空的。regions：从头跑的那几张图，各说大约多几分钟；一张都没有的只说慢多少。"""
    if not speed or 1 - speed / BUTTERFLY < SLOW:
        return ""
    tenths = "一两三四五六七八九"[int((1 - speed / BUTTERFLY) * 10) - 1]
    more = "、".join(f"{FLY_S[region][0]}大约多 {later(speed, region):.0f} 分钟" for region in regions if region in FLY_S)
    return f"你上次骑的那只每秒飞 {speed:.1f} 米，比蝴蝶慢{tenths}成多。还骑它的话，{more or '会跑得久一点'}。"


# ---- 请他自己对的三样 ----

# 日服设置页上的写法（选项表 optionData、optionData_class）：(分页, 哪一项, 该选什么)。关着的，真图上写「閉じる」或「OFF」。「方向固定」「フィールドボスの登場演出」「その他」「グラフィック」也有真图，别的没有
JAPANESE = {
    "空中骑乘快捷操作": ("操作", "飛行騎乗ショートカット操作", "長押しジャンプ"), "小地图锁定模式": ("その他", "ミニマップの回転", "方向固定"),
    "柔和镜头": ("操作", "スムーズカメラ", "0"), "隐藏HUD右侧按键提示": ("操作", "HUD右側のボタンガイドを非表示", "OFF（閉じる）"),
    "移动方向视角辅助": ("その他", "移動方向カメラアシスト", "OFF（閉じる）"), "野外BOSS登场演出": ("その他", "フィールドボスの登場演出", "OFF（閉じる）"),
    "奇波对决邀请": ("その他", "キボファイトの招待", "OFF（閉じる）"), "亮度": ("グラフィック", "明度", "50"), "饱和度": ("グラフィック", "彩度", "50"),
    "对比度": ("グラフィック", "コントラスト", "50")}
# 繁中服同样几项，是它自己的选项表，没有真图
TAIWANESE = {
    "空中骑乘快捷操作": ("控制", "空中騎乘快捷操作", "長按跳躍"), "小地图锁定模式": ("其他", "小地圖鎖定模式", "鎖定方向"),
    "柔和镜头": ("控制", "柔和鏡頭", "0"), "隐藏HUD右侧按键提示": ("控制", "隱藏HUD右側按鍵提示", "關閉"),
    "移动方向视角辅助": ("其他", "移動方向視角輔助", "關閉"), "野外BOSS登场演出": ("其他", "野外BOSS登場演出", "關閉"),
    "奇波对决邀请": ("其他", "奇波對決邀請", "關閉"), "亮度": ("影像", "亮度", "50"), "饱和度": ("影像", "飽和度", "50"), "对比度": ("影像", "對比", "50")}
LOCAL = {JA: JAPANESE, TW: TAIWANESE}
SHEET = 1                               # 单子换了内容就加一：对过旧单子的，请他再对一遍


def home(name) -> tuple:
    """游戏设置里的这一项在国服怎么写：(分页, 哪一项, 该选什么)。"""
    return next((item.tab, item.name, str(item.tried[0].value)) for item in ITEMS if item.place == GAME and item.name == name)


def written(lang, home, text=()) -> tuple:
    """这一项在他画面上怎么写：(分页, 哪一项, 该选什么)。home 是国服的三样；text 是画面上的文字（game_locale.written），没认出来的照这个服自己的；国服的只有简体，不看它。
    翻译补丁只翻了一半的，说不准这一项翻没翻，两种都写。"""
    rows = [home if one == CN else LOCAL[one].get(home[1], home) for one in (text if lang in LOCAL else ()) or (lang,) if one == CN or one in LOCAL] or [home]
    return tuple(rows[0][i] if rows[0][i] == rows[-1][i] else f"{rows[0][i]}（{rows[-1][i]}）" for i in range(3))


def sheet(lang, text=()) -> tuple:
    """软件看不到游戏设置的人，请他自己对的三样：(在哪一页, 名字, 选什么, 不对会怎样)。外服写他画面上看得到的写法，见 written。"""
    told = {"g.mount": "没改过的都不对，坐骑会叫不出来。", "g.minimap": "不对的话，软件认不出你在哪。", "g.smooth": "不是 0 的话，转向可能不准。"}
    items = {item.id: item for item in ITEMS}
    return tuple((*written(lang, home(items[id].name), text), bad) for id, bad in told.items())


# ---- 停下来的话 ----
# 都写成「怎么了。请怎么做，再点开始。」：首页会拆成两半，把该做的摆出来（ui_state._spoken）。别写「窗口」两个字，旧界面见到就整句换掉（plain_words.plain）

STOPS = {
    "p.cut": "截到的游戏画面只有一角。请把游戏关掉重开，再点开始。",
    "p.admin": "游戏是用管理员身份开的，软件不是，动不了它。请用管理员身份重开软件，再点开始。",
    "s.route": "你选的是「让软件规划」，有玩家这样跑，没跑成。请把路线换成「默认路线」，真要这样跑的不用换，再点开始。",
    "s.kind": "这种坐骑升降慢，照录制的高度飞会对不上。请把「飞多高」换成「贴着地面飞」，真要这样跑的不用换，再点开始。",
    "s.keys": "换角色的键不够两个，路上看不到奇波。请在「自动跑图」里把它们改回 1、2、3，再点开始。",
    "s.scan": "换角色的间隔要大于 0 秒，不然跑不起来。请把「切人间隔(秒)」改回 4，再点开始。",
    "s.go": "往前走的键不是 W，打奇波的时候走不动。请在游戏和软件里都把它改回 W，再点开始。",
    "page": "游戏还停在设置页。请按 Esc 回到能走动的画面，再点开始。",
    "story": "主线还没做到能用这个的地方。请先把新芽山谷的主线做完，再点开始。",
}


def stop_shape(frame, screen=None) -> str:
    """画面不是 16:9，框架也没能缩成。screen 是屏幕多大，没问到的空着。"""
    if screen and not wide(*screen) and tuple(frame) == tuple(screen):
        return f"游戏画面的长宽比例不对，现在的分辨率是 {_size(frame)}，全屏的时候软件缩不了。请在游戏的 设置 → 图像 里{_shape_fix(frame, screen)}，再点开始。"
    return f"游戏画面的长宽比例不对，现在是 {_size(frame)}。请在游戏的 设置 → 图像 里{_shape_fix(frame, screen)}，再点开始。"


def stop_sheet(lang, text=()) -> str:
    """软件看不到他的游戏设置，单子又没对过。"""
    rows = "；".join(f"{tab} → {name}，选「{want}」" for tab, name, want, _bad in sheet(lang, text))
    who = f"认出是{SERVERS[lang]}，" if lang in SERVERS and lang != "zh-CN" else ""
    return f"{who}软件看不到游戏里的设置。请先对好这三样：{rows}，都对好了，再点开始。"


def stop_mount(lang, known, text=()) -> str:
    """这一趟一次都没骑上过。known 是这一趟在游戏设置里看到「空中骑乘快捷操作」选着什么，没看过是 None：看过、是对的，就别再叫他去改。
    「召唤坐骑都没成功」这几个字首页要认（plain_words.CASES）。"""
    tab, name, want, _bad = sheet(lang, text)[0]
    look = "长按 T 看看轮盘里有没有会飞的坐骑，站到空旷的平地上"
    if known is not None and str(known) == want:
        return f"这一趟召唤坐骑都没成功，飞不起来。请{look}，再点开始。"
    return f"这一趟召唤坐骑都没成功，飞不起来。请在游戏的 设置 → {tab} → {name} 里选「{want}」；本来就是的，{look}，再点开始。"


# ---- 点过、弹过、问过的 ----

def write(path, data) -> None:
    """存一份 JSON，先写旁边再换名。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        fresh.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
        replace_file(fresh, path)
    finally:
        discard(fresh)


def _read(path, tries=4) -> str:
    """杀毒、同步的程序会占着文件一小会儿，等一下再读：当成空的，下一次存就把整份盖掉了。"""
    for left in reversed(range(tries)):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if not left:
                raise
            time.sleep(.05)


class Notes:
    """user_data/tested.json。界面和任务都读写它，所以不放 kibo_ui.json；两边要用同一份，从 notes() 拿。
    文件坏了当没问过。写不进去也不拦开始：这一回里还记着，不然每次点开始都从头问。"""

    def __init__(self, path=None):
        self.path, self._lock, data = Path(path or FILE), RLock(), {}
        try:
            data = json.loads(_read(self.path))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logger.warning("点过「知道了」的那份记录读不出来，当没问过", exc_info=True)
        data = data if isinstance(data, dict) else {}

        def book(name, kind):
            rows = data.get(name)
            return {key: value for key, value in rows.items() if type(value) is kind} if isinstance(rows, dict) else {}
        self._rows = {name: book(name, str) for name in ("known", "told", "asked")}        # 点过「知道了」的、开跑时弹过一次的、问过「照现在的跑」的：{id: 那时写的值}
        self._sheet, self._kind = book("sheet", int), book("kind", str)                   # {号的编号前几位: 单子的版本}、{号的编号前几位: 上次骑的哪一类坐骑}
        self._speed = book("speed", float)                          # {号的编号前几位: 那只加速到头以后平飞每秒几米}
        self.again = data.get("again") is True                      # 他点开看过游戏里要改的，下次开始重看一遍

    def _save(self):
        try:
            write(self.path, {**self._rows, "sheet": self._sheet, "kind": self._kind, "speed": self._speed, "again": self.again})
        except OSError:
            logger.warning("点过「知道了」的没存下来", exc_info=True)

    # ---- 一样一样的。which 是 known、told、asked ----
    def has(self, which, row) -> bool:
        """同样的值记过没有。换了一个值就是没有。"""
        return self._rows[which].get(row.id) == row.now

    def add(self, which, rows) -> None:
        with self._lock:
            self._rows[which].update({row.id: row.now for row in rows})
            self._save()

    def tidy(self, seen) -> None:
        """已经改回去的，不再记着「知道了」：以后又变成那样，要再说一次。没看到的不动。
        不管现在要做哪件事，每一样都比：打群落才要紧的，不能因为首页不说它就忘了。"""
        with self._lock:
            left = {row.id for row in compare(seen, (*JOBS, CATCH))}
            gone = [id for id in self._rows["known"] if id not in left and any(id == one or id.startswith(one + ".") for one in seen)]
            if gone:
                self._rows["known"] = {id: now for id, now in self._rows["known"].items() if id not in gone}
                self._save()

    # ---- 自己对过的那张单子。who 是号的编号前几位（account.at().tag），还没认出过号的是空的 ----
    def checked(self, who) -> bool:
        """这个号对过现在这张单子没有。还没认出号时对过的，算给头一个来问的号。"""
        with self._lock:
            if who and "" in self._sheet:
                early = self._sheet.pop("")
                self._sheet.setdefault(who, early)
                self._save()
            return self._sheet.get(who) == SHEET

    def check(self, who) -> None:
        with self._lock:
            self._sheet[who] = SHEET
            self._save()

    def uncheck(self, who) -> None:
        """对过了还是叫不出坐骑、认不出位置：白对了，下次再请他对。还没认出号时对过的也作废，不然 checked 又把它领给这个号。"""
        with self._lock:
            if [one for one in {who, ""} if self._sheet.pop(one, None) is not None]:
                self._save()

    # ---- 别的 ----
    def kind(self, who) -> str:
        """这个号上次骑的是哪一类坐骑（flight_motion.HANG、FIXED），没飞过是空的。"""
        return self._kind.get(who, "")

    def speed(self, who) -> float:
        """这个号上次骑的那只平飞每秒几米，没飞稳过是 0。"""
        return self._speed.get(who, 0.)

    def rode(self, who, kind, speed=None) -> None:
        """speed 还没飞稳的不给：还是那一类的，先留着上次的。"""
        with self._lock:
            fast = float(speed) if speed else self._speed.get(who) if self._kind.get(who) == kind else None
            if (self._kind.get(who), self._speed.get(who)) != (kind, fast):
                self._kind[who] = kind
                self._speed.pop(who, None)
                if fast:
                    self._speed[who] = fast
                self._save()

    def look_again(self, again) -> None:
        with self._lock:
            if self.again is not again:
                self.again = again
                self._save()


_notes, _notes_lock = None, RLock()


def notes() -> Notes:
    """界面和任务共用的那一份。"""
    global _notes
    with _notes_lock:
        if _notes is None:
            _notes = Notes()
        return _notes
