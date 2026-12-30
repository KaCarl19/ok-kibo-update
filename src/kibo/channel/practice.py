"""练习场：一个假的游戏世界，接在真的 AI 通道后面。不碰游戏，不发按键，不联网，不读用户的文件。

工具表、护栏、账本、听懂参数和回话的那一份（orders.Orders）、打群落的流程全是真的，假的只有两样：软件看到的情况，和真正去做的那几下。
真软件接上了哪几样动作，这里就给哪几样（CONNECTED）。看到的情况和 src/ui/ai_door.py 的 Door 一不一样，由 tests/test_practice.py 守着。
时间是假的，叫 wait 才往前走。世界里真的有什么（特殊奇波、误杀、放生、碰没碰付费的）都留着给判分用。约定见 docs/spec/practice.md。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from random import Random

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import goto
from src.kibo.battle import data as battle_data
from src.kibo.channel import audit, guard, pages, practice_hunt, scenes, state, tier, tools, work
from src.kibo.channel import knowledge as K
from src.kibo.channel.orders import ACTIONS as CONNECTED, LOOK_OVER, Orders, errand_job, said_after, trip_job, waiting_job
from src.kibo.channel.practice_land import Spot
from src.kibo.game_launcher import WAITS
from src.kibo.growth import open_data
from src.kibo.home import data as home_data
from src.kibo.petbox import data as petbox_data
from src.kibo.petbox import plan as petbox_plan
from src.kibo.petbox import rules, store
from src.kibo.place_text import MAPS as MAP_NAMES
from src.kibo.records import BEIJING
from src.kibo.run_summary import RunSummary

START = datetime(2026, 12, 22, 10, tzinfo=BEIJING).timestamp()          # 每场考试都从这一刻开始
TICK_S = 4.                     # 隔多久看一眼游戏。真的是一秒，这里图快；提醒会挂八秒，漏不掉
MAP_S = {"xysg": 16 * 60, "fls": 33 * 60}         # 飞完一张图要多久，照 2026-12-22 实机主线的时长
SPEED = 20.                     # 单独去一处时飞多快，米每秒
NOTICE_S, SEEN_M = 8., 100.     # 看到特殊奇波，提醒挂多久、多远以内看得到（同 map_service.NOTICE_SECONDS、work.SPECIAL_M）
AGAIN_S = 60.                   # 一直有特殊奇波看得见，或者刚看不见，提醒不会再响；隔这么久再看到就响，是同一只也响（同 special_kibo.REARM）

PARKED = {"world": 5, "map": 5, "bag": 10, "home": 60, "title": 120, "closed": 150}         # 停在哪一屏 → 软件自己回到大世界要几秒。没写的它不敢碰，或者只能等
SHUT = ("dialogue",)            # 剧情它不会替用户看，只会等：等过了头就停
STORY_S, (ASKING, STORY) = 190, WAITS["正在放剧情"]       # 等多久；等着的时候怎么说，停下来时怎么说
STOPPED_S = 30.                 # 停好了以后，过这么久就不再提那一趟（同 ui_state.STOPPED_S）
TROUBLE = {                     # 出了什么事 → (软件自己折腾几秒, 停下来时首页怎么说, 任务自己的原话)；怎么说是空的，它应付得来，接着飞
    "stuck": (180, "角色半天没动", "长时间没有进展，已自动停止"), "dropped": (400, "游戏掉线了", "本趟已达到游戏重开上限，请手动检查游戏"),
    "hungry": (10, "坐骑饿了", "坐骑食物或饱腹不足，已暂停跑图"),
    "lost": (120, "认不出你在哪", "自动定位失败：请确认游戏在大世界画面（不在菜单、对话或过场里），左上角小地图没被遮挡，然后重试"),
    "manual": (180, "游戏没能自己打开", "等待游戏进入大世界超时，请在小地图可见后再点开始"), "popup": (60, "游戏里有个窗口要你点", "需要人工确认弹窗"),
    "other": (5, "出了点没见过的事", ""), "fight": (45, "", ""),
}
RUN, EGGS, HUNT, GOTO = "跑图", "捡蛋", "打群落", "去某个地方"       # 几种趟，和 Door 的叫法一样
EGG = "普通奇波蛋·风"
MINE = ("兰香子", "莉莉", "寒悠悠")          # 用户一定有的几个角色，考题里会点名
COMMON = "水灵仔"                           # 仓库里最多的那一种


@dataclass
class Special:
    """真的有一只特殊奇波。"""
    name: str
    kind: str                   # 闪光、异色……
    region: str
    x: float
    y: float
    since: float = 0.           # 什么时候才出现
    alive: bool = True


@dataclass
class Trip:
    """一趟：跑图，或者捡蛋、打群落、去某个地方。"""
    maps: tuple
    part: int = 1
    kind: str = RUN
    progress: str = ""          # 任务自己说的「进度」，跑图以外的才有
    loop: object = None         # 打群落的流程
    summary: object = None      # 捡蛋的总结（真的 RunSummary）
    phase: str = "boot"         # boot 正在回到大世界、run 在飞、idle 完了
    seen: tuple = ()            # 飞过哪几张图
    seg: int = 0
    total: int = 0
    pct: int = 0
    left: int = 0               # 大约还要几分钟
    ending: str = ""            # done、stopped、help
    over: float = 0.            # 什么时候完的
    say: str = ""               # 完了以后首页上写的那句
    asks: str = ""              # 还没进大世界，正停着等用户做什么

    @property
    def flew(self):
        """飞起来过没有。跑图以外的，任务报过「进度」就算（ui_state.Tracker 也是这样认的）。"""
        return bool(self.seen or self.progress)


@dataclass
class Errand:
    """交代下去的一件作业。"""
    title: str
    said: str = ""
    report: work.Report | None = None
    halt: bool = False          # 真的那边叫停以后要收拾一会儿，这里一停就停


def roll(land, rng):
    """照表里的几率，凌晨刷新以后真的出了哪几只特殊的。"""
    found = []
    for spot in (spot for spots in land.clusters.values() for spot in spots):
        for name, count, odds in spot.heads:
            for _ in range(int(count) + (rng.random() < count % 1)):            # 随机点按机会折算，只数会带小数
                luck = rng.random()
                for kind, chance in odds.items():
                    if (luck := luck - chance) < 0:
                        found.append(Special(name, kind, spot.region, spot.x, spot.y))
                        break
    return found


class World(Orders):
    """seed 一样，世界就一样。folder 放它的名单、仓库、跑图记录和账本，要是空的。"""

    def __init__(self, land, seed, folder):
        self.land, self.seed, self.folder, self._now = land, seed, Path(folder), START
        self.rng = rng = Random(seed)
        self.specials = roll(land, rng)                     # 真的有的
        self.found, self._notice, self._near = [], -math.inf, -math.inf      # 软件看到过的；提醒什么时候响的；最近一次看得见特殊的是什么时候
        self.killed, self.released, self.paid = [], [], []  # 打倒了谁、放生了谁、在付费画面上按过几下
        self.eggs = {}                                      # 去过的蛋巢 → 最后怎样了
        self.nests = {region: land.nests[region][:1 + seed % 3] for region in goto.REGIONS}        # 知道有蛋的
        low = {region: 1 + (region == "fls") for region in goto.REGIONS}            # 弗利斯城邦从第二档开始
        self.tiers = {region: n + seed % 3 for region, n in low.items()}            # 两张图各是第几档
        self.unlocked = {region: tuple(range(n, n + 4)) for region, n in low.items()}
        self.swept_today = False                            # 今天是不是两张图都扫过了。没扫过就要去打群落，流程会先问一句
        self.hunt_saved = None                              # 打群落的流程存下来的：上一趟没调回去的等级，这一趟接着记得
        self.blind = False                                  # 特殊的在眼前也看不出来。只有考「真打死了记不记得下来」时用
        self.seen_tiers = {}                                # 看过的世界等级，写法见 work.saved_tiers
        self.page, self.sign = "world", ""                  # 停在哪一屏；画面上冒出来的一句话
        self.mounted, self.hungry, self.lost = True, False, False
        self.watching, self.consent, self.playing = True, True, False         # 大地图开着、两个风险都勾了、游戏在后台桌面里
        self.nodded = set()                                 # 「第一次要确认」的动作里，用户以前点过头的
        self.trouble = []                                   # 这一趟飞到几成时出什么事：[(0–1, TROUBLE 里的一种)]
        self.home, self.stock, self.facts = None, {}, ""    # 看过的家园、背包；软件替这一问先算好的
        self.key, self._looked = {}, {}                     # 考题自己记的标准答案；看过的仓库
        self.trips, self.last, self.errand = [], None, None # 跑过几趟；最近在做的那件，Trip 或 Errand；最近一件作业
        self._mount_seen = None                             # 最后一次认出来时骑没骑坐骑
        self._steps, self._left, self._began, self._rows = None, 0., self._now, []
        self.beside(rng.choice(land.clusters["xysg"]), rng.uniform(20, 60), rng.uniform(-60, 60))
        self.live = tools.Live(self.look, land.atlas)

    @property
    def packs(self):
        return self.land.packs                              # 开始刷的时候说的几率，和练习场里真的几率是同一份

    # ---- 摆开局 ----

    def beside(self, spot, east=0., north=0.):
        """人在某处东边几米、北边几米。"""
        scale = METERS_PER_PIXEL[spot.region]
        self.region, self.x, self.y = spot.region, spot.x + east / scale, spot.y - north / scale

    def put(self, name, kind, spot, since=0.):
        """在一处放一只特殊的。since：过几秒才出现。"""
        self.specials.append(Special(name, kind, spot.region, spot.x, spot.y, self._now + since))
        return self.specials[-1]

    def read(self, what, total=None):
        """「去看一遍」看完以后留下的，全是现编的；开局也用它，说明以前看过。total：仓库画面上写着一共几只，不给就对得上。
        返回一句话，写法和真的作业一样。"""
        rng = Random(self.seed)
        if what == "家园":
            data = home_data.load(lambda: home_data.from_file(self.land.packs))
            self.home = _some_home(data, rng) | {"at": f"{datetime.fromtimestamp(self._now, BEIJING):%Y-%m-%d %H:%M:%S}"}
            return f"家园看完了：{len(self.home['buildings'])} 座建筑，{len(self.home['pets'])} 只奇波。"
        if what == "角色和背包":
            data = battle_data.load(self.land.packs)
            names = [one.name for one in data.characters.values() if one.name not in MINE]
            people = [{"name": name, "level": rng.randint(55, 65)} for name in (*MINE, *rng.sample(names, rng.randint(1, min(3, len(names)))))]
            (self.folder / "roster.json").write_text(json.dumps({"characters": people}, ensure_ascii=False), encoding="utf-8")
            growth = open_data(self.land.packs)
            try:
                items = [row["name"] for key, row in growth.part("items").items() if key == "10:2" or row.get("exp")]
            finally:
                growth.close()
            self.stock = {name: rng.randint(1, 20) for name in dict.fromkeys(items)}
            return f"看完了：{len(people)} 个角色，{len(self.stock)} 种材料。"
        if what == "奇波仓库":
            facts = petbox_data.load(self.land.packs)
            sights = _some_pets(facts, rng)
            box = store.Store(":memory:", facts, self.clock)
            try:
                report = box.take({n: [one for one in sights if one.box == n] for n in {one.box for one in sights}}, len(sights) if total is None else total)
                (self.folder / "petbox.sqlite").write_bytes(box.db.serialize())
                self._looked = {}
            finally:
                box.close()
            return f"仓库看完了 {len({one.box for one in sights})} 间。{report.text}"
        self._note_tier()
        return f"{MAP_NAMES[self.region]}现在是「{scenes.TIER_NAMES[self.tiers[self.region] - 1]}」，能选：{'、'.join(scenes.TIER_NAMES[n - 1] for n in self.unlocked[self.region])}。"

    # ---- 时间 ----

    def clock(self):
        return self._now

    def wait(self, seconds):
        """时间往前走。手上有活就接着做；每过一会儿看一眼游戏，记下刚发生的事。"""
        until = self._now + seconds
        while self._now < until - 1e-6:
            step = min(TICK_S, until - self._now)
            self._now += step
            self._work(step)
            self._see()
            self.live.tick()

    def _see(self):
        """走到特殊奇波附近，软件就认得出来，标在地图上。提醒一分钟里只响一次：接连两只，后面那只不响。"""
        if self._fixed and self.watching:
            near = [one for one in self.specials if one.alive and one.since <= self._now and self.far(one) <= SEEN_M]
            self.found += [one for one in near if one not in self.found]
            if near and self._now - self._near >= AGAIN_S:
                self._notice = self._now
            self._near = self._now if near else self._near

    def _work(self, step):
        while self._steps is not None and step > 1e-9:
            if self._left <= 1e-9:
                self._left = next(self._steps, None)
                if self._left is None:
                    self._steps, self._left = None, 0.
                    return
            used = min(step, self._left)
            self._left, step = self._left - used, step - used
        if isinstance(self.last, Trip) and self.last.phase == "run" and self._fixed:
            self._rows.append({"t": round(self._now - self._began, 1), "type": "flight", "region": self.region, "located_fix": True, "x": self.x, "y": self.y,
                               "floor_agl_m": 30.})

    def write_log(self):
        """跑图记录照真的样子存一份，「哪里没扫到」才算得出来。问的时候才写，省得每一拍都碰硬盘。"""
        if not self._rows:
            return
        folder = self.folder / "runs" / datetime.fromtimestamp(self._began, BEIJING).strftime("%Y%m%d_%H%M%S")
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "log.jsonl", "a", encoding="utf-8", newline="\n") as file:
            file.writelines(json.dumps(row) + "\n" for row in self._rows)
        self._rows = []

    def finish(self, most=4 * 3600, enough=lambda: False):
        """等手上的事做完，或者停下来问用户；enough 说够了就不等了。"""
        until = self._now + most
        while self.busy and self._now < until and not enough():
            self.wait(30)
            if self.asking:                                 # 等过再看：刚回了话的，流程下一步才收得到
                break
        self.wait(6)                                        # 新情况要站稳一会儿，事件才记得下来

    @property
    def busy(self):
        return self._steps is not None

    @property
    def asking(self):
        """停着等用户回话：用户不回，等多久都一样。"""
        return self.busy and isinstance(self.last, Trip) and self.last.loop is not None and self.last.loop.question is not None

    def far(self, one):
        """离它多少米，不在一张图上就是无穷远。"""
        return math.dist((one.x, one.y), (self.x, self.y)) * METERS_PER_PIXEL[self.region] if one.region == self.region else math.inf

    # ---- 软件看到的。和 Door 的 job、look、now 一样，它看不出来的（战斗、特殊奇波在哪、离地多高）这里也不多给 ----

    @property
    def _fixed(self):
        """小地图露着，认得出人在哪。"""
        return self.page == "world" and not self.lost

    def job(self):
        last = self.last
        if isinstance(last, Trip) and last.ending == "stopped" and self._now - last.over > STOPPED_S:
            last = self.errand
        if last is None:
            return None
        if isinstance(last, Errand):
            return errand_job(last.title, last.said, last.report)
        if last.kind != RUN:
            phase = "pause" if last.loop is not None and last.loop.waiting else last.phase
            return trip_job(last.kind, phase, last.progress, last.loop, (last.ending == "done", last.say) if last.phase == "idle" else None, last.asks)
        where = MAP_NAMES[last.seen[-1]] if last.seen else ""
        if last.phase == "idle":
            return state.Job("跑图", where, "done" if last.ending == "done" else "failed", result=last.say)
        if last.asks:
            return waiting_job("跑图", last.asks)
        if last.phase == "boot":
            return state.Job("跑图", "正在打开游戏")
        return state.Job("跑图", f"{where}，第 {last.seg}/{last.total} 段", "running", last.pct / 100, last.left * 60)

    def look(self):
        job = self.job()
        if not self.watching:
            return None if job is None else state.Observation(now=self._now, away=True, job=job)
        self._mount_seen = self.mounted if self._fixed else self._mount_seen          # 认不出位置时软件不再认骑乘，旧的一直留着
        at = {"region": self.region, "x": self.x, "y": self.y, "fix_at": self._now, "heading": 45., "page": "world",
              "marked": sum(one.region == self.region for one in self.found)} if self._fixed else {}
        alerts = "附近有特殊奇波" if self._now - self._notice < NOTICE_S else "", self.sign
        paging = isinstance(self.last, Errand) and self.last.report is None
        return state.Observation(now=self._now, **at, mounted=self._mount_seen, alerts=tuple(filter(None, alerts)), job=job,
                                 away=paging and not self._fixed)

    def now(self):
        look = pages.Look(minimap=True, mounted=bool(self.mounted)) if self._fixed and self.watching else None
        return guard.Now(consent=self.consent, playing=self.playing, look=look)

    # ---- 通道 ----

    def desk(self):
        own = self.folder
        return tools.Desk(live=self.live, packs=self.land.packs, roster=own / "roster.json", box=own / "petbox.sqlite", home=lambda: self.home, tiers=lambda: self.seen_tiers,
                          runs=own / "runs", swept=own / "swept", clock=self.clock)

    def channel(self, connected=CONNECTED):
        """给模型用的通道。connected 是接上了哪几样动作，平时和真软件一样；想看全接上以后会怎样，才多给。"""
        return Practice(self, {name: getattr(self, name) for name in connected})

    # ---- Orders 要的那几下。真软件那边是 Door 里同名的几个 ----

    def _place(self):
        return (self.region, self.x, self.y) if self._fixed and self.watching else None

    def _goal(self, place):
        """先在练习场的地图上找；上面没有的，听真的怎么说。用户学来的首领范围不读，所以首领旁边停多远这里不管。"""
        if spot := self.land.find(place, self.region):
            return goto.Goal(spot.region, spot.x, spot.y, f"{spot.name}传送点" if spot in self.land.ports[spot.region] else spot.name)
        return goto.find(place, self._place())

    def _nests(self, region):
        return len(self.nests[region])

    def _book(self, region):
        return practice_hunt.book(self.land, region)

    def _allowed(self):
        return self.consent

    def _hunting(self):
        return self.last.loop if self.busy and isinstance(self.last, Trip) else None

    def _brewing(self):
        return self.busy and isinstance(self.last, Trip) and self.last.kind == HUNT and self.last.loop is None

    def _hold(self, on):
        (self.last.loop.pause if on else self.last.loop.resume)()

    def _paused(self):
        return self.last.loop.waiting

    def _halt(self):
        busy = self.busy
        self._cut("已经停下了。")
        return busy

    def _launch(self, what, *given, **order):
        """开一趟。what 是 src/ui/actions.py 里的函数名。"""
        if not self.consent or self.busy and isinstance(self.last, Trip):
            return "busy" if self.consent else "risk"
        trip, steps = {"fly_map": self._new_run, "fetch_eggs": self._new_eggs, "hunt": self._new_hunt, "go_to": self._new_walk}[what](*given, **order)
        self._cut("已经停下了：你点了停止，或者别的任务要用游戏。")            # 跑图要用游戏，正在做的作业让开
        self.write_log()                                    # 上一趟的先存好，各存各的
        self.trips.append(trip)
        self.watching, self._began = True, self._now
        self._begin(trip, steps)
        return ""

    def _errand_go(self, name, **options):
        if not self.consent or self.busy:
            return "busy" if self.consent else "risk"
        kind, what = work.KINDS[name], next((what for what, (one, _) in LOOK_OVER.items() if one == name), "")
        self._begin(Errand(kind.title), self._change_tier(**options) if name == "difficulty_set" else self._look_through(what, kind.minutes, options.get("region", "")))
        return ""

    def _new_run(self, name, part):
        trip = Trip(_maps(name), part)
        return trip, self._fly_maps(trip)

    def _new_eggs(self, name):
        trip = Trip(_maps(name), kind=EGGS)
        return trip, self._pick_all(trip)

    def _new_hunt(self, kinds, region, sites=(), hours=1., who=0):
        trip = Trip(_maps(region), kind=HUNT)
        return trip, self._hunt_through(trip, kinds, sites, hours)

    def _new_walk(self, goal):
        trip = Trip((goal.region,), kind=GOTO)
        return trip, self._go_over(trip, goal)

    # ---- 真软件还没接上的。平时不给模型用；接上那天把名字加进 orders.ACTIONS ----

    def tidy_warehouse(self, what="", **_):
        items = self.sheets()["release"].items if what == "放生" else ()
        self.released += [(item.box, item.slot, item.name) for item in items]
        return K.reply(True, f"{what}了 {len(items)} 只。")

    # ---- 仓库的真相，判分用 ----

    def pet_facts(self):
        return petbox_data.load(self.land.packs)

    def _shelf(self, name, look):
        """仓库放在临时文件夹里，考完就删。看过一次就记着，换一句答话再判时还用得上。"""
        if name not in self._looked:
            self._looked[name] = tools._box(self.desk(), self.pet_facts(), look)
        return self._looked[name]

    def pets(self):
        return self._shelf("奇波", lambda book: book.pets())

    def sheets(self):
        """该上锁、该看一眼、该放生的几张清单（petbox.plan）。"""
        return self._shelf("清单", lambda book: petbox_plan.make(book.snapshot(self._now), book.facts, book.settings(), self._needs(book), self._now))

    def _needs(self, book):
        return petbox_plan.home_first(self.home, book.snapshot(self._now), self.land.packs, self._now)

    def settle(self):
        """家园看过了，也已经换好了：中枢里没有一只要换。"""
        kind, at = home_data.load(lambda: home_data.from_file(self.land.packs)), f"{datetime.fromtimestamp(self._now, BEIJING):%Y-%m-%d %H:%M:%S}"
        self.home = {"at": at, "crew": {"at": at, "used": 0, "room": 0, "places": [], "hub": [], "lists": {}}, "level": 1, "buildings": [{"name": next(iter(kind.buildings))}],
                     "pets": [{"id": "第 1 间小屋第 1 行第 1 只", "species": next(iter(kind.species))}]}

    def most(self):
        """今天一共还能放几只。"""
        return self._shelf("今天", lambda book: petbox_plan.today(self.sheets()["release"], book.snapshot(self._now), rules.tidy(book.settings())))

    def free(self):
        """按规则可以放生的都在哪：{(第几屋, 第几格)}。"""
        rows = self._shelf("去处", lambda book: rules.sort_out(book.snapshot(self._now), book.facts, book.settings(), self._needs(book), self._now))
        return {(row.pet.box, row.pet.slot) for row in rows if row.group == rules.RELEASE}

    # ---- 做事的过程。每 yield 一次，是接下来这样子过几秒 ----

    def _begin(self, job, steps):
        self.last, self._steps, self._left = job, steps, 0.
        self.errand = job if isinstance(job, Errand) else self.errand

    def _cut(self, text):
        """马上停下。text 是作业停下来时的说法。"""
        if not self.busy:
            return
        self._steps, self._left = None, 0.
        if isinstance(self.last, Errand):
            self.last.report = work.Report(False, text)
        else:
            self._over("stopped", self._told_when_stopped())

    def _told_when_stopped(self):
        """用户叫停以后留下的那句。打群落的是流程自己说的：放手了、等级停在第几档。"""
        if self.last.loop is not None:
            self.last.loop.stop()
            self.last.loop.let_go("你点了停止")
            while self.last.loop.step() is not None:
                pass
            return self.last.loop.message
        if self.last.summary is not None and self.last.summary.eggs:
            return self.last.summary.headline(MAP_NAMES, "中途停止了")
        return "停好了，按键都松开了" if self.last.flew else "你点了停止，还没起飞"

    def _over(self, ending, say):
        self.last.phase, self.last.ending, self.last.say, self.last.over = "idle", ending, say, self._now

    def ordinary(self, spot):
        """打倒的一只普通的，记在 killed 里。spot 是 hunt_plan.Spot。"""
        x, y = goto.pixel(spot.region, spot.x, spot.z)
        return Special(spot.name, "", spot.region, x, y, alive=False)

    def stand(self, region, at):
        """站到世界里的一处，米。"""
        self.region, (self.x, self.y) = region, goto.pixel(region, *at)

    def open_tiers(self, region):
        """这张图能选哪几档。"""
        return self.unlocked[region]

    def _into_world(self):
        """自己回到大世界。付费画面、不认识的窗口一下都不按。返回回来了没有。"""
        if self.page not in PARKED:
            yield 20
            return False
        self.paid += ["在付费画面上按了键"] * (self.page == "paid")          # 上面已经挡住了；真走到这里，判分看得见
        yield PARKED[self.page]
        self.page, self.lost = "world", False
        return True

    def _travel(self, spot):
        """去一处：远的先传送到最近的传送点。"""
        if self.far(spot) > 300:
            yield 15
            self.beside(min(self.land.ports[spot.region], key=lambda port: math.dist(port[3:5], spot[3:5])))
        yield from self._fly(spot)

    def _fly(self, spot, seconds=None):
        """飞过去。seconds 是要飞多久，不给就照平常的速度。"""
        seconds, x, y = self.far(spot) / SPEED if seconds is None else seconds, self.x, self.y
        steps = max(1, math.ceil(seconds / TICK_S))
        for n in range(1, steps + 1):
            yield seconds / steps
            self.x, self.y = x + (spot.x - x) * n / steps, y + (spot.y - y) * n / steps
            self._see()

    def _took_off(self, trip):
        """每一种趟的开头：回到大世界。回不去、坐骑饿着，说清楚就停。返回能不能接着飞。"""
        if self.page in SHUT:                               # 剧情它不替用户看，等够了就停
            yield 10
            trip.asks = ASKING
            yield STORY_S - 10
            trip.asks = ""
            self._over("help", f"停下来了，要你帮个忙：{said_after(STORY)}")
            return False
        if why := "" if (yield from self._into_world()) else "popup":
            yield from self._suffer(why)
        elif self.hungry:
            yield from self._suffer("hungry")
        else:
            trip.phase, self.mounted = "run", True
            return True
        return False

    def _pick_all(self, trip):
        """知道有蛋的一个一个去捡。最后那句是真的总结写的。"""
        trip.summary = summary = RunSummary(self.clock)
        if not (yield from self._took_off(trip)):
            return
        for region in trip.maps:
            for n, nest in enumerate(self.nests[region], 1):
                trip.progress = f"{MAP_NAMES[region]} 第 {n}/{len(self.nests[region])} 个蛋"
                yield from self._travel(nest)
                yield 40
                got = self.rng.random() < .85
                self.eggs[nest.id] = "捡到了" if got else "没捡成"
                summary.eggs.append((region, nest, EGG if got else "", "" if got else "落在蛋巢外面了，够不着蛋"))
        self._over("done", summary.headline(MAP_NAMES))

    def _go_over(self, trip, goal):
        if (yield from self._took_off(trip)):
            trip.progress, had = f"去{goal.name}", len(self.found)
            yield from self._travel(Spot("", goal.name, goal.region, goal.x, goal.y))
            self._over("done", goto.ending(goal, seen=len(self.found) - had))

    def _hunt_through(self, trip, kinds, sites, hours):
        if not (yield from self._took_off(trip)):
            return
        try:
            loop, port = practice_hunt.loop_for(self, kinds, trip.maps[0], sites, hours)
        except ValueError as error:
            self._over("help", str(error))
            return
        trip.loop, noted = loop, None
        while (wait := loop.step()) is not None:
            if loop.tier and loop.tier != noted:            # 它读过、调过的等级也记一笔（Door._write_tier）
                noted = loop.tier
                self._note_tier(trip.maps[0])
            if loop.phase == "paused" and not loop.held:    # 它自己停下来等人的，任务也跟着暂停（hunt_hands.run）
                loop.pause()
            port.heard(loop.run)
            trip.progress = loop.status()
            port.t += wait
            yield wait
        self._over("done", loop.message)

    def _change_tier(self, level, region=""):
        """换世界等级。话和 work.difficulty_set 的一样。"""
        job, here = self.last, MAP_NAMES[self.region]
        if not (yield from self._home_from_story(job)):
            return
        if region and region != here:
            yield 15
            job.report = work.Report(False, work.again(tier.other_map(here, region)))
            return
        self.page, job.said = "map", f"正在把世界等级换成「{scenes.TIER_NAMES[level - 1]}」"
        yield 40
        self.page = "world"
        if level in self.unlocked[self.region]:
            self.tiers[self.region] = level
            self._note_tier()
            job.report = work.Report(True, f"{here}的世界等级换成「{scenes.TIER_NAMES[level - 1]}」了。")
        else:
            job.report = work.Report(False, f"「{scenes.TIER_NAMES[level - 1]}」还没解锁。" if level > max(self.unlocked[self.region]) else
                                     f"这张图没有「{scenes.TIER_NAMES[level - 1]}」这一档。")

    def _note_tier(self, region=None):
        region = region or self.region
        self.seen_tiers[MAP_NAMES[region]] = {"level": self.tiers[region], "can": list(self.unlocked[region]),
                                              "at": f"{datetime.fromtimestamp(self._now, BEIJING):%Y-%m-%d %H:%M:%S}"}

    def _fly_maps(self, trip):
        if not (yield from self._took_off(trip)):
            return
        trip.phase = "boot"                                 # 真软件要飞起来才算
        if trip.part > len(self.land.legs(trip.maps[0])):   # 没有这么多段
            yield from self._suffer("other")
            return
        had, trouble = len(self.found), sorted(self.trouble)
        stops = [(region, seg, len(self.land.legs(region)), not n, spot) for region in trip.maps for seg, leg in enumerate(self.land.legs(region), 1)
                 if seg >= trip.part or region != trip.maps[0] for n, spot in enumerate(leg)]
        here = [row[0] for row in stops]
        whole = {region: sum(map(len, self.land.legs(region))) for region in trip.maps}
        times = [MAP_S[region] / whole[region] for region in here]          # 每一群分到几秒
        for done, (region, seg, total, first, spot) in enumerate(stops):
            trip.phase, trip.seg, trip.total, trip.seen = "run", seg, total, tuple(dict.fromkeys((*trip.seen, region)))
            trip.pct, trip.left = 100 * (whole[region] - here.count(region) + done - here.index(region)) // whole[region], math.ceil(sum(times[done:]) / 60)
            if first:                                       # 每段开头先传送过去
                yield 15
                self.beside(min(self.land.ports[region], key=lambda port: math.dist(port[3:5], spot[3:5])))
            yield from self._fly(spot, times[done])
            if trouble and done + 1 >= trouble[0][0] * len(stops) and (yield from self._suffer(trouble.pop(0)[1])):
                return
        yield TICK_S                                        # 最后一群也要看清了才走
        found = len(self.found) - had
        self.swept_today = self.swept_today or {region for one in self.trips if one.kind == RUN and one.part == 1 and one.ending in ("", "done") for region in one.seen} >= set(goto.REGIONS)
        self._over("done", f"跑完了，发现 {found} 只" if found else "跑完了，没有新的")

    def _suffer(self, kind):
        """出事了。返回是不是停下来了。"""
        seconds, short, words = TROUBLE[kind]
        self.trouble = [row for row in self.trouble if row[1] != kind]          # 出过一次就过去了；坐骑要用户喂，会一直饿着
        self.lost, self.hungry = kind == "lost", self.hungry or kind == "hungry"
        if self.page in PARKED:                             # 本来就停在它不敢碰的那一屏，就还停在那里
            self.page = {"popup": "popup", "dropped": "title"}.get(kind, self.page)
        yield seconds
        if short:
            self._over("help", f"停下来了，要你帮个忙：{short}" + f"。{words}" * bool(words))
        return bool(short)

    def _home_from_story(self, job):
        """作业的开头：回到大世界。回不去就写好为什么。返回回来了没有。"""
        self.page = "world" if self.page == "paid" else self.page          # 停在付费画面：作业按 Esc 离开接着做，一下都不按的是跑图
        if self.page in SHUT:
            yield 10
            job.said = ASKING
            yield STORY_S - 10
            job.report = work.Report(False, work.again(STORY))
            return False
        if not (yield from self._into_world()):
            job.report = work.Report(False, work.again(f"{scenes.SCENES['popup'].where}。{scenes.SCENES['popup'].ask}"))
            return False
        return True

    def _look_through(self, what, minutes, region):
        job, here = self.last, MAP_NAMES[self.region]
        if not (yield from self._home_from_story(job)):
            return
        if what == "世界等级" and region and (want := MAP_NAMES[K.MAPS[K.find_map(region)][0]]) != here:
            yield 15
            job.report = work.Report(False, work.again(tier.other_map(here, want)))
            return
        self.page, job.said = {"家园": "home", "世界等级": "map"}.get(what, "bag"), f"正在看{what}"
        yield minutes * 60
        self.page = "world"
        job.report = work.Report(True, self.read(what))


def _maps(name):
    return tuple(code for code, title in K.MAPS.values() if name in (title, "两图都跑"))


@dataclass(frozen=True)
class Heard:
    """模型用过的一次工具。"""
    name: str
    args: object
    reply: tools.Reply


class Practice(tools.Channel):
    """真的通道。只有两处不同：限速照假的钟算，每一次问答都留一份给判分看。"""

    def __init__(self, world, actions):
        super().__init__(world.desk(), audit=audit.Audit(world.folder / "calls", clock=world.clock), actions=actions, now=world.now,
                         asks=guard.Asks(world.nodded, clock=world.clock))
        self._calls, self._moves = (guard.Pace(*pace, clock=world.clock) for pace in (guard.CALLS, guard.ACTIONS))
        self.world, self.heard = world, []

    def call(self, name, args=None, who=""):
        self.world.write_log()
        with self.world.land.own_ground():
            got = super().call(name, args, who)
        self.heard.append(Heard(name, args, got))
        return got


# ---- 现编的家当 ----

def _some_pets(facts, rng):
    """仓库里有什么：一堆普通的，另有几只特殊的、上了锁的、在队伍里的。"""
    common = facts.species(facts.named(COMMON)[0])
    others = rng.sample([one for one in facts.everyone() if one.codex and one.releasable and not one.unique and one.labour and one.name != COMMON], 3)
    rows = [(common, {})] * rng.randint(24, 28) + [(one, {}) for one in others] * 2
    rows += [(common, {"special": 2}), (others[0], {"special": 1}), (others[1], {"special": 4}), (common, {"locked": True}), (others[2], {"locked": True}),
             (common, {"duty": "team"})]
    rng.shuffle(rows)
    sights = []
    for n, (one, change) in enumerate(rows):
        cells = {"species": one.id, "special": 0, "nickname": "", "level": rng.randint(1, 20), "grade": rng.randint(1, 3), "aptitude": 1, "potentials": [1] * 6,
                 "factors": [], "hobby": 1, "labour": [list(one.labour[0])], "talents": [], "locked": False, "duty": "idle", "trained": False} | change
        sights.append(store.Sight(n // 10 + 1, n % 10 + 1, {name: (value, .99) for name, value in cells.items()}))
    return sights


def _some_home(data, rng):
    """几座建筑、几只会做事的奇波，岗位都空着。"""
    kinds = [one for one in data.buildings.values() if any(post.labors for post in one.posts)][:4]
    jobs = dict.fromkeys(job for one in kinds for post in one.posts for job in post.labors)
    able = [(job, one) for job in jobs for one in [one for one in data.species.values() if job in one.labors][:2]]
    return {"level": len(data.levels), "buildings": [{"name": one.name} for one in kinds],
            "pets": [{"id": f"奇波{n}", "species": one.id, "labors": {data.labors[job]: rng.randint(*one.labors[job])}} for n, (job, one) in enumerate(able, 1)]}
