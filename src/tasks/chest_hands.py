"""捡每天刷新的宝箱：一处一处飞到上空看有没有，有就落到旁边，认清了「宝箱」才按 F，记账。约定见 docs/spec/chests.md。

没有图标、没有米数，去了才知道有没有。认不清的一律记「没看清」，绝不当成没有；付费画面、要花东西的框、眼前有血条、自己的奇波没收好，都不按。
从上面下不去的从旁边进去（side_way），那边看不见光圈，照定位进，落地认字。
认箱子、认掉落的眼睛在 src/kibo/chest_look.py。按下去以后的样子 2026-12-24 实机看过（一箱真的、两只宝箱怪），见 result()。"""
from __future__ import annotations

import math
import time
from collections import Counter, namedtuple
from dataclasses import replace
from itertools import groupby
from types import SimpleNamespace

from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException
import cv2

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import boss_territory, chest_book, chest_pick, consent, egg_pick, egg_tour, look_down, no_go, server_trial, servers, side_way
from src.kibo.ai_control import Paying
from src.kibo.battle import play
from src.kibo.battle.hud import BattleHud
from src.kibo.channel import work
from src.kibo.chest_book import FAILED, MAYBE, MIMIC, MIMIC_ONLY, NONE, OPENED, SEEN, UNSURE
from src.kibo.egg_pick import (AHEAD, AIMS, BLANKS, CALM_S, DOWN, EARLY_S, GATHER, HIGH_M, OFFER_S,
                               SPECIAL, STRAYED, TAKES, TURNS, UPS)
from src.kibo.game_launcher import LaunchPaused
from src.kibo.route import Waypoint, angle_diff, bearing
from src.kibo.run_index import COSTS, SHUT, day_of
from src.kibo.run_summary import FOUND, BackfillEnd
from src.kibo.spot_approach import press_seconds
from src.tasks import clear_hands, hunt_hands
from src.tasks.hunt_hands import PAUSED, _paused
from src.tasks.KiboRouteTask import CATCHING, CHESTING, HITTING, MIMICS, ON_MIMIC, REGION_NAMES, TERRITORY_FILE, KiboRouteTask, _EggHands, _transfer_data

FIRST = CHESTING                 # 第一次用要点头，记在 consent 里
PRESSED, PAID, UNREAD, LATE = "按了", "付费", "没认清", "没按"
THERE = "有"                     # chest_look.judge 说的另外两种就是 NONE、UNSURE
LOST_HEIGHT = "人有多高算不准，没敢下去"
SEALED = "边界或禁飞区限制", "空气墙", "挡着，进不去", "没飞进去", "没有进去"         # 飞不进去的，传送走再来也一样。后三句是 side_way.py 说的，里头已经试过两回
FLICKER = "先看到有，再看又没有了"
UNCLEAR = "到了上面，没看清有没有"
LEAVES, TOO_FAR = "宝箱头上有树，没看清有没有", "够不着宝箱"
OWED = "照今天的名额算，那里应该有一个"           # 写在没看清的缘故后面；可能是有人先开过别的，所以不说一定
ASIDE_NONE = "从旁边进去了，没看到宝箱"          # 不说今天没有：没有图标，平着也认不出光圈，可能是差了一两步
LEAFY = "叶子挡着"               # 别的都看清了，只差宝箱头上有树：看见的可能是叶子
FIGHTS = chest_book.HIT_OR_CATCH          # 「打掉」「抓」的手（chest_mimic.py）写好、看过它跳出来的录像以后再打开。没打开都当「不管它」

WAIT_S, LOOKS = 3., 3            # 到了上空等这么久才许说没有；每个方向要看清几眼
ASIDE = 0, 30, -30, 180          # 依次从哪几面看，离蝴蝶正面多少度。正面看得见身子下面一大块；背后只露一条缝，两侧翅膀正好盖在宝箱上（照 200 张照片量的）
SHIFT_M, STEP_M, TWO = 4., 2., (0, 180)      # 没看清的，就地升或降这么多、往宝箱那边挪这么多，再从正面、背后看一回
SPIN = 2.4                       # 停着转镜头，坐骑不跟着转；往前飞才慢慢转过来，每秒差的角度剩 e 的负 2.4 次方。29 趟对过，平均差 2 度，最多 12 度
FACE_DEG = 12.                   # 离正面不到这么多度就不转了
CAMERA_M, ROOF_M, LEAF_M = 4., 1.5, 2.       # 低头时镜头比人高这么多；看宝箱上头、落脚点身边这么大一圈有没有树
LIGHT = 40                       # 刚冒出来是一团金白光，最多多看这么多眼等它变成光圈
NEAR_M, SURE_M = 6., 4.          # 水平离它这么近、推算的高度误差不到这么多，才许说没有
RIGHT_THERE_M = 1.               # 光圈离该在的地方这么近，几面加起来看见两眼就算（和 chest_look.BESIDE_M 是一个意思）
AGREE_M, SETTLED_M = 2., 1.5     # 光圈量的高度和账上差到这么多（高的时候差两成）就改账；改完当它误差这么大
REREAD_M, REREAD_SHARE = 5., .3  # 改完账升降过再看，光圈和账还差到这么多，就是有一眼认错了
CLOSE = "够得着"                  # _down 说的：还骑着就已经写着「宝箱」了
TWICE = "两头对过"                # _down 说的：没再挪过，隔着 3 米以上的两头都看见它在原处，最后一眼也看见了
BLIND, MOVED_M, LOWER_M = 3, 1.5, 3.     # 对准以后最多连着几回看不见还照上一眼往下降；同一只前后两眼最多差几米；降了这么多还看见它在原处，高度就是准的
QUIET_S, QUIET_MOST = 2., 5.     # 旁边连着这么久看清了没有特殊奇波才下去；最多看这么久
SIDE_SURE_M, SIDE_STEPS = 3., 9  # 从旁边进的，推算的高度误差要在这以内；下来以后朝箱子最多挪几下
STOP_M, FAR_M = 7., 10.          # 停在箱底往上这么高下坐骑（没有摔落伤害，再低翅膀就把箱子盖严了）；还高的先降到这么高再看一眼
CLOSE_M, CLOSE_SHARE = 1., .15   # 离落脚点偏到这么多才挪。提示两三米内就出来，挪一下自己就有一两米的出入：捡蛋那样求准，越挪越偏（2026-12-24 实机）
ON_TOP_M = .8                    # 正要落在箱子头上的，还是要挪开
LOW_OFF_M, OUT_M = 1.4, 2.2      # 已经很低了还偏这么多：升回去再对；对了几回还偏过后面这个数就不下去
SWAP_M = 1.6                     # 转半圈以后前后左右没有正好反过来，差这么多就是高度不对
EXACT_M, EXACT_DEEP_M = 1., 3.   # 位置差不到 1 米的，深浅差到 3 米也算对上；偏出高度错的那个方向 1 米以上的，不是高度的错
NUDGES, PLUCKS = 5, 2            # 够不着的时候朝箱子最多挪几下；挡在前面的花草最多采几次
LOOT_S = 6.                      # 按下去以后看这么久：掉落一秒左右就开始冒，前后七秒
BARS_S = .1                      # 按下去以后隔这么久看一张有没有血条，看见就不等了：站着就是挨打
COST_LOOKS, BACK_LOOKS = 3, 6    # 按完看几眼有没有冒出要花东西的框；关掉以后最多看几眼回没回到大世界
LAPS = 4                         # 一张图最多排几圈
OPEN_S, EMPTY_S = 75., 60.       # 有宝箱的、空的一处各要多久，不算路上。2026-12-24 实机一处平均不到 2 分钟，看不清的要看两回
PAUSED_S = .3
TROUBLE = (egg_pick.Miss, RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, cv2.error)
SAID = {OPENED: "开了", NONE: "今天没有", MIMIC: "是宝箱怪"}


class Miss(egg_pick.Miss):
    """这一处没弄成，话是给用户看的。state 记哪一种；again：传送走再来一回还有没有用。extra：再来的那一回不占名额。"""

    def __init__(self, why, state=UNSURE, again=True, extra=False):
        super().__init__(why, extra=extra)
        self.state, self.again = state, again


