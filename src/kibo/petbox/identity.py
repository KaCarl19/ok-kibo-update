"""认同一只：画面上看不到奇波的编号，只能靠它待在哪一格、长什么样。为什么这样认见 docs/spec/petbox.md。

只做比较，不读画面、不改清单。old 是清单里的 store.Pet，seen 是这次读到的（同样的格式，编号还是 0）。
"""
from __future__ import annotations

from collections import defaultdict
from operator import eq, le

from src.kibo.petbox.data import grows_into

DETAIL = ("special", "hobby", "potentials", "factors")      # 这几样全看清、又全一样，就不会是别的哪一只
# 家园「劳作管理」名单上挂的牌子 → 清单里的「在做什么」。队伍、轮盘、解谜、放牧、展示都有自己的牌子，在中枢里的有个圆钮（算「派驻中」），都没有就是闲着
BUSY = {"": "idle", "骑乘小队": "wheel", "战斗小队": "team", "解谜小队": "puzzle", "放牧中": "home", "派驻中": "home", "展示中": "show"}
CROWD = 5               # 像它的超过这么多只，就不把「别动」都标上去，当没找到，请用户来认
LOOKS = ("species", "level", "grade", "aptitude", "nickname", "locked", "duty")     # 分不清时，先配看着最像的


def duties(pets, seats):
    """每一只在做什么：{(小屋, 格子): (在做什么, 把握)}。seats 是家园的名单，照仓库的格子排（home.read.seats）。
    哪一间有一只对不上，就是看家园以后挪过，那一间都不信。牌子没认出来的写成没看清：以前记着闲着的，也不能再当它闲着。"""
    here, rooms = {(p.box, p.slot): p for p in pets}, defaultdict(dict)
    for at, one in seats.items():
        rooms[at[0]][at] = one

    def same(at, species):
        return at in here and (species is None or here[at].known("species") in (None, species))
    fits = [ones for ones in rooms.values() if all(same(at, species) for at, (species, _) in ones.items())]
    return {at: (BUSY[busy], .95) if busy in BUSY else (None, 0.) for ones in fits for at, (_, busy) in ones.items()}


def clash(old, seen, facts):
    """两边都看清了，而且不可能是同一只。没看清的不算冲突。

    物种只会往后长，等级、资质、潜能只升不降，因子只多不少；评分字母要物种没变才能比。
    升降的几项里，用户改过的不当证据：既然改过，说明软件在这一项上读不准。"""
    def against(name, possible, grows=True):
        cell, now = old.cell(name), seen.known(name)
        before = () if grows and cell.by_user else cell.voices
        return now is not None and bool(before) and not any(possible(value, now) for value in before)
    return (against("species", lambda a, b: grows_into(facts, a, b), False) or against("special", eq, False) or against("hobby", eq, False)
            or against("level", le) or against("aptitude", le) or against("potentials", lambda a, b: all(map(le, a, b)))
            or against("factors", lambda a, b: set(a) <= set(b))
            or seen.known("species") in old.cell("species").voices and against("grade", le))


def match(old, seen, read, facts):
    """read：这次从头到尾读完的小屋。返回四样：

    认准的 [(旧, 新)]；其余的新读数 [(旧的那只或 None, 新, 要不要标别动, 要用户看一眼的原因)]；没找到的 [旧]；
    可以丢掉的临时记录 [旧]（先前没找到的那只认回来了，原来就是它）。
    """
    spot = {(p.box, p.slot): p for p in old if p.here}
    now = {(s.box, s.slot): s for s in seen}
    messy = {p.box for place, p in spot.items() if p.box in read and (place not in now or clash(p, now[place], facts))}
    sure, rest, free = [], [], {p.id: p for p in old}
    seen = _by_details(free, [p for p in old if not p.here], seen, sure, facts)      # 先前没找到的，先认回来
    spare = [spot[s.box, s.slot] for _, s in sure if (s.box, s.slot) in spot]
    spare = [p for p in spare if not (p.pinned or p.edited or clash(p, now[p.box, p.slot], facts))]
    for p in spare:
        del free[p.id]
    for s in seen:
        place = s.box, s.slot
        if place in spot and s.box not in messy:        # 整屋都对得上：没人动过，同一格就是同一只
            sure.append((free.pop(spot[place].id), s))
        else:
            rest.append(s)
    rest = _by_details(free, list(free.values()), rest, sure, facts)
    pool = [p for p in free.values() if not p.here or p.box in read]    # 没读到的小屋里的，还算在原处
    links = _links(pool, rest, facts)
    others, gone = [], []
    for pets, numbers in _groups(pool, links, len(rest)):
        if len(pets) == len(numbers) == 1:
            s = rest[min(numbers)]
            if (pets[0].box, pets[0].slot) == (s.box, s.slot):
                sure.append((pets[0], s))
                continue
        # 用户标过或改过的不凑合：细节看过的，等细节对上了再认回来；像它的太多的，请用户来认。都先算没找到
        sound = [p for p in pets if not ((p.pinned or p.edited) and (_details(p, facts) or len(links[p.id]) > CROWD))]
        owner = _pair(sound, rest, links)
        for n in sorted(numbers):
            maybe = [p for p in sound if (p.pinned or p.edited) and n in links[p.id]]       # 它可能就是用户标过的这几只
            doubt = ""
            if maybe and len(pets) + len(numbers) > 2:
                doubt = "换过位置，长得一样的不止一只，分不清哪只是你标过或改过的，请看一眼"
            elif any(p.edited for p in maybe):
                doubt = "换过格子，看着像你改过的那只，请看一眼"
            others.append((owner.get(n), rest[n], any(p.pinned for p in maybe), doubt))
        placed = {p.id for p in owner.values()}
        gone += [p for p in pets if p.id not in placed]
    return sure, others, gone, spare


