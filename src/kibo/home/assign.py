"""求最划算的派法：得分最高的、改动最少的，再和游戏自带的推荐比一比。

得分怎么来的见 docs/spec/home.md「得分」。每个岗位的得分只看谁在这个岗位，所以这是一道「一人一岗、名额有限」的
分配题，solve() 给的是真正的最优，不是碰运气的近似。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

from .model import score_of
from .yield_calc import NOT_COUNTED, effect, estimate, make_seconds

MAKING = ("加工", "锻造", "孵化")     # 没人也能做，奇波只是让它快一点


@dataclass(frozen=True)
class Goal:
    by: str = "产量"                                  # 或「价值」：有售价的按交易站基础售价折算
    weights: dict = field(default_factory=dict)       # 大类、建筑或东西的名字 → 看重几倍；没写的是 1


@dataclass(frozen=True)
class Change:
    post: object
    before: object        # 奇波，或 None
    after: object
    why: str


@dataclass(frozen=True)
class Plan:
    layout: dict          # 岗位编号 → 奇波编号，只记有人的
    score: float
    changes: tuple        # 和现在比要改哪些岗位
    report: object


@dataclass(frozen=True)
class Plans:
    headline: str
    now: Plan
    best: Plan
    small: Plan
    official: Plan        # 照游戏自带的推荐名单派
    empty: dict           # 得分最高的方案里空着的岗位 → 为什么
    notes: tuple


# ---- 求解 ----

def _grow(values, empty, grow, pick, free, tiny):
    """在 grow 里再多填一个岗位，挑总分加得最多的填法；加不了分就不动，返回 False。加分不到 tiny 当作浮点误差。

    闲着的奇波顶进一个岗位，被顶出来的再去顶别的岗位，最后落到一个空岗位上。连着倒换几次都算在内，所以不会漏掉更好的。
    """
    held, vacant = np.flatnonzero(pick >= 0), np.flatnonzero((pick < 0) & grow)
    spare = np.flatnonzero(free)
    if not len(vacant):
        return False
    here = values[held, pick[held]]
    first, newcomer = np.full(len(values), -np.inf), np.full(len(values), -1)
    if len(spare):
        newcomer = spare[values[:, spare].argmax(1)]
        first = values[np.arange(len(values)), newcomer]
    # gain[i]：让 held[i] 上的奇波腾出来，最多能让总分加多少。开头要么是闲着的顶进来，要么是不占名额的岗位直接空出来。
    enter, leave = first[held] - here, np.where(grow[held], -np.inf, empty[held] - here)
    gain, dropped, via = np.maximum(enter, leave), leave > enter, np.full(len(held), -1)
    if len(held):
        swap = values[np.ix_(held, pick[held])] - here[:, None]      # swap[i, j]：held[j] 的奇波顶进 held[i]
        np.fill_diagonal(swap, -np.inf)
        for _ in range(len(held)):
            through = swap + gain
            j = through.argmax(1)
            reach = through[np.arange(len(held)), j]
            better = reach > gain + tiny
            if not better.any():
                break
            gain, via = np.where(better, reach, gain), np.where(better, j, via)
    direct = first[vacant] - empty[vacant]
    total, spot, start = direct.max(), int(vacant[direct.argmax()]), -1
    if len(held):
        ends = values[np.ix_(vacant, pick[held])] - empty[vacant][:, None] + gain
        where, j = np.unravel_index(ends.argmax(), ends.shape)
        if ends[where, j] > total:
            total, spot, start = ends[where, j], int(vacant[where]), int(j)
    if not total > tiny:
        return False
    old = pick.copy()
    for _ in range(len(held)):
        if start < 0:
            break
        pick[spot], spot = old[held[start]], int(held[start])
        if via[start] < 0 and dropped[start]:
            pick[spot] = -1
            return True
        start = int(via[start])
    pick[spot] = newcomer[spot]
    free[newcomer[spot]] = False
    return True


def solve(values, empty, seat, room):
    """values[岗位, 奇波]：得分，不能去是 -inf；empty：空着的得分；seat：占不占名额；room：一共几个名额。

    先把不占名额的排好，再一个名额一个名额地加。每加一次都是当时最好的填法，加完就是这么多名额下的最优。
    """
    pick, free = np.full(len(values), -1), np.ones(values.shape[1], bool)
    tiny = 1e-12 * np.abs(values[np.isfinite(values)]).max(initial=1)      # 数越大，浮点误差也越大
    for grow, times in ((~seat, len(values)), (seat, room)):
        for _ in range(times):
            if not _grow(values, empty, grow, pick, free, tiny):
                break
    return pick


def _total(values, empty, pick):
    rows = np.arange(len(pick))
    return float(np.where(pick >= 0, values[rows, pick] if values.shape[1] else empty, empty).sum())


def fewest(values, empty, seat, room, now, best, share):
    """少改几个岗位，拿到从 now 到 best 那段好处的 share 以上。

    办法是每改一个岗位收一笔「麻烦费」再求最优：费用越高改得越少。这样找到的派法，改同样多的岗位不可能更好。
    每个岗位的费用故意差一点点，好处一样的岗位才能一个一个地取舍。
    """
    rows = np.arange(len(now))
    extra = 1e-6 * (rows + 1) / max(1, len(rows))
    differs = np.arange(values.shape[1]) != now[:, None]

    def moved(pick):
        return int((pick != now).sum())

    def rated(pick):
        return _total(values, empty, pick) - float(extra[pick != now].sum())
    low, high = now, best
    enough = _total(values, empty, now) + share * (_total(values, empty, best) - _total(values, empty, now))
    while moved(high) - moved(low) > 1:
        fee = (rated(high) - rated(low)) / (moved(high) - moved(low))
        if fee <= 0:
            return low
        pick = solve(values - differs * (fee + extra)[:, None], empty - (now >= 0) * (fee + extra), seat, room)
        if not moved(low) < moved(pick) < moved(high) or rated(pick) - fee * moved(pick) <= rated(low) - fee * moved(low) + 1e-9:
            break
        if _total(values, empty, pick) >= enough:
            high = pick
        else:
            low = pick
    return high


# ---- 得分 ----

class _Scale:
    """每座建筑的「1 份」是多少，按用户看重什么来定。"""

    def __init__(self, home, goal, pets):
        self.home, self.goal, self.data = home, goal, home.data
        self.unpriced = []
        self._check()
        priced = [sum(o.per_day * o.price for o in k.output if o.price) for k in self.data.buildings.values() if k.output]
        priced = [v for v in priced if v > 0]
        self.reference = sum(priced) / len(priced) if priced else 1.      # 有售价的采集建筑平均一天值多少
        self.most = max((sum(o.per_day for o in s.graze) for s in self.data.species.values()), default=0) or 1.
        slots = defaultdict(int)
        for post in home.posts:
            slots[post.building.id] += post.role == "放养"
        self.slots = slots
        self.unit = {b.id: self._unit(b, pets) for b in home.buildings}

    def weight(self, *names):
        value = 1.
        for name in names:
            value *= self.goal.weights.get(name, 1)
        return value

    def _check(self):
        if self.goal.by not in ("产量", "价值"):
            raise ValueError(f"不认识目标「{self.goal.by}」，只能选「产量」或「价值」。")
        kinds = self.data.buildings.values()
        known = {k.kind for k in kinds} | {k.name for k in kinds} | {o.item for k in kinds for o in k.output}
        known |= {o.item for s in self.data.species.values() for o in s.graze}
        for name, value in self.goal.weights.items():
            if name not in known:
                raise ValueError(f"不认识「{name}」。可以写大类（{'、'.join(sorted({k.kind for k in kinds}))}）、建筑名或产物名。")
            if type(value) not in (int, float) or not 0 <= value <= 100:
                raise ValueError(f"「{name}」看重几倍写的是 {value!r}，应该是 0 到 100 之间的数。")

    def _unit(self, building, pets):
        kind = building.kind
        weight = self.weight(kind.kind, kind.name)
        if self.slots[building.id]:      # 拾取值多少，看牧场里大概能放养出多少
            return sum(sorted((self.graze(building, p) for p in pets), reverse=True)[:self.slots[building.id]])
        if not kind.output:
            return weight
        if self.goal.by == "价值":
            value = sum(o.per_day * o.price * self.weight(o.item) for o in kind.output if o.price)
            if value:
                return weight * value / self.reference
            self.unpriced.append(kind.name)
        return weight * sum(self.weight(o.item) for o in kind.output) / len(kind.output)

    def graze(self, building, pet):
        """一只奇波放养在牧场的得分；整个牧场放满最能产的，按产量算是 1 份。"""
        kind = self.data.species.get(pet.species)
        weight = self.weight(building.kind.kind, building.kind.name)
        if self.goal.by == "价值":
            return weight * sum(o.per_day * o.price * self.weight(o.item) for o in kind.graze if o.price) / self.reference if kind else 0.
        return weight * sum(o.per_day * self.weight(o.item) for o in kind.graze) / self.most / self.slots[building.id] if kind else 0.

    def worth(self, post, pet):
        if post.role == "放养":
            return self.graze(post.building, pet) if pet else 0.
        unit = self.unit[post.building.id]
        if pet is None and post.role not in MAKING:
            return 0.
        e = effect(post, pet, self.home)
        if post.role in MAKING:          # 省下的等待时间；知道原来几秒就按取整后的秒数
            seconds = post.building.seconds
            return unit * (1 - (make_seconds(seconds, e.left, self.data) / seconds if seconds else e.left))
        if post.role == "采集":
            made = post.building.kind.output
            return unit / e.left * (1 + sum(map(e.twice, made)) / max(1, len(made)))
        if post.role == "拾取":
            return unit / e.left
        return unit * (2 - e.left + e.chance)      # 耕作：有人干是 1，再加上快了多少、多了多少机会


# ---- 方案 ----

def _fits(post, pet):
    return pet.size in post.sizes and (not post.labors or score_of(post, pet) >= max(1, post.building.min_score))


class _Board:
    """一个家园变成求解用的数表。定死的岗位（标了别动、现在不能换）不进表，只从名额里扣掉。"""

    def __init__(self, home, goal, use_team):
        self.home = home
        self.fixed = {p.id: home.now[p.id] for p in home.posts
                      if p.id in home.now and (p.building.frozen or home.pets[home.now[p.id]].keep)}
        self.posts = [p for p in home.posts if p.id not in self.fixed and not p.building.frozen]
        placed = set(home.now.values()) - set(self.fixed.values())
        self.pets = [p for p in home.pets.values() if p.id in placed or
                     p.id not in self.fixed.values() and not p.keep and p.labors and (use_team or not p.busy)]
        self.scale = _Scale(home, goal, self.pets)
        self.seat = np.array([p.seat for p in self.posts], bool)
        self.room = max(0, home.workers - sum(p.seat for p in home.posts if p.id in self.fixed))
        index = {p.id: i for i, p in enumerate(self.pets)}
        self.now = np.array([index[home.now[p.id]] if p.id in home.now else -1 for p in self.posts], int)
        self.empty = np.array([self.scale.worth(p, None) for p in self.posts], float)
        rows, table = {}, []
        for post in self.posts:
            key = (post.building.kind.id, post.building.seconds, post.building.min_score, post.role, self.scale.slots[post.building.id])
            if key not in rows:
                rows[key] = [self.scale.worth(post, p) if _fits(post, p) else -np.inf for p in self.pets]
            table.append(rows[key])
        self.values = np.array(table, float).reshape(len(self.posts), len(self.pets))
        for i, j in enumerate(self.now):       # 现在在岗、可是不够最低评分的：算它没派上用场，不算违规
            if j >= 0 and self.values[i, j] == -np.inf:
                self.values[i, j] = self.empty[i]
        self.base = sum(self.scale.worth(p, home.pets.get(self.fixed.get(p.id))) for p in home.posts
                        if p.id in self.fixed or p.building.frozen)

    def nudged(self):
        """得分一样时：能不动就不动，再优先用普通的、没上锁的。加的这点分小到不影响真正的高低。"""
        values = self.values + np.array([0. if p.locked or p.special else 1e-7 for p in self.pets])
        rows = np.flatnonzero(self.now >= 0)
        values[rows, self.now[rows]] += 1e-6
        return values

    def layout(self, pick):
        chosen = self.fixed | {post.id: self.pets[j].id for post, j in zip(self.posts, pick) if j >= 0}
        return {p.id: chosen[p.id] for p in self.home.posts if p.id in chosen}

    def official(self):
        """照游戏自带的推荐派：按编号列出推荐物种里体型、工种对得上的前几种，手里有就派上。

        游戏只列物种，不看你有没有、也不看评分；同一种有好几只时这里替它挑评分最高的，算是往好里估。
        """
        data = self.home.data
        listed = sorted((s for s in data.species.values() if s.recommended), key=lambda s: s.id)
        pick, used, room = np.full(len(self.posts), -1), set(), self.room
        for i, post in enumerate(self.posts):
            names = [s.id for s in listed if not post.labors or s.size in post.sizes and set(s.labors) & set(post.labors)]
            for kind in names[:data.recommend_max]:
                own = [j for j, p in enumerate(self.pets) if p.species == kind and j not in used and self.values[i, j] > -np.inf]
                if own and (room or not post.seat):
                    pick[i] = max(own, key=lambda j: self.values[i, j])
                    used.add(pick[i])
                    room -= post.seat
                    break
        return pick


def _benefit(post, pet, home):
    """这只奇波在这个岗位上的好处，一句话。"""
    if post.role == "放养":
        kind = home.data.species.get(pet.species)
        return "放养每天出" + "、".join(f"{o.per_day:.0f} 个{o.item}" for o in kind.graze) if kind and kind.graze else "放养在牧场"
    score = score_of(post, pet)
    labor = home.data.labors[max((k for k in post.labors if k in pet.labors), key=pet.labors.get)]
    e = effect(post, pet, home)
    text = {"采集": f"产量到 {1 / e.left:.2f} 倍", "拾取": f"牧场产出快到 {1 / e.left:.2f} 倍", "浇水": f"作物少长 {1 - e.left:.0%} 的时间",
            "播种": f"{e.chance:.0%} 的机会不耗种子", "收获": f"{e.chance:.0%} 的机会多得种子"}.get(post.role)
    if text is None:
        seconds, recipe = post.building.seconds, post.building.recipe
        text = (f"做一{f'个「{recipe.name}」' if recipe else '件'}从 {seconds:g} 秒到 {make_seconds(seconds, e.left, home.data)} 秒"
                if seconds else f"用时一共减少 {1 - e.left:.0%}")
    return f"{labor} {score} 分，{text}"


def _changes(home, layout):
    where, found = {uid: key for key, uid in layout.items()}, []
    for post in home.posts:
        before, after = home.pets.get(home.now.get(post.id)), home.pets.get(layout.get(post.id))
        if before is after:
            continue
        moved = f"，调去「{where[before.id]}」了" if before and before.id in where else ""
        if after is None:
            why = f"{before.name}{moved[1:]}" if moved else "把名额让给更划算的岗位"
        elif before is None:
            why = _benefit(post, after, home) + "；原来没人"
        else:
            why = f"{_benefit(post, after, home)}；原来是{before.name}" + (f" {score_of(post, before)} 分" if post.labors else "") + moved
        found.append(Change(post, before, after, why + "。"))
    return tuple(found)


def _why_empty(post, home, board, layout):
    if post.building.frozen:
        return "这座现在不能换人。"
    able = [p for p in home.pets.values() if not post.labors or score_of(post, p)]
    names = "、".join(home.data.labors[k] for k in post.labors if k in home.data.labors)
    if post.labors and not able:
        return f"没有会{names}的奇波。"
    able = [p for p in able if p.size in post.sizes]
    if not able:
        return f"会{names}的体型都不对，这里只收{'、'.join(home.data.sizes[s] for s in post.sizes)}。" if names else "没有奇波了。"
    able = [p for p in able if _fits(post, p)]
    if not able:
        return f"会{names}的都不到 {post.building.min_score} 分。"
    usable = {p.id for p in board.pets}
    able = [p for p in able if p.id in usable]
    if not able:
        return "合适的都标了别动，或者正在编队里。"
    working = {layout[p.id] for p in home.posts if p.seat and p.id in layout}
    if names and all(p.id in working for p in able):
        return f"会{names}的都派去更划算的岗位了。"
    if post.seat and sum(p.seat for p in home.posts if p.id in layout) >= home.workers:
        return f"家园中枢只有 {home.workers} 个名额，先给了更划算的岗位。"
    return "合适的都在更划算的地方，或者派过来也多不了产出。"


def _notes(home, goal, board, use_team):
    notes = list(home.notes)
    pets = home.pets.values()
    counts = [
        (home.unread, "只没有读到工种评分，没有参与分配。"), ([p for p in pets if p.keep], "只标了别动，没有动它们。"),
        ([p for p in pets if p.busy and not use_team], "只在编队里或正在展示，没有动它们。"),
        ([p for p in pets if p.satiety is not None and p.satiety < home.data.tired_below],
         f"只正饿着（饱腹值不到 {home.data.tired_below}），干活的加成只剩 {home.data.tired_keep:.0%}，先补奇波餐桌；方案按吃饱算。")]
    notes += [f"有 {len(rows)} {text}" for rows, text in counts if rows]
    if goal.by == "价值" and board.scale.unpriced:
        names = "、".join(f"「{name}」" for name in dict.fromkeys(board.scale.unpriced))
        notes.append(f"{names}出的东西没有售价，这几座按产量算。")
    vague = dict.fromkeys(b.kind.name for b in home.buildings if b.kind.recipes and not b.seconds)
    if vague:
        names = "、".join(f"「{name}」" for name in vague)
        notes.append(f"{names}没写在做什么，按不取整算。几秒钟的短活很快就快到顶了，写上在做什么会更准。")
    return tuple(notes + [NOT_COUNTED])


def _headline(home, board, goal, now, best, small):
    if not home.posts:
        return "没有岗位可以排，先填家园里有哪些建筑。"
    if not board.pets:
        return "没有可以派的奇波：清单是空的，或者都没读到评分、标了别动、在编队里。"
    if not best.layout:
        return "手里的奇波没有一只适合这些岗位，每个岗位的原因见「空着」。"
    if not best.changes:
        return "现在这样已经是最好的派法了（估算）。"
    rise = best.score - now.score
    text = f"改 {len(best.changes)} 个岗位，按{goal.by}算总分从 {now.score:.2f} 到 {best.score:.2f}"
    text += f"，多 {rise / now.score:.0%}（估算）。" if now.score > rise / 5 else "（估算）。"     # 几乎从零开始时，百分比没有意义
    if rise > 0 and len(small.changes) < len(best.changes):
        text += f"只改 {len(small.changes)} 个，就能拿到其中 {(small.score - now.score) / rise:.0%} 的好处。"
    return text


def plan(home, goal=None, share=.8, use_team=False):
    """home：read_home() 的结果。share：改动最少的方案至少要拿到多少好处。use_team：编队里的能不能动。"""
    goal = goal or Goal()
    if not 0 < share <= 1:
        raise ValueError(f"share 写的是 {share!r}，应该大于 0、不超过 1。")
    board = _Board(home, goal, use_team)
    values = board.nudged()
    best = solve(values, board.empty, board.seat, board.room)
    small = fewest(values, board.empty, board.seat, board.room, board.now, best, share)

    def made(pick):
        layout = board.layout(pick)
        return Plan(layout, board.base + _total(board.values, board.empty, pick), _changes(home, layout), estimate(home, layout))
    plans = [made(pick) for pick in (board.now, best, small, board.official())]
    layout = plans[1].layout
    empty = {p.id: _why_empty(p, home, board, layout) for p in home.posts if p.id not in layout}
    return Plans(_headline(home, board, goal, *plans[:3]), *plans, empty, _notes(home, goal, board, use_team))