class Unseen(Miss):
    """在上空看过了，没看清有没有。adrift：人有多高已经说不准，下一处先传送走。"""

    def __init__(self, why, again=True, adrift=False):
        super().__init__(why, again=again)
        self.adrift = adrift


class Fighting(Miss):
    """正要按 F，眼前有血条。"""


class Paid(Exception):
    """冒出付费画面。出口自己已经按过一次 Esc，这里一下都不许再按。"""


class Spend(Exception):
    """冒出要花东西的框。back：关掉以后回到大世界了没有。"""

    def __init__(self, back):
        super().__init__(COSTS)
        self.back = back


# ---- 能不能开始 ----

def eyes():
    """认箱子的眼睛，读不进来是 None。"""
    try:
        from src.kibo import chest_look
    except ImportError:
        return None
    return chest_look


def open_now(task):
    """这一样开通了没有。没开通的时候，给用户看的话里都不提它的名字。"""
    return eyes() is not None and (chest_book.READY or task.chest_only is not None)


def barred(task) -> str:
    """现在为什么不能去捡，能去是空串。后台桌面、自己的桌面都能捡。"""
    if not open_now(task):
        return "这一样还没开通，没有开始。"
    if not consent.given(*FIRST):
        return "让软件自己去捡宝箱，第一次要你点头：在新界面左边的「每天刷新」点「去捡宝箱」"
    return ""


def mimic(task):
    """碰到宝箱怪怎么办：leave 不管它、hit 打掉、catch 抓。每去一处以前现读；没点过头的、条件不够的，都当「不管它」。"""
    if vars(task).get("_game_lang") in servers.NAMES:           # 外服先试的时候只跑开
        return "leave"
    picked = next((code for code, name in MIMICS.items() if name == task.config.get(ON_MIMIC)), "leave")
    able = {"leave": True, "hit": consent.given(*HITTING), "catch": bool(task._chest_cards) and consent.given(*CATCHING)}
    return picked if FIGHTS and able[picked] else "leave"


# ---- 眼睛和手 ----

def swing(body, turned=0., pushed=0.):
    """身子比镜头往右转了多少度：镜头转了 turned 度、往前按了 pushed 秒以后。"""
    return ((body - turned + 180) % 360 - 180) * math.exp(-SPIN * pushed)


_pauses = clear_hands.pauses


class ChestHands(_EggHands):
    """捡宝箱用的眼睛和手。飞、转、下坐骑、认右边那几行和捡蛋是同一套；按键自己分清付费、没认清，不像捡蛋那样吞成一句日志。
    一处用一双：从拿起来到现在停过的，不管继续了没有，等一下、动一下都会抛 Halted。"""
    place = "宝箱旁边"
    JOB, PICKED = servers.CHEST, ("宝箱", "银质宝箱")
    tapped = False                              # 这一处按过 F 了：跳出来的可能是宝箱怪

    def __init__(self, task, nav, state, region, look):
        super().__init__(task, nav, state, region)
        self.look, self.say = look, lambda text: task.log_info(f"捡宝箱：{text}")
        self.sleep, self.pauses = self._nap, _pauses(task)
        self.stood = None                       # 看清了自己就站在箱子旁边：在哪、多高，下一程从这里起飞
        self.body = 0.                          # 身子比镜头往右转了多少度。飞过来的时候是一致的
        self.at = self.camera = None            # 最近一次认出来的位置、镜头朝哪
        self.fresh = False                      # 位置是这一眼认出来的，不是记着的
        self.roof, self.seen = math.inf, False  # 宝箱上头多高有树、屋檐；这一回看没看到过光圈

    def awake(self):
        """按过暂停、自己的桌面上切走过，就抛 Halted，从这一处重来：停着的时候他可能把人挪开、把奇波放出来了，前面看清的都不作数。
        框架碰到暂停不出声：等的时候照常数完，取画面的时候卡到继续再往下走。所以停过又继续了的也要认得出。"""
        if _paused(self.task) or _pauses(self.task) != self.pauses:
            raise work.Halted(PAUSED)

    def _nap(self, seconds):
        steps = max(1, math.ceil(seconds / .1 - 1e-6))
        for _ in range(steps):
            self.awake()
            self.task.sleep(seconds / steps)
        self.awake()

    def turn(self, degrees):
        self.awake()
        super().turn(degrees)
        self.body = swing(self.body, turned=degrees)
        if self.camera is not None:
            self.camera = (self.camera + degrees) % 360

    def forward(self, seconds):
        self.awake()
        super().forward(seconds)
        self.body, self.at = swing(self.body, pushed=seconds), None

    def where(self):
        """悬着没动的时候，小地图一时认不出来就还是刚才那里。2026-12-24 实机：宝箱明明在画面里，位置认不出，四面全白看了。
        记着的只许拿来认「有」：黑屏、弹出页面的时候也认不出位置，那时候的「没有」不算数。"""
        here = super().where()
        self.at, self.fresh = here or self.at, here is not None
        return self.at

    def in_world(self):
        """眼前还是大世界，没黑屏、没开着页面。"""
        return bool(self.task._still_in_world())

    def yaw(self):
        """镜头朝哪。转过镜头以后小地图箭头指的还是身子，要把差的那几度减掉：直接当成镜头，四面都会在同一个地方找。"""
        fix = self._fix()
        if self.nav.direction.yaw is not None:
            self.camera = self.nav.direction.yaw
        elif fix is not None and fix.heading is not None:
            self.camera = (fix.heading - self.body) % 360
        return self.camera

    def lift(self, way, seconds):
        self.awake()
        return super().lift(way, seconds)

    def face(self, way):
        self.awake()
        super().face(way)

    def look_down(self):
        self.awake()
        super().look_down()

    def level(self):
        self.awake()
        super().level()

    def scan(self):
        self.awake()
        super().scan()

    def dismount(self):
        super().dismount(going=self.mind)

    def note(self, **fields):
        super().note(**{f"chest{key[3:]}" if key.startswith("egg") else key: value for key, value in fields.items()})

    def now(self):
        return time.monotonic()

    def mind(self):
        """不该再往下做的当场停：按过暂停、用户收回了同意、认出是外服。"""
        self.awake()
        _mind(self.task)

    def rings(self):
        frame = self.task.next_frame()
        return None if frame is None else self.look.rings(frame, self.body)

    def sigma(self):
        return self.nav._exact_book().sigma if self.nav._exact() is not None else math.inf

    def settle(self, height):
        """照光圈量出来的改高度账。"""
        self.nav._exact_book().anchor(height, sigma=SETTLED_M)

    def quiet(self):
        """旁边有没有特殊奇波：连着看清 2 秒没有是 True，有是 False，看不清是 None。"""
        watch, until = play.Lookout(keep=False), self.now() + QUIET_MOST
        while self.now() < until:
            frame = self.task._new_frame(.6)
            if frame is None:
                self.sleep(.1)
                continue
            t = self.now()
            watch.far(frame, t)
            says = watch.glance(frame, t)
            if says == play.FOUND:
                return False
            if says == play.NONE and watch.clear_for(t) >= QUIET_S:
                return True
        return None

    def clear(self):
        """按过 F 以后冒出来的血条可能是宝箱怪的，不打：照老规矩，不再按，走开。"""
        self.awake()
        return not self.tapped and super().clear()

    def kibo_in(self):
        """自己的奇波收好了没有，看不清不算。和打群落开打以前是同一眼。"""
        return hunt_hands.HuntPort._kibo_in(SimpleNamespace(task=self.task, hands=self))

    def foes(self):
        """眼前有没有血条，看不清是 None。打起来以后 F 是合击，不是开箱。"""
        reader = BattleHud()
        for _ in range(3):
            if (frame := self.task._new_frame(.6)) is not None:
                fighting, foes = reader.read(frame, self.now(), fast=False).in_battle, reader.hud.foes
                if foes:
                    return True
                if foes is not None and fighting is not True:
                    return False
            self.sleep(.2)
        return None

    LOOT = .02, .585, .30, .815

    def loot(self):
        """左边冒出来的掉落，一样一行。"""
        return tuple(str(box.name) for box in self.task.ocr(*self.LOOT) or ())

    def bitten(self):
        """眼前这一张里有没有血条。宝箱怪一跳出来就往镜头外面飞，血条只露零点几秒，所以一张一张看，不等三张。"""
        frame = self.task.next_frame()
        reader = vars(self).setdefault("_bars", BattleHud())
        return frame is not None and bool(reader.read(frame, self.now(), fast=False).in_battle or reader.hud.foes)

    def world(self):
        """人在大世界里，没开着页面、没弹框。"""
        frame = self.task.next_frame()
        return (frame is not None and bool(self.task._world_hud(frame))
                and hunt_hands.Senses().scene(hunt_hands.RouteHands(self.task, None), frame) == "world")

    def here(self):
        """整屏的字认不出是哪一屏的时候再看两样：小地图或技能栏在，右边那一列能按 F 的也在。开着页面、弹着框的时候，这两样不会一起有。
        2026-12-24 实机：人就站在箱子跟前、写着「宝箱」，连着三眼都说不是大世界。"""
        return bool(self.task._still_in_world()) and bool(self.offers())

    def words(self):
        """整屏的字，一块一块的。外服的连原来的字一起给，查要不要花东西用（chest_look.costs）。"""
        boxes = self.task.ocr(frame=self.task.next_frame()) or ()
        return [box.name for box in boxes] + [getattr(box, "raw_name", "") for box in boxes if self.abroad]

    def press(self, key, same=None):
        """按一下，返回 PRESSED、PAID、UNREAD。停止、号被退出来的照样往外抛。
        same(右边那几行)：出口认完整屏、真要发键的那一刻再看一眼，说假的就不按，返回 LATE。"""
        def still(frame):
            self.awake()
            return same(self.offers(frame=frame))
        self.awake()
        self.task._went = False
        try:
            said, receipt = self.task._guarded_key(key, **({"still": still} if same else {}) | self.aim(key, same and (lambda rows: self.awake() or same(rows))))
        except Paying as error:
            self.say(str(error))
            return PAID
        except ValueError as error:
            self.say(f"按 {key.upper()} 时：{error}")
            if self.abroad and not self.task._went:                    # 外服拦在按下去以前的，都是没按
                return LATE
            return PAID if "检测到「" in str(error) or "氪金" in str(error) else UNREAD
        if receipt.get("late"):
            return LATE
        return PAID if said.startswith("检测到") else PRESSED

    def release(self):
        hunt_hands.RouteHands(self.task, None).release()


