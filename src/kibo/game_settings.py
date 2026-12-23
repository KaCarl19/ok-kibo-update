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
from difflib import get_close_matches
from pathlib import Path
from statistics import median
from typing import NamedTuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)
FILE = Path(__file__).resolve().parents[2] / "user_data" / "game_settings.json"
SWITCH = "开跑前核对游戏设置"             # 跑图任务里的开关
CONTROL, KEYPAD, PICTURE, OTHER = TABS = "控制", "按键", "图像", "其他"       # 要看的四页
RUN, EGGS, HUNT = JOBS = "跑图", "捡蛋", "打群落"
ON, OFF = "开启", "关闭"


# ---- 软件要哪几项是什么 ----

class Rule(NamedTuple):
    tab: str
    name: str                       # 和画面上写的一样
    want: object                    # 该是什么：选项上的字，滑条是数。None 是只记下来，是几都行
    why: str                        # 不是的话会怎样，直接给用户看
    stop: bool = False              # 不改就跑不成
    jobs: tuple = JOBS              # 做哪几件事才要紧
    maybe: bool = False             # 接了手柄才有这一行，没看到不算没看清


class Problem(NamedTuple):
    name: str                       # 哪一项
    now: str
    want: str
    say: str                        # 给用户看的一句话：为什么、在哪改
    stop: bool                      # 不改就跑不成


MOUNT, AIM = "空中骑乘快捷操作", "镜头灵敏度"
COLOURS = "软件靠颜色认图标和小地图，现在这样可能会认错"
RULES = (
    # 表里的默认值是「连续跳跃」：从没改过设置的玩家都在这里
    Rule(CONTROL, MOUNT, "长按跳跃", "软件是按住空格召唤会飞的坐骑的，现在这样召不出来", True),
    Rule(OTHER, "小地图锁定模式", "锁定方向", "小地图现在会跟着镜头转，软件认不出方向", True),
    Rule(CONTROL, "柔和镜头", 0, "镜头现在慢半拍才跟上，转向、放平都会不准", True),
    Rule(CONTROL, "隐藏HUD右侧按键提示", OFF, "右边的按键提示藏起来了，软件要看它才知道落没落地、能不能捡", True, maybe=True),
    Rule(CONTROL, AIM, None, ""),        # 镜头转多快由 camera_rate 量，和量的时候不一样了，它自己重新量，不叫用户改手感
    Rule(OTHER, "移动方向视角辅助", OFF, "往旁边走的时候镜头会自己转，落地以后那几步可能走偏"),
    Rule(OTHER, "野外BOSS登场演出", OFF, "飞近首领可能会放一段演出，把跑图打断"),
    Rule(OTHER, "奇波对决邀请", OFF, "别的玩家发来邀请可能会挡住画面，把跑图打断"),
    Rule(PICTURE, "帧数", None, ""),       # 只记下来。镜头转多快和帧数没关系：30 帧、60 帧量到的只差 0.14%
    Rule(PICTURE, "亮度", 50, COLOURS), Rule(PICTURE, "饱和度", 50, COLOURS), Rule(PICTURE, "对比度", 50, COLOURS),
    Rule(CONTROL, "索敌方式", "镜头方向优先", "软件是先把镜头转到敌人身上再打的，现在可能会打到旁边的", jobs=(HUNT,)),
    Rule(CONTROL, "镜头水平反转", OFF, "软件转头可能会转反", maybe=True), Rule(CONTROL, "镜头垂直反转", OFF, "软件抬头低头可能会反过来", maybe=True),
)
# 画面上的名字 → (软件按的键, 做哪几件事要用)。空着的只有看背包、看仓库、单独打一群这些作业才用。
# 「进入/离开家园」「家园中枢」排在「商城」后面，看不到（见 reach）
KEYS = {
    "向前移动": ("w", JOBS), "向后移动": ("s", JOBS), "向左移动": ("a", (EGGS, HUNT)), "向右移动": ("d", JOBS), "交互": ("f", (EGGS,)),
    "跳跃": ("space", JOBS), "召唤/收起奇波": ("z", JOBS), "召唤坐骑": ("t", JOBS), "飞行模式提升高度": ("space", JOBS), "飞行模式降低高度": ("ctrl", JOBS),
    "普攻": ("mouse_left", (HUNT,)), "反制技": ("mouse_right", (HUNT,)), "冲刺/闪避": ("shift", (HUNT,)),
    "星鸣技": ("e", ()), "星决技": ("r", ()), "奇波技能": ("q", ()), "合击": ("f", ()),
    "菜单/退出": ("esc", JOBS), "地图": ("m", JOBS), "角色": ("c", ()), "奇波小屋": ("p", ()), "背包": ("b", ()), "编队": ("l", ())}
