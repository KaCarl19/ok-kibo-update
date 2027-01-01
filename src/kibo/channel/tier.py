"""大世界等级（大地图左上角写着「灵之星流」的那个按钮）：读现在是第几档、能选哪几档，切到某一档。

一步一步的状态机：每次给它看一眼（文字和同一张截图），它说接下来按哪个键、点哪里。自己不截图、不发输入、不计时。
每发一次都要等到证据才往下走；等不到就照眼前的画面重来，同一步最多三次；认不出就停下，说清停在哪。
切完以大地图上读回来的为准。小球上的罗马数字和锁，认字认不出来，看像素。约定和怎么接见 docs/spec/scenes.md。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
import re

import cv2
import numpy as np

from apmap.bsm.mapdata import REGIONS
from src.kibo.channel import scenes as s
from src.kibo.channel.lost import paid_words
from src.kibo.channel.navigate import BUSY, NO_PICTURE, STALE_S, STEP, UNKNOWN_S
from src.kibo.channel.pages import recognise, refusal, tier as tier_in, within

SAME = 2                # 连着几眼看到的一样才算数
OTHER = 3               # 连着几眼都停在不该在的画面，才停下。付费画面也是：头一眼起就不再按，连着几眼都是才下结论
TRIES = 3               # 同一步最多发几次
WAIT_S = 8.             # 发出去以后，最多等这么久证据
FX_S = 4.5              # 切完以后大地图上有动画，放完再读、再按 Esc。12-24、25 的 32 回：4.0 到 4.3 秒就按的 16 回，13 回没反应，各白等 4.2 到 4.9 秒；4.4 秒以后按的 16 回全都关掉了
SOON_S = 4.2            # 换完以后头一下 Esc 不算：左上角读得出新的一档了，动画却还没放完。电脑慢、动画放得久的才碰得上了：还停在地图上就早点再按，不等满 WAIT_S
REGION_ZONE = (.42, .03, .58, .07)      # 大地图顶上正中间写着是哪张图，真图在 (.50, .05)
NAME_ZONE = (.40, .29, .60, .39)        # 面板正中大球下面，选中那一档的名字，真图在 (.50, .34)
STATE_ZONE = (.35, .72, .65, .86)       # 再下面写着它的状态，真图在 (.50, .77) 和 (.50, .81)
BUTTON, ENABLE = (.155, .16), (.5, .812)        # 大地图上的等级按钮、面板上的「启用该难度」。实机点的就是这两处
SEATS = {-2: .1044, -1: .2711, 1: .7294, 2: .8961}      # 面板上四个小球的横坐标。中间大球是选中的那一档，往左低一档，往右高一档
SEAT_Y = .212           # 小球在 .182–.243 之间上下浮动，点正中间总在球里（球的半径 .041）
OPEN, LOCK, NONE, UNCLEAR = "能选", "锁", "没有", "看不清"
NOW, FREE, SHUT = "就是现在这一档", "可以启用", "还没解锁"
STATES = (("当前地图等级", NOW), ("启用该难度", FREE), ("后解锁", SHUT), ("目前地图等级", NOW))      # 第三句取自客户端文字「完成主线任务…后解锁」，没有真图。最后一句是繁中服可能的写法：那边常把「当前」写成「目前」
OPENING, APPLYING, OPENED = "点等级按钮", "点「启用该难度」", "自己开过大地图"
BESIDE, SHUTTING = "teleport", "收起传送点那一栏"         # 自己开的大地图上冒出来的那一栏，按 Esc 收起来接着做，上面的按钮一个都不点（20261225_194221：点小球的时候冒出来过一回，缘故没查清）
COVERED = "请看看左上角的小地图、右侧的按键提示是不是被挡住了，再点继续。"        # 停在大世界时说这一句：人就在那里，不能叫他「回到大世界」
CHASED = "战斗中换不了等级：旁边有奇波在打你，先脱战再换。"
UNSURE = "还没认出游戏是不是国服，没有动游戏。请把游戏停在大世界，再试一次。"
FOREIGN = "软件还认不准外服的画面，没有动游戏。世界等级请自己在大地图左上角换。"


def other_map(shown, want):
    """大地图上开着的不是要调的那张。"""
    return f"大地图上是「{shown}」，不是「{want}」。请先去「{want}」，再点继续。"


def region_in(text):
    """大地图顶上写的是哪张图。首领的头像会压住半个字（12-23 实机：站在新芽山谷西边，只认得出「新芽山」），挨着的三个字对得上就算。"""
    part = lambda name: any(name[i:i + 3] in text for i in range(len(name) - 2))
    return next((name for name in s.REGIONS if name in text), "") or next(filter(part, s.REGIONS), "")


def level_of(text):
    """「5」「第 5 档」「灵之星流」「紊乱」→ 第几档。认不出、说了两档的是 None；「低一档」「选一档」说的是差多少、随便哪一档，也是 None。
    说完那一档，后面还有别的要求的也是 None：「5 档太难了，调低点」不是要 5 档。"""
    text = re.sub(r"星脉|活跃度?等级|活跃度|难度|一下|\.0$", "", "".join(str(text).split()))      # 游戏把这个设置叫「活跃等级」，和第 3 档的「活跃」是两回事
    text = re.sub("^大?(?:世界)?(?:等级)?", "", text)
    names = {word: tier.level for tier in s.TIERS for word in (tier.name, tier.title)}
    name = "|".join(names)
    exact = rf"{name}|(?:^|(?<=[第到成为]))[1-7一二三四五六七](?!\d)"
    if not re.search("[高低升降加减难易简点些]", text):       # 说了要高一点、低一点的，后面的「一级就行」「1 档」是差几档
        exact += r"|(?<=[，,、。（(])[1-7一二三四五六七](?!\d)|(?<=[选要用回])[1-7二三四五六七](?!\d)"
    said = [(one.end(), names.get(one[0]) or "一二三四五六七".find(one[0]) + 1 or int(one[0])) for one in re.finditer(exact, text)]
    if not said or re.search("[比不别没]", text) or len(re.findall(rf"{name}|(?<!\d)[1-7](?!\d)|[一二三四五六七](?=[档级])", text)) > len(said):
        return None
    if len({level for _, level in said}) > 1 or not re.fullmatch("[档级」）)”]*(?:[吧了的呀啊哦啦，,。.！!~]|就[行好]|就可以|好了|试试|看看|谢谢)*", text[said[-1][0]:]):
        return None
    return said[0][1]


# ---- 下一步。发完隔 STEP 秒再来下一眼 ----

@dataclass(frozen=True)
class Press:
    key: str
    hold: float = .05


@dataclass(frozen=True)
class Tap:
    x: float                    # 0–1
    y: float
    what: str                   # 点的是什么，给日志看
    loose: bool = False         # 大世界里鼠标是锁着的：按住 Alt 露出来再点（work.Hands.loose）
    still: object = None        # still(画面)：点之前的最后一眼，要点的那样东西还在不在原处。空的是不用再看


@dataclass(frozen=True)
class Rest:
    """什么都不发，隔这么久再来一眼。"""
    seconds: float = STEP


@dataclass(frozen=True)
class Done:
    """做完了，或者停下了。ok、value、note 和群落循环要的 Result 一个意思，可以直接交回去。"""
    ok: bool                    # 读到了、切成了。做成了却没能回到大世界时也是真，这时 message 会说停在哪
    value: object = None
    note: str = ""              # locked 没解锁，cooling 冷却，unseen 大地图认出来了、左上角却一直没有等级；别的是空串
    message: str = ""           # 直接给用户看的话。都做成了、也回到了大世界是空串


# ---- 看面板 ----

@dataclass(frozen=True)
class Panel:
    middle: int                 # 中间选中的是第几档
    state: str                  # 它是 NOW、FREE 还是 SHUT
    kinds: tuple = field(compare=False)     # 看得到的每一档：(第几档, OPEN、LOCK、NONE 或 UNCLEAR)，从低到高。星点飘过时小球时清时不清，不算画面变了


_TURNS = np.arange(64) * 2 * np.pi / 64
_ROUND = np.sin(_TURNS), np.cos(_TURNS)


def ball(frame, seat):
    """面板上第 seat 个小球里是什么：1–7 是罗马数字，LOCK 是锁，0 是那里没有球，None 是看不清。"""
    h, w = frame.shape[:2]
    part = frame[round(.1 * h):round(.32 * h), round(SEATS[seat] * w - .066 * h):round(SEATS[seat] * w + .066 * h)]
    white = np.minimum(np.minimum(part[..., 0], part[..., 1]), part[..., 2])        # 三个颜色都亮才是白的
    grey = cv2.resize(white, (142, 238), interpolation=cv2.INTER_AREA if h > 1080 else cv2.INTER_LINEAR).astype(np.int16)     # 换成 1080p 的大小
    rows = np.arange(72, 170)[:, None]                      # 圆心可能在的高度，比浮动的范围宽一点

    def ring(radius):
        return grey[np.rint(rows + radius * _ROUND[0]).astype(int), np.rint(71 + radius * _ROUND[1]).astype(int)]
    rim = np.maximum(ring(43), ring(45))
    round_ = (np.minimum(rim - ring(36), rim - ring(52)) > 12).mean(axis=1)       # 一圈里有多少比里外都亮。真图上有球的 .94 以上，没球的 .22 以下
    if round_.max() < .7:
        return 0
    y = int(rows[round_ >= round_.max() - .02].mean())
    return _glyph(grey[y - 24:y + 25, 47:96] > 160)


def _glyph(mask):
    """小球正中的白色图案。罗马数字是 21 像素高的细笔画，数上面、下面各有几笔；锁是 28 像素高的一块。认不准返回 None。"""
    _, marks, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8))
    big = stats[:, cv2.CC_STAT_AREA] >= 12                  # 不到 12 个像素的是飘过的星点
    big[0] = False
    mask = big[marks]
    rows, columns = (np.flatnonzero(mask.any(axis=axis)) for axis in (1, 0))
    if not rows.size:
        return None
    mask = mask[rows[0]:rows[-1] + 1, columns[0]:columns[-1] + 1]
    high, wide = mask.shape
    if 25 <= high <= 32 and 16 <= wide <= 24 and mask.mean() > .4:
        return LOCK
    if not 18 <= high <= 24:
        return None
    top, bottom = (np.flatnonzero(np.diff(row.astype(int), prepend=0) == 1) for row in (mask[high // 8], mask[-1 - high // 8]))   # 每一笔从哪开始
    if (len(top), len(bottom)) == (3, 2):                   # IV 的竖在左边，VI 的竖在右边
        return 4 if abs(top[0] - bottom[0]) <= 1 else 6 if abs(top[-1] - bottom[-1]) <= 1 else None
    return {(1, 1): 1, (2, 2): 2, (3, 3): 3, (2, 1): 5, (4, 3): 7}.get((len(top), len(bottom)))


def read_panel(look, frame):
    """等级面板上写着什么。正在滑动、名字或状态没认出、数字和中间的名字对不上、一个小球都看不清，都返回 None，等下一眼。"""
    middle, below = tier_in(look, NAME_ZONE), "".join(within(look, STATE_ZONE))
    state = next((state for words, state in STATES if words in below), "")
    if frame is None or not middle or not state:
        return None
    kinds, clear = {middle: LOCK if state == SHUT else OPEN}, 0
    for seat in SEATS:
        level = middle + seat
        if 1 <= level <= len(s.TIERS):
            found = ball(frame, seat)
            if found not in (level, LOCK, None) and (found, level) != (0, 1):      # 只有第 1 档可以没有球：弗利斯城邦从第 2 档开始
                return None
            kinds[level] = {level: OPEN, LOCK: LOCK, 0: NONE}.get(found, UNCLEAR)
            clear += found in (level, LOCK)
    top = max((level for level, kind in kinds.items() if kind == OPEN), default=0)
    if not clear or any(kind == LOCK and level < top for level, kind in kinds.items()):
        return None
    # 一档一档解锁的：比能选的低，就也能选，数字看不清也不要紧
    return Panel(middle, state, tuple((level, OPEN if kind == UNCLEAR and level < top else kind) for level, kind in sorted(kinds.items())))


# ---- 一步一步做 ----

class _Stop(Exception):
    """停下。ask 是请用户做什么，不写就用场景表里那一句；whole 表示这句话已经说全了，不用再说停在哪一屏、请用户做什么。"""
    def __init__(self, why="", ask="", whole=False):
        super().__init__(why)
        self.why, self.ask, self.whole = why, ask, whole


# 认成哪一屏 → 这里的叫法；空的是还没看清
HERE = {**dict.fromkeys(s.WORLD, "world"), "map": "map", "difficulty": "panel", "unknown": "", "loading": ""}


class _Job:
    """读和切共用的骨架：看清停在哪 → 核对上一步的证据 → 有结论了就回大世界，没有就接着做。

    从大世界、大地图、等级面板哪里开始都行。子类写两样：_learn 记下看到的、有结论就写进 _answer；_go_on 在大地图和面板上接着做什么。
    """
    here = HERE

    def __init__(self, region="", *, consent=False, keys=None, log=lambda row: None, standing=False, langs=("zh-CN",)):
        """standing：定位说人就站在 region 上。自己从大世界打开的大地图，开出来的就是脚下这张：图名被头像整个压住的时候靠它。
        langs：哪几个服的画面做得了。外服只有反复打奇波会多给，别处一律只做国服。"""
        self.langs = langs
        self.region, self.standing = REGIONS.get(region, region), standing          # 在哪张图上，编号和名字都行；给了就核对，两张图是各调各的
        self.consent, self.keys, self.log = consent, keys, log
        self.tier, self.tries, self.end = 0, Counter(), None        # 大地图上读到的第几档；每一步发过几次；做完以后的 Done
        self.chased = False                                 # 是不是因为正在战斗才没换成
        self.shown = ""                                     # 大地图顶上写着是哪张图。两张图各调各的，记下来的时候要分开
        self._answer, self._scene, self._paid = None, "unknown", 0      # 结论；现在是哪一屏；连着几眼都像付费画面
        self._last = self._view = self._sent = None         # 上一张画面；上一眼看到了什么；发出去还没等到证据的那一步
        self._same, self._clear, self._stale, self._said = 0, None, "", ""
        self.shut_out = False                               # 停下的时候，大地图一眼都没见过，人又像是还在大世界里：可能是游戏一下按键都不理了（deaf_hands）

    @property
    def doing(self):
        """正在做哪一步，没在做是空的。界面照着说，也照着存图。"""
        return self._sent[0] if self._sent else ""

    def step(self, look, frame, now):
        """看一眼，返回下一步。look 和 frame 是同一张画面；界面静止、截图接口没有新画面时都给 None。now 是只增不减的秒数。"""
        if self.end is None:
            try:
                return self._step(look, frame, now)
            except _Stop as stop:
                scene = s.SCENES[self._scene]
                ask = stop.ask or (COVERED if self._scene in s.WORLD else scene.ask)
                said = stop.why if stop.whole else f"{scene.head}{'，' + stop.why if stop.why else ''}。{ask}"
                done = self._answer or self._so_far()
                self.end = replace(done, message=done.message + said)          # 已经有结论的，两样都说：没解锁、又停在了哪
        return self.end

    def _step(self, look, frame, now):
        if not self.consent:
            raise _Stop("还没有勾选「我已了解键鼠模拟的封号风险」，没有动游戏。", whole=True)
        if self._clear is None:
            self._clear = now                               # 从什么时候起一直没看清
        if look is not None:
            self._last = look, frame, now
        elif now - (self._last[2] if self._last else self._clear) > STALE_S:
            raise _Stop(NO_PICTURE, whole=True)
        elif self._last is None:
            return Rest()
        look, frame, _ = self._last                         # 没有新画面就是没变
        if look.user:
            raise _Stop(BUSY, whole=True)
        if not look.lang:                                   # 画面上还没几个字：接着看，一下都不按。一直是这样才停
            if now - self._clear > UNKNOWN_S:
                raise _Stop(UNSURE, whole=True)
            return Rest()
        if look.lang not in self.langs:
            raise _Stop(FOREIGN, whole=True)
        self._scene, self._said = recognise(look).scene, refusal(look)
        if self._scene == "paid":                           # 画面切换的那一眼也会认错（2026-12-22 实机：换好以后的大地图），所以多看两眼，一下都不按
            self._paid += 1
            if self._paid == 1:
                self.log(dict(event="paid", words=paid_words(look)))
            if self._paid >= OTHER:
                raise _Stop()
            return Rest()
        self._paid = 0
        view = place, got = self._read(self.here.get(self._scene, self._scene), look, frame)
        self._same = self._same + 1 if view == self._view else 1
        self._view = view
        if place not in HERE.values() and self._same >= OTHER and self.doing != SHUTTING:
            if place != BESIDE or not self.tries[OPENED]:
                raise _Stop()
            self._clear = now
            return self._send(SHUTTING, Press(s.key_for("back", self.keys)), lambda place, got: place in ("map", "world"), now)
        if clear := got is not None and self._same >= SAME:
            self._clear = now
        if self._sent:
            step, proof, sent, early, late = self._sent
            said = self._said if self._said != self._stale else ""      # 发完以后才冒出来的拒绝提示。之前就挂着的不是冲着这一步来的
            ok = clear and now - sent >= early and proof(place, got)
            if not (ok or said or now - sent >= late):
                return Rest()
            self.log(dict(event="tier", step=step, ok=ok, place=place, said=said, seconds=round(now - sent, 1), standing=bool(self.standing)))
            self._sent = None
            if said and not ok:
                self._refused(said)
        if not clear:
            return self._lost(place, now) if now - self._clear > UNKNOWN_S else Rest()
        if place == "map" and isinstance(got, str):         # 开着的是另一张图的。地图多半是自己打开的，关掉再说
            self._answer = self._answer or Done(False, None, "", other_map(got, self.region))
        else:
            self._learn(place, got)
        if place == "world":
            if self._answer is None:
                return self._open_map(now)
            self.end = self._answer
            return self.end
        return self._go_on(place, got, now) if self._answer is None else self._leave(now)

    def _read(self, place, look, frame):
        """这一眼看到的：在哪、看到了什么。看不清的那一半是 None；大地图上是另一张图的，第二样是它的名字。"""
        if place == "world":
            return place, True
        if place == "panel":
            return place, read_panel(look, frame)
        if place != "map":
            return place, None
        name = region_in("".join(within(look, REGION_ZONE)))
        if not name and self.standing and self.tries[OPENED]:
            name = self.region
        if self.region and name and name != self.region:
            return place, name
        self.shown = name or self.shown
        return place, tier_in(look) if tier_in(look) and (name or not self.region) else None

    def _ours(self):
        """眼前的面板是不是自己从大地图上点开的。面板上不写是哪张图，别人开着的，上面写什么都不能当真。"""
        return self.tries[OPENING] > 0

    def _so_far(self):
        """没做完就停下时，手里有什么。"""
        return Done(False, self.tier or None)

    # 做不下去的三种情形，子类可以改成别的办法
    def _lost(self, place, now):
        """一直看不清。"""
        if place == "panel" and not self._ours():
            return self._leave(now)                         # 本来就不信它，退出去就行
        self.shut_out = place in ("", "world") and not self.shown and not self.tier
        raise _Stop({"world": "画面时认得出、时认不出", "map": "读不出这是哪张图、现在是哪一档", "panel": "看不清小球和下面的字"}.get(place, ""))

    def _spent(self, step, now):
        """这一步发满了次数还没成。"""
        key = s.key_for("map", self.keys).upper()
        self.shut_out = self._scene in s.WORLD and not self.shown and not self.tier
        raise _Stop(f"{step}试了 {TRIES} 次都不行",
                    f"请在游戏的 设置 → 按键 里看看「地图」是不是 {key}，不是就改回 {key}，再点继续。" if self._scene in s.WORLD else "")

    def _refused(self, why):
        """游戏弹了拒绝的提示。"""
        raise _Stop(f"游戏提示{why}", "请换个地方，再点继续。" if self._scene in s.WORLD else "")

    # ---- 发一次 ----

    def _send(self, step, move, proof, now, early=0., late=WAIT_S):
        """proof(在哪, 看到了什么) 成立才算这一步做成了；early 秒以内看到的不算数，late 秒还没有就重来。"""
        if self.tries[step] >= TRIES:
            return self._spent(step, now)
        self.tries[step] += 1
        self._sent, self._stale = (step, proof, now, early, late), self._said
        self._view, self._same = None, 0                    # 证据要从新的画面里看
        return move

    def _open_map(self, now):
        key = s.key_for("map", self.keys)
        self.tries[OPENED] += 1
        return self._send(f"按 {key.upper()} 打开大地图", Press(key), lambda place, got: place == "map", now)

    def _open_panel(self, now):
        return self._send(OPENING, Tap(*BUTTON, "等级按钮"), lambda place, got: place == "panel", now)

    def _pick(self, panel, level, now):
        """让第 level 档滑到中间；隔着两档以上的，先滑过去两档。只是选中，还没有切换。"""
        seat = max(-2, min(2, level - panel.middle))
        level = panel.middle + seat
        return self._send(f"点第 {level} 档", Tap(SEATS[seat], SEAT_Y, f"第 {level} 档"), lambda place, got: place == "panel" and got.middle == level, now)

    def _leave(self, now):
        """关掉眼前这一层。在面板上按 Esc 没有实机样本：只关面板、连地图一起关，两种都算离开了。"""
        here = self._view[0]
        name = {"panel": "关掉等级面板", "map": "关掉大地图"}[here]
        return self._send(name, Press(s.key_for("back", self.keys)), lambda place, got: place != here and place in ("map", "world"), now,
                          late=SOON_S if here == "map" and self.tries[APPLYING] else WAIT_S)


class ReadTier(_Job):
    """读档位。value 是（现在第几档，能选的几档）；能选的看不出就是 None，不影响前一半，message 说为什么。"""

    def __init__(self, region="", *, options=True, **more):
        super().__init__(region, **more)
        self.options, self.kinds, self._why = options, {}, ""       # 还要不要看能选哪几档；已经看到的每一档；没看成是为什么

    def _so_far(self):
        return Done(True, (self.tier, None)) if self.tier else Done(False)

    def _learn(self, place, got):
        if place == "map":
            self.tier = got
        elif place == "panel" and self._ours():
            self._why = ""                                  # 面板开了，前面被拒绝的那一次不算了
            self.kinds.update((level, kind) for level, kind in got.kinds if self.kinds.get(level, UNCLEAR) == UNCLEAR)
        if self.tier and not (self.options and self._beyond()):
            levels = self._open()
            self._answer = Done(True, (self.tier, levels or None), "", "" if levels else self._why)

    def _go_on(self, place, got, now):
        if place == "map":
            return self._open_panel(now)
        return self._pick(got, self._beyond(), now) if self.options and self._ours() else self._leave(now)

    def _open(self):
        return tuple(sorted(level for level, kind in self.kinds.items() if kind == OPEN)) if self.options else ()

    def _beyond(self):
        """还要把哪一档点到中间。一次只看得到左右各两档：先看最低、最高那一档的外面，再看小球认不出的，点到中间看名字和状态就知道。都清楚了返回 0。"""
        levels = self._open()
        if not levels:
            return 1                                        # 一档都还没看到
        low, high = levels[0], levels[-1]
        if low > 1 and low - 1 not in self.kinds:
            return low
        if high < len(s.TIERS) and high + 1 not in self.kinds:
            return high
        return min((level for level, kind in self.kinds.items() if kind == UNCLEAR), default=0)

    def _skip(self, now, why):
        """面板那一半只能看到这里。还认不出的当没解锁；两头没看全的，整张单子都不报。档位在大地图上照样读得到。"""
        self.kinds = {level: LOCK if kind == UNCLEAR else kind for level, kind in self.kinds.items()}
        if self.options and self._beyond():
            self.options, self._why = False, f"{self._why or why}，能选哪几档没看到。"
        self._clear = now
        return self._leave(now)

    def _lost(self, place, now):
        if place == "map" and self.tries[OPENED]:           # 自己开的地图自己关。停在这里的话，群落循环当成走错了画面，关掉以后又从头读起
            self._answer = self._answer or (self._so_far() if self.tier else       # 先看清过第几档，后来那行字才没了的：按钮明明在，不能说没看到
                                            Done(False, None, "unseen", "大地图左上角没看到世界等级。") if self.shown else Done(False, None, "", "大地图上读不出是哪张图。"))
            self._clear = now
            return self._leave(now)
        return self._skip(now, "看不清等级面板") if place == "panel" and self._ours() else super()._lost(place, now)

    def _spent(self, step, now):
        return self._skip(now, f"{step}试了 {TRIES} 次都不行") if step.startswith("点") else super()._spent(step, now)

    def _refused(self, why):
        if not self.tier:
            super()._refused(why)
        self._why = f"游戏提示{why}"                        # 比如正在战斗，不让开面板。多半一会儿就好，照没点成再试


class SetTier(_Job):
    """切到第 target 档。value 是切完以后在大地图上读回来的档位，不是点完就算。
    没解锁 note 是 locked，冷却是 cooling（游戏没写还要多久，value 是 None）；这两种也先回到大世界再报。"""
    here = {**HERE, "battle": "world"}                      # 正在打的时候地图也打得开，换不成再说。首领战不试：站着挨打，换不成也飞不开

    def __init__(self, target, region="", **more):
        if target not in range(1, len(s.TIERS) + 1):
            raise ValueError(f"没有第 {target} 档")
        super().__init__(region, **more)
        self.target, self.name = target, s.TIER_NAMES[target - 1]

    def _ours(self):
        return not self.region or super()._ours()           # 没说是哪张图的，就在眼前这块面板上切

    def _learn(self, place, got):
        if place == "map":
            self.tier = got
            if got == self.target:
                self._answer = Done(True, got)
        elif place == "panel" and self._ours():
            if any(kind == LOCK and level <= self.target for level, kind in got.kinds):      # 一档一档解锁的，前面有锁后面就都没解锁
                self._answer = self._locked()
            elif (self.target, NONE) in got.kinds:
                self._answer = Done(False, None, "", f"这张图没有「{self.name}」这一档。")

    def _go_on(self, place, got, now):
        if place == "map":
            if self.tries[APPLYING] >= TRIES:
                return self._give_up(f"「启用该难度」点了 {TRIES} 次，还是「{s.TIER_NAMES[got - 1]}」。", now)
            return self._open_panel(now)
        if not self._ours():
            return self._leave(now)                         # 先回大地图核对图名
        if got.middle != self.target:
            return self._pick(got, self.target, now)
        if got.state == NOW:
            return self._leave(now)                         # 面板说就是这一档，和大地图上读的不一样：回去再读一次
        self.tier = 0                                       # 点了以后，之前读到的就不算数了
        return self._send(APPLYING, Tap(*ENABLE, "启用该难度"), lambda here, level: here == "map" and level == self.target, now,
                          early=FX_S, late=FX_S + WAIT_S)

    def _give_up(self, why, now):
        """点了没用：面板和地图自己关掉再说，别让他挨着打一层层关。拒绝的提示一闪就过，没看到的也会走到这里。"""
        self._answer = Done(False, self.tier or None, "", f"{why}要是旁边有奇波在打你，先脱战再换。")
        return self._leave(now)

    def _spent(self, step, now):
        if self._answer is None and step.startswith("点"):
            return self._give_up(f"{step}试了 {TRIES} 次都不行。", now)
        return super()._spent(step, now)

    def _locked(self):
        return Done(False, None, "locked", f"「{self.name}」还没解锁。")

    def _refused(self, why):
        if "冷却" in why:
            self._answer = Done(False, None, "cooling", f"{why}。")
        elif "没解锁" in why:
            self._answer = self._locked()
        elif "战斗中" in why:
            self.chased, self._answer = True, Done(False, None, "", CHASED)
        elif self._scene in s.WORLD:                        # 连地图都打不开，没有什么要关的
            super()._refused(why)
        else:
            self._answer = Done(False, None, "", f"游戏提示{why}。")