# ---- 去一处 ----

def _leaves(ground, xy, height, far):
    """以这一点为中心这么大一圈里，比 height 高的东西各从多高开始（树枝、树干、屋檐、石头）。"""
    wx, wz = ground.data.world(*xy)
    spots = [(0., 0.)] + [(r * math.sin(k * math.pi / 4), r * math.cos(k * math.pi / 4)) for r in (far / 2, far) for k in range(8)]
    return [lo for dx, dz in spots for lo, hi in ground.data.solids.intervals(wx + dx, wz + dz) if hi > height]


def _roof(ground, spot):
    """宝箱上头的树、屋檐离箱底最低多高，没有是无穷大。从它上面往下看，看见的是叶子，不能说没有宝箱。"""
    return min((lo - spot.height for lo in _leaves(ground, (spot.x, spot.y), spot.height, ROOF_M) if lo > spot.height + CAMERA_M), default=math.inf)


def _open_sky(ground, feet):
    """落脚点里身边、头顶有树的排到后面：下坐骑会挂在树底下，看不见也够不着（2026-12-24 实机）。别的先后不变。"""
    return tuple(sorted(feet, key=lambda foot: bool(_leaves(ground, foot[:2], foot[2] + chest_pick.TALL_M, LEAF_M))))


def visit(port, look, spot, feet, ways, scale):
    """到了一处附近以后的全部：停到上空看有没有，落到旁边，认字，按 F。返回 chest_book 里的一种，没弄成抛 Miss。
    feet 是能落脚的 ((x, y, 高), …)，ways 是能跑开的方向（度），都是好的在前。look 是眼睛（chest_look）。"""
    def over():
        egg_pick._over(port, (spot.x, spot.y), spot.height, scale)
        z = port.height()
        if z is not None and z - spot.height < HIGH_M - 1.:      # 已经在正上方、只是太低的，那边不管：太低了光圈会出画面
            port.lift(1, port.seconds(1, spot.height + HIGH_M + 2. - z))
            port.sleep(CALM_S)

    over()
    if (ring := _twice(port, look, spot, scale)) is None:
        return NONE
    for left in (1, 0):                                 # 推算的高度会差几十米，照光圈改过来，再停到该停的高度重看，两眼对得上才下去
        if not _off(port, look, spot, ring):
            break
        port.settle(spot.height + _place(look, ring)[2])
        port.level()
        over()
        ring = _twice(port, look, spot, scale, True)    # 再看不见会自己抛：看到过的不说没有
        if not _off(port, look, spot, ring, REREAD_M, REREAD_SHARE):
            if _off(port, look, spot, ring):            # 只差一点：光圈宽窄量得有出入。没有摔落伤害，照光圈的来
                port.settle(spot.height + _place(look, ring)[2])
            break
        if not left:
            raise Miss(LOST_HEIGHT)
    _keep_clear(port)
    if not feet:
        raise Miss(chest_pick.NO_FOOT, again=False)
    foot = feet[0]
    right, ahead, beside, sure = _down(port, look, spot, foot, scale)
    right, ahead, beside = _half_turn(port, look, spot, (right, ahead), beside, foot, ways, scale, sure)
    moves = egg_pick._towards(*beside)
    return _get_off(port, look, spot, foot, [*moves, *TURNS[1:], *egg_pick._towards(right, ahead)[:NUDGES - len(moves)]])


def _get_off(port, look, spot, foot, moves):
    """下坐骑，收好自己的奇波，照 moves 朝那几边挪，认清了就按。"""
    port.mind()
    port.dismount()
    if port.mounted() is not False:
        raise Miss("下不了坐骑")
    port.sleep(EARLY_S)
    fought = port.clear()                               # 普通奇波追着打的先打掉。打过一场，镜头转过了，朝哪边挪不作数
    if not port.kibo_in():
        raise Miss("没看清自己的奇波收没收")
    return _open(port, look, spot, foot, [*TURNS[1:]] if fought else moves, fought)


def visit_side(port, look, spot, scale):
    """从上面下不去的：从旁边开着的那一面平着飞进去。每天的宝箱没有图标，全照定位和推算的高度；进去了没看到字的只能说没看清。"""
    def where(port, spot, scale, yaw):
        for _ in range(egg_pick.LOST):                  # 没有图标可找，换人、转镜头都没用，只等位置回来
            at, z = port.where(), port.height()
            if None not in (at, z):
                return *_turned((spot.x - at[0]) * scale, (at[1] - spot.y) * scale, yaw), z - spot.height
            port.sleep(.25)
        raise Miss("进去的路上认不出自己在哪")

    def ready():
        if port.sigma() >= SIDE_SURE_M:
            raise Miss(LOST_HEIGHT)
        if not (calm := port.quiet()):
            raise Miss("看不清旁边有没有特殊奇波" if calm is None else SPECIAL, again=calm is None)

    try:
        box = side_way.enter(port, spot, spot.side, scale, where, lambda: _close(port, look), ready)
    except side_way.Shut as miss:
        raise Miss(str(miss), again=False) from None    # 里头已经退出来再试过一回
    foot = *spot.side.at(spot, scale, 0.), spot.height
    try:
        return _get_off(port, look, spot, foot, [*egg_pick._towards(*box, SIDE_STEPS), *TURNS[1:]])
    except Miss as miss:
        if str(miss) != TOO_FAR:
            raise
        raise Miss(ASIDE_NONE, again=False) from None


def _close(port, look):
    """还骑着的时候，右边已经写着「宝箱」：够得着了，不用再对准，下坐骑就行（2026-12-24 实机看到的）。"""
    return look.named(port.offers()) == "box"