def _details(pet, facts):
    """细节全看清了才有，拿来当身份用。用软件读到的比：读错的下次还会照样读错。"""
    cells = [pet.cell(name) for name in ("species", *DETAIL)]
    return repr([line_of(cells[0].read, facts), *(c.read for c in cells[1:])]) if all(c.read_clear for c in cells) else None


def _by_details(free, pets, rest, sure, facts):
    """换了格子，但细节全对得上、两边又都只有这一只：就是它。返回还没认出来的读数。"""
    holders, seekers = defaultdict(list), defaultdict(list)
    for p in pets:
        holders[_details(p, facts)].append(p)
    for s in rest:
        seekers[_details(s, facts)].append(s)
    left = []
    for k, sights in seekers.items():
        pets = holders.get(k, ())
        if k is not None and len(pets) == len(sights) == 1 and not clash(pets[0], sights[0], facts):
            sure.append((free.pop(pets[0].id), sights[0]))
        else:
            left += sights
    return left


def line_of(sid, facts):
    """同一条进化线上的给同一个记号。"""
    one = facts.species(sid)
    return one.line if one and one.line else ("单独", sid)


def _links(pool, rest, facts):
    """每只旧的可能是哪几个新读数（序号）：同一条进化线上，又不冲突。"""
    lines, links = defaultdict(list), {}
    for n, s in enumerate(rest):
        lines[line_of(s.cell("species").value, facts)].append(n)
    for p in pool:
        kind = p.cell("species")
        ways = {line_of(sid, facts) for sid in kind.voices or (kind.value,)}     # 用户改过物种的，两种说法都试
        links[p.id] = {n for way in ways for n in lines[way] if not clash(p, rest[n], facts)}
    return links


def _groups(pool, links, count):
    """互相牵连的放一组：([旧的, …], {新读数的序号, …})；谁也对不上的自己一组。"""
    home, alone = {}, []                                 # 新读数的序号 → 它归哪一组
    for p in pool:
        group = [p], set(links[p.id])
        for other in {id(home[n]): home[n] for n in links[p.id] if n in home}.values():
            group[0].extend(other[0])
            group[1].update(other[1])
        home.update(dict.fromkeys(group[1], group))
        if not group[1]:
            alone.append(group)
    alone += [([], {n}) for n in range(count) if n not in home]
    return [*alone, *{id(group): group for group in home.values()}.values()]


def _pair(pets, rest, links):
    """分不清谁是谁的时候怎么配：标了别动的先配上，免得它落单；再配同一格的、看着最像的。返回 {新读数的序号: 旧的那只}。"""
    looks = {n: [rest[n].known(name) for name in LOOKS] for p in pets for n in links[p.id]}
    ways = []
    for p in pets:
        mine = [p.known(name) for name in LOOKS]
        ways += [(not p.pinned, (p.box, p.slot) != (rest[n].box, rest[n].slot), -sum(map(eq, mine, looks[n])), p.id, n)
                 for n in links[p.id]]
    byid, owner, placed = {p.id: p for p in pets}, {}, set()
    for *_, pid, n in sorted(ways):
        if pid not in placed and n not in owner:
            owner[n] = byid[pid]
            placed.add(pid)
    return owner
