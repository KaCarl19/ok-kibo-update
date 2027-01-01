"""这一轮哪些蛋巢有蛋：跑图时顺带认出来，不用专门去看，也不动手。

画面上的蛋图标写着离人多少米，人在哪、多高也知道（nest_gauge 写进跑图记录的那几行），只和一个巢对得上，那个巢就有蛋；
靠近飞过、图标一次都没对上，就是没有。2026-12-22 新芽两趟各认出 20 个随机蛋巢，正好是游戏每轮刷的个数，两趟认的是同一批。"""
import json
import logging
import math
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

from apmap.bsm.fsutil import replace
from src.kibo import boss_territory, game_data, no_go, side_way
from src.kibo.json_file import replace_json
from src.kibo.records import BEIJING
from src.kibo.swept import started

ROOT = Path(__file__).resolve().parents[2]
FILE, TERRITORY = ROOT / "user_data" / "eggs.json", ROOT / "user_data" / "boss_territory.json"
SHIPPED = ROOT / "assets" / "nests.json"          # 随包的：软件去不了哪几个巢、为什么（tools/build_nest_shut.py）
HAS, NONE, TAKEN, UNKNOWN, DUE = "有", "没有", "捡了", "不知道", "该有了"          # DUE 只有固定蛋点有：上回空了到现在已经够 70 小时
FIT_M = 6.                   # 图标上的米数和算出来的差不到这么多，才算对得上
SURE = 3                     # 只对得上这一个巢的读数，至少几个才说有蛋。真有蛋的 12-22 最少 10 个，没蛋的都是 0 个
NEAR_M, LOOKS = 60., 8       # 离得这么近看过至少这么多拍，还没对上，才说没有
AGAIN = timedelta(hours=70)  # 固定蛋点捡过以后多久再有。跑图记录对得上：捡走 36 小时后还没有，73 小时后又有了
ROUND, SINCE = timedelta(days=3), datetime(2026, 12, 22, 4, tzinfo=BEIJING)          # 随机蛋巢每 3 天凌晨 4 点换一批，其中一回是这一天
logger = logging.getLogger(__name__)
_book = RLock()


@dataclass(frozen=True)
class Nest:
    id: int
    name: str
    x: float                 # 底图像素
    y: float
    height: float            # 蛋点的高度，和贴地飞行用的是同一个零点
    state: str = UNKNOWN
    at: datetime | None = None
    shut: str = ""           # 软件为什么去不了，去得了是空串
    side: object = None      # 从上面下不去、从旁边哪一面进得去（side_way.Side）

    @property
    def fixed(self):
        return "固定" in self.name


def now():
    return datetime.now(BEIJING)


def round_of(when):
    """随机蛋巢每 3 天凌晨 4 点换一批，两张图同一天。返回这一批从什么时候开始。
    旧约定是每周三：当成了星期三 4 点。12-30 照 37 趟记录对过：12-23 星期三过了 4 点没换，换在 12-25，再换在 12-28 前后。"""
    return SINCE + (when - SINCE) // ROUND * ROUND


def next_at(nest, when=None):
    """这个巢下一回几时有蛋、换蛋。固定蛋点还有蛋、没看过的说不出来，是 None。"""
    if nest.fixed:
        return nest.at + AGAIN if nest.at is not None and nest.state in (TAKEN, NONE) else None
    return round_of(when or now()) + ROUND


def next_day(when=None):
    """下一批几时来，写给人看的。最多隔三天，写哪一天比写「3 天后」清楚。"""
    at = round_of(when or now()) + ROUND
    return f"{at.month} 月 {at.day} 日凌晨 4 点"


def turns(when=None):
    """过一会儿就会变的那一部分：现在是哪一批，有几处过了 70 小时。界面攒着的，这个变了就要重新问。只看记着的，不读地形。"""
    when = when or now()
    return round_of(when), bisect_right(_ends(_stamp()), when)


def _stamp():
    try:
        return FILE, FILE.stat().st_mtime_ns
    except OSError:
        return FILE, None


@lru_cache(maxsize=1)
def _ends(_which):
    return sorted(datetime.fromisoformat(at) + AGAIN for rows in _load().values() for state, at in rows.values() if state in (TAKEN, NONE))


def _map(region):
    """(这张图的数据包, 它的蛋点)，本机没有就是 None。界面线程也会来问，所以不读碰撞体。"""
    data = game_data.light(region)
    for _, folder, manifest in game_data.packages() if data is not None else ():
        if str(manifest["version"]) == data.version:
            try:
                return data, json.loads((folder / "nests.json").read_text(encoding="utf-8"))[region]
            except (OSError, ValueError, KeyError):
                return None
    return None


