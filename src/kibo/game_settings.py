"""游戏设置页：一屏上写着哪几项、现在是什么；哪几项和软件要的不一样，怎么跟用户说。只算数，不截图、不发输入，也不替用户改。

软件按哪个键、怎么召唤坐骑、小地图朝哪边，都是照主人那个号写的。别的玩家改过设置，或者从来没改过，就对不上。
翻设置页的是 channel/work.py 的 settings，认是不是设置页在 channel/pages.py。约定见 docs/spec/game-settings.md。
位置都是 0–1，取自 2026-12-22 的 1920×1080 真图。
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime
from difflib import get_close_matches
from pathlib import Path
from statistics import median
from typing import NamedTuple

import cv2
import numpy as np

from src.kibo import tested
# 这几样只在 tested.py 里写一份：那边不能导入这里，这里要看图
from src.kibo.tested import CATCH, CHEST, CONTROL, EGGS, HUNT, JAPANESE, JOBS, KEYPAD, LOCAL, OFF, ON, OTHER, PICTURE, RUN, TABS
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
FILE = Path(__file__).resolve().parents[2] / "user_data" / "game_settings.json"
SWITCH = "开跑前核对游戏设置"             # 跑图任务里的开关


# ---- 软件要哪几项是什么 ----

class Rule(NamedTuple):
    tab: str
    name: str                       # 和画面上写的一样
    want: object                    # 该是什么：选项上的字，滑条是数。None 是只记下来，是几都行
    why: str                        # 不是的话会怎样，直接给用户看
    stop: bool = False              # 不改就跑不成
    jobs: tuple = JOBS              # 做哪几件事才要紧
    maybe: bool = False             # 没看到不算没看清：接了手柄才有这一行，或者怎样都行


class Problem(NamedTuple):
    name: str                       # 哪一项
    now: str
    want: str
    say: str                        # 给用户看的一句话：为什么、在哪改
    stop: bool                      # 不改就跑不成

    @property
    def id(self) -> str:
        """清单里的编号：提醒过一次的记在 tested.Notes 里，照编号和值认。"""
        return next((item.id for item in tested.ITEMS if item.place == tested.GAME and item.name == self.name), f"g.keys.{self.name}")


MOUNT, AIM = "空中骑乘快捷操作", "镜头灵敏度"
# 清单在 tested.ITEMS，要加、要改都去那里。只记下来的、自己适应的没有「该是什么」；怎样都行的、自动抓才用的，没看清也不提
RULES = tuple(Rule(item.tab, item.name, item.tried[0].value if item.act not in (tested.ADAPT, tested.NOTE) or item.odd else None, item.why, item.act == tested.STOP,
                   item.jobs, item.maybe or item.act == tested.NOTE and not item.odd or item.jobs == (CATCH,))
              for item in tested.ITEMS if item.place == tested.GAME and item.tab != KEYPAD)
LINK = "星结奇波"
# 画面上的名字 → (软件按的键, 做哪几件事要用)。空着的只有看背包、看仓库、单独打一群这些作业才用。
# 「进入/离开家园」「家园中枢」排在「商城」后面，看不到（见 reach）
KEYS = {
    "向前移动": ("w", JOBS), "向后移动": ("s", JOBS), "向左移动": ("a", (EGGS, HUNT, CHEST)), "向右移动": ("d", JOBS), "交互": ("f", (EGGS, CHEST)),
    "跳跃": ("space", JOBS), "召唤/收起奇波": ("z", JOBS), "召唤坐骑": ("t", JOBS), "飞行模式提升高度": ("space", JOBS), "飞行模式降低高度": ("ctrl", JOBS),
    "普攻": ("mouse_left", (HUNT, CATCH)), "反制技": ("mouse_right", (HUNT,)), "冲刺/闪避": ("shift", (HUNT, CATCH)),
    "星鸣技": ("e", ()), "星决技": ("r", ()), "奇波技能": ("q", ()), "合击": ("f", ()),
    LINK: ("g", (CATCH,)), "菜单/退出": ("esc", JOBS), "地图": ("m", JOBS), "角色": ("c", ()), "奇波小屋": ("p", ()), "背包": ("b", ()), "编队": ("l", ())}
SWAPS = ("切换角色1", "切换角色2", "切换角色3")
# 打起来用的，互相调换了软件照着按（battle/play.KEYS 里的动作名）：画面上的名字 → 哪几个动作
FIGHT = {"普攻": ("attack", "heavy_attack"), "反制技": ("counter",), "冲刺/闪避": ("dodge",)}
WANT = {**{tab: frozenset(rule.name for rule in RULES if rule.tab == tab) for tab in TABS}, KEYPAD: frozenset((*KEYS, *SWAPS))}      # 每一页要找到的
TOLD = "，或者到软件的「自动跑图」里，把「我改过游戏按键」写成一样的"


def fight_keys(seen) -> dict:
    """游戏里普攻、反制、闪避互相调换过的，打的时候该按什么：{动作: 键}，只写和平常不一样的。没换过是空的。
    只认这三个键互相换：换到别的键上，可能和「锁定」那些没看的撞在一起，字母键帽也偶尔认错。有一样没看清、两样一样的，也不认。
    普攻换到 Shift 上的不认：一下一下地按，连按五下 Shift 会叫出 Windows 的粘滞键。"""
    now = {name: seen.get(name) for name in FIGHT}
    if set(now.values()) != {KEYS[name][0] for name in FIGHT} or now["普攻"] == KEYS["冲刺/闪避"][0]:
        return {}
    return {action: key for name, key in now.items() if key != KEYS[name][0] for action in FIGHT[name]}


def fight_plain(seen) -> bool:
    """打架的三样都看清了，而且都没换过。不是的，每次开打前都要重看。"""
    return all(seen.get(name) == KEYS[name][0] for name in FIGHT)


def carried(old, new, whole=False) -> dict:
    """同一次开的游戏里重看了一遍：这回没看清的用上回看到的补上，拦过的才不会因为没看成就放过去。
    打架的三样是一起换的：有一样两回都看清了、不一样，就是他动过了，互相换的都不补；换到别的键上的还补，那不是一起换的。
    whole 是这回四页都看完了：接了手柄才有的那几行没看到，是手柄拔了，不补。"""
    moved = any(None not in (old.get(name), new.get(name)) and old[name] != new[name] for name in FIGHT)
    gone = {name for name in FIGHT if moved and old.get(name) in {KEYS[one][0] for one in FIGHT}} | {rule.name for rule in RULES if whole and rule.maybe}
    return {name: value for name, value in old.items() if name not in gone} | {name: value for name, value in new.items() if value is not None}


def followed(seen) -> str:
    """照着按的是哪几个，写日志用：「普攻是鼠标右键、反制技是鼠标左键」。"""
    keys = fight_keys(seen)
    return "、".join(f"{name}是{_shown(keys[actions[0]])}" for name, actions in FIGHT.items() if actions[0] in keys)


def _pressed(seen, config, doing=()):
    """改过的按键：[(Problem, 做哪几件事要用)]。软件会照着按的不算；要自己抓的都算，投卡也是左键，对调以后按哪个没试过。
    打架的三样里两样是同一个键的，是看错了：游戏里改键碰上了会对调，不会这样。颜色太淡时，那只鼠标会认成 0、C 这样的字母
    （别的动作占着那个鼠标键的不算，那是真的换过）。这两种说一声，不拦。
    撞上的那一样没看清的，说不准：不投卡的说一声，要投卡的拦。"""
    found, fits = [], {} if CATCH in doing else fight_keys(seen)
    for name, (key, jobs) in KEYS.items():
        if name in FIGHT and FIGHT[name][0] in fits:
            continue
        ahead, now = name == "向前移动", seen.get(name)
        key = str(config.get("前进键") or key).lower() if ahead else key
        if now is not None and not _alike(now, key):
            other = next((other for other in FIGHT if other != name and name in FIGHT and now == KEYS[other][0]), None)       # 撞上了打架的另一样
            unread = other is not None and seen.get(other) is None
            doubt = other is not None and seen.get(other) == now or unread and CATCH not in doing or (
                key.startswith("mouse") and now in tuple("0odqc") and key not in (at for one, at in seen.items() if one != name))
            if unread and key.startswith("mouse"):
                jobs = (HUNT, CATCH)
            found.append((Problem(name, _shown(now), _shown(key), f"「{name}」现在是 {_shown(now)}，软件按的是 {_shown(key)}。"
                                  f"请在游戏的 设置 → {KEYPAD} → {name} 里改回 {_shown(key)}{TOLD if ahead else ''}。"
                                  + f"本来就是{_shown(key)}的，不用管，是软件看错了。" * doubt, bool(jobs) and not doubt), jobs))
    now, keys = [seen.get(name) for name in SWAPS], [key.strip().lower() for key in str(config.get("切人键") or "1,2,3").split(",") if key.strip()]
    if None not in now and not all(any(_alike(key, one) for one in now) for key in keys):
        has, wants = ("、".join(map(_shown, some)) for some in (now, keys))
        found.append((Problem("切换角色", has, wants, f"「切换角色」现在是 {has}，软件按的是 {wants}。请在游戏的 设置 → {KEYPAD} 里改回来{TOLD}。", True), JOBS))
    return found


def problems(seen, doing=(), config=None):
    """读到的里面哪几项不对，不改就跑不成的排前面。没看到、没看清的不算不对。

    doing 是接着要做的事（JOBS 里的几样，自己抓的再加 CATCH），不写就全说，只有自动抓才要紧的除外。config 是跑图任务的设置：
    「骑乘方式」「前进键」「切人键」用户告诉过软件，照他说的比。"""
    config, found, items = config or {}, [], {item.name: item for item in tested.ITEMS if item.place == tested.GAME}

    def add(problem, jobs):
        if set(doing) & set(jobs) if doing else jobs != (CATCH,):
            found.append(problem)

    for rule in RULES:
        now, want, where = seen.get(rule.name), rule.want, f"游戏的 设置 → {rule.tab} → {rule.name}"
        ride = config.get("骑乘方式") if rule.name == MOUNT else None
        if None in (now, want) or ride == "不骑乘":                      # 「连续跳跃」开跑时一律改回「长按空格」（KiboRouteTask._ride_to_fly），照「长按空格」比
            continue
        if (wrong := tested.verdict(items[rule.name], now, doing or rule.jobs)) and wrong.act not in (tested.ADAPT, tested.NOTE):
            put, is_now = (f"调到 {want}", f" {now}") if isinstance(want, int) else (f"选「{want}」", f"「{now}」")
            stop = wrong.act == tested.STOP
            add(Problem(rule.name, str(now), str(want), f"{wrong.why}。{'请' if stop else '建议'}在{where} 里{put}，现在是{is_now}。", stop), rule.jobs)
    for problem, jobs in _pressed(seen, config, doing):
        add(problem, jobs)
    return sorted(found, key=lambda one: not one.stop)


def as_tested(seen, doing, config=None) -> dict:
    """读到的 {名字: 值} → 清单要的 {id: 值}，给 tested.compare 用，也写进每一趟的记录。没看到的不写。doing、config 和 problems 一样。"""
    config = config or {}
    found = {item.id: seen[item.name] for item in tested.ITEMS if item.place == tested.GAME and item.tab != KEYPAD and seen.get(item.name) is not None}
    if config.get("骑乘方式") == "不骑乘":
        found.pop("g.mount", None)
    if any(seen.get(name) is not None for name in KEYS):
        changed = [f"「{one.name}」是 {one.now}" for one, jobs in _pressed(seen, config, doing) if one.name != LINK and set(doing) & set(jobs)]
        found["g.keys"] = "、".join(changed) or tested.NO_KEY_CHANGED
    if (link := seen.get(LINK)) is not None:
        found["g.link"] = KEYS[LINK][0] if _alike(link, KEYS[LINK][0]) else link
    return found


def tell(found):
    """几处合成一段给用户看的话，先说不改就跑不成的。一处都没有就是空串。"""
    lines = []
    for stop, head in ((True, "要先改，改好再点开始"), (False, "建议改")):
        if some := [one.say for one in found if one.stop is stop]:
            lines += [f"{'另外' if lines else '游戏里'}有 {len(some)} 处设置{head}：", *(f"{i}. {say}" for i, say in enumerate(some, 1))]
    return "\n".join(lines)


def keys_of(job):
    """做这件事会按哪些键，给人看：「W、S、空格」。job 是 JOBS 里的。"""
    return "、".join(dict.fromkeys([_shown(key) for key, jobs in KEYS.values() if job in jobs] + ["1、2、3"] * (job in (RUN, HUNT))))


def abroad(lang, text=()):
    """外服开跑前说的：(不改就跑不成的几项，一句话；全部要看的，写进日志)。软件不翻外服的设置页，也不核对。国服是两个空串。
    text 是画面上的文字，选项的名字写他看得到的那种（tested.written）。"""
    if lang not in LOCAL:
        return "", ""
    must, better = [], []
    for rule in RULES:
        if rule.want is None or rule.name not in LOCAL[lang]:
            continue
        tab, name, want = tested.written(lang, (rule.tab, rule.name, str(rule.want)), text)
        (must if rule.stop else better).append((rule.maybe, f"{tab} → {name}，选「{want}」"))
    short = "请先自己打开游戏设置改好这几项，软件不会替你核对：" + "；".join(text for maybe, text in must if not maybe) + "。没改过的请先点停止，改好再开始。"
    rows = [text + ("（没接手柄的看不到这一项，不用管）" if maybe else "") for maybe, text in must]
    return short, "\n".join(("游戏设置里要自己看的。这几项不对就跑不成：", *rows, "这几项最好也改：", *(text for _, text in better),
                            "按键没改过的不用动；改过的，把移动、跳跃、召唤坐骑这几样改回默认。"))


def missing(seen):
    """该看到却没看清的，一项一句。"""
    maybe = {LINK, *(rule.name for rule in RULES if rule.maybe)}
    return tuple(f"「{tab}」那一页的「{name}」没看清。" for tab in TABS for name in sorted(WANT[tab] - maybe) if name not in seen)


def save(seen, who) -> None:
    """记下这次读到的。who 是现在这个号的编号前几位（account.at().tag）。"""
    tested.write(FILE, {"at": datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S"), "who": who, "settings": seen})


def last(path=None) -> tuple:
    """上次读到的：(什么时候, 是哪个号, {名字: 值})。没读过、文件坏了是空的。1.1.1 以前存的没写是哪个号；号对不上的、没写的，别拿来说现在这个号。"""
    try:
        data = json.loads(Path(path or FILE).read_text(encoding="utf-8"))
        return str(data.get("at") or ""), str(data.get("who") or ""), dict(data["settings"])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        logger.warning("上次读到的游戏设置读不出来，当没读过", exc_info=True)
    return "", "", {}


def load(path=None):
    """上次读到的 {名字: 值}，不管是哪个号的。没读过、文件坏了是空的。"""
    return last(path)[2]


def changes(old, new):
    """和上次比变了哪几项。有一次没看到的不算变。"""
    return [f"{name} {old[name]} → {now}" for name, now in new.items() if name in old and old[name] != now]


# ---- 往下翻 ----

ROW, PULL, SLIP = .0681, .46, 1.2       # 一行多高；一次拖多长；拖这么长最多滚几倍（实机量到 1.07，留点余地）
HIDDEN = .79                            # 一行的中心低过它，字就一点都露不出来
# 「界面操作」从头数的几行。再下一行就是「普罗米利亚游记」，然后是「观测」「商城」：防氪护栏一看到就会退出去
BEFORE_SHOP = ("菜单/退出", "角色", "奇波小屋", "背包", "快捷背包", "编队", "地图", "星之旅录", "活动")


def reach(tab, rows):
    """再往下翻该拖多长（占画面高），0 是不能再翻了。按键那一页停在「地图」露出来、付费入口还没露出来的地方。"""
    if tab != KEYPAD:
        return PULL
    shop = min((rows[name] + ROW * (len(BEFORE_SHOP) - i) for i, name in enumerate(BEFORE_SHOP) if name in rows), default=math.inf)
    room = (shop - HIDDEN) / SLIP
    return min(PULL, room) if room > .06 else 0.


def moved(before, after):
    """翻了以后各行往上走了多少，拿两屏都有的比。一行都对不上是 None。"""
    both = [before[name] - after[name] for name in before if name in after]
    return median(both) if both else None


# ---- 读一屏 ----

TOP, BOTTOM = .163, .742                # 整行露出来的才看，上下边上半截的等翻过去
KNOB = .6073, .8478                     # 滑条两头，圆钮的中心
RANGES = {AIM: (1, 10), "柔和镜头": (0, 4), "亮度": (40, 60), "饱和度": (40, 60), "对比度": (40, 60)}      # 滑条两头是几，取自客户端的选项表
CHOICES = ("连续跳跃", "长按跳跃", "锁定方向", "镜头朝向", "移动方向优先", "镜头方向优先", "距离优先")
NAMES = sorted(frozenset().union(*WANT.values()))
CAPS = re.compile(r"[a-z0-9]|f\d\d?|space|ctrl|shift|alt|tab|enter|esc|caps")
SHOWN = {"space": "空格", "mouse_left": "鼠标左键", "mouse_right": "鼠标右键", "mouse_middle": "鼠标中键"}
LIKE = ("1il", "2z7", "5s", "0oqd", "8b", "6gc", "uv")          # 键帽上单个的字母常和这些认混


def rows(words):
    """这一屏上整行露出来的，左边写着什么：{名字: 在多高}，分组的标题也在里面。words 是整屏认出来的字（pages.Word）。"""
    return {_near("".join(word.text.split()), NAMES, .85): word.y for word in words
            if word.x is not None and word.x < .30 and TOP < word.y < BOTTOM}


def read(frame, words, boxes, tab, rows):
    """这几项现在是什么：{名字: 值}，没看清的、右边什么都没有的（分组的标题）不写。boxes(一小块) 是认字的，和 work.Hands.boxes 一样。

    滑条是整数，开关是「开启」「关闭」，下拉框是上面写的字，按键是软件里的叫法（w、space、mouse_left）。
    整屏认字会漏掉单个的数字和字母，所以那一小块要裁下来放大了再认；开关和圆钮在哪只看像素。"""
    found = {name: _cap(frame, boxes, y) if tab == KEYPAD else _value(frame, words, boxes, name, y) for name, y in rows.items()}
    return {name: value for name, value in found.items() if value not in (None, "")}


def key_of(text):
    """键帽上写的字 → 软件里的叫法。不是认得的键就是 None。"""
    text = "".join(text.split()).lower()
    return text if CAPS.fullmatch(text) else None


def _near(text, names, close):
    """认错一两个字的，换成最像的那个；都不像就照原样。"""
    return next(iter(get_close_matches(text, names, 1, close)), text)


def _alike(now, key):
    return now == key or len(now) == len(key) == 1 and any(now in some and key in some for some in LIKE)


def _shown(key):
    return SHOWN.get(key) or (key.capitalize() if len(key) > 2 else key.upper())


def _light(frame, left, right, y):
    """这一小块有多白。"""
    h, w = frame.shape[:2]
    return frame[round((y - .006) * h):round((y + .006) * h), round(left * w):round(right * w)].min(-1).mean()


def _said(frame, boxes, left, right, y, half):
    """裁下来放大一倍再认。真图上 27 个数字、38 个键帽都认对了，不放大会漏掉三成。"""
    h, w = frame.shape[:2]
    part = frame[round((y - half) * h):round((y + half) * h), round(left * w):round(right * w)]
    return "".join("".join(box.name.split()) for box in boxes(cv2.resize(part, None, fx=2160 / h, fy=2160 / h, interpolation=cv2.INTER_CUBIC)))


def _value(frame, words, boxes, name, y):
    if min(_light(frame, .632, .646, y), _light(frame, .810, .824, y)) > 236:           # 整条是白的：下拉框，字在正中间
        text = next((word.text for word in words if word.x is not None and abs(word.x - .730) < .012 and abs(word.y - y) < .02), "")
        return _near("".join(text.split()), CHOICES, .7)
    off, on = _light(frame, .771, .780, y), _light(frame, .837, .847, y)
    if max(off, on) > 240 and min(off, on) < 190:                                       # 开关：选中的那一半是白的
        return ON if on > off else OFF
    said = _said(frame, boxes, .568, .600, y, .0185).upper().replace("O", "0")
    said = int(said) if re.fullmatch(r"\d{1,3}", said) else None
    if name not in RANGES:
        return said
    (low, high), at = RANGES[name], _knob(frame, y)
    slid = None if at is None else round(low + (high - low) * at)
    return slid if said in (None, slid) else None           # 圆圈里的数和圆钮的位置对不上，就当没看清


def _knob(frame, y):
    """滑条上的圆钮停在几分之几，看不到是 None。它是白的，滑条是青绿和灰的。"""
    h, w = frame.shape[:2]
    first, last, size = round(KNOB[0] * w), round(KNOB[1] * w), max(3, round(9 * h / 1080))
    left = first - size
    line = frame[round((y - .0037) * h):round((y + .0037) * h), left:last + size].min(-1).mean(0)
    white = np.convolve(line, np.ones(size) / size, "same")[size - 1:last - left + 2]
    at = int(np.argmax(white))
    return min(1., max(0., (at - 1) / (last - first))) if white[at] > 205 and white[at] - np.median(white) > 35 else None


def _cap(frame, boxes, y):
    """键帽上是哪个键。鼠标键画的是一只鼠标，亮着的那半边是青的。"""
    mouse = _mouse(frame, y)
    return key_of(_said(frame, boxes, .764, .812, y, .021)) if mouse is None else mouse or None


def _mouse(frame, y):
    """键帽上那只鼠标亮的是哪边。不是鼠标是 None；是鼠标、说不准哪边是空串。

    键帽和鼠标左右对称，只有亮着的那半边不对称：先盖住亮的那块，找出对称轴，再看那块在轴的哪一边。不看它在画面哪里：
    原来是和画面上写死的一条线比，画面横着偏 6 个像素，左键就成了右键（玩家反馈）。真图挪、缩、调颜色试了 5292 张，没有一张认反。"""
    h, w = frame.shape[:2]
    part = frame[max(0, round((y - .021) * h)):round((y + .021) * h), round(.745 * w):round(.830 * w)]
    size = 2160 / h                                                 # 放大到 1080p 的两倍再量，下面的数都是这时候的像素
    part = cv2.resize(part, None, fx=size, fy=size, interpolation=cv2.INTER_AREA if size < 1 else cv2.INTER_LINEAR).astype(np.float32)
    blue = (part[..., 0] - part[..., 2] > 75) & (part[..., 1] - part[..., 2] > 40)       # 真图上鼠标的青色 123、88，键帽底下淡紫的边 58、22：画面偏蓝时光看前一样会混
    blue[:22] = blue[-22:] = False                                  # 长按的那种，键帽上头另有一个青色的三角
    count, marks, about, middle = cv2.connectedComponentsWithStats(blue.astype(np.uint8))
    if count < 2:
        return None
    biggest = 1 + int(np.argmax(about[1:, cv2.CC_STAT_AREA]))
    if about[biggest, cv2.CC_STAT_WIDTH] > 28 or about[biggest, cv2.CC_STAT_HEIGHT] < 10:
        return None                                                 # 又宽又扁：是键帽底下那条边。鼠标亮的那块十四宽、十八高
    if about[biggest, cv2.CC_STAT_AREA] <= 48:
        return ""
    lit, gray, x = cv2.dilate((marks == biggest).astype(np.uint8), np.ones((7, 7), np.uint8)) > 0, part.min(-1), middle[biggest][0]
    found = []
    for twice in range(round(2 * x) - 32, round(2 * x) + 33):       # 轴离那块中间 4 个像素多，往两边找到 8 个；轴两边各看 19 个，正好一个键帽
        left = math.ceil(twice / 2 - 38)
        if left < 0 or twice - left >= gray.shape[1]:
            return ""                                               # 偏到了边上，有几条轴比不了
        one, hidden = gray[:, left:twice - left + 1], lit[:, left:twice - left + 1]
        found.append((float(np.abs(one - one[:, ::-1])[~(hidden | hidden[:, ::-1])].mean()), x - twice / 2))
    best = sorted((min(cost for cost, off in found if low <= off < high), key) for low, high, key in ((-99, -4, "mouse_left"), (-4, 4, "mouse_middle"), (4, 99, "mouse_right")))
    return best[0][1] if best[0][0] < 10 and best[1][0] - best[0][0] >= 3 else ""        # 真图上最好的不到 6，第二好的多 15 以上