_turned = side_way.turned


def _place(look, ring):
    """光圈在人的 (右边几米, 前面几米, 下面几米)。箱子多大是固定的，看它多宽就知道多远。"""
    below = look.depth(ring)
    return *look_down.offset(ring.u, ring.v, below), below


def _off(port, look, spot, ring, metres=AGREE_M, share=.2):
    z = port.height()
    below = _place(look, ring)[2]
    return z is None or abs(z - spot.height - below) > max(metres, share * below)


def _face(port, aside=0.):
    """镜头转到蝴蝶正面，再偏过去 aside 度：身子下面那一块翅膀盖不着。本来就差不多的不转，返回假。"""
    turn = (port.body - aside) % 360 - 180
    if abs(turn) <= FACE_DEG:
        return False
    port.turn(turn)
    port.sleep(CALM_S)
    return True


def _look(port, look, spot, scale):
    """低头看一眼：(有、没有、没看清, 光圈, 光圈是不是就在该在的地方)，没有画面是 None。"""
    rings = port.rings()
    if rings is None:
        return None
    at, yaw, z, sigma = port.where(), port.yaw(), port.height(), port.sigma()
    if at is None or yaw is None:
        return UNSURE, None, False
    dx, dz = _turned((spot.x - at[0]) * scale, (at[1] - spot.y) * scale, yaw)
    below, sigma = (HIGH_M, math.inf) if z is None else (max(1., z - spot.height), sigma)
    says, ring = look.judge(rings, dx, dz, below, sigma, port.fresh)
    port.note(chest_says=says, chest_off=[round(dx, 1), round(dz, 1)], chest_below=round(below, 1), chest_body=round(port.body), chest_fresh=port.fresh, chest_sigma=round(min(sigma, 99.), 1),
              chest_ring=ring and [round(ring.u, 3), round(ring.v, 3), round(ring.wide, 3)])
    port.seen |= says == THERE and ring is not None
    if says == NONE and (math.hypot(dx, dz) > NEAR_M or sigma >= SURE_M or not look.clear(*look_down.project(dx, dz, below))
                         or not port.fresh or not port.in_world()):
        says = UNSURE
    if says == NONE and below + CAMERA_M > port.roof:
        says = LEAFY
    return says, ring, ring is not None and math.dist(_place(look, ring)[:2], (dx, dz)) <= RIGHT_THERE_M


def _twice(port, look, spot, scale, again=False):
    """低头看；没看清、闪了一眼又没了的，就地换个高度再看一回，不传送走：传送走再来的 23 处，一处都没多开（2026-12-24、25 实机）。
    again：还不行的话，要不要传送走再来。照光圈改过账又看不见的要：多半是账改坏了，得从头量。
    高度账误差已经太大的不挪，传送走重来：不许说「没有」，再看也白看。往下降碰到东西的也是：账改成了脚下的地面，挂在树顶上会低十几米，还显得很准。"""
    try:
        return _see(port, look, spot, scale)
    except Unseen as miss:
        if port.sigma() >= SURE_M:
            raise
        port.still(f"chest_{spot.id}_before")
        why = str(miss)
    port.level()
    if (z := port.height()) is not None:
        high = z - spot.height
        way = (1 if high + SHIFT_M <= min(HIGH_M + egg_pick.BAND_M, port.roof - CAMERA_M) else           # 升到树上面去，看清了空地也只能当叶子
               -1 if high - SHIFT_M >= HIGH_M - 1. else 0)
        if way and port.lift(way, port.seconds(way, SHIFT_M)) and way < 0:
            raise Unseen(why)
    if (at := port.where()) is not None and (yaw := port.yaw()) is not None and at != (spot.x, spot.y):
        port.turn(angle_diff(bearing(*at, spot.x, spot.y), yaw))
    port.forward(press_seconds(STEP_M))
    port.sleep(CALM_S)
    try:
        return _see(port, look, spot, scale, TWO)
    except Unseen as miss:
        raise Unseen(str(miss), again, port.sigma() >= SURE_M) from None


def _see(port, look, spot, scale, sides=ASIDE):
    """低头看它在不在：在的返回光圈，看清了没有是 None，看不清抛 Miss。
    先转到蝴蝶正面看，那边翅膀盖不着；还看不清就换一面。两个方向都看清了三眼空地就算没有；四面里只有一个方向看得清的，那个方向三眼都空也算。
    光圈要连着两眼；就在该在的地方的，几面加起来两眼就算，中间夹着「没有」也不清零。sides 只给两面的是第二回，不用再等 3 秒。
    看到过一眼光圈的，后来再看不见也不说没有。宝箱头上有树的也只看清两面，飞几回看见的都是叶子，不再来。"""
    port.look_down()
    until, bare, leafy, blanks, light, there = port.now() + (WAIT_S if sides is ASIDE else 0.), 0, 0, 0, 0, 0
    for aside in sides:
        _face(port, aside) or port.sleep(CALM_S)
        hits = n = clean = leaves = 0
        while n < LOOKS:
            seen = _look(port, look, spot, scale)
            if seen is None:
                blanks += 1
                if blanks > BLANKS:
                    raise Miss("一直没有画面，看不见下面")
            elif seen[0] == THERE and seen[1] is not None:
                hits, there = hits + 1, there + seen[2]
                if hits > 1 or there > 1:
                    return seen[1]
            elif seen[0] == THERE and light < LIGHT:
                light += 1                              # 还是一团光
            elif seen[0] not in (NONE, LEAFY) or port.now() >= until:         # 飞着时东西出现有延迟，太早的「没有」不算数
                hits, n, clean, leaves = 0, n + 1, clean + (seen[0] == NONE), leaves + (seen[0] == LEAFY)
            port.sleep(.25)
        bare += clean == LOOKS
        leafy += clean < LOOKS == clean + leaves
        if clean == LOOKS and not aside:
            port.still(f"chest_{spot.id}_none")         # 正面的空地照片还太少，说「没有」的都留一张，回来对
        if bare + leafy > 1 and not there:              # 就在该在的地方闪过一眼的，四面看完
            break
    if not bare + leafy:
        raise Unseen(UNCLEAR)
    if port.seen:
        raise Unseen(FLICKER)
    if leafy:
        raise Miss(LEAVES, again=False)
    return None


def _keep_clear(port):
    """旁边有特殊奇波就不下去：打起来会伤着它。"""
    calm = port.quiet()
    if calm is None:
        port.turn(90)
        port.sleep(CALM_S)
        calm = port.quiet()
    if calm is None:
        raise Miss("看不清旁边有没有特殊奇波")
    if not calm:
        raise Miss(SPECIAL, again=False)


def _again(port, look, spot, scale, sides=(None,)):
    """降的路上再找它，几眼都没有是 None。sides：依次从哪几面看，离蝴蝶正面多少度；None 是就照现在这样看。"""
    for aside in sides:
        if aside is not None:
            _face(port, aside)
        for _ in range(LOOKS + 1):
            seen = _look(port, look, spot, scale)
            if seen is not None and seen[0] == THERE and seen[1] is not None:
                return _place(look, seen[1])
            port.sleep(.25)
    return None


def _to_foot(foot, spot, scale, yaw):
    """从箱子到落脚点：镜头的右边、前面几米。"""
    return _turned((foot[0] - spot.x) * scale, (spot.y - foot[1]) * scale, yaw)