@lru_cache(maxsize=1)
def _shipped():
    try:
        return json.loads(SHIPPED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("去不了的蛋巢那张表读不出来，当都去得了", exc_info=True)
        return {}


def circles():
    """首领圈那份文件几时改的：圈学大了，去不了的会变多。攒着账的要一起看它。"""
    try:
        return TERRITORY.stat().st_mtime_ns
    except OSError:
        return 0


def _shut(region, data, nests):
    """这张图上软件去不了的巢：{编号: 为什么}，和 egg_pick.closed 判的一样，可是不用读碰撞体，界面能问。随包的表只写地形挡着的；
    禁飞区现算（他可以有自己的一份）；首领圈会越学越大，表里记着多远，照这台电脑学到的现比。地形换了版、表还没跟着重做的，当都去得了，到时候任务自己还会看一遍。"""
    table = _shipped()
    if table.get("data") != data.version or region not in table:
        return {}
    learned = boss_territory.load(TERRITORY)
    near = {int(nest): "在首领的领地里" for nest, bosses in table[region]["bosses"].items()
            if any(metres <= boss_territory.radius(learned, region, (x, y)) for x, y, metres in bosses)}
    zones, sides, banned = no_go.zones(region, data.scale, True, True), side_way.sides(region, data.version), {}
    for row in nests:
        nest, at = row["id"], data.pixel(row["x"], row["z"])
        way = sides[nest].path(SimpleNamespace(x=at[0], y=at[1]), data.scale) if nest in sides else ()          # 从旁边进的，飞进去的那条线也不许碰着
        if any(zone.contains(one) for zone in zones for one in (at, *way)):
            banned[nest] = "在禁飞区里"
        if any(math.dist(one, (x, y)) * data.scale <= boss_territory.radius(learned, region, (x, y)) for x, y, _ in table[region]["bosses"].get(str(nest), ()) for one in way):
            near[nest] = "在首领的领地里"
    return {int(nest): why for nest, why in table[region]["shut"].items() if int(nest) not in sides} | near | banned          # 几样都占的，说哪一样和 closed 一样


def _load(*, writing=False):
    """writing：读出来要接着记的。一时读不到的照样抛 OSError，不能拿一份空账盖掉旧的；坏了的改名留着，从头记。"""
    try:
        with _book:
            kept = json.loads(FILE.read_text(encoding="utf-8"))
        for _state, when in (row for rows in kept.values() for row in rows.values()):
            datetime.fromisoformat(when)
        return kept
    except FileNotFoundError:
        return {}
    except OSError:
        if writing:
            raise
        return {}
    except (ValueError, TypeError, AttributeError):        # 蓝屏、断电以后常是一份全是零的
        if writing:
            aside = FILE.with_name(f"{FILE.stem}.bad_{now():%Y%m%d_%H%M%S}.json")
            logger.warning("哪些蛋巢有蛋的记录坏了，改名留着，从头记：%s", aside.name)
            replace(FILE, aside)
        return {}


def _keep(region, news):
    """记下 {巢: (有没有, 什么时候看的)}。比手上旧的不收。固定蛋点空着、又看了一眼还是空的，照第一回算：70 小时从那时候数起。"""
    found = _map(region) if any(state == NONE for state, _ in news.values()) else None
    fixed = {n["id"] for n in found[1] if "固定" in n["name"]} if found else ()
    with _book:                              # 补算和正在捡的要从同一份最新的账上接着记
        kept = _load(writing=True)
        mine = kept.setdefault(region, {})
        for nest, (state, when) in news.items():
            old = mine.get(str(nest))
            if old and state == NONE and old[0] in (TAKEN, NONE) and nest in fixed and when - datetime.fromisoformat(old[1]) < AGAIN:
                continue
            if old is None or old[1] < when.isoformat():
                mine[str(nest)] = [state, when.isoformat()]
        FILE.parent.mkdir(parents=True, exist_ok=True)
        replace_json(FILE, kept, indent=1)


def update(run):
    """看完一趟跑图的记录，把认出来的记下来。返回 {图: (几个有蛋, 几个没有)}；没有记录、没有本机资料就是空的。"""
    run, begun = Path(run), started(Path(run).name)
    looks, region, done = defaultdict(list), None, set()
    try:
        # 挂一夜的记录很长，只留后面要用的几项。读完以前不记账，末尾还没写完的半行不算。
        with (run / "log.jsonl").open("rb") as lines:
            for line in lines:
                if not line.endswith(b"\n"):
                    break
                if b'"nest_at"' not in line and b'"exact_z"' not in line and b'"egg_done"' not in line:
                    continue
                row = json.loads(line)
                if "egg_done" in row:
                    done.add(row["egg_done"])             # 这趟自己去捡过的，捡的时候就记下了
                if "nest_at" in row:
                    looks[region].append((row["t"], *row["nest_at"], row["nest_guess"][0], row["nest"].get("eggs", ())))
                elif row.get("located_fix") and None not in (row.get("x"), row.get("y"), row.get("exact_z")):
                    region = row["region"]
                    looks[region].append((row["t"], row["x"], row["y"], row["exact_z"], None))
    except (OSError, ValueError):
        return {}
    told = {}
    for region, seen in looks.items():
        if region is None or begun is None or (known := _map(region)) is None:
            continue
        data, nests = known
        cut = (round_of(begun + timedelta(seconds=max(look[0] for look in seen))) - begun).total_seconds()        # 跑着的时候换了一批：会换的那些只看换了以后的
        news, fixed = _judge(data, nests, seen, begun), {one["id"] for one in nests if "固定" in one["name"]}
        if cut > 0:
            late = _judge(data, nests, [look for look in seen if look[0] >= cut], begun)
            news = {nest: said for nest, said in news.items() if nest in fixed} | {nest: said for nest, said in late.items() if nest not in fixed}
        news = {nest: said for nest, said in news.items() if nest not in done}
        _keep(region, news)
        told[region] = tuple(sum(state == want for state, _ in news.values()) for want in (HAS, NONE))
    return told


def _judge(data, nests, seen, begun):
    only, any_fit, near, last = defaultdict(int), defaultdict(int), defaultdict(int), {}
    for t, x, y, z, read in seen:
        wx, wz = data.world(x, y)
        far = {n["id"]: math.dist((wx, z, wz), (n["x"], n["y"], n["z"])) for n in nests}
        if read is None:
            for nest, gap in far.items():
                if gap < NEAR_M:
                    near[nest] += 1
                    last[nest] = t
        for metres in read or ():
            fits = [nest for nest, gap in far.items() if abs(gap - metres - .5) < FIT_M]        # 图标上的米数是去尾的
            for nest in fits:
                any_fit[nest] += 1
            if len(fits) == 1:
                only[fits[0]] += 1
                last[fits[0]] = t
    news = {}
    for nest, t in last.items():
        state = HAS if only[nest] >= SURE else NONE if near[nest] >= LOOKS and not only[nest] and any_fit[nest] <= near[nest] / 2 else None
        if state:
            news[nest] = state, begun + timedelta(seconds=t)
    return news


def glimpsed(region, nest, looks):
    """飞过来的路上看见过这个巢的图标没有。looks 是 [(时刻, x, y, 推算的高度, [图标上的米数])]。"""
    known = _map(region)
    return known is not None and _judge(*known, looks, now()).get(nest, (NONE,))[0] == HAS


def picked(region, nest, when=None):
    _keep(region, {nest: (TAKEN, when or now())})


def gone(region, nest, when=None):
    """走到跟前看过，那里没有蛋。"""
    _keep(region, {nest: (NONE, when or now())})


def known(region, when=None):
    """这张图每个蛋巢现在有没有蛋。上一批看到的不算数。"""
    found, when = _map(region), when or now()
    if found is None:
        return []
    data, nests = found
    kept, out, shut, sides = _load().get(region, {}), [], _shut(region, data, nests), side_way.sides(region, data.version)
    for n in nests:
        nest = Nest(n["id"], n["name"], *data.pixel(n["x"], n["z"]), n["y"])
        state, at = kept.get(str(nest.id), (UNKNOWN, None))
        at = at and datetime.fromisoformat(at)
        if at and nest.fixed and state != HAS and when - at >= AGAIN:
            state, at = DUE, at + AGAIN
        elif at and not nest.fixed and at < round_of(when):
            state, at = UNKNOWN, None
        out.append(Nest(nest.id, nest.name, nest.x, nest.y, nest.height, state, at, shut.get(nest.id, ""), sides.get(nest.id)))
    return out


def there(region, when=None):
    """知道有蛋、还没捡的，软件去不了的也在里面（shut 写着为什么）：大地图上都画，去不了的他可以自己去捡。
    固定蛋点空了满 70 小时的也算：不用先飞过去看见，直接去捡。"""
    return [nest for nest in seen(region, when) if nest.state in (HAS, DUE)]


def seen(region, when=None):
    """同 known。这张图一趟都没记过的是空的，不用为它去读地形：新电脑第一次打开，画地图时就会来问，窗口要陪着等数据包展开。"""
    return known(region, when) if _load().get(region) else []


def todo(region, when=None):
    """知道有蛋、还没捡、软件也去得了的。去不了的不算还剩：算进去的话，捡完了还一直叫人「接着做」，一开始就结束（玩家 2026-12-26）。"""
    return [nest for nest in there(region, when) if not nest.shut]
