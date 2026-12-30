"""操作清单：上锁、标记、移动、放生，各出一张，等用户点头。这里只出清单和把关，不动手，不产生键鼠输入。

放生不能撤回，所以开工前必须过 accept 这一关：要有用户亲手点出来的确认，确认只管那一张清单、几分钟内有效、只能用一次。
这个模块只认确认，不造确认：Approval 只写了它长什么样；是不是真的，由界面那边的 genuine 说了算。约定见 docs/spec/petbox.md。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from typing import Protocol

from src.kibo.petbox import rules
from src.kibo.records import BEIJING

OPS = {"lock": "上锁", "mark": "要看一眼的", "relocate": "移动", "release": "放生"}
BATCH = 12                  # 一张放生清单最多几只：最后那张单子一屏四列三行，再多要往下拖，没有样本，对不全就不敢放
CONFIRM_S = 300             # 点完确认 5 分钟内要开工，过了就重新点
WHOLE = "把 20 间小屋和每座建筑也翻一遍"       # 「家园分工」里那个开关，和 texts.py 的 homework.c_whole 一样，测试会对
LOOK = f"先在「家园分工」里打开「{WHOLE}」，再看一遍家园"
LOOK_HUB = f"在「家园分工」里再看一遍家园就行，不用打开「{WHOLE}」"
SHOWN = ("level", "grade", "aptitude", "factors", "labour")     # 清单上写给用户看的几项


class Approval(Protocol):
    """用户亲手点出来的确认。故意不提供造它的办法：真的那张只能由界面上的确认按钮产生。"""
    plan: str               # 哪一张清单（Plan.digest）
    count: int              # 点的时候界面上写着几只
    at: float               # 什么时候点的
    nonce: str              # 每张都不一样的编号，用过就作废


@dataclass(frozen=True)
class Item:
    pet: int
    box: int
    slot: int
    name: str
    looks: str
    why: str
    to: tuple | None        # 移动去（小屋, 格子）
    stamp: str              # 出清单那一刻它的样子，开工前要一模一样

    @property
    def where(self):
        return f"第 {self.box} 屋第 {self.slot} 格"


@dataclass(frozen=True)
class Plan:
    op: str
    made_at: float
    total: int              # 出清单时仓库里一共几只
    count: int              # 这张清单上几只
    items: tuple
    left: int               # 也够条件、这次没排上的
    note: str               # 清单为什么是空的，或者要留意什么

    @property
    def after(self):
        """做完以后仓库里应该剩几只，拿去和游戏显示的总数核对。"""
        return self.total - self.count if self.op == "release" else self.total

    @property
    def digest(self):
        """整张清单的指纹，改一个字就不一样。"""
        return sha256(json.dumps(asdict(self), ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    @property
    def text(self):
        head = f"{OPS[self.op]}：{self.count} 只" + (f"，做完仓库应剩 {self.after} 只" if self.op == "release" else "")
        head += f"，还有 {self.left} 只没排上" if self.left else ""
        rows = [f"{n}. {i.name}，{i.where}" + (f" → 第 {i.to[0]} 屋第 {i.to[1]} 格" if i.to else "") + f"。{i.looks}。{i.why}"
                for n, i in enumerate(self.items, 1)]
        return "\n".join([head, *([self.note] if self.note else []), *rows])


def _stamp(pet):
    """它此刻的样子。只是又读了一遍、读出来没变，指纹不变。"""
    cells = {name: [cell.value, cell.clear, cell.by_user] for name, cell in pet.cells.items()}
    return sha256(json.dumps([cells, pet.doubt], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _item(pet, why, facts, to=None):
    looks = [(f"{rules.FIELDS[name].label} " if name != "level" else "") + pet.words(name, facts) if pet.known(name) is not None else f"{rules.FIELDS[name].label}没看清"
             for name in SHOWN if pet.known(name) is not None or name not in rules.MAYBE]       # 不拦着放的几样没看到，在理由里说
    name = pet.known("nickname") or pet.words("species", facts) or "没认出是哪一种的奇波"
    return Item(pet.id, pet.box, pet.slot, name, "，".join(looks), why, to, _stamp(pet))


def _moved_in(hub, before, boxed):
    """看完小屋以后，中枢里换上来过谁没有。hub 是这会儿在中枢里的，before 是看小屋那一趟在中枢里的，boxed 是那一趟在小屋里的。
    多出来的、那一趟又正好有一样的闲在小屋里，就是它：两份都在，可小屋那一份还当它闲着。只是那一趟没认清、后来涨了分的不算，不然怎么看都过不去。"""
    def same(one, pet):
        return (one.species in (None, pet.species) and {labor for labor, *_ in one.labors} == set(pet.labors)
                and all(score in (None, pet.labors[labor]) for labor, score, _ in one.labors))
    before = list(before)
    for one in sorted(hub, key=lambda one: not one.clear):          # 认得清的先对
        if hit := next((pet for pet in before if same(one, pet)), None):
            before.remove(hit)
        elif any(not pet.busy and same(one, pet) for pet in boxed):
            return True
    return False


def home_first(raw, snap, root=None, now=None) -> rules.Needs:
    """家园那边的说法：换好了没有，哪几只先留着。Needs.first 空 = 换好了，可以挑放生。

    raw 是上次看到的家园（work.saved_home），snap 是仓库（store.snapshot()）。换谁不在这里算，听 home/crew.py 的 choose()，和「家园分工」那一页是同一份数据、同一个算法：
    那边劝换，这里就一只都不放，话也照那边的；那边说不用换，这里就不拦。那边没比成的、人不够的几样活，只留住小屋里会干的那几只。
    小屋里谁闲着只有带着小屋看的那一趟知道：那以后中枢里换过奇波的，也要再看一遍。"""
    from src.kibo.home import crew, data, model, read
    if not raw:
        return rules.Needs()
    try:
        kinds = data.load(lambda: data.from_file(data.ROOT if root is None else root))
        home, seats = model.read_home(raw, kinds), read.seats(raw)
        age = (time.time() if now is None else now) - datetime.strptime(raw["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING).timestamp()
        hub, swaps, thin = raw.get("crew") and crew.Saved.load(raw["crew"]), (), {}
        if hub:
            hub.kept = crew.kept(snap.pets)             # 看完家园以后才标的也算
            swaps, _ = crew.choose(hub, kinds, thin=thin)
    except (data.NoHomeData, model.BadHome, LookupError, TypeError, ValueError, AttributeError, StopIteration):
        return rules.Needs(first=f"家园看不明白，不知道要用谁。{LOOK}")
    boxed = {}
    for pet in home.pets.values():
        if spot := re.fullmatch(r"第 (\d+) 间小屋第 (\d+) 行第 (\d+) 只", pet.id):
            box, row, nth = map(int, spot.groups())
            boxed[box, (row - 1) * read.BOX.columns + nth] = pet
    if not boxed:
        return rules.Needs(first=f"上次看家园没看全，不知道要用谁。{LOOK}")
    if not -rules.CLOCK_SLIP_S <= age <= rules.FRESH_S:
        return rules.Needs(first=f"家园是 {max(1, int(age // rules.FRESH_S))} 天前看的，后来的奇波都没比过。{LOOK}")
    if not hub or hub.at < raw["at"]:           # 两份是一趟里先后看的。中枢那一份更早，就是这一趟没看成
        return rules.Needs(first=f"还不知道家园中枢里该换谁。{LOOK_HUB}")
    if raw.get("hole"):
        return rules.Needs(first=raw["hole"].rstrip("。"))
    if swaps:
        return rules.Needs(first=f"家园还有 {len(swaps)} 只换上去更好（{'；'.join(swap.building for swap in swaps[:3])}{'；等' if len(swaps) > 3 else ''}）。"
                                 f"先在「家园分工」里换好，再打开「{WHOLE}」看一遍家园，然后挑放生。不想换上去的，在「仓库家园」里给它标上「别动」")
    if _moved_in(hub.hub, (pet for pet in home.pets.values() if pet.id.startswith("中枢")), boxed.values()):
        return rules.Needs(first=f"看完小屋以后，家园中枢里换过奇波，不知道现在谁闲着。{LOOK}")
    here = {(pet.box, pet.slot): pet for pet in snap.pets}
    spare = {place: pet for place, pet in boxed.items() if not pet.busy and not (place in here and here[place].pinned)}
    keep = {place: (species, "家园里没看清它会干什么、有几分，先留着") for place, (species, busy) in seats.items() if busy != "派驻中" and place not in boxed}
    for labor, (why, ones) in thin.items():
        posts = [post for _, post in hub.seats(labor, kinds, all=True)]
        able = [(pet.labors[labor], place) for place, pet in spare.items() if pet.labors.get(labor) and any(pet.size in post.sizes for post in posts)]
        able.sort(key=lambda one: -one[0])
        maybe = {(one.species, frozenset((key, score) for key, score, _ in one.labors)) for one in ones}        # 说不准该不该换上的那几只，分不在前面也留
        for n, (score, place) in enumerate(able):
            if n < len(posts) or (spare[place].species, frozenset(spare[place].labors.items())) in maybe:
                keep.setdefault(place, (spare[place].species, f"会{kinds.labors[labor]}，{score} 分。家园里这样活{why}，先留着"))
    hold = {}
    for place, (species, why) in keep.items():
        pet = here.get(place)
        if pet and species in (None, pet.known("species") or species):
            hold[pet.id] = why
        elif place[0] in snap.boxes:            # 该留的那只不在原处了，不知道现在是哪一只
            return rules.Needs(first=f"看完家园以后，仓库里有奇波换过位置，要留的那几只对不上了。{LOOK}")
    half = [line.rstrip("。") for line in raw.get("missing") or () if re.search("小屋看了|小屋只看到前|两屏接不上", line)]
    note = f"家园有 {len(half)} 处没看清，那里的奇波没算进来（{'；'.join(half[:2])}{'；等' if len(half) > 2 else ''}）" if half else ""
    return rules.Needs(first="", hold=hold, note=note)


def _hold(snap, facts, needs):
    """整个仓库还没理清、家园还没换好的时候，一只都不放。空 = 可以往下走。"""
    out = [] if facts.version else ["本机没有奇波资料，出不了放生清单"]
    out += [needs.first] * bool(needs.first)
    if snap.shown is None:
        out.append("还没读到游戏里显示的总数，先把仓库完整读一遍")
    elif snap.shown != len(snap.pets):
        out.append(f"数量对不上：游戏里显示 {snap.shown} 只，清单里 {len(snap.pets)} 只，先重新读一遍")
    if snap.lost:
        out.append(f"你标过或改过的有 {len(snap.lost)} 只没找到（原来在{'、'.join(p.where for p in snap.lost[:5])}），"
                   "先找到，或者说一声不用找了")
    return out


def make(snap, facts, settings=None, needs=rules.Needs(), now=None) -> dict:
    """出四张清单：{"lock": Plan, "mark": Plan, "relocate": Plan, "release": Plan}。snap 是 store.snapshot()。"""
    settings, now = rules.tidy(settings), time.time() if now is None else now
    return draw_up(rules.sort_out(snap, facts, settings, needs, now), snap, facts, settings, now, needs=needs)


def draw_up(verdicts, snap, facts, settings, now, ops=tuple(OPS), needs=rules.Needs()) -> dict:
    """已经用 rules.sort_out 分好了的，直接出清单，不再分一遍。ops 是要哪几张；settings 要先过 rules.tidy。"""
    def sheet(op, rows, left=0, note=""):
        items = tuple(_item(pet, why, facts, *to) for pet, why, *to in rows)
        return Plan(op, now, len(snap.pets), len(items), items, left, note)

    def lock():
        good = [v for v in verdicts if v.pet.known("locked") is False and not v.pet.pinned and (v.pet.known("special") or "good" in v.by)]
        good.sort(key=lambda v: (not v.pet.known("special"), -(v.pet.known("grade") or 0), -(v.pet.known("aptitude") or 0), v.pet.id))      # 特殊的、评分高的先锁
        return sheet("lock", [(v.pet, "；".join(v.reasons)) for v in good])

    def mark():
        return sheet("mark", [(v.pet, v.pet.doubt or "；".join(v.reasons)) for v in verdicts if v.pet.doubt or v.group == rules.CHECK])

    def relocate():
        return sheet("relocate", *_gather(snap, facts, verdicts, settings["boxes"]))

    def release():
        worst = sorted((v for v in verdicts if v.group == rules.RELEASE),
                       key=lambda v: (v.pet.known("grade"), v.pet.known("aptitude"), v.pet.known("level"), v.pet.id))
        hold, room = _hold(snap, facts, needs), max(0, settings["daily"] - snap.released)
        chosen = [] if hold else worst[:min(room, BATCH)]
        full = f"今天的名额用完了（每天 {settings['daily']} 只，凌晨 4 点换日）" if worst and not room else ""
        blind = [v.look for v in chosen if rules.unseen(v.look)]
        note = "；".join(hold) or full or "；".join(filter(None, [needs.note, rules.unseen({name for look in blind for name in look}, len(blind))]))
        return sheet("release", [(v.pet, "；".join(v.reasons)) for v in chosen], len(worst) - len(chosen), note)
    makers = {"lock": lock, "mark": mark, "relocate": relocate, "release": release}
    return {op: makers[op]() for op in ops}


def today(sheet, snap, settings):
    """今天一共还能放几只。一张单子最多 BATCH 只，多的要看过仓库再出下一张。settings 要先过 rules.tidy。"""
    return min(sheet.count + sheet.left, settings["daily"] - snap.released) if sheet.count else 0


def _gather(snap, facts, verdicts, targets):
    """把同一类的归到用户指定的小屋。只往读过的空格里放，放不下的先不挪。返回（要挪的, 没排上几只, 说明）。"""
    taken, rows, left, notes = {(p.box, p.slot) for p in snap.pets}, [], 0, []
    for group, box in targets.items():
        waiting = [v.pet for v in verdicts if v.group == group and v.pet.box != box] if box else []
        if waiting and box not in snap.boxes:
            notes.append(f"第 {box} 屋还没读过，不知道有没有空位")
        free = [(box, slot) for slot in range(1, facts.per_box + 1) if (box, slot) not in taken] if box in snap.boxes else []
        rows += [(pet, f"{rules.GROUPS[group]}的归到一起", to) for pet, to in zip(waiting, free)]
        taken.update(free[:len(waiting)])
        left += max(0, len(waiting) - len(free))
    return rows, left, "；".join(notes)


def accept(plan, approval, store, genuine, now=None, needs=rules.Needs()) -> tuple:
    """放生开工前唯一的关口。返回空 = 放行，这张确认同时作废、名额先占上；否则是拒绝的理由，一只都不许放。

    genuine(approval) 由界面给，只有确实是用户点出来的才返回 True；AI 通道和命令行不许自己传一个。
    needs 要当场重新算：出清单以后，家园可能又看过一遍了。不给就当家园没看过，不放行。
    放行以后，每一只动手前先问 recheck，放掉了调 store.mark_released，做完或中途停下调一次 store.close_release。"""
    now, facts = time.time() if now is None else now, store.facts
    if approval is None:
        return ("还没有你亲手点的确认",)
    if genuine(approval) is not True:
        return ("这张确认不是你在软件界面上点出来的",)
    problems = []
    if plan.op != "release" or not plan.items:
        problems.append("这不是放生清单，或者上面一只都没有")
    if not 0 <= now - approval.at <= CONFIRM_S:
        problems.append("确认过期了，要重新点一次")
    if approval.plan != plan.digest:
        problems.append("点过确认以后，清单改过了")
    if len(plan.items) > BATCH:
        problems.append(f"一次最多放 {BATCH} 只")
    if not approval.count == plan.count == len(plan.items) == len({item.pet for item in plan.items}):
        problems.append("数量对不上：确认、清单和清单上的奇波不是一个数")
    if type(approval.nonce) is not str or not approval.nonce or store.used(approval.nonce):
        problems.append("这张确认没有编号，或者已经用过了")
    limit = rules.tidy(store.settings())["daily"]       # 每次都看用户现在存着的，出清单以后改小了也算
    snap = store.snapshot(now)
    if snap.released + len(plan.items) > limit:
        problems.append(f"超过今天的名额：每天 {limit} 只，今天已经 {snap.released} 只")
    if plan.total != len(snap.pets):
        problems.append("出清单以后，仓库里多了或少了奇波")
    here, marked = {p.id: p for p in snap.pets}, rules.marks(snap, facts)
    problems += [f"{item.name}（{item.where}）：{needs.hold[item.pet]}" for item in plan.items if item.pet in needs.hold]
    problems += [*_hold(snap, facts, needs), *filter(None, (_check(item, here, marked, facts, now) for item in plan.items))]
    if not problems and not store.book(approval.nonce, plan.digest, [item.pet for item in plan.items], limit, now):
        problems.append("名额或者这张确认刚刚被别处用掉了")
    return tuple(problems)


def recheck(item, store, now=None) -> str:
    """放行以后要一只只做上好几分钟，每一只动手前再问一次。空 = 还能放，否则是不能放的原因，要停下来。"""
    snap = store.snapshot(now)
    return _check(item, {p.id: p for p in snap.pets}, rules.marks(snap, store.facts), store.facts, time.time() if now is None else now)


def _check(item, here, marked, facts, now):
    """还在原处、还是能放的、还是出清单时那个样子。"""
    pet = here.get(item.pet)
    if pet is None or (pet.box, pet.slot) != (item.box, item.slot):
        why = "不在原来的格子里了"
    else:
        why = "；".join(rules.forbidden(pet, facts) + rules.unclear(pet, marked, facts, now))
        why = why or ("和出清单时不一样了" if _stamp(pet) != item.stamp else "")
    return f"{item.name}（{item.where}）：{why}" if why else ""
