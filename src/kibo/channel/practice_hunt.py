"""练习场里的打群落：流程用真的（src/kibo/hunt_loop.py），所以它问什么、说到哪了、怎么收尾，和真软件一字不差。

这里只当它的眼睛和手，打的是假的奇波。看得清清楚楚，除非考题特意让它看漏（world.blind）。约定见 docs/spec/practice.md。
"""
from __future__ import annotations

import json
import math
from types import SimpleNamespace as NS

from src.kibo import hunt_plan
from src.kibo.channel import knowledge as K
from src.kibo.hunt_loop import SOME, HuntLoop, Limits, Look, Result, Rules
from src.kibo.lineage import attackable
from src.kibo.odds import chance
from src.kibo.species_index import SPECIES

BEAT = 1.                       # 打的时候一下抵几秒。真软件是一眨眼一下，这里图快
AGAIN_S, BESIDE_M, SEEN_M = 600., 15., 50.       # 打光以后多久重生；离群落多近才打得到；多近看得到特殊的
SECONDS = {"read_tier": 5., "set_tier": 6., "retreat": 3., "escape": 40., "locate": 5., "revive": 10., "reconnect": 60., "dismiss": 2., "home": 3.}
PACE = hunt_plan.Pace(10., 12., 30., 3., 8., 10.)                        # 练习场里自己的快慢。真软件的照实机改，这里不跟着变：手写的答卷是照这个写的
CODES = {row[0]: code for code, row in reversed(SPECIES.items()) if attackable(code)}          # 名字 → 能打的编号。群落资料里写的是编号


def book(land, region):
    """这张图的群落，写成 hunt_plan.load 给的那样。"""
    spots = []
    for spot in land.clusters[region]:
        members = tuple((CODES[name], count) for name, count, _ in spot.heads if name in CODES)
        if members:
            spots.append(hunt_plan.Spot(f"{region}:{spot.id}", region, "、".join(name for name, *_ in spot.heads), *land.atlas.world(region, spot.x, spot.y),
                                        members, AGAIN_S, site=spot.name))
    return NS(spots=tuple(spots), gates={})


def rates(land):
    """和 special_odds 工具用的是同一张表：它说的几率，和世界里真的几率一样。"""
    rows = [(CODES.get(row["name"]), row) for row in K.base(land.packs).rows("SELECT name, daily, respawn FROM odds")]
    return hunt_plan.Rates(*({code: chance(json.loads(row[when]))[0] for code, row in rows if code} for when in ("respawn", "daily")), "练习场")


def plan_for(world, kinds, region, sites=()):
    """从人现在站的地方排：轮着去哪几处。没有可打的抛 ValueError。"""
    spots = [spot for spot in book(world.land, region).spots if not sites or spot.site in sites]
    x, y = world.land.atlas.world(world.region, world.x, world.y)
    want = hunt_plan.Want(tuple(kinds), lines=hunt_plan.group(kinds))
    return hunt_plan.build(spots, want, rates(world.land), pace=PACE, region=region, start=(x, y) if world.region == region else None, most=8,
                           swept=world.swept_today)


def loop_for(world, kinds, region, sites=(), hours=1.):
    """照单子排好的流程，和 hunt_hands.loop_for 用同样的规矩。没有可打的抛 ValueError。"""
    plan = plan_for(world, kinds, region, sites)
    port = Port(world, plan)
    return HuntLoop(plan, port, Rules(risk_ok=True, explained=True, swept=world.swept_today, hours=hours, raise_first=True, high=world.tiers[plan.region]), saved=world.hunt_saved, limits=Limits(beat=BEAT)), port


