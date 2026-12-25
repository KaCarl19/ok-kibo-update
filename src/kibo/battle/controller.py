"""战斗控制器：读一次战斗界面，说下一步该做什么。只产出意图，不读画面、不产生任何键鼠输入。

两个循环。快循环 react() 只管反制和闪避，每拿到一帧就问一次；慢循环 decide() 放技能、换人、合击。
读数里任何一项都可能是「看不清」（None）。看不清时宁可少放，不会拿旧画面当新的用。
两个循环可以各读一部分，没读的填 None；要在同一个线程里轮着问，不能同时问。
输入层真正按下以后调 pressed() 回报一声。约定、意图和读数清单见 docs/spec/battle.md。
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from .policy import Policy
from .profile import Move, basic

ACTIONS = {"attack": "普攻", "heavy_attack": "重击", "skill": "星鸣技", "ultimate": "星决技", "command_kibo": "奇波技", "coop": "合击",
           "swap": "换人", "counter": "反制", "dodge": "闪避", "target": "换目标", "wait": "先不动", "retreat": "撤", "stop": "停手"}
# 预警亮起到第一下命中隔多久（秒）：出招时间轴的中位数，黄圈和红圈约三分之二正好是 0.7。
LEAD = {"黄": .7, "红": .7, "地面": 1.}
COUNTER_OPEN = .5       # 反制按下后 0.5 秒以内挨的黄圈攻击都会被弹开
DODGE_OPEN = .3         # 命中前 0.3 秒以内闪才算完美闪避，普通闪避没有无敌
EDGE = .04              # 离窗口边缘留一点余量
BUFFER, EARLY = .35, .25    # 游戏会记住 0.35 秒内提前按的键；我们主动提前时保守些
SETTLE = 1.5            # 按下后这么久以内，画面还显示「好了」只当它没反应过来
SWAP_LOCK = .4          # 换人动作本身要 0.4 秒
STALE = 1.              # 这么久没再看清，以前看到的就不算数了
DOUBT = 5.              # 连着两次没按成的招，多半是灯认错了，过这么久再试
FORGET = 8.             # 连续看不清这么久就停手交还
KINDS = ("attack", "heavy_attack", "skill", "ultimate", "counter", "dodge_forward", "swap")
SAME_WAIT = {"dodge": "dodge_forward", "command_kibo": "skill", "coop": "ultimate"}      # 跟着谁的时间窗走


@dataclass(frozen=True, slots=True)
class Alert:
    """一次预警。同一次预警的 seen_at 要保持不变，控制器靠它认出是不是同一次。"""
    kind: str | None                # 黄 = 可以反制，红 = 只能躲，地面 = 地上的红圈，None = 看不清颜色
    seen_at: float                  # 第一次出现在画面上的时刻
    hit_at: float | None = None     # 认得出是哪一招时，直接给命中时刻


@dataclass(frozen=True, slots=True)
class Foe:
    hp: float | None = None         # 血量百分比
    elements: tuple = ()            # 属性编号，看不清就留空
    stance: float | None = None     # 架势槽还剩百分之几；没有架势槽或看不清都留 None
    broken: bool | None = None      # 架势已经破了
    kind: str = ""                  # 首领、精英、小怪；不知道留空
    locked: bool = False            # 现在打的就是它


@dataclass(frozen=True, slots=True)
class Reading:
    """战斗界面的一次读数。没看清的一律填 None，不要拿 0 或 False 顶替。"""
    t: float                        # 截图时刻（秒），一直往前走的时钟
    in_battle: bool | None = None
    active: int | None = None       # 主控是几号位，1 到 3
    hp: tuple = ()                  # 每个人的血量百分比，倒下填 0
    skill: bool | None = None       # 主控的星鸣技好了没有
    ultimate: bool | None = None    # 主控的星决技亮不亮
    kibo: bool | None = None        # 奇波技好了没有
    coop: bool | None = None        # 合击提示在不在
    swap: bool | None = None        # 现在能不能换人
    alerts: tuple | None = None     # 看得见的预警；没有填空的 ()，看不清填 None
    foes: tuple | None = None
    special: bool | None = None     # 认出特殊奇波


@dataclass(frozen=True, slots=True)
class Intent:
    action: str
    reason: str
    slot: int | None = None         # 换到几号位
    hold_s: float = 0.              # 要按住多久，0 是点一下
    at: float | None = None         # 最好在这个时刻按下，None 是尽快
    until: float = math.inf         # 过了这个时刻就作废，不要补按
    hit: float | None = None        # 这是在应付哪一次命中

    def __str__(self):
        return f"{f'换到 {self.slot} 号位' if self.action == 'swap' else ACTIONS[self.action]}：{self.reason}"


class Controller:
    def __init__(self, team, policy=None, leads=None):
        """team 按 1 到 3 号位给档案，不认识的填 None；一场战斗用一个新的 Controller。

        leads 是这种敌人自己的预警提前量（profile.read_leads()），不知道敌人是谁就不给，用通用值。
        """
        if not 1 <= len(team) <= 3:
            raise ValueError("队伍要有 1 到 3 个人")
        self.team = [p or basic() for p in team]
        self.policy = policy or Policy()
        self.leads = {**{colour: (lead,) for colour, lead in LEAD.items()}, **(leads or {})}
        self.active = None
        self.end = None                 # 撤或停手，定了就不反悔
        self.began = self.seen_at = self.first_t = self.last = None
        self.recent_hp = [deque(maxlen=3) for _ in team]
        self.away = 0                   # 连续几次读到「不在战斗」
        self.other = (None, 0)          # 画面说主控是别人：(谁, 连续几次)
        self.sure = {}                  # 每盏「好了」的灯：(连续亮了几次, 最后一次看清的时刻)
        self.trying = None              # 刚按下、还没从画面上证实的招：[几号位, 招, 按下时刻, 灯又亮了几次]
        self.failed = {}                # (几号位, 招) → 最近两次没按成的时刻，按成了就清掉
        self.foes, self.foes_at, self.stance_at = (), -math.inf, -math.inf
        self.alerts, self.clear = [], 0     # 还没落下来的攻击 [[命中时刻, 颜色, 预警什么时候亮的]]；连续几次说没有预警
        self.answered = deque(maxlen=8)     # 已经应付过的命中时刻
        self.used = {}                  # (几号位, 招) → 最近几次按下的时刻
        self.free_at, self.safe_until = {}, -math.inf
        self.busy_until = -math.inf     # 上一招的伤害打完的时刻。防守可以打断它，进攻不要
        self.follow = {}                # 几号位 → (该接哪招, 最晚什么时候, 要占几秒)
        self.swapped_at = self.target_at = -math.inf
        self.wanted = 0                 # 连续几次觉得该换目标
        self.saving_since = None        # 星决技从什么时候开始攒着
        self.absent = 0                 # 几号位本来就没指望她上场：她倒着，不算「倒下几个人就撤」里的
        self.mash, self.doing = False, ""       # 普攻没收招的时候也接着点（连点），由打的循环定；最近真做出来的是哪一招

    # ------------------------------------------------------------ 两个循环

    def step(self, r):
        """两个循环合起来问一次：先看要不要防守，再看该放什么。"""
        return self.react(r) or self.decide(r)

    def react(self, r):
        """快循环：只管反制和闪避。没有要应付的，或者还没到按的时候，返回 None。"""
        self._watch(r)
        if self.end and self.end.action == "stop":
            return self.end
        if self.away >= 2:      # 菜单和过场里也会有像预警的圈
            return None
        land = r.t + self.policy.lag_ms / 1000
        coming = self._coming(land)
        return coming and self._answer(r, land, *coming)

    def decide(self, r):
        """慢循环：合击、救急换人、技能、换人，都没有就普攻。总会给出一个意图。"""
        self._watch(r)
        if not self.end:
            self.end = self._leave(r)
        if self.end:
            return self.end
        if idle := self._idle(r):
            return idle
        land = r.t + self.policy.lag_ms / 1000
        me, p = self.active or 1, self._me()
        if "coop" in p.order and self._ready(r, "coop", land) and self._can("coop", land):
            return Intent("coop", "合击点到了，能直接打空架势")
        if rescue := self._rescue(r, land):
            return rescue
        if target := self._target(r, land):
            return target
        planned = self.follow.get(me)       # 接普攻的不用单说，后面本来就会普攻
        if planned and planned[0] == "heavy_attack" and land <= planned[1] and self._can("heavy_attack", land):
            return Intent("heavy_attack", "趁刚放完技能，接强化重击", hold_s=p.moves["heavy_attack"].full_s)
        for name in p.order:
            if name != "coop" and self._ready(r, name, land) and self._can(name, land) and self._worth_it(name, land):
                return Intent(name, f"{p.name}的{ACTIONS[name]}好了")
        if swap := self._better_hero(r, land):
            return swap
        if self.free_at.get("attack", -math.inf) > land + EARLY and not (self.mash and self.doing == "attack" and not p.order):          # 会放技能的不连点：多出来的那一下普攻会把技能挤到后面去
            return Intent("wait", "上一个动作还没做完")
        return Intent("attack", "没有别的可放")

    def pressed(self, intent, t):
        """输入层在 t 时刻真的按下了。不回报也能打，只是冷却和动作占用全靠看画面。返回假：上一招还早着，这一下游戏不理。"""
        me, p, name = self.active or 1, self._me(), intent.action
        if self.free_at.get(SAME_WAIT.get(name, name), -math.inf) > t + BUFFER:
            return False        # 上一招还没做完，游戏不会理这一下
        self.doing = name
        if intent.hit is not None:
            self.answered.append(intent.hit)
        if name == "target":
            self.target_at, self.wanted = t, 0
        if name == "swap":
            self._changed(me, intent.slot, t)
        slot = "dodge_forward" if name == "dodge" else name
        move = p.moves.get(slot)
        if move is None or name == "swap":
            return
        self._use(me, slot, t)
        if name in ("skill", "ultimate", "coop") and move.charges == 1:     # 能存几次的，按成了灯也可能还亮着
            self.trying = [me, name, t, 0]
        self.free_at = {k: t + move.free(k) for k in KINDS if k != "swap"} | {"swap": t + move.free_s.get("swap", 0.)}
        self.busy_until = t + move.free("attack") if name in ("skill", "ultimate", "coop") else -math.inf
        if (planned := self.follow.get(me)) and planned[0] == name:
            self.busy_until = t + planned[2]
        if intent.hold_s:       # 按住的时候腾不出手放别的，但反制和闪避随时能打断
            self.free_at |= {k: max(self.free_at[k], t + intent.hold_s + .3) for k in ("attack", "heavy_attack", "skill", "ultimate", "swap")}
        self.safe_until = max(self.safe_until, t + move.safe_s)
        if name == "counter":   # 一次反制能弹开窗口里所有的黄圈
            self.answered.extend(hit for hit, kind, _ in self.alerts if kind == "黄" and t <= hit <= t + COUNTER_OPEN)
        if name == "ultimate":
            self.saving_since = None
        self._plan_follow(me, name, t)

    # ------------------------------------------------------------ 记住看清过的

    def _watch(self, r):
        if r == self.last:      # 两个循环会拿同一次读数来问，只记一次。时刻一样、内容不同的是各读了一部分，都要记
            return
        self.last = r
        self.first_t = r.t if self.first_t is None else self.first_t
        if r.special:
            self.end = Intent("stop", "认出特殊奇波，停手，留给捕捉")
        if any(v is not None for v in (r.in_battle, r.active, r.skill, r.ultimate, r.foes, *(r.hp or ()))):
            self.seen_at = r.t
            self.began = r.t if self.began is None else self.began
        if r.in_battle is not None:
            self.away = 0 if r.in_battle else self.away + 1
        self._watch_active(r)       # 先弄清是谁在场，灯都是他的
        broken = None
        if r.foes is not None:
            self.foes, self.foes_at = r.foes, r.t
            foe = self._foe()
            broken = foe.broken if foe else False
            if foe and foe.stance is not None:
                self.stance_at = r.t
        elif r.t - self.foes_at > 2:
            self.foes = ()
        for name, lit in (("skill", r.skill), ("ultimate", r.ultimate), ("command_kibo", r.kibo), ("coop", r.coop), ("swap", r.swap),
                          ("broken", broken)):
            if lit is not None:
                self.sure[name] = (self.sure.get(name, (0, 0.))[0] + 1 if lit else 0, r.t)
        self._watch_press(r)
        for recent, value in zip(self.recent_hp, r.hp or ()):
            if value is not None:
                recent.append(value)
        self._watch_alerts(r)

    def _lit(self, name):
        """连着三次读到「好了」、而且刚看清过才信。信早了，读错一回就会以为自己正在放大招、不用防守。"""
        count, at = self.sure.get(name, (0, 0.))
        return count >= 3 and self.last.t - at <= STALE

    def _watch_press(self, r):
        """按下 0.35 秒后灯还连着亮两次，就是没按成：撤回「动不了」和「无敌」的判断，可以重按。"""
        if self.trying is None or r.t - self.trying[2] < BUFFER:
            return
        slot, name, at, again = self.trying
        lit = {"skill": r.skill, "ultimate": r.ultimate, "coop": r.coop}[name]
        out = lit is not None and not lit       # 不写 is False：识别给的可能是 numpy 布尔或 0
        if out:
            self.failed.pop((slot, name), None)
        if out or r.t - at > SETTLE or slot != (self.active or 1):
            self.trying = None
        elif lit and again:
            self.trying, self.free_at, self.safe_until, self.busy_until = None, {}, -math.inf, -math.inf
            self.used[slot, name].pop()
            self.follow.pop(slot, None)
            self.failed.setdefault((slot, name), deque(maxlen=2)).append(r.t)
        elif lit:
            self.trying[3] = 1

    def _watch_active(self, r):
        """主控换了要连看两次才信。自己刚按过换人时，画面要过一会儿才跟上。"""
        if r.active is None or not 1 <= r.active <= len(self.team) or r.active == self.active:
            self.other = (None, 0) if r.active is not None else self.other
            return
        if r.t - self.swapped_at < .6:
            return
        count = self.other[1] + 1 if self.other[0] == r.active else 1
        self.other = (r.active, count)
        if self.active is None or count >= 2:
            self.active, self.other, self.free_at, self.safe_until, self.busy_until = r.active, (None, 0), {}, -math.inf, -math.inf
            self.sure = {}

    def _watch_alerts(self, r):
        for a in r.alerts or ():
            hits = (a.hit_at,) if a.hit_at is not None else [a.seen_at + lead for lead in self.leads.get(a.kind, (.7,))]
            for hit in hits:
                known = next((row for row in self.alerts if abs(row[0] - hit) < .15), None)
                if known is None:
                    self.alerts.append([hit, a.kind, a.seen_at])
                elif a.kind is not None:
                    known[1] = a.kind
        if r.alerts is not None:
            self.clear = 0 if r.alerts else self.clear + 1
        if self._lit("broken"):
            self.alerts = []
        if self.clear >= 3:     # 圈至少亮 0.7 秒，提早灭了就是这一招被打断了；亮够了才灭的，后面照样会打到
            self.alerts = [row for row in self.alerts if r.t - row[2] > .65]
        self.alerts = sorted((row for row in self.alerts if row[0] > r.t - .2), key=lambda row: row[0])

    def _me(self):
        return self.team[(self.active or 1) - 1]

    def _foe(self):
        return next((f for f in self.foes if f.locked), self.foes[0] if self.foes else None)

    def _hp(self, slot):
        """最近三次读数的中间值，单独跳一次不算数。还没看清过三次是 None。"""
        recent = sorted(self.recent_hp[slot - 1])
        return recent[1] if len(recent) == 3 else None

    def hp(self, slot):
        """这个号位还剩百分之几的血，看不清是 None。"""
        return self._hp(slot)

    def down(self):
        """倒下的是几号位。"""
        return [i for i in range(1, len(self.team) + 1) if i != self.absent and (hp := self._hp(i)) is not None and hp <= 0]

    # ------------------------------------------------------------ 快循环：应付下一次攻击

    def _coming(self, land):
        """最近一次还没应付、无敌也盖不住的攻击：(命中时刻, 颜色)。"""
        for hit, kind, _ in self.alerts:
            if hit > land and hit > self.safe_until and all(abs(hit - done) > .2 for done in self.answered):
                return hit, kind
        return None

    def _answer(self, r, land, hit, kind):
        policy, p = self.policy, self._me()
        ways = []       # (动作, 最早, 最好, 最晚, 理由)，排在前面的优先
        parry = ("counter", hit - COUNTER_OPEN + EDGE, hit - policy.counter_lead_ms / 1000, hit - EDGE)
        only_dodge = self.end is not None       # 已经决定撤了，不再出手
        if kind == "黄" and policy.counter and not only_dodge:
            ways.append((*parry, "黄圈，反制能打断它"))
        for name in () if only_dodge else ("coop", "skill", "ultimate"):
            move = p.moves.get(name)
            if move is None or move.safe_s < .5 or name != "coop" and not policy.evade_with_skill:
                continue
            if name == "ultimate" and policy.ultimate == "不放" or not self._ready(r, name, land):
                continue
            opens = hit - move.safe_s + EDGE
            ways.append((name, opens, max(opens, land), hit - EDGE, f"要挨打了，{ACTIONS[name]}出手有 {move.safe_s:.1f} 秒无敌"))
        if policy.dodge:
            ways.append(("dodge", hit - DODGE_OPEN + EDGE, hit - policy.dodge_lead_ms / 1000, hit - EDGE, "快打到了，闪开"))
        if policy.counter and not only_dodge:
            ways.append((*parry, "躲不开了，挡一下少掉点血"))
        for name, opens, best, latest, reason in ways:
            soonest = max(land, opens, self.free_at.get(SAME_WAIT.get(name, name), -math.inf))
            if soonest > latest:
                continue
            best = max(best, soonest)
            if best - land > .07:       # 还早。先不占手，下一帧再问
                return None
            return Intent(name, reason, at=best, until=latest, hit=hit)
        return None

    # ------------------------------------------------------------ 慢循环：什么时候不该打

    def _leave(self, r):
        down, line = self.down(), self.policy.retreat_hp
        if len(down) >= min(self.policy.stop_downs, len(self.team)):
            return Intent("retreat", f"已经倒下 {len(down)} 个人")
        # 从没看清过的不能指望，按没有算
        known = [hp for i in range(1, len(self.team) + 1) if i not in down and (hp := self._hp(i)) is not None]
        if known and max(known) < line:
            return Intent("retreat", f"还能打的人血量都不到 {line}%")
        if self.began is not None and r.t - self.began > self.policy.max_s:
            return Intent("retreat", f"打了 {self.policy.max_s:g} 秒还没打完")
        return None

    def _idle(self, r):
        blind = r.t - (self.first_t if self.seen_at is None else self.seen_at)
        if blind > FORGET:
            return Intent("stop", f"{FORGET:g} 秒都看不清画面，停手")
        if blind > STALE or self.seen_at is None:
            return Intent("wait", "看不清画面，先不动")
        return Intent("wait", "现在不在战斗") if self.away >= 2 else None

    # ------------------------------------------------------------ 慢循环：放什么

    def _use(self, slot, name, t):
        self.used.setdefault((slot, name), deque(maxlen=4)).append(t)

    def _off_cooldown(self, slot, name, land):
        """按自己的计时，这招该好了没有。没按过就从开打算起。"""
        move = self.team[slot - 1].moves[name]
        uses = [t for t in self.used.get((slot, name), ()) if land - t < move.cooldown_s + .5]
        return len(uses) < move.charges

    def _ready(self, r, name, land):
        seen = {"skill": r.skill, "ultimate": r.ultimate, "command_kibo": r.kibo, "coop": r.coop}[name]
        me, move = self.active or 1, self._me().moves.get(name)
        last, failed = self.used.get((me, name)), self.failed.get((me, name), ())
        if move is None or seen is not None and not seen:
            return False
        if last and land - last[-1] < (SETTLE if move.charges == 1 else .8) or len(failed) == 2 and land - failed[1] < DOUBT:
            return False
        if self._lit(name):
            return True
        # 看不清：星鸣技按计时来，开打以来也要过了一轮冷却才算数；另外几样猜不了
        if seen or name != "skill" or self.began is None or land - self.began <= move.cooldown_s + .5:
            return False
        return self._off_cooldown(me, name, land)

    def _can(self, name, land):
        """动作接不接得上，以及放出去会不会来不及应付下一次攻击。"""
        if max(self.busy_until, self.free_at.get(SAME_WAIT.get(name, name), -math.inf)) > land + EARLY:
            return False
        return self._fits(self._me().moves[name], land)

    def _fits(self, move, land):
        coming, policy = self._coming(land), self.policy
        if coming is None or not (policy.counter or policy.dodge):
            return True
        hit, kind = coming
        if hit <= land + move.safe_s:
            return True
        parry = kind == "黄" and policy.counter or not policy.dodge
        lead = policy.counter_lead_ms if parry else policy.dodge_lead_ms
        return land + move.free("counter" if parry else "dodge_forward") <= hit - lead / 1000

    def _worth_it(self, name, land):
        """星决技要不要留。其余的好了就放。"""
        if name != "ultimate":
            return True
        foe, rule = self._foe(), self.policy.ultimate
        if rule == "不放" or foe and len(self.foes) == 1 and foe.hp is not None and foe.hp < 8:
            return False        # 快死的敌人不值得
        if rule == "留给破绽" and land - self.stance_at < 5 and not self._lit("broken"):     # 五秒内见过架势槽，偶尔看不清不算没有
            self.saving_since = land if self.saving_since is None else self.saving_since
            return land - self.saving_since > 25    # 一直等不到破绽就不等了，能量满了再攒也是浪费
        return True

    def _plan_follow(self, slot, name, t):
        p = self.team[slot - 1]
        if name in p.follow:
            then, power, busy = p.follow[name]
            if then == "attack" or power > p.rate() * busy:     # 同样的时间普攻能打出更多，就不接
                self.follow[slot] = (then, t + 8, busy)
        elif slot in self.follow and self.follow[slot][0] == name:
            del self.follow[slot]

    def _target(self, r, land):
        want, foe = self.policy.target, self._foe()
        if want == "当前" or not r.foes or len(r.foes) < 2 or land - self.target_at < SETTLE:
            return None
        if want == "血少的":
            seen = [f for f in self.foes if f.hp is not None]
            better = seen and foe.hp is not None and min(f.hp for f in seen) < foe.hp - 10
        else:
            better = foe.kind != want and any(f.kind == want for f in self.foes)
        self.wanted = self.wanted + 1 if better else 0
        return Intent("target", f"先打{want}") if self.wanted >= 3 else None

    # ------------------------------------------------------------ 慢循环：换人

    def _changed(self, old, new, t):
        """换人按下去了：留场型的旧人放完星携技再走，入场型的新人一上来就放。"""
        if "exit" in self.team[old - 1].moves and self._off_cooldown(old, "exit", t):
            self._use(old, "exit", t)
        self.active, self.other, self.swapped_at, self.sure = new, (None, 0), t, {}
        entry = self._arrival(new, t)
        self.free_at, self.safe_until, self.busy_until = {k: t + entry.free(k) for k in KINDS}, t + entry.safe_s, t + entry.free("attack")
        if entry.slot == "entry":
            self._use(new, "entry", t)
            self._plan_follow(new, "entry", t)

    def _arrival(self, slot, land):
        """这个人上场的第一下：星携技好了就是星携技，没好就只有换人动作。"""
        entry = self.team[slot - 1].moves.get("entry")
        if entry and self._off_cooldown(slot, "entry", land):
            return entry
        return Move("swap", length_s=SWAP_LOCK)

    def _swappable(self, r, land):
        """现在能换到哪些人。看不清能不能换时，按 8 秒回一点来估。"""
        me, policy = self.active or 1, self.policy
        if not policy.swap or self.free_at.get("swap", -math.inf) > land + EARLY:
            return []
        if not self._lit("swap") and (r.swap is not None or land - max(self.swapped_at, self.began) < 8):
            return []
        if land - self.swapped_at < SETTLE:
            return []
        return [i for i in range(1, len(self.team) + 1) if i != me and (self._hp(i) or 0) > policy.retreat_hp
                and self._fits(self._arrival(i, land), land)]

    def _rescue(self, r, land):
        hp = self._hp(self.active or 1)
        if hp is None or hp >= self.policy.swap_hp:
            return None
        better = [i for i in self._swappable(r, land) if self._hp(i) >= hp + 15]
        if not better:
            return None
        return Intent("swap", f"血量只剩 {hp:g}%，换血多的上", slot=max(better, key=self._hp))

    def _edge(self, slot):
        """属性克制。敌人有好几种属性就加起来（推断）。"""
        foe = self._foe()
        return 1 + sum(self.team[slot - 1].versus.get(e, 0.) for e in foe.elements or ()) if foe else 1.

    def _value(self, slot, land, arriving):
        """让这个人打满一个换人间隔，大概能打出多少倍率：先放星携技、星鸣技和接的那下，剩下的时间普攻。"""
        p, left, total = self.team[slot - 1], self.policy.swap_every_s, 0.
        bursts = [self._arrival(slot, land)] if arriving else []
        if "skill" in p.moves and self._off_cooldown(slot, "skill", land):
            bursts.append(p.moves["skill"])
        for move in bursts:
            _, power, busy = p.follow.get(move.slot, ("", 0., 0.))
            total += move.power + power
            left -= move.free("attack") + busy
        leaving = self._me().moves.get("exit")
        if arriving and leaving and self._off_cooldown(self.active or 1, "exit", land):
            total += max(leaving.power, 100.)       # 有的留场技不打伤害，给治疗或增益，按 100 算
        return (total + p.rate() * max(0., left)) * self._edge(slot)

    def _better_hero(self, r, land):
        """手上的技能都放完了，看看换谁上更划算。"""
        me = self.active or 1
        if land - self.swapped_at < self.policy.swap_every_s or me in self.follow and land <= self.follow[me][1]:
            return None
        cast = self.used.get((me, "skill"))
        if land < self.busy_until and not (cast and land <= cast[-1] + self._me().moves["skill"].swap_s):
            return None     # 上一招还没打完，这时走就白放了。星鸣技出手后有一小段时间例外，人走了它会自己打完
        choices = [i for i in self._swappable(r, land) if self._hp(i) >= self.policy.swap_hp]
        best = max(choices, key=lambda i: self._value(i, land, True), default=None)
        if best is None or self._value(best, land, True) <= self._value(me, land, False) * 1.1:
            return None
        return Intent("swap", f"技能都放完了，换{self.team[best - 1].name}上来接着打", slot=best)