def _down(port, look, spot, foot, scale):
    """停到落脚点上空，一段一段降到 7 米。返回箱子在人的 (右边几米, 前面几米)，落脚点还在人的 (右边几米, 前面几米)，和高度是不是两头都对过。
    越低翅膀盖得越多：直着往下降的时候人不挪，看不见就照上一眼的位置算；和上一眼、和账差太多的那一眼多半认错了（里圈、花纹），不信。"""
    ups = blind = 0
    slid = 0.                                           # 上一眼以后往前挪了大约几米：位置是估的，要四面都看一遍，对得松一点
    since, twice = None, False                          # 上次往前挪以后头一眼看见它时多高；那以后两头对过没有
    known, top, sure, fell = None, None, False, 0.      # 上一眼它在人的 (往东, 往北) 几米；那时多高；往前那一下最多扎下去几米
    for _ in range(AIMS):
        port.mind()
        port.sleep(CALM_S)
        z = port.height()
        high = None if z is None else z - spot.height
        low = high is None or high <= FAR_M + AGREE_M
        got = None if low and _close(port, look) else _again(port, look, spot, scale, ASIDE[:1] if known and not slid else ASIDE)
        yaw = port.yaw()
        if got is None and _close(port, look):                      # 高度算错了的也认：写着「宝箱」就是够得着
            at, yaw = port.where(), yaw or 0.
            box = _turned(*known, yaw) if known else (0., 0.) if at is None else _turned((spot.x - at[0]) * scale, (at[1] - spot.y) * scale, yaw)
            dx, dz = _to_foot(foot, spot, scale, yaw)
            return *box, (box[0] + dx, box[1] + dz), CLOSE
        if yaw is None:
            raise Miss("降的时候看不到宝箱了，没有下去")
        if got is not None and high is not None and top is not None:
            slack = max(AGREE_M, .3 * high)
            if not high - fell - slack <= got[2] <= high + slack or known and math.dist(_turned(*got[:2], -yaw), known) > MOVED_M + slid:
                got = None
        if got is not None:
            right, ahead, below = got
            port.settle(spot.height + below)            # 低着头往前会往下扎，按键推不出来
            sure = sure or known is not None and not slid and top - below >= LOWER_M
            since = below if since is None else max(since, below)
            twice = since - below >= LOWER_M
            known, blind, slid = _turned(right, ahead, -yaw), 0, 0.
            top = below if top is None else max(top, below)
        elif known is None or high is None or blind >= BLIND:
            raise Miss("降的时候看不到宝箱了，没有下去")
        else:
            blind += 1
            (right, ahead), below = _turned(*known, yaw), high
        fell = 0.
        dx, dz = _to_foot(foot, spot, scale, yaw)
        aside, front = right + dx, ahead + dz
        away, low = math.hypot(aside, front), below <= STOP_M + 1.
        port.note(chest_aim=[round(aside, 2), round(front, 2)], chest_high=round(below, 1))
        near = .45 if math.hypot(right, ahead) < ON_TOP_M else CLOSE_M
        if not low and away > max(near, CLOSE_SHARE * below if near == CLOSE_M else 0.):
            if abs(turn := math.degrees(math.atan2(aside, front))) > 8:
                port.turn(turn)
            seconds = min(away / AHEAD, (below - STOP_M) / DOWN)
            port.forward(press_seconds(seconds))
            slid, fell, since, twice = min(away, seconds * AHEAD), max(0., seconds * DOWN), None, False
            east, north = _turned(aside, front, -yaw)            # 照推的力气估现在它在哪；看得见就照看见的
            known = known[0] - east / away * slid, known[1] - north / away * slid
        elif low and away > LOW_OFF_M and ups < UPS:
            ups += 1
            port.lift(1, port.seconds(1, FAR_M + 1. - below))
        elif low and away > OUT_M:
            break
        elif low:
            return right, ahead, (aside, front), TWICE if twice and not blind else sure or not blind      # 最后一眼是亲眼看见的，远近是照光圈量的，也信
        else:
            port.lift(-1, port.seconds(-1, below - (STOP_M if below <= FAR_M + 2. else FAR_M)))
    raise Miss("对不准宝箱旁边那块平地，没有下去")


def _half_turn(port, look, spot, box, beside, foot, ways, scale, sure=False):
    """转半圈再看一眼：高度对的话，前后左右正好反过来。那边被翅膀盖着就再转 120 度看，照转过的角度比。
    两边都看不见的，照 _down 说的信不信（sure）。两头对过的（TWICE），看到的那一眼偏得不像高度的错，也信它：高度算错，两眼都只在各自镜头的前后偏，
    换到一起，差只会落在一个方向上（转 180 度就是前后，300 度是斜着的）；偏到这个方向外面去的，是翅膀上的花纹。
    对上了，把镜头摆到背朝要跑的那一边。box、beside 是 _down 给的，返回同样两样，照现在的镜头算。"""
    yaw, wrong, turned, tall = port.yaw(), None, 0, False       # wrong：对不对得上，一眼都没看见是 None；tall：对不上的里面，有没有像是高度算错的
    for turn, most in () if sure == CLOSE else ((180, SWAP_M), (120, SWAP_M * .6)):        # 一共转了 300 度，等于往回 60 度，还在正面看得见的边上；高度错出来的偏差小一半，看偏的那一点不变
        port.turn(turn)
        port.sleep(CALM_S)
        turned += turn
        seen, z = _again(port, look, spot, scale), port.height()
        apart = None if seen is None else math.dist(_turned(*box, turned), seen[:2])
        if seen is not None and z is not None and abs(seen[2] - (z - spot.height)) > max(AGREE_M, .3 * seen[2], EXACT_DEEP_M if apart <= EXACT_M else 0.):
            seen = None                                         # 认成里圈、翅膀上的花纹了。位置分毫不差的，深浅量得松一点（102107 头一回差 2.7 米，白飞一趟）
        if seen is not None:
            wrong = apart > most
            (right, ahead), (back, up) = _turned(*box, turned), _turned(0., 1., turned)
            off, way = (seen[0] - right, seen[1] - ahead), (-back, 1. - up)
            tall |= wrong and abs(off[0] * way[1] - off[1] * way[0]) <= EXACT_M * math.hypot(*way)
        if wrong is False:
            break                                               # 对不上的再换一面看：多半是这一眼认偏了。换了一面看不见，还是对不上
    if sure == TWICE and wrong and not tall:
        wrong = None
    box, beside = _turned(*box, turned), _turned(*beside, turned)
    if sure != CLOSE and (yaw is None or (not sure if wrong is None else wrong)) and not _close(port, look):
        raise Miss(LOST_HEIGHT)
    turn = 0.
    if ways and yaw is not None:
        out = math.degrees(math.atan2(foot[0] - spot.x, spot.y - foot[1])) % 360
        way = next((way for way in ways if abs(angle_diff(way, out)) <= 90), ways[0])       # 别从箱子头上跑过去
        turn = angle_diff(way + 180, yaw + turned)
        port.turn(turn)
        port.sleep(CALM_S)
    return *_turned(*box, turn), _turned(*beside, turn)


def _open(port, look, spot, foot, moves, fought=False):
    """认清第一行写着「宝箱」才按 F，看按下去怎么样。按以前有普通奇波追着打的，先打掉再认；fought：刚打过一场。"""
    pressed = False
    for n in range(TAKES):
        try:
            try:
                _offered(port, look, moves if not n else TURNS[1:])
            except Miss as miss:
                if pressed:                             # 按过了，那一行又没了：说不准开没开，不再按
                    raise Miss("按了 F，没看清怎么样", again=False) from None
                if fought and not isinstance(miss, Fighting):
                    raise Miss(STRAYED, FAILED, extra=True) from None
                raise
            port.stood, had = foot, port.loot()
            done = _press(port, look, lambda now: look.named(now) == "box", seen := [])
        except Fighting:                                # 不管这一样的、不是被缠上的，clear 说没打过
            if pressed or n == TAKES - 1 or not port.clear():
                raise
            fought = True
            continue
        if not done:
            continue
        pressed = True
        port.still(f"chest_{spot.id}_f{n + 1}")
        if (got := result(port, look, spot, had, seen)) is not None:
            return got
    raise Miss("按了几次 F 都没反应" if pressed else "能按 F 的第一样一直在变，没有按", FAILED)


def _after(port, seen, seconds):
    """按完一张一张看有没有血条，看见了马上停，最多看 seconds 秒；再看冒没冒掉落。都记下来，返回有没有血条。"""
    until = port.now() + seconds
    while not (bar := port.bitten()) and port.now() < until:
        port.sleep(BARS_S)
    seen.append((bar, port.loot()))
    return bar


