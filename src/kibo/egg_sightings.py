"""这一轮哪些蛋巢有蛋：跑图时顺带认出来，不用专门去看，也不动手。

画面上的蛋图标写着离人多少米，人在哪、多高也知道（nest_gauge 写进跑图记录的那几行），只和一个巢对得上，那个巢就有蛋；
靠近飞过、图标一次都没对上，就是没有。2026-12-22 新芽两趟各认出 20 个随机蛋巢，正好是游戏每轮刷的个数，两趟认的是同一批。"""
import json
import logging
import math
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from src.kibo import boss_territory, game_data, game_version, no_go, side_way
from src.kibo.records import BEIJING
from src.kibo.swept import started

ROOT = Path(__file__).resolve().parents[2]
FILE, TERRITORY = ROOT / "user_data" / "eggs.json", ROOT / "user_data" / "boss_territory.json"
SHIPPED = ROOT / "assets" / "nests.json"          # 随包的：软件去不了哪几个巢、为什么（tools/build_nest_shut.py）
HAS, NONE, TAKEN, UNKNOWN = "有", "没有", "捡了", "不知道"
FIT_M = 6.                   # 图标上的米数和算出来的差不到这么多，才算对得上
SURE = 3                     # 只对得上这一个巢的读数，至少几个才说有蛋。真有蛋的 12-22 最少 10 个，没蛋的都是 0 个
NEAR_M, LOOKS = 60., 8       # 离得这么近看过至少这么多拍，还没对上，才说没有
AGAIN = timedelta(hours=70)  # 固定蛋点捡过以后多久再有（资料里推出来的，没有实机核对）
logger = logging.getLogger(__name__)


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


def week_of(when):
    """随机蛋巢每周三凌晨 4 点换一批（资料里推出来的）。返回这一轮从什么时候开始。"""
    day = (when - timedelta(hours=4)).date()
    return datetime(day.year, day.month, day.day, 4, tzinfo=BEIJING) - timedelta(days=(day.weekday() - 2) % 7)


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
    zones, sides, banned = no_go.zones(region, data.scale), side_way.sides(region, data.version), {}
    for row in nests:
        nest, at = row["id"], data.pixel(row["x"], row["z"])
        way = sides[nest].path(SimpleNamespace(x=at[0], y=at[1]), data.scale) if nest in sides else ()          # 从旁边进的，飞进去的那条线也不许碰着
        if any(zone.contains(one) for zone in zones for one in (at, *way)):
            banned[nest] = "在禁飞区里"
        if any(math.dist(one, (x, y)) * data.scale <= boss_territory.radius(learned, region, (x, y)) for x, y, _ in table[region]["bosses"].get(str(nest), ()) for one in way):
            near[nest] = "在首领的领地里"
    return {int(nest): why for nest, why in table[region]["shut"].items() if int(nest) not in sides} | near | banned          # 几样都占的，说哪一样和 closed 一样


def _load():
    try:
        kept = json.loads(FILE.read_text(encoding="utf-8"))
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def _keep(region, news):
    """记下 {巢: (有没有, 什么时候看的)}。比手上旧的不收。"""
    kept = _load()
    mine = kept.setdefault(region, {})
    for nest, (state, when) in news.items():
        if str(nest) not in mine or mine[str(nest)][1] < when.isoformat():
            mine[str(nest)] = [state, when.isoformat()]
    FILE.parent.mkdir(parents=True, exist_ok=True)
    fresh = FILE.with_suffix(".tmp")
    fresh.write_text(json.dumps(kept, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(fresh, FILE)


def update(run):
    """看完一趟跑图的记录，把认出来的记下来。返回 {图: (几个有蛋, 几个没有)}；没有记录、没有本机资料就是空的。
    日服的米数读不出来，图标对不上哪个巢，不能当成没有蛋。"""
    if game_version.odd_digits():
        return {}
    run, begun = Path(run), started(Path(run).name)
    try:
        rows = [json.loads(line) for line in (run / "log.jsonl").read_bytes().split(b"\n")[:-1]
                if b'"nest_at"' in line or b'"exact_z"' in line or b'"egg_done"' in line]
    except (OSError, ValueError):
        return {}
    looks, region = defaultdict(list), None
    for row in rows:
        if "nest_at" in row:
            looks[region].append((row["t"], *row["nest_at"], row["nest_guess"][0], row["nest"].get("eggs", ())))
        elif row.get("located_fix") and None not in (row.get("x"), row.get("y"), row.get("exact_z")):
            region = row["region"]
            looks[region].append((row["t"], row["x"], row["y"], row["exact_z"], None))
    told, done = {}, {row.get("egg_done") for row in rows}              # 这趟自己去捡过的，捡的时候就记下了
    for region, seen in looks.items():
        if region is None or begun is None or (known := _map(region)) is None:
            continue
        news = {nest: said for nest, said in _judge(*known, seen, begun).items() if nest not in done}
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
    """这张图每个蛋巢现在有没有蛋。上一轮看到的不算数。"""
    found, when = _map(region), when or now()
    if found is None:
        return []
    data, nests = found
    kept, out, shut, sides = _load().get(region, {}), [], _shut(region, data, nests), side_way.sides(region, data.version)
    for n in nests:
        nest = Nest(n["id"], n["name"], *data.pixel(n["x"], n["z"]), n["y"])
        state, at = kept.get(str(nest.id), (UNKNOWN, None))
        at = at and datetime.fromisoformat(at)
        if at and (at < week_of(when) if not nest.fixed else state != HAS and when - at >= AGAIN):
            state, at = UNKNOWN, None
        out.append(Nest(nest.id, nest.name, nest.x, nest.y, nest.height, state, at, shut.get(nest.id, ""), sides.get(nest.id)))
    return out


def there(region, when=None):
    """知道有蛋、还没捡的，软件去不了的也在里面（shut 写着为什么）：大地图上都画，去不了的他可以自己去捡。"""
    if not _load().get(region):
        return []                       # 这张图一趟都没记过，不用为它去读地形：新电脑第一次打开，画地图时就会来问，窗口要陪着等数据包展开
    return [nest for nest in known(region, when) if nest.state == HAS]


def todo(region, when=None):
    """知道有蛋、还没捡、软件也去得了的。去不了的不算还剩：算进去的话，捡完了还一直叫人「接着做」，一开始就结束（玩家 2026-12-26）。"""
    return [nest for nest in there(region, when) if not nest.shut]
