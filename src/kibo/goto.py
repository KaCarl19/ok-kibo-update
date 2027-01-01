"""去一个地方：听懂要去哪，挑个停得住的地方，写成单子。飞由自动跑图任务做（src/tasks/goto_hands.py）。约定见 docs/spec/goto.md。

只算数、读点位和单子，不看画面，不发键鼠。位置一律是底图像素；说给人听的坐标是游戏里的米，和「看状态」报的一样。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, replace
from difflib import get_close_matches
from functools import lru_cache
from pathlib import Path

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import boss_territory, caves, no_go, susu
from src.kibo.boundary import inside
from src.kibo.egg_tour import SPEED, TRANSFER_S
from src.kibo.json_file import replace_json
from src.kibo.place_text import MAPS

USER = Path(__file__).resolve().parents[2] / "user_data"
ORDER, TERRITORY = USER / "goto_order.json", USER / "boss_territory.json"
REGIONS = {"xysg": "新芽山谷", "fls": "弗利斯城邦"}       # 飞得了的两张
SPARE_M = 15.                           # 离首领的领地再多留这么远：停着的时候坐骑会飘
STEP_M, FAR_M = 10., 400.               # 停不住的话，一圈一圈往外找，最远找到这里
OWN_M = 30.                             # 和首领同名、离它这么近的刷新点，就是首领自己
CAN = "可以写传送点、首领、奇波、地名、群落编号，或者「新芽山谷 120, -340」这样的坐标。"
_TAIL = re.compile(r"(?:的|这个|那个)?(?:传送点|刷新点|领地|附近|旁边|边上|上空|那里|那边|那儿|坐标|群落(?!\d))$")
_XY = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,，、;； ]+\s*(?:[yzYZ]\s*[=:：]\s*)?(-?\d+(?:\.\d+)?)")


@dataclass(frozen=True)
class Goal:
    """要去的一处。停的地方和说的地方不一样时，note 写为什么、差多远，aim 是说的那个地方。"""
    region: str
    x: float
    y: float
    name: str
    note: str = ""
    aim: tuple = ()


def _areas():
    from apmap.bsm import regions
    try:
        return regions.decode_regions(regions.REGION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sites():
    """群落编号 → (图, x, y)。要有本机资料，没有就认不出编号。"""
    from src.kibo.channel import knowledge
    from src.kibo.channel.state import CENTRES
    db = knowledge.base()
    if db is None:
        return {}
    found = {}
    for row in db.rows("SELECT code, scene, x, z FROM site"):
        region = knowledge.MAPS[row["scene"]][0] if row["scene"] in knowledge.MAPS else ""
        if region in CENTRES:
            found[row["code"]] = region, *pixel(region, row["x"], row["z"])
    return found


def pixel(region, east, north):
    """游戏里的坐标（米）→ 底图像素。和 channel/state.py 的 Atlas.world 正好相反。"""
    from src.kibo.channel.state import CENTRES, MAP_PX
    (cx, cz), scale = CENTRES[region], METERS_PER_PIXEL[region]
    return MAP_PX / 2 + (east - cx) / scale, MAP_PX / 2 - (north - cz) / scale


PORTAL, KIBO, BOSS, SITE, AREA, OTHER = range(6)         # 一个名字对得上几样时，先认前面的


@lru_cache(maxsize=1)
def places():
    """叫什么 → [(是哪一样, 说的时候怎么叫, 图, x, y), …]。"""
    points = [p for p in susu.load().points if p.region in REGIONS and p.sub != "sceneBorderTransfer"]
    bosses, found = {p.name: p for p in points if p.category == "boss"}, {}

    def put(name, *row):
        found.setdefault(name, []).append(row)
    for p in points:
        if p.category == "transfer":
            if p.name not in MAPS.values():             # 和图同名的，是通往那张图的出口，会把人送走
                name = p.name.split("·")[0]
                put(name, PORTAL, f"{name}传送点", p.region, p.x, p.y)
        elif p.category == "kiboHabitat":
            boss = bosses.get(p.name)                   # 首领在群落表里也登记了一份，不算普通的
            if boss is None or boss.region != p.region or math.dist((p.x, p.y), (boss.x, boss.y)) * METERS_PER_PIXEL[p.region] > OWN_M:
                put(p.name, KIBO, f"{p.name}的刷新点", p.region, p.x, p.y)
        else:
            put(p.name, *((BOSS, f"首领{p.name}") if p.category == "boss" else (OTHER, p.name)), p.region, p.x, p.y)
    for code, at in _sites().items():
        put(code, SITE, code, *at)
    portals = [row for rows in found.values() for row in rows if row[0] == PORTAL]
    for region, rows in _areas().items():
        for name, ring in rows if region in REGIONS else ():
            put(name, AREA, name, region, *_middle(ring, [row[3:] for row in portals if row[2] == region]))
    return found


def _middle(ring, portals):
    """这一片里的传送点；没有就是正中间。"""
    import cv2
    import numpy as np
    shape = np.asarray(ring, np.float32)
    x, y = (float(value) for value in shape.reshape(-1, 2).mean(axis=0))
    held = [at for at in portals if cv2.pointPolygonTest(shape, (float(at[0]), float(at[1])), False) >= 0]
    return min(held, key=lambda at: math.dist(at, (x, y)), default=(x, y))


def _map_in(text):
    """话里说的是哪张图：(代号, 去掉图名剩下的)。没说是 ("", 原话)。"""
    for region, name in REGIONS.items():
        for word in (name, name[:2] if region == "xysg" else name[:3]):
            if word in text:
                return region, re.sub(r"^(?:的|里的|里|上的|上)|[，,、\s]+$", "", text.replace(word, "", 1).strip(" ，,、·")).strip(" ，,、·")
    return "", text


def find(text, here=None):
    """听懂要去哪。here 是人在哪：(图, x, y)，不知道是 None；同名的去这张图上最近的。听不懂抛 ValueError，写着能怎么说。"""
    text = str(text or "").strip(" 「」『』“”\"'。")
    region, rest = _map_in(text)
    if "夏露露" in text:
        raise ValueError("「夏露露村」还去不了，软件只会飞新芽山谷和弗利斯城邦。")
    if xy := _XY.search(bare := re.sub(r"[xX]\s*[=:：]\s*", "", rest)):
        if more := re.sub(r"[^\w]|_|飞?[去到]|坐标|位置|这[里个]|那[里个]|附近|的", "", bare.replace(xy[0], "", 1)):        # 前面写着别的地名的，不能当成现在这张图
            raise ValueError(f"「{more[:20]}」不是图名，不知道是哪张图的坐标。{CAN}")
        return _at(region or (here[0] if here and here[0] in REGIONS else ""), *map(float, xy.groups()))
    names, short = places(), _plain(rest)
    for said, only in (text, ""), (rest, region):                           # 有的地名里就带着图名，所以先照原话找
        if rows := _named(said, only):
            return _nearest(rows, here)
    if region and not rest:
        return _nearest([row for rows in names.values() for row in rows if row[0] == PORTAL and row[2] == region], here)
    whole = [name for name, rows in names.items() if len(short) > 1 and short in name and any(row[0] < OTHER for row in rows)]
    boss = "首领" * ("首领" in rest)
    if len(whole) == 1 and (rows := _named(boss + whole[0], region)):        # 只说了名字里的一段，又只有一个对得上
        return _nearest(rows, here)
    if region and (others := _named(rest, "")):
        raise ValueError(f"{REGIONS[region]}没有「{boss}{short}」，{REGIONS[others[0][2]]}有。")
    if boss and _named(short, ""):
        raise ValueError(f"没有叫「{short}」的首领，普通的有。要去就只写「{short}」。")
    if not short:
        raise ValueError(f"没说要去哪。{CAN}")
    close = whole[:3] or get_close_matches(short, names, 3, .5)
    raise ValueError(f"地图上没有「{rest[:20]}」。" + (f"名字相近的有：{'、'.join(close)}。" if close else "") + CAN)


def _plain(said):
    """「首领某某旁边」只留名字。"""
    while (cut := _TAIL.sub("", said).strip(" 「」")) != said:
        said = cut
    return re.sub(r"^(?:世界首领|地区首领|首领|奇波)", "", said).strip(" 「」")


def _named(said, region):
    """这个名字的几处，都是同一样东西。说了「首领」的只认首领。"""
    rows = [row for row in places().get(said) or places().get(_plain(said)) or () if region in ("", row[2])]
    if "首领" in said and said not in places():
        return [row for row in rows if row[0] == BOSS]
    return [row for row in rows if row[0] == min(row[0] for row in rows)]


def _nearest(rows, here):
    """先挑和人在同一张图上的，再挑最近的。不知道人在哪就用排在前面的那个。"""
    if not rows:
        raise ValueError(f"那张图上没有能去的地方。{CAN}")
    if here is not None:
        rows = sorted(rows, key=lambda row: (row[2] != here[0], math.dist(row[3:], here[1:]) if row[2] == here[0] else 0))
    _, say, region, x, y = rows[0]
    return Goal(region, float(x), float(y), say)


def _at(region, east, north):
    if not region:
        raise ValueError(f"坐标要说清是哪张图。{CAN}")
    x, y = pixel(region, east, north)
    if not (0 <= x < 8192 and 0 <= y < 8192):
        raise ValueError(f"「{REGIONS[region]} {east:.0f}, {north:.0f}」在地图外面。{CAN}")
    return Goal(region, x, y, f"{REGIONS[region]}坐标 {east:.0f}, {north:.0f}")


def _grounds(region):
    """这张图上每个首领的领地：[((x, y), 半径几米), …]。"""
    table = boss_territory.load(TERRITORY)
    return [((p.x, p.y), boss_territory.radius(table, region, (p.x, p.y))) for p in susu.load().points if p.category == "boss" and p.region == region]


def on_ground(region, x, y):
    """在不在哪个首领的领地里。"""
    return any(math.dist(at, (x, y)) * METERS_PER_PIXEL[region] <= far for at, far in _grounds(region))


def shut(region, allowed=None):
    """这张图上哪里停不得。返回一个问法：(x, y) → 为什么停不得，能停是空串。allowed(a, b) 是飞的那边自己的规矩，见 way()。
    它带着禁飞区的（flight_edge_check）照它那一批；没带、还没出发的照真实地形算：去一个地方总是贴着地形飞的。"""
    scale, bosses = METERS_PER_PIXEL[region], _grounds(region)
    if (zones := getattr(allowed, "areas", None)) is None:
        zones = no_go.zones(region, scale, True, True)

    def why(x, y):
        if any(math.dist(at, (x, y)) * scale <= far + SPARE_M for at, far in bosses):
            return "首领的领地里"
        if not inside(region, x, y, scale):
            return "地图边界外面"
        closed = no_go.walled_off(region, x, y) or any(zone.contains((x, y)) for zone in zones) or allowed and not allowed((x, y), (x, y))
        return "飞不进去的地方" if closed else ""
    return why


def den(goal):
    """要去的是不是飞得进去的山洞里面。不是墙围着的洞，头顶上面也有地方，只写得出平面坐标的当在外面。"""
    return caves.way_in(goal.region, *(goal.aim or (goal.x, goal.y)))


def stops(goal, allowed=None):
    """停得住的地方 [(x, y), …]，和为什么挪了地方（没挪是空串）。本来就行的只有它自己；不行的，是旁边最近的那一圈里能停的。
    飞得进去的洞里的，停在走廊上离它最近、离首领又不太近的那一点。"""
    if (cave := den(goal)) is not None:
        x, y, _ = cave.nodes[cave.nearest(goal.x, goal.y, rest=True)]
        far = math.dist((x, y), (goal.x, goal.y)) * METERS_PER_PIXEL[goal.region]
        return [(x, y)], f"停在{cave.name}里，离它 {far:.0f} 米" if far > 3. else ""
    closed = shut(goal.region, allowed)
    if not (why := closed(goal.x, goal.y)):
        return [(goal.x, goal.y)], ""
    scale = METERS_PER_PIXEL[goal.region]
    for ring in range(1, round(FAR_M / STEP_M) + 1):
        far = ring * STEP_M
        spots = [(goal.x + far / scale * math.cos(k * math.tau / 36), goal.y + far / scale * math.sin(k * math.tau / 36)) for k in range(36)]
        if good := [at for at in spots if not closed(*at)]:
            return good, f"停在它的领地外面，离它 {far:.0f} 米" if goal.name.startswith("首领") else f"停在它旁边 {far:.0f} 米的地方：它在{why}"
    raise ValueError(f"「{goal.name}」那一带都是飞不进去的地方，去不了。")


def settle(goal, here=None):
    """挑个停得住的地方：不在首领领地、禁飞区、空气墙里，也不出边界。本来就行的原样返回；不行就停在旁边最近的地方，写清差多远。
    这时还不知道会从哪边过去，先挑人现在的那一侧；真要飞的时候由 way() 重挑。"""
    spots, note = stops(goal)
    if not note:
        return goal
    back = here[1:] if here is not None and here[0] == goal.region else (goal.x, goal.y)
    x, y = min(spots, key=lambda at: math.dist(at, back))
    return replace(goal, x=x, y=y, note=note, aim=(goal.x, goal.y))


def way(goal, here, door, allowed=None):
    """要飞的时候再定：(停在哪, 先传送到哪里；None 是从 here 照直飞)。位置都是底图上的，不知道人在哪 here 是 None；
    door(停的点) 是飞的那边真会选的传送点，没有是 None；allowed(a, b) 是它自己的规矩：照直飞过去行不行。
    先挑一路不闯进首领领地的，里面再挑快的：停在首领旁边的，得停在过来的那一侧，不然直线会从它头顶穿过去。都要穿过的，再问 around()。"""
    goal = replace(goal, x=goal.aim[0], y=goal.aim[1], note="", aim=()) if goal.aim else goal
    (spots, note), scale, grounds, ways = stops(goal, allowed), METERS_PER_PIXEL[goal.region], _grounds(goal.region), []
    for spot in spots:
        starts = [(here, 0.), (door(spot), TRANSFER_S)]
        ways += [(bool(_crossed(grounds, scale, start, spot)), extra + math.dist(start, spot) * scale / SPEED, spot, start if extra else None)
                 for start, extra in starts if start is not None]
    *_, spot, first = min(ways, key=lambda row: row[:2], default=(spots[0], None))
    return (replace(goal, x=spot[0], y=spot[1], note=note, aim=(goal.x, goal.y)) if note else goal), first


def around(goal, here, door, allowed=None):
    """照直过去只能穿过首领的领地时，先拐到旁边哪一点：(拐弯的点, 先传送到哪里)。不用拐、拐不开是 None。参数和 way() 一样，goal 是它挑好的。"""
    scale, grounds, spot = METERS_PER_PIXEL[goal.region], _grounds(goal.region), (goal.x, goal.y)
    met = [_crossed(grounds, scale, start, spot) for start in (here, door(spot)) if start is not None]
    if not met or not all(met):
        return None
    closed, bends = shut(goal.region, allowed), []
    for at, far in {ground for some in met for ground in some}:
        wide = (far + SPARE_M) * 1.25 / scale               # 离得太近，拐过去的那一段还会蹭到边上
        turns = [(at[0] + wide * math.cos(k * math.tau / 16), at[1] + wide * math.sin(k * math.tau / 16)) for k in range(16)]
        bends += [bend for bend in turns if not closed(*bend) and (allowed is None or allowed(bend, spot))]
    for spare in (SPARE_M / 2, 0., -SPARE_M / 2):           # 坐骑转弯会甩出去一点，先多留几米；留不出来就贴着边，再不行擦着边，总比从正中间穿过去好
        found = []
        for bend in bends:
            if not _crossed(grounds, scale, bend, spot, spare):
                found += [(extra + (math.dist(start, bend) + math.dist(bend, spot)) * scale / SPEED, bend, start if extra else None)
                          for start, extra in ((here, 0.), (door(bend), TRANSFER_S))
                          if start is not None and not _crossed(grounds, scale, start, bend, spare) and (allowed is None or allowed(start, bend))]
        if found:
            return min(found, key=lambda row: row[0])[1:]
    return None


def _crossed(grounds, scale, a, b, spare=0.):
    """从 a 照直到 b，会穿过哪几个首领的领地；spare 是边上还要多留几米。出发时就站在领地里面的那个不算，总得先出来。"""
    return [(at, far) for at, far in grounds if _beside(a, b, at) * scale <= far + spare and far < math.dist(a, at) * scale]


def _beside(a, b, at):
    """从 a 照直到 b，离 at 最近的时候有多远。"""
    way = math.dist(a, b) ** 2
    t = max(0., min(1., ((at[0] - a[0]) * (b[0] - a[0]) + (at[1] - a[1]) * (b[1] - a[1])) / way)) if way else 0.
    return math.dist((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), at)


def called(goal):
    """说给人听的：唤雷遗迹传送点（新芽山谷）。名字里已经有图名的不说两遍。"""
    return goal.name if REGIONS[goal.region] in goal.name else f"{goal.name}（{REGIONS[goal.region]}）"


def ending(goal, why="", left=None, seen=0):
    """最后那一句。why 空的就是到了；left 是离它还有几米，不知道是 None；seen 是路上看到几只特殊的。
    开头两种写法和跑图总结一样，界面照它认出是到了还是出了事。"""
    rare = f"路上看到特殊奇波 {seen} 只，去「地图」看位置。" * bool(seen)
    if not why:
        return f"跑完了：到了{called(goal)}，{goal.note or '停在那里'}。{rare}"
    return f"没跑完（{why}）：没到{called(goal)}" + ("。" if left is None else f"，停在离它约 {left:.0f} 米的地方。") + rare


# ---- 单子 ----

def write_order(goal):
    ORDER.parent.mkdir(parents=True, exist_ok=True)
    replace_json(ORDER, asdict(goal), newline="\n")
    return goal


def read_order():
    """要去哪。没有、写坏了抛 ValueError。"""
    try:
        goal = Goal(**json.loads(ORDER.read_text(encoding="utf-8")))
        goal = replace(goal, aim=tuple(goal.aim))
        if (goal.region in REGIONS and all(type(v) in (int, float) and math.isfinite(v) for v in (goal.x, goal.y, *goal.aim)) and len(goal.aim) in (0, 2)
                and isinstance(goal.name, str)):
            return goal
    except FileNotFoundError:
        raise ValueError(f"还没说要去哪。{CAN}") from None
    except (OSError, ValueError, TypeError):
        pass
    raise ValueError("要去哪读不出来，请再说一遍。")