def result(port, look, spot, had, seen):
    """按下去以后怎么样：开到了、是宝箱怪；没按上是 None，再按一次。had 是按之前左边就有的，seen 是按完那一两秒先看到的。
    真宝箱：东西自己飞到身上，左边一样一样冒。宝箱怪：盖子也掀开，一样东西都不掉，提示也没了；它一跳出来就飞到镜头外面，血条不一定看得到。"""
    until = port.now() + LOOT_S
    while True:
        if bar := any(bar for bar, _ in seen):
            seen.append((True, port.loot()))            # 也可能是旁边冲过来的怪：下结论以前再看一眼掉落
        if any(look.loot(rows, had) for _, rows in seen):
            return OPENED
        if bar:
            return MIMIC
        if port.now() >= until:
            break
        _after(port, seen, .3)
    if look.named(port.offers()) == "box":
        return None
    if spot.kind in (MAYBE, MIMIC_ONLY):
        return MIMIC                                    # 开了、没掉东西：看漏了血条
    raise Miss("按了 F，没看清怎么样", again=False)


def _offered(port, look, moves):
    """等第一行写着「宝箱」，连着两眼才算。背对着它就不给提示，朝四面各转一下。挡在前面的花草先采掉。"""
    plucked, other = 0, False
    for way in (None, *moves):
        if way is not None:
            port.face(way)
        hits = 0
        for _ in range(round(OFFER_S / .3) + (way is not None)):
            port.sleep(.3)
            rows = port.offers()
            says = look.named(rows)
            if says == "box":
                hits += 1
                if hits > 1:
                    return rows
                continue
            hits = 0
            if says and any(word in rows[0] for word in GATHER) and plucked < PLUCKS:
                if _press(port, look, lambda now, first=rows[0]: now[:1] == [first]):
                    plucked += 1
                    port.sleep(1.5)
            else:
                other |= bool(says)
    raise Miss("能按 F 的第一样是别的东西，没有按" if other else TOO_FAR, FAILED)


def _press(port, look, same, seen=None):
    """按一下 F。按以前眼前要是大世界、没有血条、没写着要花东西；这几样要看一两秒，人滑一下第一行就换了，所以发键以前再看一眼那几行，same(那几行) 说不是了就不按，返回假。
    按完冒出付费画面、要花东西的框，到此为止。"""
    port.mind()
    for look_again in (True, True, False):              # 一眼认不准的（草挡着、光一闪）再看两眼
        if port.world() is True or port.here():
            break
        if not look_again:
            raise Miss("眼前不是大世界，没有按", FAILED)
        port.sleep(.4)
    if port.foes() is not False:
        raise Fighting("旁边在打架，或者看不清，没有按", FAILED)
    if _costs(port, look):
        raise Miss("画面上写着要花东西，没有按", FAILED)
    before = getattr(port, "tapped", False)

    def sure(now):
        if ok := same(now):                             # 最后一眼过了、马上发键才记：这以前被暂停的，没按过。按完再被暂停、取不到画面，也知道按过
            port.tapped = before or seen is not None    # 开箱的那一下才算，采花草不算
        return ok
    if (got := port.press("f", sure)) == PAID:
        raise Paid
    if got == LATE:
        port.tapped = before
        return False
    for _ in range(COST_LOOKS):
        bar = seen is not None and _after(port, seen, .3)       # 宝箱怪的血条常常一闪就没，等不到认完整屏的字
        if seen is None:
            port.sleep(.3)
        if _costs(port, look):
            raise Spend(_shut_box(port, look))
        if bar:                                         # 看见血条就不多看了，可是框弹没弹总要看过一眼
            break
    return True


def _costs(port, look):
    """画面上是不是写着要花东西。"""
    return look.costs(port.words(), lang) if (lang := getattr(port, "abroad", "")) else look.costs(port.words())


def _shut_box(port, look):
    """关掉要花东西的框。看清它还在才按一次 Esc，不在了再按会打开主菜单。返回看没看到回到大世界。外服不替他关，留给他自己看。"""
    if getattr(port, "abroad", ""):
        return False
    if look.costs(port.words()) and port.press("esc") == PAID:
        raise Paid
    for _ in range(BACK_LOOKS):
        if port.world() is True:
            return True
        port.sleep(.5)
    return False


# ---- 一整轮 ----

Land = namedtuple("Land", "ground shut bosses near")


def trip(task, regions, nav, state, fly):
    """一张图一张图地去。中途该停下的（收回了同意、付费画面、发现了就停）返回为什么。"""
    summary = task._run_summary
    summary.picking = FIRST[1]
    if summary.chest_shut:
        return ""
    if why := barred(task):
        task.log_info(why, notify=True)
        return ""
    task._backfill_blocked = []                          # 上一轮没飞到的，这一轮重新试
    task._chest_seen, task._chest_enough = set(), set()  # 这一趟里看到过光圈的；没看清，可是再去也一样的
    task._chest_short = {}                               # {编号: [落下去够不着宝箱的落脚点]}
    for _ in range(8):
        if (here := state()).located and here.mounted is not None:
            break
        task.sleep(.4)                                   # 刚开始那几拍还看不出骑没骑
    if here.located and here.mounted is False:
        task._mark_teleport_ground(here)
    if vars(task).get("_transfer_pending") or here.located and no_go.walled_off(here.region, here.x, here.y):
        task._backfill_relocate = True                   # 高度不能用，或者停在空气墙围住的洞里：先传送走
    stop = ""                                            # 外服先试的那一个做完了，停下来说的话
    task._chest_mimic = None                             # 站在哪只宝箱怪旁边：(图, 哪一处)。飞走了就清掉
    try:
        for region in regions:
            if not (summary.chest_shut or stop):
                stop = _round(task, region, nav, state, fly) or ""
        if task._chest_mimic and state().mounted is not True:
            _leave(task, fly)
    except BackfillEnd as end:
        if str(end) == FOUND:
            task._release_forward_hard()                 # 不松的话坐骑会自己一直往前飞，离开刚找到的那只
        return str(end)
    finally:
        count(task, regions)
    return stop


def _leave(task, fly):
    """最后一处碰到的是宝箱怪：没有下一处带着走开，自己传送到最近的传送点，骑着停在那里。打着的时候坐骑叫不出来，大地图照样打得开、传得走（2026-12-24 实机）。"""
    region, one = task._chest_mimic
    doors = [p for p in _transfer_data(task, region, METERS_PER_PIXEL[region])[0].points
             if p.region == region and p.category == "transfer" and p.sub != "sceneBorderTransfer"]
    why = "附近没有传送点"
    if doors:
        door = min(doors, key=lambda p: math.dist((p.x, p.y), (one.x, one.y)))
        task._backfill_blocked, task._backfill_relocate = [], True
        ok, why = fly(region, Waypoint(door.x, door.y, mount=True), "离开宝箱怪", False)
        if ok:
            _calm(task)
            return
    task.log_info(f"没能从宝箱怪旁边走开，请看一眼游戏：{why}", notify=True)


def _calm(task):
    """离开宝箱怪了：「正在跑开」那句收掉。"""
    if task._chest_mimic:
        task._chest_mimic = None
        task.info_set("跑图状态", "")


def count(task, regions):
    """这几张图还有几处没看，写进总结。点了名的不算。"""
    for region in regions:
        task._run_summary.chest_left[region] = 0 if task.chest_only else len(chest_book.todo(region, leave=mimic(task) == "leave"))


def _mind(task):
    """每一处之前、按键之前都问：收回了马上停；开头没认出来、路上才认出是外服的也停。"""
    if not consent.given(*FIRST):
        task._run_summary.stop(f"你收回了「{FIRST[1]}」的同意")
    if why := server_trial.why(task, servers.CHEST):
        task._run_summary.stop(why)


def _land(task, region, nav):
    """这张图上哪里不许去、哪里有奇波，都按底图像素。"""
    scale, table = METERS_PER_PIXEL[region], boss_territory.load(TERRITORY_FILE)
    return Land(nav.exact_source(region), no_go.zones(region, scale, True),
                [(xy, boss_territory.radius(table, region, xy, KiboRouteTask._boss_room(task)) / scale) for xy in task._boss_points(region)], task._colony_points(region))