SWAPS = ("切换角色1", "切换角色2", "切换角色3")
WANT = {**{tab: frozenset(rule.name for rule in RULES if rule.tab == tab) for tab in TABS}, KEYPAD: frozenset((*KEYS, *SWAPS))}      # 每一页要找到的
TOLD = "，或者到软件的「自动跑图」里，把「我改过游戏按键」写成一样的"


def problems(seen, doing=(), config=None):
    """读到的里面哪几项不对，不改就跑不成的排前面。没看到、没看清的不算不对。

    doing 是接着要做的事（JOBS 里的几样），不写就全说。config 是跑图任务的设置：「骑乘方式」「前进键」「切人键」用户告诉过软件，照他说的比。"""
    config, found = config or {}, []

    def add(name, now, want, say, stop, jobs):
        if not doing or set(doing) & set(jobs):
            found.append(Problem(name, str(now), str(want), say, stop))

    for rule in RULES:
        now, want, where = seen.get(rule.name), rule.want, f"游戏的 设置 → {rule.tab} → {rule.name}"
        ride = config.get("骑乘方式") if rule.name == MOUNT else None
        if None in (now, want) or ride == "不骑乘":
            continue
        if ride == "连续跳跃":
            if now != ride:
                add(rule.name, now, ride, f"软件的「骑乘方式」是「连续跳跃」，{where} 却是「{now}」，坐骑召不出来。"
                                          f"请把软件的「骑乘方式」改成「长按空格」，游戏里选「{want}」。", True, rule.jobs)
        elif now != want:
            put, is_now = (f"调到 {want}", f" {now}") if isinstance(want, int) else (f"选「{want}」", f"「{now}」")
            add(rule.name, now, want, f"{rule.why}。{'请' if rule.stop else '建议'}在{where} 里{put}，现在是{is_now}。", rule.stop, rule.jobs)
    for name, (key, jobs) in KEYS.items():
        ahead, now = name == "向前移动", seen.get(name)
        key = str(config.get("前进键") or key).lower() if ahead else key
        if now is not None and not _alike(now, key):
            add(name, _shown(now), _shown(key), f"「{name}」现在是 {_shown(now)}，软件按的是 {_shown(key)}。"
                                                f"请在游戏的 设置 → {KEYPAD} → {name} 里改回 {_shown(key)}{TOLD if ahead else ''}。", bool(jobs), jobs)
    now, keys = [seen.get(name) for name in SWAPS], [key.strip().lower() for key in str(config.get("切人键") or "1,2,3").split(",") if key.strip()]
    if None not in now and not all(any(_alike(key, one) for one in now) for key in keys):
        has, wants = ("、".join(map(_shown, some)) for some in (now, keys))
        add("切换角色", has, wants, f"「切换角色」现在是 {has}，软件按的是 {wants}。请在游戏的 设置 → {KEYPAD} 里改回来{TOLD}。", True, JOBS)
    return sorted(found, key=lambda one: not one.stop)


def tell(found):
    """几处合成一段给用户看的话，先说不改就跑不成的。一处都没有就是空串。"""
    lines = []
    for stop, head in ((True, "要先改，改好再点开始"), (False, "建议改")):
        if some := [one.say for one in found if one.stop is stop]:
            lines += [f"{'另外' if lines else '游戏里'}有 {len(some)} 处设置{head}：", *(f"{i}. {say}" for i, say in enumerate(some, 1))]
    return "\n".join(lines)


def missing(seen):
    """该看到却没看清的，一项一句。"""
    maybe = {rule.name for rule in RULES if rule.maybe}
    return tuple(f"「{tab}」那一页的「{name}」没看清。" for tab in TABS for name in sorted(WANT[tab] - maybe) if name not in seen)


def load(path=None):
    """上次读到的 {名字: 值}。没读过、文件坏了是空的。"""
    try:
        return dict(json.loads(Path(path or FILE).read_text(encoding="utf-8"))["settings"])
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("上次读到的游戏设置读不出来，当没读过", exc_info=True)
        return {}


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
    """键帽上是哪个键。鼠标键画的是一只鼠标，亮着的那半边是青的；长按的那种上头另有一个青色的三角，所以只看键帽正中间。"""
    h, w = frame.shape[:2]
    part = frame[round((y - .010) * h):round((y + .010) * h), round(.777 * w):round(.798 * w)].astype(np.int16)
    lit = np.nonzero(part[..., 0] - part[..., 2] > 75)[1]            # 真图上鼠标 123，字母最多 44
    if len(lit) > 12 * (h / 1080) ** 2:
        side = (lit.mean() + .5) / part.shape[1] - .5
        return "mouse_middle" if abs(side) < .04 else "mouse_left" if side < 0 else "mouse_right"
    return key_of(_said(frame, boxes, .764, .812, y, .021))