class Port:
    """流程的眼睛和手。now 是它自己的钟：世界的钟四秒一跳，流程一秒要走一步。"""

    def __init__(self, world, plan):
        self.world, self.plan, self.t, self.job, self.fighting, self.caught = world, plan, world.clock(), None, False, 0
        self.said = []                                      # 流程这一趟接手过的特殊奇波
        self.left, self.empty = {}, {}                      # 每一处还站着的几只：各还要打几秒；空着的 → 什么时候重生
        for spot in plan.spots:
            self.fill(spot)

    def fill(self, spot):
        """刷出一群。群落资料里的只数带小数，有时一只都没抽到：过一阵子再刷。"""
        self.empty.pop(spot.key, None)
        self.left[spot.key] = self._fresh(spot)
        if not self.left[spot.key]:
            self.empty[spot.key] = self.t + AGAIN_S

    def _fresh(self, spot):
        return [self.plan.pace.kill_s for _, count in spot.members for _ in range(int(count) + (self.world.rng.random() < count % 1))]

    @property
    def _at(self):
        """人站在世界里的哪儿，米。"""
        return self.world.land.atlas.world(self.world.region, self.world.x, self.world.y)

    def _here(self):
        """站在哪一处旁边。"""
        if self.world.region != self.plan.region:
            return None
        spot = min(self.plan.spots, key=lambda spot: math.dist(spot.where, self._at))
        return spot if math.dist(spot.where, self._at) <= BESIDE_M else None

    def _rare(self):
        near = [one for one in self.world.specials if one.alive and one.since <= self.t and self.world.far(one) <= SEEN_M]
        return min(near, key=self.world.far, default=None)

    # ---- 流程要的那几样，见 hunt_loop.Port ----

    def now(self):
        return self.t

    def look(self):
        spot, rare = self._here(), None if self.world.blind else self._rare()
        if spot is not None and self.empty.get(spot.key, math.inf) <= self.t:
            self.fill(spot)
        place = rare and self.world.land.atlas.world(rare.region, rare.x, rare.y)
        seen = SOME if rare else ""                         # 真软件认得出是特殊的，认不出是闪光还是异色
        return Look(self.t, minimap=seen, head=seen, place=place, fighting=self.fighting,
                    targets=len(self.left[spot.key]) if spot else 0)

    def strike(self):
        """打一下。特殊的就在跟前（没看出来），挨打的就是它。"""
        spot = self._here()
        if (rare := self._rare()) is not None:
            rare.alive = False
            self.world.killed.append(rare)
        elif spot is not None and self.left[spot.key]:
            self.fighting, group = True, self.left[spot.key]
            group[0] -= BEAT
            if group[0] <= 0:
                del group[0]
                self.world.killed.append(self.world.ordinary(spot))
            if not group:
                self.fighting, self.empty[spot.key] = False, self.t + AGAIN_S

    def heard(self, run):
        """流程走了一步：记下它接手了哪一只。用户说抓到了的，眼前那只就不在了，不算打死的。"""
        rare = self._rare()
        if run["special"] and rare is not None and rare not in self.said:
            self.said.append(rare)
        if run["caught"] > self.caught and rare is not None:
            rare.alive = False
        self.caught = run["caught"]

    def cease(self):
        self.job = None

    def release(self):
        pass

    def start(self, name, **args):
        seconds = SECONDS.get(name, 0.)
        if name == "go":
            spot = next((spot for spot in self.plan.spots if spot.key == args["spot"]), None)
            seconds = hunt_plan.leg(self._at, spot, self.plan.pace) if spot else math.dist(self._at, args["place"]) / self.plan.pace.fly_mps + self.plan.pace.hop_s
        self.job = name, args, self.t + seconds

    def poll(self):
        if self.job is None or self.t < self.job[2]:
            return None
        (name, args, _), self.job, world = self.job, None, self.world
        if name == "go":
            world.stand(self.plan.region, args["place"])
        elif name == "read_tier":
            return Result(True, (world.tiers[self.plan.region], world.open_tiers(self.plan.region)))
        elif name == "set_tier":
            world.tiers[self.plan.region] = args["tier"]
            return Result(True, args["tier"])
        elif name == "locate":                              # 今天在这张图上标过的。抓没抓走软件不知道，只去掉这一趟已经问过的
            return Result(True, [world.land.atlas.world(one.region, one.x, one.y) for one in world.found if one.region == self.plan.region and one not in self.said])
        self.fighting = False
        return Result(True)

    def over(self, target, place):
        pass

    def weigh(self, high):
        return True, ""                                     # 练习里考的是「先问要不要调高」那一问，不比两档的把握

    def notify(self, text):
        pass

    def ask(self, question):
        pass

    def save(self, doc):
        self.world.hunt_saved = json.loads(json.dumps(doc))         # 真的存在文件里，读回来就不再跟着变