def _due(task, region, tried, more, again):
    """这会儿还该去的：没看过的；没看清、没开成的，这一趟里再去一次。again：连以前没看清的也去。"""
    only = task.chest_only
    rows = ([one for one in chest_book.known(region) if one.id in only] if only is not None else
            chest_book.todo(region, leave=mimic(task) == "leave", again=True))
    return [one for one in rows if (one.id in more if one.id in tried else again or only is not None or one.state in ("", SEEN))]


def _owed(task, region, closed):
    """一圈走完，照名额倒推一定有、却没看清的那几处。按过 F 的不算：多半已经开了，缺的那一个就是它。closed(哪一处)：在这台电脑上为什么去不了。"""
    rows = [one if one.closed or one.state else replace(one, closed=closed(one)) for one in chest_book.known(region)]
    chance = chest_book.chance(region, rows, mimic(task) == "leave")
    if odd := {group: "没有一处说不清" if share == math.inf else round(share, 2) for group, share in chance.items() if share > 1}:
        task._recorder.flight(chest_over=odd)                    # 有一处「没有」说错了，或者有人先开过：回来对照片
    tapped = clear_hands.tapped(task)
    return [one for one in rows if one.state == UNSURE and chance.get(one.group) == 1 and (region, one.id) not in tapped and not one.why.startswith(PRESSED)]        # 比 1 大的，账本身就对不上，不照它多跑


def _say_owed(task, region, closed):
    """还没看清的，把「那里应该有一个」写进缘故：用户自己走一趟就拿得到。"""
    for one in _owed(task, region, closed):
        if OWED in one.why:
            continue
        why = f"{one.why}。{OWED}" if one.why else OWED
        if any(where == region and row.id == one.id and state for where, row, state, _ in task._run_summary.chests[task._run_summary.chest_from:]):
            _write(task._run_summary, region, one, UNSURE, why)
        try:
            chest_book.note(region, one.id, UNSURE, one.at, why)
        except OSError:
            return


def _round(task, region, nav, state, fly):
    """一张图上该去的一处一处去。一圈走完再问一次账上还有没有，到空了为止。过了凌晨 4 点，照新的一天从头来，只来一次。
    外服先试的那一个做完了，返回停下来说的话。"""
    place, scale, summary = REGION_NAMES[region], METERS_PER_PIXEL[region], task._run_summary
    if not KiboRouteTask._exact_ready(nav, region):
        task.log_info(f"{place}：没有这张图的地形资料，不敢降到宝箱旁边，不捡了", notify=True)
        return
    clear_hands.ready(task, nav, state, region)
    land, shut = _land(task, region, nav), {}
    doors = [(p.name, (p.x, p.y)) for p in _transfer_data(task, region, scale)[0].points
             if p.region == region and p.category == "transfer" and p.sub != "sceneBorderTransfer"]
    leaving = lambda: mimic(task) == "leave"
    today = lambda: day_of(chest_book.now())

    def closed(one):
        """照这台电脑的地形再算一遍，以这一遍为准。"""
        if one.id not in shut:
            shut[one.id] = chest_pick.closed(land.ground, one, land.shut, land.bosses)
        why = shut[one.id]
        return why

    def due():
        rows = _due(task, region, tried, more, again)
        for one in rows:
            if why := closed(one):
                _write(summary, region, one, "", why)
        return [one for one in rows if not closed(one)]

    day, moved, laps, counted = today(), False, 0, False         # counted：一圈走完，照名额倒推过了
    tried, more = Counter(), set()
    again = not chest_book.todo(region, leave=leaving())         # 没看过的一处都不剩了还叫它来，是点了「再去看看」
    while True:
        if today() != day:                                       # 走着走着、最后一处看着看着过了 4 点，都从这里重来
            if moved:
                task.log_info("过了凌晨 4 点，宝箱换了一批，这回先到这里")
                return
            task.log_info("过了凌晨 4 点，宝箱换了一批，照新的一天接着看")
            day, moved, laps, again, summary.chest_from = today(), True, 0, False, len(summary.chests)
            more = {one.id for one in chest_book.known(region) if one.state in (UNSURE, FAILED) and one.why != SPECIAL and one.id not in task._chest_enough}       # 刚过 4 点没弄成的那处，照样还有一次
            task._chest_seen.clear()                             # 昨天看到过的，和今天有没有不相干
            task._chest_enough.clear()
            tried, counted = Counter(more), False
        spots = due()
        if not spots and not counted and task.chest_only is None:
            counted = True                                       # 一定有的，准许再去看一次；头上有树、旁边有特殊奇波、飞不进去的再去也一样
            more |= {one.id for one in _owed(task, region, closed) if one.id in tried and one.why not in (LEAVES, SPECIAL) and not any(word in one.why for word in SEALED)}
            spots = due()
        if laps >= LAPS or not spots:
            if task.chest_only is None and not spots:
                _say_owed(task, region, closed)
            return
        laps += 1
        legs, minutes = _order(region, spots, doors, scale, state())
        back = all(one.id in tried for one in spots)
        gone = len(chest_book.spots(region)) - chest_book.tally(region, leave=leaving()).reach
        task.log_info(f"{place}：{len(spots)} 处没弄成的再各去一次，大约 {minutes} 分钟" if back else
                      f"{place}：今天还有 {len(spots)} 处要看，大约 {minutes} 分钟" + (f"，{gone} 处去不了" if gone else ""))
        skipped = False
        if back:
            task._backfill_blocked = []                          # 刚才没飞到的那一带，这回重新试
        for i, (one, direct) in enumerate(legs, 1):
            _mind(task)
            if today() != day:
                break
            if one.id not in {row.id for row in due()}:          # 这一组够数了，或者换了「碰到宝箱怪」
                skipped = True
                continue
            label = f"{'补 ' if one.id in tried else ''}第 {i}/{len(legs)} 处宝箱"
            task.info_set("进度", f"{place} {label}")
            got = _fetch(task, region, one, label, direct and not skipped, nav, state, fly, tries=1 if one.id in tried else 2)
            skipped, why = False, next(row[3] for row in reversed(summary.chests) if row[0] == region and row[1].id == one.id)
            more.discard(one.id)
            if got in (UNSURE, FAILED) and one.id not in tried and why != SPECIAL and one.id not in task._chest_enough:
                more.add(one.id)
            tried[one.id] += 1
            task.log_info(f"捡宝箱：{label.removesuffix('宝箱')}，" + (SAID.get(got) or f"{got}，{why}"))
            if summary.chest_shut:
                task.log_info(f"这里的宝箱{COSTS}，没有开。这一趟不再捡宝箱", notify=True)
                return
            if stop := server_trial.rest(task, servers.CHEST, got == NONE):          # 外服先试的那一个开过了，或者连着几处都没弄成
                task.log_info(stop, notify=True)
                return stop


def _order(region, spots, doors, scale, here):
    """[(哪一处, 是不是照直飞过去)] 和大约几分钟。路过时看见过的先去完；没路跑的宝箱怪排最后。"""
    start, legs, spent = (here.x, here.y) if here.located and here.region == region else None, [], 0.
    turn = lambda one: 0 if one.state == SEEN else 2 if one.kind == MIMIC_ONLY and not one.flee else 1
    for _, batch in groupby(sorted(spots, key=turn), key=turn):
        batch = list(batch)
        points = [(one.x, one.y) for one in batch]
        tour = egg_tour.order(points, doors, scale, start)
        spent, start = spent + egg_tour.seconds(tour, points, scale, start), points[tour[-1].spot]
        legs += [(batch[leg.spot], leg.door is None) for leg in tour]
    every = chest_book.tally(region, leave=False)
    share = min(1., every.daily / every.reach) if every.reach else 1.        # 平均有几成的地方今天有
    return legs, max(1, round((spent + len(spots) * (EMPTY_S + (OPEN_S - EMPTY_S) * share)) / 60))


