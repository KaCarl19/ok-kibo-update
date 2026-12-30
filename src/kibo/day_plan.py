"""每天刷新的三样（跑图、宝箱、蛋）：还剩什么、这一趟做什么、大按钮写什么。只算数，不碰界面、不碰游戏，界面和任务都用。约定见 docs/spec/daily.md。

不存「做到哪」：每次开始前照三份账现算，换号、过 4 点、软件崩了都不用对账。开始以后才认出换了号的，任务会停下请他再点一次。图一律用代号（xysg、fls），只有「做哪张图」存那个选项的名字。"""
from dataclasses import dataclass

from src.kibo.run_index import BOTH, CODES, Flown
from src.kibo.servers import SHUT

ALL = RUN, CHEST, EGG = "run", "chest", "egg"            # 先后是定死的：跑图才认得出哪里有蛋
BOTH_MAPS = "xysg", "fls"


@dataclass(frozen=True)
class Left:
    run: tuple = ()              # ((图, 从第几段), …)，还没飞齐的，停着的排前面
    chest: tuple = ()            # 还有没看的图
    egg: tuple = ()              # 知道有蛋的图
    began: tuple = ()            # 今天动过的是哪几样


@dataclass(frozen=True)
class Day:
    """这一趟要做什么。任务照它，界面停下以后也照它再来。"""
    map: str                     # 开始时「做哪张图」
    want: tuple                  # 勾着哪几样，做不了的不在里面
    runs: tuple = ()             # 跑哪几张，按先后
    seg: int = 1                 # 第一张从第几段起，后面的从头
    chest: tuple = ()            # 捡哪几张图上的，和跑哪张没关系
    egg: tuple = ()


def maps_of(name):
    return BOTH_MAPS if name == BOTH else (CODES[name],)


def left_of(flown, chests, eggs, name):
    """flown 是 {图: run_index.Flown}，chests 是 {图: chest_book.Tally}，eggs 是 {图: (知道还有几处, 这一轮捡到几个)}。没有的图当没动过。"""
    maps = maps_of(name)
    flights = {region: flown.get(region, Flown()) for region in maps}
    began = (any(one.done or one.seg > 1 for one in flights.values()), any(chests[region].looked for region in maps if region in chests),
             any(eggs[region][1] for region in maps if region in eggs))
    return Left(tuple(sorted(((region, one.seg) for region, one in flights.items() if not one.done), key=lambda row: -row[1])),
                tuple(region for region in maps if region in chests and chests[region].left),
                tuple(region for region in maps if region in eggs and eggs[region][0]),
                tuple(kind for kind, yes in zip(ALL, began) if yes))


def plan(left, name, want, here, kinds=ALL):
    """这一趟做什么，一样都不剩是 None。here 是人在哪张图，kinds 是现在做得了的几样。"""
    want = tuple(kind for kind in ALL if kind in want and kind in kinds)
    runs = sorted(left.run, key=lambda row: (-row[1], row[0] != here)) if RUN in want else []
    ends = runs[-1][0] if runs else here                 # 跑完图人在哪，先捡那张的
    order = lambda maps: tuple(sorted(maps, key=lambda region: region != ends))
    chest = order(left.chest) if CHEST in want else ()
    egg = order(maps_of(name) if runs else left.egg) if EGG in want else ()          # 还要跑图的，现在不知道有蛋也带上
    if not (runs or chest or egg):
        return None
    return Day(name, want, tuple(region for region, _ in runs), runs[0][1] if runs else 1, chest, egg)


def barred(kind, *, ground, lang, ready, may):
    """这一样现在为什么做不了，空串是能做："ready" 没开通、"abroad" 这个外服还没做好、"ground" 没有地形资料。在后台跑、用自己的桌面都一样。
    lang 是 game_version.server()，没碰到过外服是 None，照国服来；may 就是 servers.gate。要先试一个的不灰：按下去再问。"""
    if kind == RUN:
        return ""
    return next((why for why, no in (("ready", kind == CHEST and not ready), ("abroad", lang and may(lang, kind) == SHUT), ("ground", not ground)) if no), "")


def asks(day, given):
    """开始以前还要问哪几样，按先后。given 是已经点过头的几样。"""
    return tuple(kind for kind, maps in ((CHEST, day.chest), (EGG, day.egg)) if maps and kind not in given)


def big(left, want):
    """大按钮："go" 一起做完、"on" 接着做剩下的、"done" 都做完了，按不动。"""
    if not any(getattr(left, kind) for kind in want):
        return "done"
    return "on" if any(kind in left.began for kind in want) else "go"
