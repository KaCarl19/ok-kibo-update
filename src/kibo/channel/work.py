"""作业：要在游戏里走好几步的事，比如换世界等级、把家园看一遍。

一件作业就是一个函数 run(hands, **选项)，从头做到尾，返回 Report。它只跟 Hands 要眼睛和手，自己不截图、不发输入。
动手的是 AI 操控任务（src/tasks/AIControlTask.py）：每一下前后都查付费画面；用户叫停、别的任务要用、画面不对，
Hands 就抛 Halted，begin() 收尾。约定见 docs/spec/work.md。
"""
from __future__ import annotations

import json
import logging
import math
import shutil
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

from src.kibo import account, game_launcher, game_settings
from src.kibo.channel import pages, scenes, tier
from src.kibo.channel.navigate import STEP, Navigator, Options, Tools
from src.kibo.channel.pages import Look, recognise
from src.kibo.json_file import replace_json
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
USER = Path(__file__).resolve().parents[3] / "user_data"
HOME_FILE, GROWTH_FILE = USER / "home" / "now.json", USER / "growth" / "now.json"
CREW_FILE = USER / "home" / "crew.json"                 # 家园中枢里该换谁，和 now.json 是两份
TIER_FILE = USER / "tier_read" / "now.json"             # 名字以 _read 结尾的文件夹跟着游戏号走
SHOTS, TERRITORY = USER / "errand_shots", USER / "boss_territory.json"
GLANCES = 20            # 做完一步以后最多看这么多眼，每眼隔 STEP 秒
KEPT_S, KEPT_MPS = 5., 13.5          # 位置这一会儿认不出来：这么多秒以内认准过的还拿来问离首领多远；人每秒最多走开这么多米（骑着坐骑最快）
AWAY = "你切到别的窗口去了，已经停手"        # 用自己的桌面，游戏不在最前面


class Halted(Exception):
    """停下。写的话直接给用户看。"""
    scene = ""                                              # 走路那一套停下的，停在哪一屏（scenes.SCENES 里的名字）；半路给打断的是空的


class Away(Halted):
    """自己的桌面上，用户切走了，或者切走过又回来。不是叫停、不是暂停：等他回来，同一件事从头做，先前看到的都不算数。"""


class SignedOut(game_launcher.SignedOut, Halted):
    """游戏把号退出来了（src/kibo/kicked.py）。作业照停下算；跑图、打群落照进不了游戏算，整趟都停，不等着人点继续。"""


class Hands(Protocol):
    """任务给的眼睛和手，位置都是 0–1。每一下都可能抛 Halted。"""
    frame: object                                           # 最近看到的画面
    fresh: bool                                             # 上一次 picture() 拿到的是不是新的一张
    monthly: bool                                           # 用户开了「自动关闭每日月卡画面」。没有这一样的当没开

    def look(self): ...                                     # 新的一眼，认好字（pages.Look）；画面没变、没有新截图时是 None；游戏没开时 window 是空的
    def picture(self): ...                                  # 只要画面，不认字；没有新的就还是刚才那张
    def read(self, part) -> str: ...                        # 认一小块上的字，连成一串
    def boxes(self, part) -> list: ...                      # 认一小块上的字，一块一块的：name、x、y、width、height
    def key(self, name: str, hold: float = .05) -> None: ...
    def loose(self, x: float, y: float, what: str = "", still=None): ...          # 大世界里：按住 Alt 露出鼠标，点一下，松开。还的和 spot 一样
    def spot(self, x: float, y: float, what: str = "", still=None) -> bool | None: ...      # still(画面) 是点之前的最后一眼，说假的就不点，返回 False
    def pull(self, start, end, what: str = "") -> None: ... # 按住从 start 拖到 end
    def hover(self, x: float, y: float) -> None: ...        # 鼠标停过去，不点
    def aside(self) -> None: ...                            # 鼠标挪到右下角：停在格子上，那一格会放大，认不出来。只在有鼠标箭头的页面用，在大世界里会转视角
    def open(self) -> None: ...                             # 游戏没开、停在标题页、正在加载：带进大世界，进去了才返回
    def release(self) -> None: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
    def say(self, text: str) -> None: ...                   # 正在做什么，给用户看
    def tail(self, text: str) -> None: ...                  # 不管怎么结束，最后那句话后面都接上这一句；给空的就是不用了
    def quick(self): ...                                    # 战斗用的快手（battle/play.py 的 Port），用 with 打开。没有能用的输入就抛 Halted


@dataclass(frozen=True)
class Report:
    ok: bool
    text: str                                               # 一句话，直接给用户看
    value: object = None
    missing: tuple = ()                                     # 没看到、没看清的，一条一句


@dataclass(frozen=True)
class Kind:
    title: str
    run: Callable                                           # run(hands, **选项) -> Report
    minutes: float                                          # 大约几分钟
    options: tuple = ()                                     # 认得的选项名
    changes: bool = False                                   # 会不会改游戏里的东西


# ---- 公用的几步 ----

def again(text):
    """走路、换等级停下来的话写着「再点继续」，是给打群落、跑图看的。作业旁边没有「继续」，换成「再试一次」。"""
    return text.replace("再点继续", "再试一次").replace("再点一次开始", "再试一次").replace("再点开始", "再试一次")


def outside(look):
    """人还没进游戏，要先 hands.open()。标题页、登录、更新、号被退出来的也算：点不点、等不等、停下来怎么说，都由那条路定。"""
    return look is not None and recognise(look).scene in ("offline", "title", "login", "update", *scenes.SENT_OUT)


def go(hands, need):
    """走到要去的那一屏，"world" 是大世界。走不到就停下，把缘故告诉用户。
    还没进游戏的先交给 hands.open()，和跑图开头是同一条路（docs/spec/start.md）。"""
    def look():
        seen = hands.look()
        return Look(window="") if outside(seen) else seen

    def job(name):
        if name != "restart":
            raise Halted(f"这一步要先{scenes.JOBS[name]}，软件还不会自己做。请自己弄好，再试一次。")
        hands.open()

    tools = Tools(look=look, key=hands.key, spot=hands.spot, now=hands.now, sleep=hands.sleep, release=hands.release, job=job,
                  log=lambda row: logger.info("走路 %s", row), beijing=lambda: datetime.now(BEIJING))
    # 没勾风险的，任务自己就不会跑到这里。每天的奖励画面，他开了「自动关闭每日月卡画面」才点；说不清开没开的，当没开
    gates = ("launch", "daily") if getattr(hands, "monthly", False) is True else ("launch",)
    walk = Navigator(tools, Options(consent=True, gates=frozenset(gates), trust=frozenset(scenes.IN_USE)))
    result = walk.ensure(need)
    if result.scene == "unknown" and not getattr(hands, "own", False):          # 多半是刚开起来还黑着。那条路等得久，进没进大世界它也认得
        hands.open()
        result = walk.ensure(need)
    if not result.ok:
        halt = Halted(result.message)
        halt.scene = result.scene
        raise halt
    return result.scene


def drive(hands, job, say=False):
    """照 channel/tier.py 那种状态机做：看一眼，问下一步，做，直到它说完了。还没进游戏的先进去。
    say：每一步都说一声在做什么，也就顺手存下一张图。打群落的时候有它自己的话要说，不用。"""
    look = hands.look()
    if outside(look):
        hands.open()
        look = hands.look()
    while True:
        step = job.step(look, hands.frame if look is not None else None, hands.now())
        if isinstance(step, tier.Done):
            return step
        if say and not isinstance(step, tier.Rest):
            hands.say(job.doing)
        if isinstance(step, tier.Press):
            hands.key(step.key, step.hold)
        elif isinstance(step, tier.Tap):
            (hands.loose if step.loose else hands.spot)(step.x, step.y, step.what, *((step.still,) if step.still else ()))
        hands.sleep(step.seconds if isinstance(step, tier.Rest) else STEP)
        look = hands.look()


def settle(hands, least=.6, most=3.):
    """等画面换完：连着两眼几乎一样。角色页那种一直在动的，等满 most 秒就算。"""
    def small():
        return cv2.resize(hands.picture(), (480, 270), interpolation=cv2.INTER_AREA).astype(np.int16)
    hands.sleep(least)
    before, until = small(), hands.now() + most
    while hands.now() < until:
        hands.sleep(.4)
        now = small()
        if (np.abs(now - before).max(-1) > 12).mean() < .02:
            return
        before = now


def twice(hands, look, good, what):
    """连着两次看到一样的（what 说比哪些）、而且 good 才算数，返回它；看了 GLANCES 眼还不行是 None。"""
    last = None
    for _ in range(GLANCES):
        seen = look()
        now = what(seen) if good(seen) else None
        if now is not None and now == last:
            return seen
        last = now
        hands.sleep(STEP)
    return None