def _write(summary, region, spot, state, why):
    """总结里一处一行，再去一次的盖掉前一行。凌晨 4 点以前去过的不许盖：开了几个要一起算。没去的不分哪天，只写一行。"""
    row = region, spot, state, why
    for i, (where, one, had, _) in enumerate(summary.chests):
        if (where, one.id) == (region, spot.id) and (i >= summary.chest_from or not (had or state)):
            summary.chests[i] = row
            return
    summary.chests.append(row)


def _fetch(task, region, spot, label, direct, nav, state, fly, tries=2):
    """去一处，记账，返回 chest_book 里的一种。没弄成的再来一回。被叫停的不记账，抛出去；按了暂停的，继续以后从这一处重来。"""
    look, scale, land, summary = eyes(), METERS_PER_PIXEL[region], _land(task, region, nav), task._run_summary
    where = land.ground, spot, land.shut, land.bosses
    runs, bonus, pressed = ["", "，再试一次"][:tries], True, (region, spot.id) in clear_hands.tapped(task)       # bonus：打掉了缠上来的奇波、人离开了那里的，多给一回；pressed：早先在这一处按过 F，没开到
    got, why, again, stop, gots, lost = UNSURE, "", "", "", [], tries < 2         # lost：没飞到、传送走再来过一回了。一圈完了再去的那回不用

    while runs:
        adrift = False
        again, when = runs.pop(0), chest_book.now()
        jammed = list(vars(task).get("_backfill_blocked") or ())
        ok, why = fly(region, Waypoint(*(spot.side.at(spot, scale) if spot.side else (spot.x, spot.y)), mount=True), label + again, direct or bool(again))
        if not ok:
            got = UNSURE
            if lost or any(word in why for word in SEALED):
                break
            lost = True                                          # 刚开完一箱的窄地方召不出坐骑、半路卡住（2026-12-24 实机 3 处就这么漏了）：传送走再来，不占看两回的名额
            task._backfill_blocked, task._backfill_relocate = jammed, True
            task.log_info(f"捡宝箱：没飞到（{why}），传送走再来")
            runs.insert(0, again)
            continue
        _calm(task)
        seen = chest_book.now()
        hands, more = ChestHands(task, nav, state, region, look), False
        hands.roof, hands.tapped = _roof(land.ground, spot), pressed
        task._in_navigation, task._exact_region = True, region
        feet = _open_sky(land.ground, chest_pick.beside(*where, land.near))
        short = task._chest_short.setdefault(spot.id, [])
        feet = tuple(sorted(feet, key=short.count))              # 落下去却够不着的那几处排最后：树叶不在地形数据里，换一处落
        try:
            got, why = visit_side(hands, look, spot, scale) if spot.side else visit(hands, look, spot, feet, chest_pick.ways(*where), scale), ""
            if got == NONE and spot.id in task._chest_seen:      # 上一回看到过光圈：两回不一样，说不准
                got, why = UNSURE, FLICKER
        except work.Halted as halt:
            if isinstance(halt, LaunchPaused):                   # 号被退出来了：一个键都不许再发
                raise
            _wait(task, hands, str(halt))
            if server_trial.using(task, vars(task).get("_game_lang"), servers.CHEST):          # 外服先试的那一个已经按过了：不再来第二回
                got, why = UNSURE, "按了 F，中间停过一下，没看清怎么样"
                gots.append(got)
                break
            runs.insert(0, again)
            if (here := state()).mounted is False:               # 站在地上：从脚下重新算高度。他可能走开了，不当还在箱子旁边
                task._mark_teleport_ground(here)
                nav.exact_stood = None
            else:                                                # 他可能动过手，高度账和人对不上了
                task._backfill_relocate = True
            continue
        except Paid:
            got, why, stop = UNSURE, "冒出了付费画面", "发现付费相关画面，没有再动"
        except Spend as spend:
            got, why, summary.chest_shut = FAILED, COSTS, SHUT
            stop = "" if spend.back else "要花东西的框没能关掉，请你看一眼"
        except TROUBLE as miss:
            got, why, more, adrift = getattr(miss, "state", UNSURE), str(miss), getattr(miss, "again", True), getattr(miss, "adrift", False)
            task.log_info(f"捡宝箱：{why}")
            if why == TOO_FAR and feet:
                short.append(feet[0])
            if bonus and getattr(miss, "extra", False):
                bonus = False
                runs.append("，再试一次")
            task._still(f"chest_{spot.id}{'_2' if again else ''}", _frame(task))
        finally:
            task._in_navigation, task._exact_region = False, None
            if pressed := hands.tapped:                          # 记在任务上：被暂停、出了错的不记账，过了凌晨 4 点账是一张白纸，都不能忘
                vars(task).setdefault("_chest_pressed", {})[region, spot.id] = spot.x, spot.y, time.monotonic()
            if hands.seen:
                task._chest_seen.add(spot.id)
        gots.append(got)
        when = chest_book.now()
        if day_of(when) != day_of(seen):                         # 看着看着过了凌晨 4 点：看见的是前一天那一批，记在今天会白占一个名额
            when = seen
        here = state()
        if here.mounted is False:                                # 站在地上，下一程从这里起飞。站在箱子旁边的话，脚下多高是准的
            task._mark_teleport_ground(here)
            nav.exact_stood = hands.stood
        elif more or adrift:
            task._backfill_relocate = True                       # 骑着卡在半路，或者说不准自己多高：下一程先传送走
        if spot.side:
            task._backfill_relocate = True                       # 头顶盖着，在这里召坐骑会顶上去
        if not more or server_trial.using(task, vars(task).get("_game_lang"), servers.CHEST):         # 外服先试的那一个按过了，成不成都不再来第二回
            break
    if (why in (LEAVES, UNCLEAR, FLICKER) or spot.side and gots[-1:] == [UNSURE]) and not more or gots == [UNSURE] * 2:              # 头上有树的飞几回都一样；从旁边进不去的，里头已经试过两回；到了上面看过两回的，一圈完了再去也一样（2026-12-24 实机补了 5 处、7 分钟，一处都没多开）。没开成的（够不着换一处落、旁边在打架）还值得去
        task._chest_enough.add(spot.id)
    _write(summary, region, spot, got, why)
    try:
        chest_book.note(region, spot.id, got, when, why)
    except OSError as error:
        task.log_info(f"这一处看过了，可是没存下来，看看硬盘满没满：{error}")
    task._recorder.flight(chest_done=spot.id, chest_state=got)
    if got == OPENED:
        vars(task).get("_chest_pressed", {}).pop((region, spot.id), None)            # 真开到了箱子：旁边的普通奇波照打
    if got == MIMIC:                                             # 下一程的坐骑带着走开，没有下一处的见 _leave
        task._chest_mimic = region, spot
        task._backfill_relocate = vars(task).get("_backfill_relocate", False) or not chest_pick.ways(*where)          # 旁边没有路跑：不去骑，直接开大地图传送走，打着的时候也传得走
        task.info_set("跑图状态", "宝箱怪跳出来了，正在跑开")
    if stop:
        summary.stop(stop)
    if why == SPECIAL:
        _tell_special(task, state)
    return got


def _frame(task):
    try:
        return task.next_frame()
    except (CaptureException, CaptureBusyException):
        return None


def _wait(task, hands, why):
    """半路被叫停：松键。是用户按了暂停就在这里等他继续（可能已经继续了），自己的桌面上他切走了就等他回来，别的照它写的话停下。"""
    hands.release()
    if work.AWAY in why:
        task._require_front()
    elif why != PAUSED and not _paused(task):
        task._run_summary.stop(why)
    while _paused(task):
        task._stall.beat()
        task.sleep(PAUSED_S)


def _tell_special(task, state, doing=FIRST[1]):
    """旁边有特殊奇波：照跑图的规矩记下来、提醒，「发现后」选的是停就停在这里，选的是去抓也只记下来：去捡东西的路上不去抓（Catcher.busy）。定位那边要看准几次才算，等它几秒。"""
    catcher = vars(task).get("_catcher")
    for _ in range(6):
        here = state()
        if task._check_kibo(here, SimpleNamespace(name=doing)):
            task._run_summary.stop(FOUND)
        if catcher is not None:
            catcher.look(here)
        task.sleep(.5)
