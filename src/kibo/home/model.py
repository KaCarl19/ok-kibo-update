"""家园现状：几级、有哪些建筑、谁在哪个岗位、手里有哪些奇波。

read_home() 收用户手填或从画面读来的字典。填错的地方一次全部列出来，每条都说清在哪、哪里不对。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import get_close_matches


class BadHome(ValueError):
    def __init__(self, problems):
        super().__init__("\n".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Pet:
    id: str
    name: str
    species: int | None
    size: int
    labors: dict              # 工种 → 评分
    talents: tuple = ()
    keep: bool = False        # 用户标了别动
    locked: bool = False      # 上锁只是防放生，照样能干活
    special: bool = False     # 闪光、异色、星彩不影响工种评分
    busy: str = ""            # 在战斗、坐骑、解谜编队里，或正在展示
    satiety: int | None = None


@dataclass(frozen=True)
class Building:
    id: str
    kind: object              # data.BuildingKind
    recipe: object = None     # data.Recipe；没说做什么就是 None
    seconds: float | None = None    # 做一件原来要几秒；没说做什么、这里又有几种用时的，是 None
    frozen: bool = False      # 这座现在不能换人（比如队列正在做东西）
    min_score: int = 0        # 岗位至少要几分


@dataclass(frozen=True)
class Post:
    id: str
    building: Building
    role: str
    labors: tuple
    sizes: tuple
    seat: bool                # 占不占家园中枢的名额；牧场放养不占


@dataclass(frozen=True)
class Home:
    data: object              # data.HomeData
    level: int
    workers: int              # 家园中枢最多放几只
    buildings: tuple
    posts: tuple
    pets: dict
    now: dict                 # 岗位编号 → 奇波编号，只记有人的
    bonuses: tuple            # 已经生效的心得和野外设施
    unread: tuple = ()        # 没读到工种评分的，不参与分配
    notes: tuple = ()


def score_of(post, pet):
    """这只奇波在这个岗位上用几分算：岗位收的工种里最高的那个。不会就是 0。"""
    return max((pet.labors.get(k, 0) for k in post.labors), default=0)


def _whole(value, low, high):
    return type(value) is int and low <= value <= high


class _Reader:
    def __init__(self, data):
        self.data, self.problems = data, []

    def say(self, text):
        self.problems.append(text)

    def rows(self, raw, key, what):
        value = raw.get(key) or []
        if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
            self.say(f"{what}要写成一个列表，每一项写清楚一{'座' if what == '建筑' else '只'}。")
            return []
        return value

    def find(self, word, table, where, what):
        """按编号或名字找资料里的一行。table：编号 → 名字。"""
        if word is None or word == "":
            self.say(f"{where}：没写是什么{what}。")
            return None
        if type(word) is int and word in table:
            return word
        same = [key for key, name in table.items() if name == word]
        if len(same) == 1:
            return same[0]
        if same:
            self.say(f"{where}：叫「{word}」的{what}有 {len(same)} 个，请写编号：{'、'.join(map(str, same))}。")
            return None
        close = get_close_matches(str(word), list(map(str, table.values())), 1, .5)
        self.say(f"{where}：不认识{what}「{word}」" + (f"，是不是「{close[0]}」？" if close else "。"))
        return None

    def pet(self, raw, number):
        data = self.data
        where = f"第 {number} 只奇波"
        kind = None
        if raw.get("species") is not None:
            kind = data.species.get(self.find(raw["species"], {k: v.name for k, v in data.species.items()}, where, "奇波"))
        uid = str(raw.get("id") or f"第{number}只")
        name = str(raw.get("name") or (kind.name if kind else uid))
        where = f"奇波「{name}」"
        size = raw.get("size")
        if size is not None:
            size = self.find(size, data.sizes, where, "体型")
        elif kind:
            size = kind.size
        elif raw.get("species") is None:
            self.say(f"{where}：没写体型，也没写是什么奇波，看不出哪些岗位收它。")
        labors = {}
        given = raw.get("labors") or {}
        if not isinstance(given, dict):
            self.say(f"{where}：工种评分要写成「工种：分数」。")
            given = {}
        for word, score in given.items():
            labor = self.find(int(word) if str(word).isdigit() else word, data.labors, where, "工种")
            if labor is not None and not _whole(score, 1, 100):
                self.say(f"{where}：{data.labors[labor]}评分写的是 {score!r}，应该是 1 到 100 的整数。")
            elif labor is not None:
                labors[labor] = score
        satiety = raw.get("satiety")
        if satiety is not None and not _whole(satiety, 0, 100):
            self.say(f"{where}：饱腹值写的是 {satiety!r}，应该是 0 到 100 的整数。")
        talents = self.bonuses(raw.get("talents") or [], "天赋", where)
        return Pet(uid, name, kind.id if kind else None, size, labors, talents, bool(raw.get("keep")), bool(raw.get("locked")),
                   bool(raw.get("special")), str(raw.get("busy") or ""), satiety)

    def bonuses(self, words, source, where):
        rows = [b for b in self.data.bonuses if b.source == source]
        if words == "全部":
            return tuple(rows)
        if not isinstance(words, (list, tuple)):
            self.say(f"{where}：{source}要写成一个列表，或者写「全部」。")
            return ()
        names = {b.id: b.name for b in rows}
        chosen = {self.find(word, names, where, source) for word in words}
        return tuple(b for b in rows if b.id in chosen)

    def building(self, raw, number, seen):
        data = self.data
        key = self.find(raw.get("name"), {k: v.name for k, v in data.buildings.items()}, f"第 {number} 座建筑", "建筑")
        if key is None:
            return None
        kind = data.buildings[key]
        seen[kind.id] += 1
        uid = str(raw.get("id") or kind.name + (f"#{seen[kind.id]}" if seen[kind.id] > 1 else ""))
        recipe = raw.get("recipe")
        if recipe is not None:
            known = {k: data.recipes[k].name for k in kind.recipes if k in data.recipes}
            if recipe not in known and recipe not in known.values():
                self.say(f"「{uid}」做不了「{recipe}」。")
                recipe = None
            else:
                recipe = data.recipes.get(self.find(recipe, known, f"「{uid}」", "配方"))
        times = {recipe.seconds} if recipe else {data.recipes[k].seconds for k in kind.recipes if k in data.recipes}
        low = raw.get("min_score", 0)
        if not _whole(low, 0, 100):
            self.say(f"「{uid}」：最低评分写的是 {low!r}，应该是 0 到 100 的整数。")
            low = 0
        return Building(uid, kind, recipe, times.pop() if len(times) == 1 else None, bool(raw.get("frozen")), low)

    def posts(self, building, raw, slots):
        """这座建筑的岗位，和现在谁在岗。"""
        kinds, posts, now = building.kind.posts, [], {}
        given = raw.get("pets")
        if not isinstance(given, dict):
            given = {kinds[0].role: given} if given else {}
        for role in given:
            if role not in {k.role for k in kinds}:
                self.say(f"「{building.id}」没有「{role}」这个岗位，只有：{'、'.join(k.role for k in kinds)}。")
        for kind in kinds:
            staff = given.get(kind.role)
            staff = list(staff) if isinstance(staff, (list, tuple)) else [staff] if staff else []
            count = slots if kind.many else 1
            if len(staff) > count:
                self.say(f"「{building.id}」的{kind.role}写了 {len(staff)} 只，可是只有 {count} 个位置。")
            for i in range(count):
                uid = building.id if len(kinds) == 1 else f"{building.id}/{kind.role}" + (str(i + 1) if kind.many else "")
                posts.append(Post(uid, building, kind.role, kind.labors, kind.sizes, not kind.many))
                if i < len(staff):
                    now[uid] = str(staff[i])
        return posts, now

    def layout(self, posts, now, pets, workers):
        """现在的派法要守规矩，否则多半是读错了，比较起来没有意义。"""
        by_id = {p.id: p for p in posts}
        where = {}
        for post_id, uid in now.items():
            post, pet = by_id[post_id], pets.get(uid)
            if pet is None:
                self.say(f"「{post_id}」里写着奇波「{uid}」，可是奇波清单里没有这只。")
                continue
            if uid in where:
                self.say(f"奇波「{pet.name}」（{uid}）同时在「{where[uid]}」和「{post_id}」，一只只能在一个地方。")
            where[uid] = post_id
            if pet.size is not None and pet.size not in post.sizes:
                self.say(f"奇波「{pet.name}」在「{post_id}」里，可是那里不收{self.data.sizes[pet.size]}体型。")
            if post.labors and not pet.labors:
                self.say(f"奇波「{pet.name}」在「{post_id}」里，可是没有读到评分，没法和别的比。")
            elif post.labors and not score_of(post, pet):
                names = "、".join(self.data.labors[k] for k in post.labors if k in self.data.labors)
                self.say(f"奇波「{pet.name}」在「{post_id}」里，可是它不会{names}。")
        count = sum(by_id[key].seat for key in now)
        if count > workers:
            self.say(f"现在派了 {count} 只，可是这一级家园中枢最多 {workers} 只，请检查等级或名额。")


def read_home(raw, data):
    """raw 的写法见 docs/spec/home.md。有问题就抛 BadHome，problems 里一条一句。"""
    if not isinstance(raw, dict):
        raise BadHome(["家园现状要写成一个字典：家园几级、有哪些建筑、有哪些奇波。"])
    reader = _Reader(data)
    level = raw.get("level")
    if not _whole(level, 1, len(data.levels)):
        reader.say(f"家园等级写的是 {level!r}，应该是 1 到 {len(data.levels)} 的整数。")
        level = 1
    workers, slots = data.levels[level - 1]
    if "workers" in raw:
        workers = raw["workers"]
        if not _whole(workers, 0, 999):
            reader.say(f"家园中枢名额写的是 {workers!r}，应该是 0 或更大的整数。")
            workers = 0

    pets = {}
    for i, row in enumerate(reader.rows(raw, "pets", "奇波"), 1):
        pet = reader.pet(row, i)
        if pet.id in pets:
            reader.say(f"奇波编号「{pet.id}」写了两次，每只要有自己的编号。")
        pets[pet.id] = pet

    buildings, posts, now, seen = [], [], {}, Counter()
    for i, row in enumerate(reader.rows(raw, "buildings", "建筑"), 1):
        building = reader.building(row, i, seen)
        if building is None:
            continue
        if any(b.id == building.id for b in buildings):
            reader.say(f"建筑编号「{building.id}」写了两次，每座要有自己的编号。")
        room = row.get("slots", slots)
        if not _whole(room, 0, 999):
            reader.say(f"「{building.id}」：位置数写的是 {room!r}，应该是 0 或更大的整数。")
            room = 0
        more, staff = reader.posts(building, row, room)
        buildings.append(building)
        posts += more
        now.update(staff)
    reader.layout(posts, now, pets, workers)

    bonuses = reader.bonuses(raw.get("techs") or [], "心得", "心得") + reader.bonuses(raw.get("wild") or [], "野外", "野外设施")
    if reader.problems:
        raise BadHome(reader.problems)
    notes = []
    for key, count in seen.items():
        kind = data.buildings[key]
        most = sum(n for unlock, n in kind.limit if unlock <= level)
        if kind.limit and count > most:
            notes.append(f"写了 {count} 座「{kind.name}」，资料里家园 {level} 级最多 {most} 座；先按你写的算。")
    for pet in pets.values():
        usual = data.species[pet.species].labors if pet.species else pet.labors
        odd = [data.labors[k] for k in pet.labors if k not in usual]
        if odd:
            names = "、".join(data.labors[k] for k in usual if k in data.labors)
            notes.append(f"「{pet.name}」写着会{'、'.join(odd)}，资料里这种奇波会的是{names}，可能读错了；先按你写的算。")
    return Home(data, level, workers, tuple(buildings), tuple(posts), pets, now, bonuses,
                tuple(p for p in pets.values() if not p.labors), tuple(notes))