def stamp():
    return datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def keep(path, value):
    """存一份 JSON，先写临时文件再换名。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_json(path, value, indent=1, newline="\n")


class Shots:
    """每做完一步留一张图，读错了好对着找原因。每件作业只留最近一次的，只在本机；存不下就算了，不耽误做事。"""

    def __init__(self, name):
        self.folder, self.count = SHOTS / name, 0
        shutil.rmtree(self.folder, ignore_errors=True)

    def add(self, note, frame):
        if not note or frame is None:
            return
        self.count += 1
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / f"{self.count:03d}.jpg").write_bytes(cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes())
            with open(self.folder / "做了什么.txt", "a", encoding="utf-8") as stream:
                stream.write(f"{self.count:03d} {datetime.now(BEIJING):%H:%M:%S} {note}\n")
        except (OSError, cv2.error) as error:
            logger.debug("这一步的图没存下来：%s", error)


# ---- 回到大世界 ----

def world(hands):
    """别的作业开头也会这样走一遍，单独交代它是为了先把游戏开好：软件打开时、用户点「再试一次」时。"""
    hands.say("正在回到大世界")
    go(hands, "world")
    return Report(True, "已经在大世界里了。")


# ---- 游戏设置 ----

def settings(hands, whole=False):
    """把游戏的设置页看一遍，记下来，说哪几项要改。控制、按键、图像、其他四页，只看不改；账户那一页不进，「脱离卡死」「恢复默认设置」不碰。
    要的都看到了就不往下翻，whole 是每一页都看到底。半路没成的先退回大世界再说：停在设置页上，跑图、别的作业都接不下去。"""
    seen = {}
    try:
        go(hands, "menu")
        hands.say("正在打开游戏的设置")
        shot = _turn_to(hands, lambda: pages.gear(hands.picture()), "设置的齿轮")
        for tab in game_settings.TABS:
            hands.say(f"正在看设置里的「{tab}」")
            if shot[2] != tab:
                shot = _turn_to(hands, partial(_icon, hands, tab), f"「{tab}」的图标", tab)
            _read_tab(hands, tab, shot, seen, whole)
        if not seen:
            raise Halted("设置页打开了，可是一项都没认出来。")
    except Halted:
        go(hands, "world")
        raise
    go(hands, "world")
    if changed := game_settings.changes(game_settings.load(), seen):
        logger.info("游戏设置和上次不一样：%s", "；".join(changed))
    game_settings.save(seen, account.at().tag)
    missed = game_settings.missing(seen)
    more = f"\n有 {len(missed)} 项没看清。" if missed else ""
    if keys := game_settings.followed(seen):
        more += f"\n打架的键换过：{keys}。反复打奇波照着按；要软件自己抓，得先改回来。"
    return Report(True, f"游戏设置看完了。{game_settings.tell(game_settings.problems(seen)) or '没有要改的。'}{more}", seen, missed)


def _glance(hands):
    """(画面, 上面的字, 设置页选中的是哪个分页)。不用 look()：设置页是静止的，没有新画面时它什么都不给。"""
    frame = hands.picture()
    words = pages.read(hands.boxes(frame), frame.shape[1], frame.shape[0])
    return frame, words, pages.settings_tab(Look(words))


def _icon(hands, tab):
    """现在这一眼上 tab 的图标在哪。每次点之前都重新认选中的是哪个：图标的位置跟着它变。"""
    now = _glance(hands)[2]
    return pages.tab_spot(tab, now) if now else None


def _turn_to(hands, spot, what, tab=""):
    """点一下 spot() 说的地方，等设置页选中的是 tab（不写就是哪个都行），返回那一眼。点两次都不成就停。"""
    for _ in range(2):
        for _ in range(GLANCES):
            if (at := spot()) is not None:
                break
            hands.sleep(STEP)
        else:
            break
        hands.spot(*at, what)
        settle(hands, least=.3)
        for _ in range(GLANCES):
            shot = _glance(hands)
            if shot[2] and tab in ("", shot[2]):
                return shot
            hands.sleep(STEP)
    raise Halted(f"没能打开游戏设置里的「{tab}」。" if tab else "没能从主菜单打开游戏的设置。")


def _read_tab(hands, tab, shot, seen, whole):
    """从露出来的那一屏往下看，看到的记进 seen，要的都有了、到底了就回来。往下翻是按住左边名字那一列往上拖，碰不到滑条和开关。"""
    bottom = False
    for _ in range(GLANCES):
        frame, words, _ = shot
        rows = game_settings.rows(words)
        seen.update(game_settings.read(frame, words, hands.boxes, tab, {name: y for name, y in rows.items() if name not in seen}))
        pull = game_settings.reach(tab, rows)
        if bottom or not pull or not whole and game_settings.WANT[tab] <= seen.keys():
            return
        hands.pull((.3, .73), (.3, .73 - pull), "往下翻")
        settle(hands, least=.3)
        for wait in (0., 1.):               # 一点没动的，也可能是还没拿到新的画面，等一秒再看一眼
            hands.sleep(wait)
            shot = _glance(hands)
            gone = game_settings.moved(rows, game_settings.rows(shot[1]))
            if shot[2] == tab and (gone is None or gone > .01):
                break
        if shot[2] != tab:                  # 弹出了别的东西、被带到别处去了：不知道那是什么，不能接着拖
            raise Halted(f"看设置里的「{tab}」时画面换了，没有再动。")
        bottom = gone is not None and gone < .8 * pull      # 没翻过去那么多，就是到底了


# ---- 世界等级 ----

# 看等级、换等级都从这里开始，重新打开大地图：开着的可能是另一张图的，两张图各调各的。正在打的不用先跑开
OUTDOORS = (*scenes.WORLD, "battle", "boss_battle")


def _tiers(levels):
    return "、".join(tier.s.TIER_NAMES[level - 1] for level in levels or ())


def _stands_on(hands, region):
    """定位说人就站在 region 那张图上：图名被首领的头像压住的时候靠它。刚关掉大地图要等一会儿才认得出。没指名哪张图的不用问，定位没开着的问不到。"""
    from src.kibo.map_service import MapService
    service, name = MapService.running() if region else None, lambda one: tier.REGIONS.get(one, one)
    for _ in range(7 if service else 0):
        here = service.state()
        if here.fix:
            return name(here.region) == name(region)
        hands.sleep(.5)
    return False


def difficulty_read(hands, region=""):
    hands.say("正在看世界等级")
    go(hands, OUTDOORS)
    job = tier.ReadTier(region, consent=True, standing=_stands_on(hands, region), log=lambda row: logger.info("%s", row))
    done = drive(hands, job, say=True)
    if not done.ok:
        return Report(False, done.message)
    level, can = done.value
    note_tier(job.shown or job.region, level, can)
    text = f"{job.shown}现在是「{tier.s.TIER_NAMES[level - 1]}」" + (f"，能选：{_tiers(can)}" if can else "，能选哪几档没看清") + "。"
    return Report(True, text + done.message, {"level": level, "can": can})


def note_tier(where, level, can=None):
    """记下这张图现在是第几档、能选哪几档，给 AI 看的工具说明要写。没看到图名的不记：两张图各调各的。"""
    if where:
        saved = saved_tiers()
        known = can or saved.get(where, {}).get("can")
        saved[where] = {"level": level, "can": sorted({*known, level}) if known else [], "at": stamp()}       # 站上去过的就是能选的，后来新解锁的也算
        try:
            keep(TIER_FILE, saved)
        except OSError:
            logger.warning("世界等级没记下来", exc_info=True)


def saved_tiers():
    """上次看到各张图是第几档：{图名: {"level", "can", "at"}}。没看过、文件坏了是空的。"""
    try:
        rows = json.loads(TIER_FILE.read_text(encoding="utf-8"))
        return {name: row for name, row in rows.items() if type(row["level"]) is int and isinstance(row["can"], list) and row["at"]}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        logger.warning("上次看到的世界等级读不出来", exc_info=True)
        return {}


FLEES, OFF_S, AWAY_M = 2, 5., 130.      # 最多飞开几次；飞开以后停多久再试；附近这么远以内有首领领地的不飞
HOLD_S, LEGS = 1.8, 6                   # 助手一下最多按 1.8 秒；每一下都从停着起步，往前大约 16 米，六下一百米左右
FLEW = "旁边有奇波在追，叫坐骑往前飞开过，人可能不在原来的地方了，还骑着坐骑停在半空。"


def fly_off(hands, again=False):
    """旁边有奇波在追，换不了等级：飞起来，往前一百米左右，停几秒。没飞成返回 False，一步都不往前走。again 是这件作业已经飞开过了。
    往哪边飞看镜头朝哪，说不准，所以附近有首领的不飞，认不出人在哪也不飞。打着的时候坐骑常常叫不出来，那就只能请用户自己脱战。"""
    from src.kibo.map_service import MapService
    here, wait = None, GLANCES if MapService.running() else 2 * GLANCES      # 地图刚关掉，要几秒才重新认出人在哪；定位还没开着的，读地图还要一会儿
    service = MapService.ensure_running()
    for _ in range(wait):
        here = service.state() if service else None
        if here is None or here.fix and here.m_per_px:
            break
        hands.sleep(STEP)
    if here is None or not (here.fix and here.m_per_px) or boss_within(here, AWAY_M) is not None:
        return False
    hands.say("旁边有奇波在追，先飞开一点")
    if (where := riding(twice(hands, hands.look, riding, riding))) not in ("步行", "空中"):
        return False
    hands.tail(FLEW)                                    # 先留好这一句：用户点停止时抛的是框架自己的异常，拦下来再说就晚了
    hands.key("space", HOLD_S)                          # 步行的，长按空格叫坐骑，出来时人已经在天上。按坐骑键叫出来的可能站在地上，要很快地双击才飞得起来
    if where == "步行" and (where := riding(twice(hands, hands.look, riding, riding))) != "空中":
        if where == "步行" and not again:
            hands.tail("")
        return False
    for _ in range(LEGS):
        hands.key("w", HOLD_S)
    hands.sleep(OFF_S)
    return True


def difficulty_set(hands, level, region=""):
    """换世界等级。有奇波在追的时候游戏不让换：先飞开一段再试，还不行就关好面板，说清楚。"""
    name, fled = tier.s.TIER_NAMES[int(level) - 1], 0
    while True:
        hands.say(f"正在把世界等级换成「{name}」")
        go(hands, OUTDOORS)
        job = tier.SetTier(int(level), region, consent=True, standing=_stands_on(hands, region), log=lambda row: logger.info("%s", row))
        done = drive(hands, job, say=True)
        if done.ok or not job.chased or fled == FLEES or not fly_off(hands, fled > 0):
            break
        fled += 1
    if done.ok:
        note_tier(job.shown or job.region, int(level))
    done_words = f"{job.shown and job.shown + '的'}世界等级换成「{name}」了。{done.message}"
    return Report(done.ok, done_words if done.ok else done.message or f"没换成「{name}」。", {"level": done.value, "note": done.note})


# ---- 家园 ----

def _home_data():
    """看家园要的资料，小图也核一下有没有。"""
    from src.kibo.home import read
    from src.kibo.home.data import NoHomeData, load
    missing = "能用的家园资料"
    try:
        data = load()
        missing = "认家园用的小图"              # 旧的数据包里没有小图，只有资料
        read.load_icons()
    except NoHomeData as error:                 # 看不懂就别白跑一趟。原话里写着脚本名，是说给开发的人听的
        logger.info("看不了家园：%s", error)
        raise Halted(f"这台电脑上没有{missing}，去了也看不懂，没有动游戏。") from error
    return data


def _walk_home(hands, boxes, inside=True):
    """进家园照 read.plan_walk 看一遍，返回看到的。名单怎么都打不开的，crews 是空的。"""
    from src.kibo.home import read
    go(hands, "home")
    seen, missed = read.Seen(read.page(hands.picture(), hands.read)), Counter()
    while steps := read.plan_walk(seen, int(boxes), inside):
        step = steps[0]
        hands.say(step.note)
        if not _home_step(hands, seen, step):
            seen.give_up(step, hands.picture(), hands.read)
            if step.until == read.LABOR and not seen.crews:
                break
            missed[step] += 1
            if missed[step] > 1:
                raise Halted(f"看家园时「{step.note}」试了两次都没成，先停下了。请自己回到大世界，再点一次。")
    return seen


def home_read(hands, boxes=20):
    """进家园，把中枢、小屋和每座建筑看一遍，存下来，再回到大世界。只翻页、点开看，不派、不收、不改。"""
    from src.kibo.home import read
    data = _home_data()
    seen = _walk_home(hands, boxes)
    if not seen.crews:                          # 谁在干活、谁闲着都不知道，看得再多也没用，存下来还会把上次好好的一份冲掉
        go(hands, "world")
        return Report(False, "家园里的奇波名单没打开，这次看到的没有存，上次的还在。请再点一次。")
    raw, missing = read.merge(seen, data, _box_kinds())
    keep(HOME_FILE, {"at": stamp(), "home": raw, "missing": list(missing)})
    _duties()
    go(hands, "world")
    more = f"有 {len(missing)} 处没看清或没看到。" if missing else ""
    return Report(True, f"家园看完了：{len(seen.stations)} 座建筑，{len(raw['pets'])} 只奇波。{more}", raw, tuple(missing))


def _box_kinds():
    """仓库清单上每一格是哪种奇波，给家园名单上没认出种类的补：{第几间: {第几格: (物种或 None, 是不是单独画的外观)}}。
    没看过的、看过超过一天的那几间不给，空着的小屋给空的。清单打不开不耽误看家园，只是没得补。"""
    from src.kibo.petbox import rules, store
    try:
        if not (path := HOME_FILE.parents[1] / "petbox" / store.PATH.name).exists():
            return {}
        with closing(store.Store(path)) as book:
            snap, now = book.snapshot(), datetime.now().timestamp()
        rooms = {box: {} for box, at in snap.boxes.items() if -rules.CLOCK_SLIP_S <= now - at <= rules.FRESH_S}
        for pet in snap.pets:
            if pet.box in rooms:
                look = pet.known("special")
                rooms[pet.box][pet.slot] = pet.known("species"), look is not None and "异色" in store.SPECIALS[look]
        return rooms
    except (OSError, ValueError, KeyError, TypeError, store.StoreError, sqlite3.Error):
        logger.warning("仓库的清单打不开，家园名单上没认出来的不补", exc_info=True)
        return {}


def _duties(book=None):
    """每一只在做什么记到仓库的清单里。奇波小屋里看不出谁在忙，家园「劳作管理」的名单上都挂着牌子。没看过家园、没看过仓库的就不记。
    book 是打开着的清单，不给就自己打开。记不成不耽误看过的，只是还不知道谁在忙。"""
    from src.kibo.home.read import seats
    from src.kibo.petbox import identity, store
    try:
        if book is None:
            if (path := HOME_FILE.parents[1] / "petbox" / store.PATH.name).exists():
                with closing(store.Store(path)) as mine:
                    _duties(mine)
            return
        saved = json.loads(HOME_FILE.read_text(encoding="utf-8"))
        at = datetime.strptime(saved["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING).timestamp()
        logger.info("照家园的名单记了 %s 只在做什么", book.lend("duty", identity.duties(book.pets(), seats(saved["home"])), at))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, store.StoreError, sqlite3.Error):
        logger.warning("家园的名单没记到仓库的清单里", exc_info=True)


def _home_step(hands, seen, step):
    """做一步，等它到了。点了、按了等不到，而且还停在原来那一屏，就是游戏没理，再来一次：刚打开的一屏头两三秒点了不算。
    画面换过的不能再点，会点在里面的东西上。"""
    from src.kibo.home import read
    before = seen.page
    for _ in range(2):
        if step.act == "按键":
            hands.key(step.key)
        elif step.act == "点":
            hands.spot(*step.at, step.note)
        elif step.act == "拖":
            hands.pull(step.at, step.to, step.note)
        for _ in range(GLANCES):
            hands.sleep(STEP)
            if seen.take(step, hands.picture(), hands.read):
                return True
        if step.act not in ("点", "按键") or before in (None, step.until) or read.page(hands.picture(), hands.read) != before:
            break
    return False


def _saved_crew(path):
    from src.kibo.home import crew
    try:
        saved = crew.load(path)
    except crew.Broken:
        logger.warning("上次看到的家园中枢读不出来，要重新看一遍", exc_info=True)
        saved = None
    return {"crew": saved and asdict(saved), "hole": crew.hole(saved, path.with_name(crew.MOVES.name)) if saved else ""}


def saved_home(path=None):
    """上次看到的家园现状，照存的样子给（写法见 docs/spec/home.md，用 home.model.read_home 读），多带上什么时候看的 at、没看清的 missing，
    和旁边 crew.json 那一份：中枢里该换谁 crew（没看过、读不出来是 None）、上一回撤了一只没补上的 hole。没看过、文件坏了是 None。"""
    path = Path(path or HOME_FILE)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        return saved["home"] | {"at": saved.get("at"), "missing": saved.get("missing")} | _saved_crew(path.with_name(CREW_FILE.name))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("上次看到的家园读不出来，要重新看一遍", exc_info=True)
        return None


def _carry(hands, walk, say, tail=False):
    """照 dispatch.Walk 那种一步一步的生成器动手，每步把新的一眼送回去。tail：随时可能被叫停，换到哪了每一步都先留好。"""
    steps = walk.steps()
    step = next(steps, None)
    while step is not None:
        if tail:
            hands.tail(walk.told())
        if step.note:
            hands.say(say(step.note))
        if step.act == "按键":
            hands.key(step.key)
        elif step.act == "拖":
            hands.pull(step.at, step.to, step.note)
        elif step.act == "让开":
            hands.aside()
        elif step.act == "停着":
            hands.hover(*step.at)
        elif step.act != "看":                  # 点，和各自那几下会改家园的
            hands.spot(*step.at, step.note)
        hands.sleep(STEP)
        frame = hands.picture()
        try:
            step = steps.send((frame, hands.fresh))
        except StopIteration:
            step = None


def _nodded(ticket):
    """家园里要动手的，开头都一样：点过头没有、小图在不在、凭证换清单。"""
    from src.kibo import consent
    from src.kibo.home import dispatch, read
    from src.kibo.home.data import NoHomeData
    if not consent.given(*dispatch.FIRST):
        raise Halted("让软件派驻奇波，第一次要你先在「仓库家园」里点头，没有动游戏。")
    try:
        read.load_icons()
        return dispatch.redeem(ticket)
    except NoHomeData as error:
        logger.info("派不了家园：%s", error)
        raise Halted("这台电脑上没有认家园用的小图，去了也看不懂，没有动游戏。") from error
    except dispatch.Refused as refusal:
        raise Halted(str(refusal)) from refusal


def _into_home(hands):
    """拿着清单进家园。游戏刚开起来的，进去了才认得准是哪个号；画面太小的，奇波认不出。"""
    who = account.at().tag
    go(hands, "home")
    if account.at().tag != who:
        raise Halted("现在开着的是另一个游戏号，这张清单不是它的，一处都没换。请重新看一遍家园。")
    _big_enough(hands)


def _big_enough(hands):
    from src.kibo.home import dispatch
    if (high := hands.picture().shape[0]) < dispatch.LEAST:
        raise Halted(f"游戏画面只有 {high} 高，家园里的奇波太小，认不出，一处都没换。请把游戏画面调到 1920×1080 或更大，再试一次。")


def _kept(root=None):
    """仓库里标了「别动」的是哪几种（crew.kept）。root 是 user_data，界面用自己的那一份。"""
    from src.kibo.home import crew
    from src.kibo.petbox import store
    try:
        if not (path := Path(root or HOME_FILE.parents[1]) / "petbox" / store.PATH.name).exists():
            return []
        with closing(store.Store(path)) as book:
            return crew.kept(book.snapshot().pets)
    except (OSError, ValueError, KeyError, TypeError, store.StoreError, sqlite3.Error) as error:
        raise Halted("仓库的清单打不开，不知道你标过哪些「别动」，家园里的没有动。请先看一遍奇波仓库。") from error


def unsettle(species, root=None):
    """要换进家园的是这几种：仓库里、上次看到的家园里，记着它们闲着的都改成没看清，再看一遍家园才重新知道。
    放生靠「在做什么」挡正用着的，刚换进去的不能还当它闲着。两边认不出是同一只，所以整种都改；没认出种类的也算。"""
    from src.kibo.home.read import UNSURE
    from src.kibo.petbox import store
    root, species = Path(root or HOME_FILE.parents[1]), set(species)
    try:
        if (path := root / "home" / HOME_FILE.name).exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            seats = [[*at, kind, UNSURE if not busy and (kind is None or kind in species) else busy] for *at, kind, busy in saved["home"].get("seats", ())]
            keep(path, saved | {"home": saved["home"] | {"seats": seats}})
        if (path := root / "petbox" / store.PATH.name).exists():
            with closing(store.Store(path)) as book:
                book.lend("duty", {(pet.box, pet.slot): (None, 0.) for pet in book.pets() if pet.here and "idle" in pet.cell("duty").voices
                                   and (not (kinds := pet.cell("species").voices) or species.intersection(kinds))}, datetime.now().timestamp())
    except (OSError, ValueError, KeyError, TypeError, store.StoreError, sqlite3.Error) as error:
        raise Halted("没能在仓库的清单里记下要换谁，怕以后把刚换进家园的当成闲着的，一只都没换。请关掉软件重开，再试一次。") from error


def home_crew(hands, whole=False):
    """看家园中枢里该换谁：中枢里有谁、每样活要几只、按工种筛出来的前几只，比到谁就停鼠标看谁的天赋。只看，不换。
    whole：先照老样子把 20 间小屋和每座建筑也翻一遍，仓库要靠它知道谁在忙。"""
    from src.kibo.home import crew, dispatch
    data = _home_data()
    if whole:
        first = home_read(hands)
        if not first.ok:
            return first
    go(hands, "home")
    _big_enough(hands)
    kept = _kept()                              # 进了游戏才认得准是哪个号，仓库的清单跟着号走
    seen = _walk_home(hands, 0, inside=False)
    try:
        saved = crew.gather(seen, data, stamp(), kept)
    except dispatch.Refused as refusal:
        go(hands, "world")
        return Report(False, f"{refusal}上次的还在。")
    walk = crew.Look(saved, data, hands.read, hands.boxes)
    _carry(hands, walk, lambda note: note)
    if walk.end or not saved.lists:
        if not walk.stay:
            go(hands, "world")
        return Report(False, f"{walk.end or '按工种筛的名单一样都没看成。'}这次看到的没有存，上次的还在。")
    keep(CREW_FILE, asdict(saved))
    go(hands, "world")
    swaps, notes = crew.choose(saved, data)
    return Report(True, f"家园中枢看完了：{f'有 {len(swaps)} 只值得换' if swaps else '现在这样就挺好，不用换'}。", asdict(saved), tuple(notes))


def home_swap(hands, ticket=""):
    """照用户点过头的清单，在家园中枢里撤一只、补一只，再回到大世界。先做哪一步、看到什么算成，都在 home/crew.py。"""
    from src.kibo import consent
    from src.kibo.home import crew, dispatch
    card, data = _nodded(ticket), _home_data()
    _into_home(hands)
    kept = _kept()                              # 看完家园以后才标的，清单上还没有
    if marked := next((one.name for swap in card.moves for one in (swap.out, swap.into) if one.species in kept), ""):
        raise Halted(f"你在仓库里给{marked}标了「别动」，这张清单不能用了，一只都没换。请重新看一遍，再照新的清单换。")
    unsettle(swap.into.species for swap in card.moves)             # 要赶在动手以前：半路断电也不会漏
    walk = crew.Swaps(card, data, hands.read, may=lambda: consent.given(*dispatch.FIRST))
    try:
        _carry(hands, walk, lambda note: f"第 {walk.nth} 只，共 {len(card.moves)} 只：{note}" if walk.nth else note, tail=True)
    finally:
        try:
            if any(row["state"] == dispatch.DONE for row in walk.book.rows) and (saved := crew.load(CREW_FILE)):
                keep(CREW_FILE, asdict(crew.moved(saved, walk.book.rows)))
        except (OSError, crew.Broken):
            logger.warning("换好的几只没记进上次看到的家园中枢", exc_info=True)
    hands.tail(walk.text())
    if not walk.stay:
        go(hands, "world")
    hands.tail("")
    kept = tuple(f"{row['building']}：{row['why']}" for row in walk.book.rows if row["state"] == dispatch.KEPT)
    return Report(not walk.end and len(kept) < len(card.moves), walk.text(), walk.book.rows, kept)


def home_dispatch(hands, ticket=""):
    """照用户点过头的清单，把奇波换到家园的岗位上，再回到大世界。先做哪一步、看到什么算到了，都在 home/dispatch.py，这里只管动手。
    会改家园的只有派驻页上的「精确派驻」那一下。ticket 是那张清单的凭证，只有界面给得出，用一次就作废。"""
    from src.kibo import consent
    from src.kibo.home import dispatch
    card = _nodded(ticket)
    _into_home(hands)
    walk = dispatch.Walk(card, hands.read, may=lambda: consent.given(*dispatch.FIRST))
    try:
        _carry(hands, walk, lambda note: f"第 {walk.nth} 处，共 {len(card.moves)} 处：{note}" if walk.nth else note, tail=True)
    finally:
        _home_moved(walk.book.rows)
    hands.tail(walk.text())
    if not walk.stay:                               # 弹了没见过的框、认不出停在哪，就停在那里给用户看
        go(hands, "world")
    hands.tail("")
    kept = tuple(f"{row['building']}：{row['why']}" for row in walk.book.rows if row["state"] == dispatch.KEPT)
    return Report(not walk.end and len(kept) < len(card.moves), walk.text(), walk.book.rows, kept + card.left)


def _home_moved(rows):
    """换好的几处记进上次看到的家园：不然界面照着旧的，还会再劝他换一遍。"""
    from src.kibo.home import dispatch
    if not any(row["state"] in (dispatch.DONE, dispatch.THERE) for row in rows):
        return
    try:
        saved = json.loads(HOME_FILE.read_text(encoding="utf-8"))
        keep(HOME_FILE, saved | {"home": dispatch.moved(saved["home"], rows)})
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("换好的几处没记进上次看到的家园", exc_info=True)


# ---- 角色和背包 ----

def roster_read(hands, heroes=True, bag=True):
    """把角色页和背包看一遍：等级、临阶、技能、装备，养成材料各有多少。只点头像、页签和格子，不升级、不装备、不打开东西。"""
    from src.kibo.battle import data as battle, roster
    from src.kibo.growth import read
    know = read.load()
    if know.data is None or know.icons is None:
        raise Halted(f"这台电脑上没有{'养成用的资料' if know.data is None else '认角色和材料用的小图'}，去了也看不懂，没有动游戏。")
    go(hands, "world")
    seen = []

    def store(whole):
        """记下看到的。没看完的（whole 是假）沿用上一次的：八分钟的活半路停了，不能白看，也不能把上次的冲掉。"""
        made, old = read.merge(seen, know, whole=whole), {}
        if not whole:
            try:
                old = json.loads(GROWTH_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        both = {name: {**old.get(name, {}), **made[name]} for name in ("goals", "stock")}
        keep(GROWTH_FILE, {"at": stamp(), **both, **{name: made[name] for name in ("kibo", "missing")}})
        facts = battle.load()
        roster.save(roster.load(facts).merged(roster.from_dict(made["roster"], facts)))     # 没读到的不动用户手填的
        return made
    walk = read.plan_walk(bool(heroes), bool(bag), know, seen)
    try:
        step = next(walk)
        while step["do"] != "done":
            hands.say(step["why"])
            if step["do"] == "key":
                hands.key(tier.s.key_for(step["key"]))
            elif step["do"] == "click":
                hands.spot(*step["at"], step["why"])
            elif step["do"] == "drag":
                hands.pull(step["at"], step["to"], step["why"])
            settle(hands, most=3. if step["do"] == "drag" else 1.2)      # 角色页一直在动，等不到静止；没换好的话读的时候认得出来，会再等
            step = walk.send(getattr(read, step["read"])(hands.picture(), hands.boxes, know) if step["read"] else None)
    except Halted as halt:
        if not seen:
            raise
        store(False)
        raise Halted(f"{halt}已经看完的都记下来了。") from halt
    seen[:] = step["seen"]
    made = store(True)
    go(hands, "world")
    more = f"有 {len(made['missing'])} 处没看清或没看到。" if made["missing"] else ""
    return Report(True, f"看完了：{len(made['roster']['characters'])} 个角色，{len(made['stock'])} 种材料。{more}", made, tuple(made["missing"]))


# ---- 奇波仓库 ----

# 点开一只能看清的几样。爱好、工种、天赋、在做什么、养过没有这五样点开也读不到，不能为它们去点
CLOSER = {"species", "special", "nickname", "level", "grade", "aptitude", "potentials", "factors"}
SIFTING = "奇波小屋里的筛选可能还开着，点左下角的红叉就能清掉。"
PULLS = 40              # 筛完的单子最多往下翻几次。一次两行，够看四百多只
PRESSES, TURN = 3, 8    # 换间、点红叉，没反应的最多补两下，一共三下；换间每按一下看这么多眼，还没换才算没反应（平常不到一秒就换了）
MISSES = 3              # 点开了却没读成的，连着这么多只就不再点了：多半是画面不对劲，不是那一只的事


def _live(hands):
    """一张接一张给画面，每张都和上一张不一样。老是同一张，就是游戏卡住了，给 None：看到的是旧样子，点过的那下还排着队。"""
    last, patience = None, GLANCES

    def frame():
        nonlocal last, patience
        while True:
            now = hands.picture()
            if last is None or not np.array_equal(last, now):
                last, patience = now, GLANCES
                return now
            if not patience:
                return None
            patience -= 1
            hands.sleep(STEP)
    return frame


def _tap(hands, at, what, ready, done, turns=2):
    """在奇波小屋里点一下，等到 done(画面)。点之前要连着两张会动的画面都 ready(画面)；没反应的再点，一共最多点 turns 次。返回成没成，一下都没点是 None。
    游戏卡住时不许补点：等它醒过来，补的那下就点在下一屏上了。红叉清掉以后，那个位置是小屋的锁；「确认」点完，那里是「喂食」。"""
    for turn in range(turns):
        frame, seen = _live(hands), 0
        if turn:
            frame()                                 # 头一张可能还是卡住时的旧画面：不丢掉，刚醒来的一张就能和它凑成两张
        for _ in range(GLANCES):
            now = frame()
            if turn and done(now):                  # 头一下其实点上了，只是慢
                return True
            seen = seen + 1 if ready(now) else 0
            if seen == 2:
                break
            hands.sleep(STEP / 5)
        else:
            return False if turn else None
        hands.spot(round(at[0] / 1920, 4), round(at[1] / 1080, 4), what, **({"still": ready} if turn else {}))         # 认字要半秒，这当口可能正好换了屏：补的那下点之前再看一眼
        for _ in range(GLANCES):
            if done(hands.picture()):
                return True
            hands.sleep(STEP)
    return False


def _unsift(hands):
    """奇波小屋开着筛选的，收起面板、清掉；平时的样子一下都不点。返回最后是哪种样子，认不出、卡住了是 None。"""
    from src.kibo.petbox import read

    def page(frame):
        return read.page_of(frame, hands.read)

    def seen():
        frame = _live(hands)
        return twice(hands, lambda: page(frame()), bool, str)
    now = seen() or seen()                          # 有时连着十来秒都认不出是哪一屏：这时不能点，多认一轮
    if now == read.FILTER and _tap(hands, read.SPOTS["back"], "收起筛选", lambda frame: page(frame) == read.FILTER, lambda frame: page(frame) in (read.HOUSE, read.SIFTED)):
        now = seen()
    if now == read.SIFTED and _tap(hands, read.SIFT["clear"], "清掉筛选", lambda frame: page(frame) == read.SIFTED, lambda frame: page(frame) == read.HOUSE, PRESSES):
        now = read.HOUSE
    if now != read.HOUSE:
        logger.warning("奇波小屋没回到不带筛选的样子，最后认出的是：%s", now or "认不出")
    return now


def _sift(hands, kind, facts):
    """在打开了的筛选面板上，把所有小屋里「kind」这一种筛出来：([单子上的几只], 没看全的缘故)。没看到单子的，前一样是 None。筛完不清，由外面清。"""
    from src.kibo.petbox import read

    def on(frame):
        """面板上选着哪几样；面板没开、说不准是 None。"""
        return read.chosen(frame) if read.page_of(frame, hands.read) == read.FILTER else None

    def chosen():
        return twice(hands, lambda: on(hands.picture()), lambda seen: seen is not None, sorted)
    want, now = {"所有小屋", kind}, chosen() or ()
    for name in ("所有小屋", kind):
        if name not in now:                         # 已经选上的不能再点，再点一下就取消了
            _tap(hands, read.SIFT[name], f"选「{name}」", lambda frame: name not in (on(frame) or {name}), lambda frame: name in (on(frame) or ()))
    if (now := chosen()) != want:
        return None, f"没筛成：筛选面板里还选着别的（{'、'.join(sorted(now - want))}）" if now and now > want else "没筛成：选不上要的条件"
    if not _tap(hands, read.SIFT["sure"], "确认", lambda frame: on(frame) == want, lambda frame: read.page_of(frame, hands.read) == read.SIFTED):
        return None, "没筛成：按了「确认」，单子没出来"
    return _scroll(hands, facts)


def _scroll(hands, facts):
    """筛完的单子从头看到底：(单子上的几只, 没看全的缘故)。头一屏就没看清的，前一样是 None。
    一屏放得下 30 只，再多就按住两列中间的空当往上带。前后两屏重着的几行要对得上；最后一行有空位，或者拖了不动、停的高度也对，才算看到底了。"""
    from src.kibo.petbox import read
    frame = _live(hands)                            # 单子才画了一半时游戏卡住，老给同一张，也会两眼一样

    def look(before, off):
        """新的一眼：(画面, 格子, 比 before 又往上走了多少像素)。"""
        now = frame()
        by = 0. if before is None else read.moved(before, now)
        return now, read.Grid() if by is None else read.read_grid(now, hands.read, facts, off=off + by), by

    def clear(before=None, off=0.):
        """不动了、连着两眼读得一样，才算看清。"""
        return twice(hands, lambda: look(before, off), lambda seen: seen[1].listed is not None,
                     lambda seen: (round(seen[2]), [(one.slot, *(item.value for item in (one.species, one.score, one.grade, one.aptitude, one.locked))) for one in seen[1].listed]))
    if (seen := clear()) is None:
        return None, "单子没看清"
    if not (rows := seen[1].listed):
        return None, "单子是空的。空单子长什么样还没核对过，先不当真"
    still = 0
    for turn in range(PULLS + 1):
        if len(seen[1].listed) < len(seen[1].slots):
            return rows, ""
        if turn == PULLS:
            return rows, f"单子太长，往下翻了 {PULLS} 次还没到底"
        # 按下去的地方要是有一只，拖走的就是它：连着两张会动的画面都认出是这张单子、那一条空着，才拖
        if twice(hands, frame, lambda now: read.page_of(now, hands.read) == read.SIFTED and read.clear_lane(now), lambda now: True) is None:
            return rows, "单子没敢往下翻：要按住的那块空当没看准"
        hands.pull(*((round(x / 1920, 4), round(y / 1080, 4)) for x, y in read.LANE), "往下翻")
        hands.sleep(STEP)
        if (seen := clear(seen[0], seen[1].off)) is None:
            return rows, "单子翻到一半没看清"
        if abs(seen[2]) < 2:                        # 没动：到底了，或者这一下游戏没理
            if read.at_bottom(seen[0], seen[1]):
                return rows, ""
            still += 1
            if still == 3:
                return rows, "单子拖不动，又不像到了底"
        elif (more := read.joined(rows, seen[1].listed)) is None:
            return rows, "单子翻过去以后，重着的几行和刚才的对不上"
        else:
            rows, still = more, 0


def _sift_all(hands, facts, sheets, short):
    """三种特殊奇波各筛一遍。看到的单子放进 sheets：{"异色": (几只, 看全了没有)}，没看全的缘故放进 short：{缘故: [哪几种]}。
    怎么停下，都先把筛选清掉再走；清不掉的（用户点了停止、游戏卡住），最后那句话里告诉他自己怎么清。"""
    from src.kibo.petbox import read
    sifting = False
    try:
        for kind in read.KINDS:
            hands.say(f"用游戏的筛选找{kind}的")
            hands.tail(SIFTING)
            sifting = True
            opened = _tap(hands, read.SIFT["open"], "打开筛选", lambda frame: read.page_of(frame, hands.read) == read.HOUSE,
                          lambda frame: read.page_of(frame, hands.read) == read.FILTER)
            rows, why = _sift(hands, kind, facts) if opened else (None, "没筛成：筛选面板没打开")
            if rows:
                sheets[kind] = rows, not why
            if why:
                short.setdefault(why, []).append(kind)
            sifting = False                 # 清过一回没清掉的，不再清第二回
            if opened is not None:
                hands.say("清掉筛选")
                if _unsift(hands) != read.HOUSE:
                    raise Halted("奇波小屋的筛选没清掉，先停下了。已经看完的都记下来了。")
            hands.tail("")
    finally:
        if sifting:
            with suppress(Halted):
                if read.page_of(hands.picture(), hands.read) and _unsift(hands) == read.HOUSE:
                    hands.tail("")


def warehouse_read(hands, details=0):
    """把奇波小屋一间一间看一遍，再用游戏自带的筛选认出哪些是特殊的，记进本机清单；details 是最多点开几只看细节。
    只换间、点筛选、点开看，不锁、不移、不放。

    每一间都要连着两次读得一样才收。二十间都这样读全了，数出来的只数就当总数用：画面上没有写总数。"""
    from src.kibo.petbox import data as pets
    from src.kibo.petbox import read, rules, store
    facts = pets.load()
    if not facts.version:
        raise Halted("本机没有奇波资料，看不懂仓库，没有动游戏。")
    if read.load_icons() is None:               # 没有小图，格子里是谁一只都认不出，走到仓库也是白跑
        raise Halted("这台电脑上没有认奇波用的小图，去了也认不出来，没有动游戏。")
    go(hands, "kibo_house")
    hands.aside()

    def plain(cells):
        return {name: value for name, (value, _) in cells.items()}              # 把握每次会差一点，只比读到了什么

    def page(box=None, frame=hands.picture):
        """第 box 间的格子，看清了整间才算。总评也要两次一样，单子上的认回来靠它。"""
        return twice(hands, lambda: read.read_grid(frame(), hands.read, facts), lambda grid: grid.whole and box in (None, grid.box.value),
                     lambda grid: (grid.page, grid.box.value, [(one.slot, plain(one.cells()), one.score.value) for one in grid.slots if one.taken.value]))

    def there(box):
        """现在能不能点第 box 间的格子：画面在动，整间都看清了，没有弹框盖着，而且真的是这一间。"""
        grid = page(box, _live(hands))
        return grid is not None and grid.page == read.HOUSE

    def turn(step):
        """换一间，等左下角的编号换过来。没换的再按：先认清画面在动、整间都看清、还是原来那一间，认不清就不按。换没换成，由后面读格子的那步说了算。"""
        for again in range(PRESSES):
            if again:
                now = page(None, _live(hands))
                if now is None or (now.page, now.box.value) != (read.HOUSE, step.box - 1 if step.key == "d" else step.box + 1):
                    return
            hands.key(step.key)
            for _ in range(TURN):
                if read.box_of(hands.picture(), hands.read) == step.box:
                    return
                hands.sleep(STEP)

    def follow(steps, on, skip=None):
        """照计划一步一步做，读的那几步交给 on。换间、点开没有对上就停；skip(step) 说真的，这一步跳过，接着做下一步。"""
        at = None           # 核对过现在就在第几间。换间的那下游戏没理的话，点开的是别的小屋里的，会记错到这一间头上
        for step in steps:
            hands.say(step.why)
            if step.do == "point" and step.slot and step.box != at:
                if not there(step.box):
                    raise Halted(f"看不准现在是不是第 {step.box} 间，没有再点开。已经看完的都记下来了。")
                at = step.box
            if step.do == "key":
                turn(step)
            elif step.do == "point":
                hands.spot(*step.at, step.why)
                if step.slot and step.at == read.spot(step.slot):
                    hands.aside()     # 鼠标停在上面，格子会放大，认不出点开的是哪一只
            elif not on(step) and not (skip and skip(step)):
                raise Halted(f"看仓库时「{step.why}」没读成，先停下了。已经看完的都记下来了。")

    if _unsift(hands) in (read.FILTER, read.SIFTED):                            # 上回留下的筛选，有的奇波被藏起来了
        raise Halted("奇波小屋开着筛选，没能清掉。请点左下角的红叉清掉，再点一次。")
    if (grid := page()) is None:
        raise Halted("看不清奇波小屋里的格子，先停下了。")
    done, sheets, short, stray, box_of = {}, {}, {}, 0, store.Store(facts=facts)
    try:
        def cells(step):
            got = page(step.box)
            if got is not None:
                done[step.box] = got
            return got is not None
        try:
            follow(read.plan_walk(grid), cells)
            _sift_all(hands, facts, sheets, short)          # 走到这里，每一间都读到了；少一间，单子上的就认不回来
        finally:
            if done:
                slots = {(box, one.slot): one for box, got in done.items() for one in got.slots if one.taken.value}
                special, stray, crooked = read.specials(slots, sheets) if sheets else ({}, 0, ())
                if crooked:
                    short["单子，先后和格子对不上"] = crooked
                report = box_of.take({box: read.sights(got, special=special) for box, got in done.items()}, len(slots) if len(done) == read.BOXES else None)
                _duties(box_of)
        dim = [v for v in rules.sort_out(box_of.snapshot(), facts, rules.tidy(box_of.settings())) if v.pet.here and CLOSER & set(v.look)]
        # 先点开待核对的：别的已经有理由要留了，看不看都一样
        want = [(v.pet.box, v.pet.slot) for v in sorted(dim, key=lambda v: (not v.pet.doubt, v.group != rules.CHECK, v.pet.cell("potentials").at))[:int(details)]]

        blurred, streak = [], 0
        opened, note = 0, ""

        def one(step):
            nonlocal streak, opened
            for turn in range(2):
                got = twice(hands, lambda: read.read_detail(hands.picture(), hands.read, facts, brief=True),
                            lambda seen: seen.slot == step.slot, lambda seen: (seen.tab, plain(seen.cells())))
                if got is None or got.tab == step.tab:
                    break
                if turn:                    # 换了还是不对，这一只不算读成
                    return False
                x, y = read.SPOTS[step.tab]             # 前一只没点开的时候，换页签的那下也落空了，计划里后面不会再点
                hands.spot(x / 1920, y / 1080, "换页签")
            if got is None or box_of.detail(step.box, step.slot, got.cells()) is None:
                return False
            streak = 0
            opened += 1
            return True

        def skip(step):
            nonlocal streak
            blurred.append((step.box, step.slot))
            streak += 1
            return streak < MISSES and there(step.box)

        if want:
            grid = page()
            if grid is None:
                note = "看不清奇波小屋里的格子，没有点开看细节。"
            else:
                follow(read.plan_walk(grid, done, want), one, skip)
        rare = store.rare(box_of.pets())
    finally:
        box_of.close()
    go(hands, "world")
    missing = [f"{'、'.join(kinds)}的{why}。" for why, kinds in short.items()]
    if stray:
        missing.append(f"单子和格子有 {stray} 只对不上。")
    more = f"{''.join(missing)}所以没在单子上的，有些还说不准是不是普通的。" if missing else ""
    if opened or blurred:
        more += f"点开看了 {opened} 只。"
    if blurred:
        places = "、".join(f"第 {box} 间第 {slot} 格" for box, slot in blurred[:3])
        note = f"点开了没看清的：{places}。" if len(blurred) <= 3 else f"点开了没看清的有 {len(blurred)} 只：{places}等。"
    if note:
        missing.append(note)
        more += note
    return Report(True, f"仓库看完了 {len(done)} 间。{report.text}{rare}。{more}", {"boxes": len(done), "size": report.size}, tuple(missing))


def warehouse_do(hands, ticket=""):
    """照用户点过头的清单，在奇波小屋里上锁、放生，再回到大世界。先做哪一步、看到什么算到了，都在 petbox/hands.py，这里只管动手。
    会改仓库的只有两下：名字后面那把锁、最后那张单子上的「确认」。ticket 是那张清单的凭证，只有界面给得出，用一次就作废。"""
    from src.kibo import nod
    from src.kibo.petbox import data as pets
    from src.kibo.petbox import hands as moves
    from src.kibo.petbox import plan, read, rules, store
    facts = pets.load()
    if not facts.version or read.load_icons() is None:
        raise Halted("这台电脑上没有认奇波用的资料或者小图，去了也看不懂，没有动游戏。")
    try:
        sheet, approval = nod.redeem(ticket)
    except nod.Refused as refusal:
        raise Halted(str(refusal)) from refusal
    if sheet.op not in moves.DOES:
        raise Halted("这一种软件还不会替你做，没有动游戏。")
    release, who, rows, open_box = sheet.op == "release", account.at().tag, (), partial(store.Store, facts=facts)
    if release:
        with closing(open_box()) as box:            # 进游戏之前就关上：这个文件开着，换了游戏号就挪不走
            problems = plan.accept(sheet, approval, box, nod.genuine, needs=plan.home_first(saved_home(), box.snapshot()))
        if problems:
            raise Halted(f"这批没有放，也没有动游戏：{moves.rooms('；'.join(problems))}。")
    try:
        go(hands, "kibo_house")
        from src.kibo import guard11
        if sheet.op == "lock" and (why := guard11.waiting("lock")):
            raise Halted(why)
        if account.at().tag != who:                 # 游戏刚开起来的，进去了才认得准是哪个号
            raise Halted("现在开着的是另一个游戏号，这张清单不是它的，一只都没动。请重新看一遍奇波仓库。")
        if (high := hands.picture().shape[0]) < moves.LEAST:
            raise Halted(f"游戏画面只有 {high} 高，格子上的字和锁太小，认不准，一只都没动。请把游戏画面调到 1920×1080 或更大，再试一次。")
        hands.aside()
        if _unsift(hands) in (read.FILTER, read.SIFTED):
            raise Halted("奇波小屋开着筛选，没能清掉，一只都没动。请点左下角的红叉清掉，再试一次。")
        with closing(open_box()) as box:
            walk = moves.Walk(sheet, box, hands.read, hands.boxes, save=partial(keep, moves.NOTES), nonce=approval.nonce)
            rows, steps = walk.rows, walk.steps()
            step = next(steps)
            while step is not None:
                hands.tail(walk.told())             # 用户随时可能点停止，做到哪了要先留好
                if step.note:
                    hands.say(f"第 {walk.nth} 只，共 {len(rows)} 只：{step.note}" if walk.nth else step.note)
                if step.act == "按键":
                    hands.key(step.key)
                elif step.act == "让开":
                    hands.aside()
                elif step.act in ("点", moves.LOCK, moves.LET_GO):
                    hands.spot(*step.at, step.note)
                hands.sleep(STEP)
                frame = hands.picture()
                try:
                    step = steps.send((frame, hands.fresh))
                except StopIteration:
                    step = None
    finally:
        if release:
            _settle_release(rows, approval.nonce, open_box)
    hands.tail(walk.text())
    if not walk.stay:                               # 弹了没见过的框、认不出停在哪，就停在那里给用户看
        go(hands, "world")
    hands.tail("")
    kept = tuple(f"{moves.place(row)}：{row['why']}" for row in rows if row["state"] == moves.KEPT)
    return Report(not walk.end and any(row["state"] in (moves.DONE, moves.THERE) for row in rows), walk.text(), rows, kept)


def _settle_release(rows, nonce, open_box):
    """放掉的从本机清单里划掉，没放的把名额还回来。只要有一只说不准放没放掉，整批的名额都先占着：宁可今天少放几只。"""
    from src.kibo.petbox import hands as moves
    try:
        with closing(open_box()) as box:
            for row in rows:
                if row["state"] == moves.DONE:
                    box.mark_released(row["pet"], nonce)
            if not any(row["state"] == moves.HOT for row in rows):
                box.close_release(nonce)
    except Exception:                               # 账没记上，也不能把上面真正停下的缘故盖掉。名额没还，只会少放
        logger.exception("放生的账没记上")


# ---- 打眼前这一群 ----

DROPS = 6               # 在天上最多按这么多次下降，每次 1.8 秒，约 14 米
SPECIAL_M = 100         # 特殊奇波在这么远以内，小地图和画面上就有标记（2026-12-22 实机读到过 98 米）


def riding(look):
    """人这会儿是「步行」，还是骑着坐骑在「空中」「地面」「陆行」（只会跑的坐骑）。看不出是 None，不能当成落了地。"""
    from src.kibo import mounts
    if look is None:
        return None
    if look.mounted is False or look.mounted is None and recognise(look).scene in ("world_walk", "battle"):     # 键帽被挡住时，看右边写的字
        return "步行"
    hint = mounts.flight_hud("".join(word.text for word in look.words if word.x > .75))
    return hint if hint in ("空中", "地面", "陆行") else None


def on_foot(hands):
    """骑着就先下来。在天上先降到地上再按坐骑键，不然人会掉下去。每一步连看两眼一样才算，降不到底、下不来就停。返回看到的那一眼。"""
    drops = tries = 0
    while True:
        look = twice(hands, hands.look, riding, riding)
        if look is None:
            raise Halted("看不清是不是骑着坐骑、落没落地，没有开打。请自己落到地上、下了坐骑，再点一次。")
        where = riding(look)
        if where == "步行":
            return look
        hands.say("正在从坐骑上下来")
        if where == "空中" and drops < DROPS:
            hands.key("ctrl", 1.8)
            drops += 1
        elif tries == 2:
            raise Halted("没能从坐骑上下来，没有开打。请自己下来，再点一次。")
        else:
            # 按够了还写着在天上的：只会飞的坐骑（蝴蝶）落了地也这么写；真还悬着的，掉下去也不掉血（主人 2026-12-24）
            hands.key(tier.s.key_for("mount"), .08)
            hands.sleep(3. if where == "空中" else 1.5)
            tries += 1


def boss_within(here, spare=0.):
    """人在不在哪个首领的领地里，spare 是再往外多算几米。返回离它多少米，不在是 None。"""
    from src.kibo import boss_territory, susu
    from src.kibo.sweep_store import region_index
    learned = boss_territory.load(TERRITORY)
    for point in region_index(susu.load(), here.region).points:
        away = math.dist((point.x, point.y), (here.x, here.y)) * here.m_per_px
        if point.category == "地区首领" and away <= boss_territory.radius(learned, here.region, (point.x, point.y)) + spare:
            return away
    return None


def boss_edge(here):
    """离最近的首领领地边还有几米，已经在里面的是负的；这张图上没有首领是无穷远。"""
    from src.kibo import boss_territory, susu
    from src.kibo.sweep_store import region_index
    learned = boss_territory.load(TERRITORY)
    return min((math.dist((point.x, point.y), (here.x, here.y)) * here.m_per_px - boss_territory.radius(learned, here.region, (point.x, point.y))
                for point in region_index(susu.load(), here.region).points if point.category == "地区首领"), default=math.inf)


def clear_of_bosses(hands, look):
    """首领的领地里不开打。认不出人在地图上哪里，就看不出附近有没有首领，也不打。
    这一会儿认不出、几秒前还认得的（2026-12-31 实机：弗利斯一片黄土上空，悬着不动半分钟都续不上），照那时候的位置问，人这几秒里最多能走多远都算在里面。
    返回 (人在哪, 可能差几米)。"""
    from src.kibo.map_service import MapService
    if look is not None and ((seen := recognise(look)).scene == "boss_battle" or seen.territory):
        raise Halted("这里是首领的领地，没有开打。请走远一点，再点一次。")
    service, kept, slack, asked = MapService.ensure_running(), None, 0., hands.now()
    for n in range(GLANCES):
        here = service.state() if service else None
        if here is not None and here.fix and here.m_per_px:
            break
        if n == 0 and service:
            kept = service.lately(KEPT_S)
        far = KEPT_MPS * (kept[1] + hands.now() - asked) if kept else 0.              # 等的这两眼里人也还能走开
        if n == 2 and kept and kept[0].m_per_px and boss_within(kept[0], far) is None:          # 先等两眼，认得出最好
            here, slack = kept[0], far
            break
        hands.sleep(STEP)
    else:
        raise Halted("没认出你在地图上的哪里，看不出附近有没有首领，没有开打。请打开「地图」那一页，等它认出位置再点一次。")
    if (away := boss_within(here)) is not None:
        raise Halted(f"这里离首领只有 {away:.0f} 米，在它的领地里，没有开打。请走远一点，再点一次。")
    return here, slack


def special_near(service):
    """这一分钟里，附近有没有看准过特殊奇波。定位线程只在头一回看到时提醒，后来一直看得见也不再说，所以要翻标记。"""
    from src.kibo.kibo_marks import KiboMarks
    here, store = service.state(), KiboMarks.shared()
    now = store.clock()
    fresh = [mark for mark in store.marks(here.region if here.fix else None) if 0 <= now - mark["last"] <= 60]
    return bool(fresh) and (not here.fix or any(        # 位置刚好丢了，量不出多远，就当它在附近
        math.dist((mark["x"], mark["y"]), (here.x, here.y)) * here.m_per_px <= SPECIAL_M for mark in fresh))


def fight(hands, minutes=3):
    """走到眼前这一群跟前，打到没有为止。看到特殊奇波马上停手，绝不打死它。打的那一段在 battle/play.py，约定见 docs/spec/fight.md。"""
    from src.kibo.battle import data as battle, play, profile, roster
    from src.kibo.map_service import MapService
    quick = hands.quick()                       # 没有能用的输入就不打。先问清楚，别白白下了坐骑
    hands.say("正在看周围")
    look = hands.look()
    for _ in range(GLANCES):                    # 还没认出是哪个服：接着看，不动手
        if look is None or look.lang:
            break
        hands.sleep(STEP)
        look = hands.look() or look
    if look is not None and not look.lang:
        raise Halted("还没认出游戏是不是国服，没有开打。请把游戏停在大世界，再点一次。")
    if look is not None and look.lang != "zh-CN":
        raise Halted("现在只认得准国服简体中文的画面，没有开打。")
    go(hands, (*scenes.WORLD, "battle"))        # 已经打起来了就接着打，不用先跑开再回来
    for step in (hands.look, partial(on_foot, hands)):      # 先查清楚再下坐骑，别把人放进首领的领地里。往下降的时候会飘一段，再查一遍
        clear_of_bosses(hands, step())
        service = MapService.running()
        if service is not None and special_near(service):
            end = play.End("special", "附近刚看到过特殊奇波，没有开打。")
            return Report(True, end.text, asdict(end))

    def told():
        """定位线程这会儿是不是在提醒附近有特殊奇波。只看一个数，不等它的锁：打的时候每一帧都要问。"""
        return service is not None and service.beside()
    # 名单里没写谁在队里，拿等级最高的三个当队伍；角色档案一律用通用的
    levels = sorted((one.level for one in roster.load(battle.load()).characters if one.level), reverse=True)
    # 星决技、合击先不放：一放好几秒收不回来，过场里也看不到特殊奇波。实机看清楚了再放开
    one = profile.basic()
    one = replace(one, order=("skill", "command_kibo"), moves={slot: move for slot, move in one.moves.items() if slot not in ("ultimate", "coop")})
    with quick as port, MapService.icons_only():
        end = play.Play(port, [one] * 3, minutes=max(.5, min(30., float(minutes))), level=levels[2] if len(levels) > 2 else None,
                        lookout=play.Lookout(told), diary=play.Diary()).run()
    text = end.text
    if end.seconds:
        text += f"打了 {end.seconds:.0f} 秒，大约打倒 {end.kills} 只（数头顶血条估的），"
        text += f"倒下过 {'、'.join(map(str, end.downs))} 号位。" if end.downs else "没有人倒下。"
    return Report(end.why in ("won", "special"), text, asdict(end))


def capture(hands, **given):
    """用星结卡抓眼前这一只。没有本人在界面上点头拿到的凭证，一张都不投（docs/spec/capture.md）。"""
    from src.tasks import capture_hands
    return capture_hands.errand(hands, **given)


KINDS = {
    "world": Kind("回到大世界", world, 2),
    "settings": Kind("核对游戏设置", settings, 1, ("whole",)),
    "difficulty_read": Kind("看世界等级", difficulty_read, 1, ("region",)),
    "difficulty_set": Kind("换世界等级", difficulty_set, 1, ("level", "region"), changes=True),
    "home_read": Kind("看一遍家园", home_read, 8, ("boxes",)),
    "home_crew": Kind("看家园中枢该换谁", home_crew, 5, ("whole",)),
    "home_dispatch": Kind("照清单派驻家园", home_dispatch, 4, ("ticket",), changes=True),
    "home_swap": Kind("照清单换家园中枢里的奇波", home_swap, 4, ("ticket",), changes=True),
    "roster_read": Kind("看一遍角色和背包", roster_read, 8, ("heroes", "bag")),
    "warehouse_read": Kind("看一遍奇波仓库", warehouse_read, 3, ("details",)),
    "warehouse_do": Kind("照清单整理仓库", warehouse_do, 5, ("ticket",), changes=True),
    "fight": Kind("打眼前这一群", fight, 3, ("minutes",), changes=True),
    "capture": Kind("用星结卡抓眼前这一只", capture, 3, ("ticket", "kibo", "special", "away"), changes=True),
}


def check(name, options):
    """这件作业认不认得、选项对不对。不对就抛 ValueError。"""
    if name not in KINDS:
        raise ValueError(f"没有「{name}」这件作业")
    if odd := set(options) - set(KINDS[name].options):
        raise ValueError(f"「{KINDS[name].title}」不认得这些选项：{'、'.join(sorted(odd))}")
    return partial(KINDS[name].run, **options)


def begin(name, hands, options):
    """做一件，怎么结束都返回 Report，手上的键一定松开。任务自己的停止异常照样往外抛。"""
    run = check(name, options)
    try:
        if account.kept() is not None and not outside(hands.look()):       # 认准是哪个游戏号，不然会记到上一个号名下。还没进游戏的，进去那条路最后会认
            account.meet(hands.sleep)
        return run(hands)
    except (Halted, account.Stuck) as halt:
        return Report(False, str(halt))
    except (ValueError, LookupError, TypeError, AttributeError, ArithmeticError, OSError, RuntimeError, cv2.error) as error:
        logger.exception("作业「%s」出错", KINDS[name].title)
        return Report(False, f"「{KINDS[name].title}」没做完，软件出了错（{type(error).__name__}），已经停下。")
    finally:
        hands.release()
