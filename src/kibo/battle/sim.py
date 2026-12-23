"""离线对战模拟：按时间轴推演敌人出招和我方动作，不开游戏就能比不同打法的胜率、用时和受伤。

只在内存里算，不碰游戏、画面和键鼠。有数据依据的规则写成下面的常量；没有依据、只能假定的全放在 Rules 里，
方便改了重跑，看结论还成不成立。没有模拟的：走位和距离、印记、奇波自己的普攻、药品。约定见 docs/spec/battle.md。

    .venv/Scripts/python.exe -X utf8 -m src.kibo.battle.sim --team 甲,乙,丙 --enemy 1001,1002*3 --games 20 --seed 1
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import Counter
from dataclasses import dataclass, field
from heapq import heappop, heappush
from pathlib import Path

from .controller import BUFFER, COUNTER_OPEN, KINDS, SAME_WAIT, SWAP_LOCK, Alert, Controller, Foe, Intent, Reading
from .policy import Policy, preset
from .profile import HARVEST, alert_colour, build, leads, read_sources

# 下面这些在配置表、全局战斗配置或教程里有明文
BREAK_S, BREAK_BONUS = 11., .5          # 架势破坏持续多久、多挨多少伤害
GUARD, GUARD_S = .3, .87                # 反制没弹开时的减伤，和这个架势维持多久
PARRY_CUT = {"破坏": .10}               # 反制成功削掉架势上限的一成，其他职业 7%
SWAP_POINTS, SWAP_POINT_S = 3, 8.       # 换人点数上限、几秒回一点
ENERGY_SHARE, ENERGY_SECOND = .5, (.417, .208)      # 回能分给队友的比例；场上、场下每秒自己回多少
TOKENS = 3                              # 敌人同时出招的名额


@dataclass(frozen=True, slots=True)
class Rules:
    """没有数据、只能假定的规则。"""
    stagger_s: float = 1.2      # 敌人被反制后发愣多久
    slip: float = .5            # 没闪在完美窗口里，靠位移躲开的机会
    slow_s: float = .6          # 完美闪避的 0.8 秒慢动作，相当于把敌人拖后多久
    knock_s: float = .5         # 挨打后多久动不了，这段时间也不再挨打
    kibo_power: float = 300.    # 奇波技一次多少倍率


@dataclass(frozen=True, slots=True)
class Strike:
    """敌人的一招，时间从出招算起（秒）。"""
    length_s: float
    hits: tuple                 # ((时刻, 倍率 %, 能不能反制), …)
    alerts: tuple = ()          # ((时刻, 颜色), …)
    dodges: tuple = ()          # ((从, 到), …) 完美闪避的窗口
    cooldown_s: float = 6.
    token: int = 1              # 占几个出招名额


@dataclass(frozen=True, slots=True)
class Enemy:
    name: str
    kind: str                   # 首领、精英、小怪
    hp: float                   # 合计多少倍率（%）才打得死
    hurt: float                 # 100% 倍率打掉我方百分之几的血
    strikes: tuple = ()
    elements: tuple = ()
    stance: float = 0.          # 架势槽总量，0 是没有
    coop_at: float = .7         # 架势剩到几成时能合击
    token_s: float = 1.5        # 几秒回一个出招名额
    rest_s: tuple = (4., 5.5)   # 两招之间歇多久


@dataclass(frozen=True, slots=True)
class Eyes:
    """看画面看得多准。"""
    every_s: tuple = (.05, .07)     # 隔多久一帧；子会话取帧中位 54 毫秒
    lag_s: float = .06              # 截图到读完
    blank: float = .08              # 每一项看不清的机会
    wrong: float = .02              # 每一项读错的机会
    miss: float = .1                # 整次预警都没认出来的机会
    colour: float = .05             # 预警颜色认错的机会
    ghosts: float = .5              # 每分钟凭空看到几次预警
    dark_from: float = math.inf     # 从这时起什么都看不清
    special_from: float = math.inf  # 从这时起认出特殊奇波
    foes: bool = True               # 看不看得到敌人的血条
    exact: bool = False             # 直接知道命中时刻，只给仿官方托管用


@dataclass(frozen=True, slots=True)
class Hands:
    delay: tuple = (.08, .20)       # 决定以后多久键才真正按下


PERFECT = Eyes((.03, .03), 0., 0., 0., 0., 0., 0., exact=True)
INSTANT = Hands((0., 0.))


@dataclass(frozen=True, slots=True)
class Result:
    outcome: str                # 赢、倒光、撤、停、超时
    seconds: float
    hurt: float                 # 全队一共掉了多少血，百分点
    downs: int
    parried: tuple              # (弹开几次, 来了几次)，只数有预警、能反制的
    dodged: tuple               # (完美闪开几次, 来了几次)，只数有预警、不能反制的
    breaks: int
    casts: dict = field(compare=False)
    last_cast: float = field(default=0., compare=False)


class _Hero:
    def __init__(self, profile):
        self.p, self.hp, self.energy, self.kibo = profile, 100., 0., 0.
        self.used, self.free, self.live = {}, {}, set()
        self.safe = self.parry = self.guard = self.slip = self.riposte = self.cast_at = self.step_end = -math.inf
        self.evaded = -math.inf     # 完美闪避护到什么时候，统计用
        self.step, self.boost = 0, None     # 普攻第几段；(接什么, 倍率, 占几秒, 到什么时候)

    def ready(self, slot, t):
        move = self.p.moves.get(slot)
        return move is not None and sum(t - at < move.cooldown_s for at in self.used.get(slot, ())) < move.charges


class _Foe:
    def __init__(self, enemy):
        self.e, self.hp, self.stance = enemy, enemy.hp, enemy.stance
        self.strike, self.sid, self.start, self.delay, self.shown = None, 0, 0., 0., []
        self.broken = self.slowed = -math.inf
        self.cooldown, self.coop = {}, False


class _Fight:
    def __init__(self, team, enemies, brain, seed, eyes, hands, rules, limit_s):
        self.rnd, self.brain, self.eyes, self.hands, self.rules, self.limit = random.Random(seed), brain, eyes, hands, rules, limit_s
        self.heroes, self.foes = [_Hero(p) for p in team], [_Foe(e) for e in enemies]
        self.t, self.queue, self.count, self.active, self.lock = 0., [], 0, 0, 0
        self.points, self.tokens, self.token_s = 0., 1., min((e.token_s for e in enemies), default=1.5)
        self.key, self.holding, self.ghost, self.over = None, -math.inf, None, ""
        self.hurt, self.downs, self.breaks, self.casts, self.last_cast = 0., 0, 0, Counter(), 0.
        self.parried, self.dodged = [0, 0], [0, 0]

    def push(self, t, what, *args):
        self.count += 1
        heappush(self.queue, (t, self.count, what, args))

    def run(self):
        for i in range(len(self.foes)):
            self.push(self.rnd.uniform(.5, 1.5), self.begin, i, 0)
        self.push(0., self.look)
        while self.queue and not self.over:
            t, _, what, args = heappop(self.queue)
            if t > self.limit:
                self.t, self.over = self.limit, "超时"
                break
            self.flow(t - self.t)
            self.t = t
            what(*args)
        return Result(self.over or "超时", round(self.t, 2), round(self.hurt, 1), self.downs, tuple(self.parried), tuple(self.dodged),
                      self.breaks, dict(self.casts), round(self.last_cast, 2))

    def flow(self, dt):
        for i, h in enumerate(self.heroes):
            h.energy = min(100., h.energy + dt * ENERGY_SECOND[i != self.active])
        self.points = min(SWAP_POINTS, self.points + dt / SWAP_POINT_S)
        self.tokens = min(TOKENS, self.tokens + dt / self.token_s)

    # ------------------------------------------------------------ 敌人

    def begin(self, i, sid):
        f, t = self.foes[i], self.t
        if f.hp <= 0 or f.sid != sid:       # 编号变了，说明这一次出招已经被打断作废
            return
        ready = [s for s in f.e.strikes if f.cooldown.get(s, 0.) <= t and s.token <= self.tokens]
        if not ready:
            if f.e.strikes:
                self.push(t + .4, self.begin, i, sid)
            return
        s = self.rnd.choice(ready)
        self.tokens -= s.token
        f.strike, f.start, f.delay, f.cooldown[s] = s, t, 0., t + s.cooldown_s
        f.sid += 1
        f.shown = []
        for at, kind in s.alerts or (((0., "内部"),) if self.eyes.exact else ()):
            hit = next((h[0] for h in s.hits if h[0] >= at), None)
            if hit is not None and self.rnd.random() >= self.eyes.miss:
                if self.rnd.random() < self.eyes.colour:
                    kind = {"黄": "红", "红": "黄"}.get(kind, kind)
                f.shown.append([t + at, None, kind, t + hit])
        # 统计成功率只算每次预警后面的第一下，一招里后续没有单独预警的不算
        warned = {next((h[0] for h in s.hits if h[0] >= at), None) for at, _ in s.alerts}
        for at, ratio, soft in s.hits:
            self.push(t + at, self.blow, i, f.sid, ratio, soft, at in warned, 0.)
        self.push(t + s.length_s, self.rest, i, f.sid, 0.)

    def held_back(self, f, sid, seen, what, *args):
        """慢动作会把这一招剩下的部分整个推后。"""
        if f.sid != sid or f.strike is None:
            return True
        if f.delay > seen:
            self.push(self.t + f.delay - seen, what, *args, f.delay)
            return True
        return False

    def rest(self, i, sid, seen):
        f = self.foes[i]
        if not self.held_back(f, sid, seen, self.rest, i, sid):
            f.strike = None
            self.push(self.t + self.rnd.uniform(*f.e.rest_s), self.begin, i, sid)

    def interrupt(self, i, wait):
        f = self.foes[i]
        f.strike, f.sid = None, f.sid + 1
        self.push(self.t + wait, self.begin, i, f.sid)

    def blow(self, i, sid, ratio, soft, warned, seen):
        f, h, t = self.foes[i], self.heroes[self.active], self.t
        if self.held_back(f, sid, seen, self.blow, i, sid, ratio, soft, warned):
            return
        if t <= h.safe:
            if t <= h.evaded and not soft and warned:
                self.dodged[0] += 1
                self.dodged[1] += 1
            return
        if soft:
            self.parried[1] += warned
            if t <= h.parry:
                self.parried[0] += warned
                h.safe = t + .5
                self.interrupt(i, self.rules.stagger_s)
                self.damage(f, i, h, h.p.moves["counter"].power, f.e.stance * PARRY_CUT.get(h.p.profession, .07))
                return
        else:
            self.dodged[1] += warned
        if t <= h.slip and self.rnd.random() < self.rules.slip:
            return
        loss = min(h.hp, ratio / 100 * f.e.hurt * self.rnd.uniform(.9, 1.1) * (1 - GUARD if t <= h.guard else 1.))
        h.hp -= loss
        self.hurt += loss
        h.safe, h.step = t + self.rules.knock_s, 0
        if t >= h.cast_at:      # 星鸣技、星决技出手时抗打断很高，挨打不会停；别的都会断
            h.live.clear()
            h.free = dict.fromkeys(KINDS, t + self.rules.knock_s)
        if h.hp <= 0:
            self.fall()

    def fall(self):
        self.downs += 1
        alive = [i for i, h in enumerate(self.heroes) if h.hp > 0]
        if not alive:
            self.over = "倒光"
            return
        self.heroes[self.active].live.clear()
        self.active = alive[0]
        h = self.heroes[self.active]
        h.free, h.safe = dict.fromkeys(KINDS, self.t + .8), self.t + .8

    # ------------------------------------------------------------ 我方

    def target(self):
        if self.foes[self.lock].hp <= 0:
            self.lock = next((i for i, f in enumerate(self.foes) if f.hp > 0), self.lock)
        return self.foes[self.lock]

    def land(self, who, action, power, energy, kibo, stance):
        """我方一次命中。动作中途被打断的，后面几下就不算了。"""
        h = self.heroes[who]
        if action and action not in h.live:
            return
        for i, other in enumerate(self.heroes):
            other.energy = min(100., other.energy + energy * (1. if i == who else ENERGY_SHARE))
            other.kibo = min(100., other.kibo + kibo)
        f = self.target()
        self.damage(f, self.lock, h, power, stance)

    def damage(self, f, i, h, power, stance):
        edge = 1 + sum(h.p.versus.get(e, 0.) for e in f.e.elements)
        f.hp -= power * edge * (1 + BREAK_BONUS if self.t < f.broken else 1.)
        if f.hp <= 0:
            f.strike = None
            if all(foe.hp <= 0 for foe in self.foes):
                self.over = "赢"
        elif f.e.stance and self.t >= f.broken:
            f.stance -= stance
            f.coop = f.stance <= f.e.stance * f.e.coop_at
            if f.stance <= 0:
                f.broken, f.stance, f.coop = self.t + BREAK_S, f.e.stance, False
                self.breaks += 1
                self.interrupt(i, BREAK_S + .5)

    def cast(self, slot, power=None, hits=None, busy=0., aside=False):
        """出一招。busy 秒内放不了别的，但随时能闪和反制；aside 是人已经下场、招还留在场上，不占用现在的主控。"""
        h, t = self.heroes[self.active], self.t
        m = h.p.moves[slot]
        self.count += 1
        action = self.count
        h.live = h.live | {action} if aside else {action}
        hits = hits or m.hits_s or (max(.3, m.free("attack") * .6),)
        power = m.power if power is None else power
        for at in hits:
            self.push(t + at, self.land, self.active, action, *(v / len(hits) for v in (power, m.energy, m.kibo_energy, m.stance)))
        h.used.setdefault(slot, []).append(t)
        self.casts[slot] += 1
        self.last_cast = t
        if not aside:
            h.free = {k: t + m.free(k) for k in KINDS if k != "swap"} | {"swap": t + m.free_s.get("swap", 0.)}
            if busy:
                h.free |= {k: max(h.free[k], t + busy) for k in ("attack", "heavy_attack", "skill", "ultimate")}
            h.safe = max(h.safe, t + m.safe_s)
            h.cast_at = t + m.free("attack") if slot in ("skill", "ultimate", "entry", "coop") else -math.inf
            if slot != "attack":
                h.step = 0
            if slot in h.p.follow:
                h.boost = (*h.p.follow[slot], t + 10)
        return m

    def press(self, intent, again=False):
        """一个键真的按下去了。条件不够就是白按，和游戏里一样。"""
        h, t, name = self.heroes[self.active], self.t, intent.action
        if name == "target":
            alive = [i for i, f in enumerate(self.foes) if f.hp > 0 and i != self.lock]
            self.lock = min(alive, key=lambda i: self.foes[i].hp / self.foes[i].e.hp, default=self.lock)
            return
        slot = "dodge_forward" if name == "dodge" else name
        wait = h.free.get(SAME_WAIT.get(name, name), -math.inf) - t
        if wait > 0:
            if wait <= BUFFER and not again:
                self.push(t + wait, self.press, intent, True)
            return
        if name == "swap":
            self.swap(intent.slot - 1)
        elif name == "attack":
            self.attack(h)
        elif name == "heavy_attack":
            move, boost = h.p.moves[slot], h.boost
            if boost and boost[0] == slot and t <= boost[3] and intent.hold_s >= move.full_s - .1:
                h.boost = None
                self.cast(slot, boost[1], self.spread(intent.hold_s, boost[2]), boost[2])
            else:
                self.cast(slot, busy=intent.hold_s + .3)
        elif name == "skill" and h.ready(slot, t):
            self.cast(slot)
        elif name == "ultimate" and h.energy >= 100:
            h.energy = 0.
            self.cast(slot)
        elif name == "command_kibo" and h.kibo >= 100 and h.ready(slot, t):
            h.kibo = 0.
            self.cast(slot, power=0.)
            self.push(t + 1., self.land, self.active, 0, self.rules.kibo_power, 0., 0., .5)
        elif name == "coop" and slot in h.p.moves and self.target().coop:
            f = self.target()
            self.cast(slot)
            self.damage(f, self.lock, h, 0., f.stance)      # 直接打空架势
        elif name == "counter":
            self.cast(slot, power=0.)
            h.parry, h.guard = t + COUNTER_OPEN, t + GUARD_S
        elif name == "dodge" and h.ready(slot, t):
            self.dodge(h)

    @staticmethod
    def spread(start, end):
        """强化招式的命中没有逐条的时间，均匀铺在蓄力结束到收招之间（假定）。"""
        return tuple(start + (end - start) * share for share in (.3, .5, .7))

    def attack(self, h):
        t, m = self.t, h.p.moves["attack"]
        if t <= h.riposte and "extreme_counter" in h.p.moves:
            h.riposte = -math.inf
            self.cast("extreme_counter")
            return
        if h.boost and h.boost[0] == "attack" and t <= h.boost[3]:
            _, power, busy, _ = h.boost
            h.boost = None
            self.cast("attack", power, self.spread(0., busy), busy)
            return
        h.step = h.step if t <= h.step_end + 1 else 0
        start = m.steps_s[h.step]
        end = m.steps_s[h.step + 1] if h.step + 1 < len(m.steps_s) else m.length_s
        hits, step = [at - start for at in m.hits_s if start <= at < end], h.step
        share = len(hits) / max(1, len(m.hits_s))
        self.count += 1
        action = self.count
        h.live = {action}
        for at in hits:
            self.push(t + at, self.land, self.active, action, *(v * share / len(hits) for v in (m.power, m.energy, m.kibo_energy, m.stance)))
        h.free = {k: t + m.free(k) for k in KINDS if k not in ("attack", "swap")} | {"attack": t + end - start}
        h.step, h.step_end, h.cast_at = (step + 1) % len(m.steps_s), t + end - start, -math.inf
        self.casts["attack"] += 1
        self.last_cast = t

    def dodge(self, h):
        t, perfect = self.t, False
        for f in self.foes:
            if f.strike and any(f.start + f.delay + a <= t <= f.start + f.delay + b for a, b in f.strike.dodges):
                perfect = True
                if t - f.slowed >= 1:       # 一秒内只触发一次慢动作
                    f.delay, f.slowed = f.delay + self.rules.slow_s, t
        self.cast("dodge_forward", power=0.)
        if perfect:
            evade = h.p.moves.get("limit_evade")
            h.safe = h.evaded = t + self.rules.slow_s + (evade.safe_s if evade and evade.safe_s else .4)
            h.riposte = t + 1.5
        else:
            h.slip = t + .5

    def swap(self, new):
        old, t = self.heroes[self.active], self.t
        if not 0 <= new < len(self.heroes) or new == self.active or self.heroes[new].hp <= 0 or self.points < 1:
            return
        self.points -= 1
        self.casts["swap"] += 1
        skill = old.used.get("skill")
        if not (skill and t <= skill[-1] + old.p.moves["skill"].swap_s):    # 还在合轴时间里的星鸣技会自己打完
            old.live.clear()
        if old.ready("exit", t):
            self.cast("exit", aside=True)
        self.active = new
        h = self.heroes[new]
        h.free, h.safe, h.evaded, h.step = dict.fromkeys(KINDS, t + SWAP_LOCK), -math.inf, -math.inf, 0
        if h.ready("entry", t):
            self.cast("entry")

    # ------------------------------------------------------------ 眼睛和手

    def look(self):
        self.push(self.t + self.rnd.uniform(*self.eyes.every_s), self.look)
        self.push(self.t + self.eyes.lag_s, self.think, self.see())

    def see(self):
        t, e, rnd = self.t, self.eyes, self.rnd
        if t >= e.dark_from:
            return Reading(t)

        def dim(value, mistake):
            dice = rnd.random()
            return None if dice < e.blank else mistake() if dice < e.blank + e.wrong else value

        flag = lambda value: dim(value, lambda: not value)
        h, f = self.heroes[self.active], self.target()
        alerts = []
        for foe in self.foes:
            for row in foe.shown if foe.strike else ():
                if row[0] + foe.delay <= t <= (row[3] if e.exact else row[0] + 1) + foe.delay:
                    row[1] = t if row[1] is None else row[1]
                    alerts.append(Alert(row[2], row[1], row[3] + foe.delay if e.exact else None))
        if rnd.random() < e.ghosts / 60 * sum(e.every_s) / 2:
            self.ghost = Alert(rnd.choice(("黄", "红")), t)
        if self.ghost and t - self.ghost.seen_at < .3:
            alerts.append(self.ghost)
        foes = tuple(Foe(dim(100 * x.hp / x.e.hp, lambda: rnd.uniform(0, 100)), x.e.elements,
                         dim(100 * x.stance / x.e.stance, lambda: rnd.uniform(0, 100)) if x.e.stance else None,
                         flag(t < x.broken), x.e.kind, x is f) for x in self.foes if x.hp > 0)
        return Reading(t, flag(True), dim(self.active + 1, lambda: rnd.randint(1, len(self.heroes))),
                       tuple(dim(round(x.hp), lambda: rnd.randint(0, 100)) for x in self.heroes),
                       flag(h.ready("skill", t)), flag(h.energy >= 100), flag(h.kibo >= 100 and h.ready("command_kibo", t)),
                       flag(f.coop), flag(self.points >= 1), None if rnd.random() < e.blank else tuple(alerts),
                       foes if e.foes and rnd.random() >= e.blank else None, t >= e.special_from)

    def think(self, r):
        intent, t = self.brain.step(r), self.t
        if intent is None or intent.action == "wait":
            return
        if intent.action in ("stop", "retreat"):
            self.over = {"stop": "停", "retreat": "撤"}[intent.action]
            return
        urgent = intent.hit is not None
        if self.key and (self.key[1] or not urgent) or t < self.holding and not urgent:
            return      # 上一个键还没按下去，或者正按着蓄力；只有反制和闪避能插队
        usual = sum(self.hands.delay) / 2
        send = max(t, (intent.at if intent.at is not None else t) - usual)
        self.count += 1
        self.key = (self.count, urgent)
        self.push(send + self.rnd.uniform(*self.hands.delay), self.finger, self.count, intent)

    def finger(self, uid, intent):
        if self.key is None or self.key[0] != uid:
            return
        self.key, self.holding = None, self.t + intent.hold_s
        self.brain.pressed(intent, self.t)
        self.press(intent)


def fight(team, enemies, brain, seed=0, eyes=Eyes(), hands=Hands(), rules=Rules(), limit_s=180.):
    """打一场，返回 Result。同样的种子一定得到同样的结果。"""
    return _Fight(team, enemies, brain, seed, eyes, hands, rules, limit_s).run()


# ---------------------------------------------------------------- 对照用的打法

class AttackOnly:
    """只会普攻。"""
    def step(self, r):
        return Intent("attack", "只会普攻")

    def pressed(self, intent, t):
        pass


class PressWhenReady(AttackOnly):
    """技能好了就按，不换人、不闪、不反制。"""
    def step(self, r):
        for name, ready in (("coop", r.coop), ("ultimate", r.ultimate), ("skill", r.skill), ("command_kibo", r.kibo)):
            if ready:
                return Intent(name, "好了就按")
        return Intent("attack", "没有好的技能")


class Official(AttackOnly):
    """仿官方托管，照它的行为树：能量满了放星决技；黄圈反制，之后歇 3 秒；不在反制时能闪就闪，隔 1 秒；每 20 秒换人；星鸣技好了就放。

    它在游戏里面跑，所以给它最准的眼睛和最快的手，反制和闪避都按最有利的时机，掉血是往少里估。
    用时不一定对它有利：轮换上来的辅助有增益和治疗，这里没有模拟。
    charged 是行为树里点了名、放完技能会接强化重击的人：{几号位: 按住几秒}。
    """
    def __init__(self, charged=None):
        self.parry_at = self.evade_at = self.busy = self.covered = -math.inf
        self.swap_at, self.charged, self.boosted = 0., charged or {}, set()

    def step(self, r):
        t, hp, self.now = r.t, r.hp, r.active
        if r.ultimate:
            return Intent("ultimate", "能量满了")
        for a in r.alerts or ():
            left = a.hit_at - t
            if a.kind == "黄" and a.hit_at <= self.covered:
                continue        # 刚按的反制会弹开它
            if a.kind == "黄" and .05 <= left <= .3 and t >= self.parry_at:
                return Intent("counter", "黄圈", hit=a.hit_at)
            if .05 <= left <= .2 and t >= self.evade_at:
                return Intent("dodge", "能闪", hit=a.hit_at)
        others = [i for i in range(1, len(hp) + 1) if i != r.active and hp[i - 1]]
        if t >= self.swap_at and t >= self.busy and others and r.swap:
            return Intent("swap", "到时间了", slot=min((i for i in others if i > r.active), default=others[0]))
        if r.skill:
            return Intent("skill", "好了")
        if r.active in self.boosted and t >= self.busy:
            return Intent("heavy_attack", "身上有强化", slot=r.active, hold_s=self.charged[r.active])
        return Intent("attack", "没别的")

    def pressed(self, intent, t):
        if intent.action in ("skill", "ultimate"):
            self.busy = t + 1.5
            self.boosted |= {self.now} & set(self.charged)
        elif intent.action == "heavy_attack":
            self.boosted.discard(intent.slot)
        elif intent.action == "counter":
            self.parry_at, self.covered = t + 3, t + COUNTER_OPEN
        elif intent.action == "dodge":
            self.evade_at = t + 1
        elif intent.action == "swap":
            self.swap_at = t + 20


def brains(team, enemies=(), named=frozenset()):
    """名字 → (怎么造一个, 眼睛, 手)。我们认得出敌人是谁，用它自己的预警提前量；named 见 read_official()。"""
    charged = {i: p.moves["heavy_attack"].full_s for i, p in enumerate(team, 1) if p.id in named}
    known = leads((colour, hit - at) for e in enemies for s in e.strikes for at, colour in s.alerts
                  if (hit := next((h[0] for h in s.hits if h[0] >= at), None)) is not None)
    return {"我们（稳妥）": (lambda: Controller(team, Policy(), known), Eyes(), Hands()),
            "我们（进取）": (lambda: Controller(team, preset("进取"), known), Eyes(), Hands()),
            "只会普攻": (AttackOnly, Eyes(), Hands()), "技能好了就按": (PressWhenReady, Eyes(), Hands()),
            "仿官方托管": (lambda: Official(charged), PERFECT, INSTANT)}


def compare(team, groups, games=20, seed=1, rules=Rules(), limit_s=180., only=None, named=frozenset()):
    """每种打法对每组敌人各打 games 局，种子一一对应。返回一行一个字典。"""
    rows = []
    for label, enemies in groups.items():
        for name, (brain, eyes, hands) in brains(team, enemies, named).items():
            if only and name not in only:
                continue
            got = [fight(team, enemies, brain(), seed + k, eyes, hands, rules, limit_s) for k in range(games)]
            won = [r.seconds for r in got if r.outcome == "赢"]
            rate = lambda key: [sum(v) for v in zip(*(getattr(r, key) for r in got))]
            rows.append({"敌人": label, "打法": name, "局数": games, "赢": len(won), "用时": round(statistics.median(won), 1) if won else None,
                         "掉血": round(statistics.fmean(r.hurt for r in got), 1), "倒下": round(statistics.fmean(r.downs for r in got), 2),
                         "反制": rate("parried"), "闪避": rate("dodged"), "收场": dict(Counter(r.outcome for r in got))})
    return rows


def table(rows):
    def percent(pair):
        return f"{pair[0]}/{pair[1]}" if pair[1] else "-"
    lines = ["敌人 | 打法 | 赢 | 用时中位（秒） | 掉血（百分点） | 倒下 | 黄圈反制 | 红圈闪开", "-|-|-|-|-|-|-|-"]
    lines += [f"{r['敌人']} | {r['打法']} | {r['赢']}/{r['局数']} | {'-' if r['用时'] is None else r['用时']} | {r['掉血']} | {r['倒下']} | "
              f"{percent(r['反制'])} | {percent(r['闪避'])}" for r in rows]
    return "\n".join(lines)


# ---------------------------------------------------------------- 真实敌人（只在本机有数据时）

KIND = {1: "首领", 2: "精英", 3: "小怪"}
STANCE = 25.        # 首领架势槽按多大算：相当于全队连打 50 秒左右打空（假定，表里只有首领和精英的相对大小）
BULLET_M = 6.       # 子弹飞多远（假定）


def _strike(track, row):
    """时间轴上的一招。带几套动作的只取第一套；0.15 秒以内的命中并成一下。"""
    parts = [x["sub"] for key in ("hits", "bullets") for x in track.get(key) or ()]
    if not parts:
        return None
    part = min(parts, key=lambda s: (track.get("sub_skills") or [s]).index(s) if s in (track.get("sub_skills") or [s]) else 99)
    mine = lambda key: [x for x in track.get(key) or () if x["sub"] == part]
    raw = [(x["t"][0], d.get("ratio_pct") or 10., bool(x["counterable"])) for x in mine("hits") for d in x["damage"][:1]]
    raw += [(x["t"][0] + (min(1., BULLET_M / b["speed"]) if b.get("speed") else .3),
             b["damage"][0].get("ratio_pct") or 10., bool(b.get("counterable")))
            for x in mine("bullets") for b in x["bullets"][:1] if b["damage"]]
    hits = []
    for at, ratio, soft in sorted(raw):
        if hits and at - hits[-1][0] < .15:
            hits[-1] = (hits[-1][0], hits[-1][1] + ratio, hits[-1][2] or soft)
        else:
            hits.append((round(at, 3), ratio, soft))
    if not hits:
        return None
    alerts = [(x["t"][0], colour) for x in mine("warnings") if (colour := alert_colour(x["fx"]))]
    dodges = [tuple(x["t"]) for key in ("perfect_dodge", "precheck_v2") for x in mine(key)] or [(max(0., at - .3), at) for at, *_ in hits]
    return Strike(max(track["duration_s"], hits[-1][0]), tuple(hits), tuple(alerts), tuple(dodges),
                  max(1., (row.get("cool_down_ms") or 0) / 1000), max(0, row.get("ai_token") or 0))


def read_enemies(root=HARVEST, level=60, gear=2., skill=1.3):
    """{敌人 ID: Enemy}，没有数据返回空。

    血量和攻击 = 单位基础（万分比）× 等级模板，我方按同等级、装备把攻击和生命各抬到 gear 倍、技能倍率乘 skill 来折算。
    这个乘法是推断的（能量上限算出来正好是 100，对得上）；没算防御。
    """
    root = Path(root)
    try:
        main = json.loads((root / "combat/combat.json").read_text(encoding="utf-8"))
        extra = json.loads((root / "gapfill/tables/combat/combat_ext.json").read_text(encoding="utf-8"))
        line = json.loads((root / "gapfill/battle/out/battle_timeline.json").read_text(encoding="utf-8"))
        values, stats = extra["attribute_templates"]["template_value"], extra["enemy_stats"]["enemies"]
        ours = values[str(extra["hero_growth"]["routes"]["1"][level - 1]["template"])]
        levels = extra["enemy_level_templates"]["by_difficulty"]["1001"]
        theirs = {int(kind): values[str(rows[level - 1]["template"])] for kind, rows in levels.items()}
    except (OSError, ValueError, KeyError, IndexError):
        return {}
    elements = {e["id"]: tuple(e["elements"]) for e in (main["enemies"].values() if isinstance(main["enemies"], dict) else main["enemies"])}
    out = {}
    for e in line["enemies"]:
        base, kind = (stats.get(str(e["enemy_id"])) or {}).get("base_attributes"), e["enemy_type"]
        if not base or kind not in theirs or not base.get("5"):
            continue
        ids = {s["skill_id"] for s in e["skills"] if s["slot"].startswith("skill:") and str(s["skill_id"]) in line["skills"]}
        strikes = tuple(filter(None, (_strike(line["skills"][str(i)], main["enemy_skills"].get(str(i), {})) for i in sorted(ids))))
        their, joint = theirs[kind], str(e.get("joint_attack_point") or 7000).split("|")[0]
        out[e["enemy_id"]] = Enemy(
            e["name"] or str(e["enemy_id"]), KIND[kind], base["5"] / 1e4 * their["5"] / (ours["1"] * gear * skill) * 100,
            base["1"] / 1e4 * their["1"] / (ours["5"] * gear) * 100, strikes, elements.get(e["enemy_id"], ()),
            STANCE * their["201"] / theirs[1]["201"] if e.get("break_point") else 0., int(joint) / 10000,
            2.5 if kind == 1 else 1.5, (.8, 1.3) if kind == 1 else (2., 3.5) if kind == 2 else (4., 5.5))
    return out


def read_official(root=HARVEST):
    """官方托管的行为树里点了名、会接强化重击的角色 ID。没有数据返回空。"""
    try:
        graphs = json.loads((Path(root) / "gapfill/battle/out/graphs_digest.json").read_text(encoding="utf-8"))
        graphs = graphs.get("graphs", graphs)
        tree = next(g for name, g in graphs.items() if "hero_autoFight" in name)
        return {uid // 1000 for uid in tree["refs"]["element_ids"]}     # 条目编号的前六位就是角色 ID
    except (OSError, ValueError, KeyError, StopIteration):
        return set()


def main():
    ask = argparse.ArgumentParser(description="用本机战斗数据离线对战，比较不同打法")
    ask.add_argument("--harvest", default=str(HARVEST), help="解包产物目录")
    ask.add_argument("--team", required=True, help="三个角色的名字，用逗号隔开")
    ask.add_argument("--enemy", required=True, help="敌人 ID，用逗号隔开；同时打几只写成 1002*3")
    ask.add_argument("--games", type=int, default=20)
    ask.add_argument("--seed", type=int, default=1)
    args = ask.parse_args()
    sources = read_sources(args.harvest)
    if sources is None:
        ask.error(f"{args.harvest} 里没有战斗数据")
    names, known, groups = {p.name: p for p in build(sources).values()}, read_enemies(args.harvest), {}
    if wrong := [n for n in args.team.split(",") if n not in names]:
        ask.error(f"没有这些角色：{'、'.join(wrong)}")
    asked = [x.partition("*") for x in args.enemy.split(",")]
    if wrong := ["".join(x) for x in asked if not (x[0] + x[2]).isdigit() or int(x[0] or 0) not in known or not int(x[2] or 1)]:
        ask.error(f"没有这些敌人：{'、'.join(wrong)}")
    for uid, _, count in asked:
        enemy = known[int(uid)]
        groups[f"{enemy.kind} {enemy.name}" + (f"×{count}" if count else "")] = (enemy,) * int(count or 1)
    team = tuple(names[n] for n in args.team.split(","))
    print(table(compare(team, groups, args.games, args.seed, named=read_official(args.harvest))))


if __name__ == "__main__":
    main()
