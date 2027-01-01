"""照现在的扫描范围，给一张图现排整图路线。随包那套是照 100 米排的，范围改了就不合算：看得远了，用不着飞那么密。约定见 docs/spec/scan-range.md。

只做计算，不读画面、不发按键。排一张图十秒上下，放后台线程；排好的存在 user_data/routes/auto，条件一样就接着用，有一样变了就重排。
不进模拟：照估计飞，每处多留些余地，漏了的由跑完补漏去补。没排成的照旧飞随包那套，它照 100 米排，范围再大也一处不少，只是慢。
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from hashlib import sha1
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from src.kibo import scan_range

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2] / "user_data" / "routes" / "auto"
MADE_FOR, VERSION = 100, 1               # 随包那套照多少米排的；排法改了就加一，存着的重排
OLD_S = 3 * 86400.                       # 别的几套放这么久才清：可能正有一趟在飞它
MADE_LOW_M = 15.                         # 随包那套照离地几米排的
AWAY_M = 15.                             # 离首领领地比随包那套再远这么多：转弯切角、躲地形会偏出去二十来米，随包的在模拟里一趟趟修过，现排的没有
LAND_M, NEAR_M = 8., 150.                # 传送落地会偏这么多；软件先在这么近的传送点里挑
_lock = threading.Lock()                 # 一次只排一张：两张一起排，谁都快不了
_made = 0


@dataclass(frozen=True)
class Kept:
    """排好存着的一套。missed 是扫不到的：[(名字, x, y, 为什么)]。"""
    region: str
    tag: str
    reach: float
    minutes: float
    metres: float
    files: tuple
    missed: tuple
    clearance: float | None = None       # 照离地几米排的


def wanted() -> bool:
    """现在的扫描范围，是不是随包那套以外的。"""
    return scan_range.metres() != MADE_FOR


def made() -> int:
    """这次开着软件，排好过几回。界面拿它知道几分钟那句要不要重算。"""
    return _made


def _tag(region, ground, clearance, reach):
    """照什么排的：扫描范围、离地几米、哪一版地形和刷新点、首领领地多大、随包的是哪一套、排法第几版。有一样不同就是另一套。"""
    from src.kibo import goto, route_optimizer, snap
    ours = route_optimizer._stamp(route_optimizer.shipped(route_optimizer.ROOT, route_optimizer.DESIGNED, region))
    spots = [(p.id, p.x, p.y, p.z) for p in snap.places(region)]
    data = reach, round(float(clearance), 1), str(ground.data.version), spots, goto._grounds(region), ours, VERSION
    return f"r{reach:.0f}{sha1(repr(data).encode()).hexdigest()[:6]}"


def current(region, root=None) -> Kept | None:
    """照现在的扫描范围排好存着的那一套，不管别的条件变没变。没排过、坏了、范围对不上的是 None。"""
    folder = Path(ROOT if root is None else root) / region
    try:
        note = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        files = tuple(folder / name for name in note["files"])
        if note["reach"] != scan_range.metres() or not files or not all(path.is_file() for path in files):
            return None
        return Kept(region, note["tag"], note["reach"], note["minutes"], note["metres"], files, tuple(tuple(row) for row in note["missed"]), note.get("clearance"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("排好的路线读不出来，重排一遍", exc_info=True)
        return None


def ready(region, clearance=15., root=None) -> Kept | None:
    """存着的那一套还能不能用：条件全都没变才给。"""
    from src.kibo.exact_ground import ground_for
    kept, ground = current(region, root), ground_for(region, clearance)
    return kept if kept is not None and ground is not None and kept.tag == _tag(region, ground, clearance, kept.reach) else None


def chooser(sky):
    """问法 legal(传送点, 第一个航点)：软件从那里起飞会不会选这个传送点、落地偏几米连线还让不让飞。和 KiboRouteTask._select_transfer 飞自动排好的一段时一样。"""
    from src.kibo import goto, susu
    from src.kibo.line_route import BOSS_SPARE_M
    from src.kibo.planner import flight_edge_check
    from src.kibo.route import route_transfer
    region, scale, grounds = sky.region, sky.scale, goto._grounds(sky.region)
    edge = flight_edge_check(region, scale, rocks=False)
    doors = SimpleNamespace(points=[p for p in susu.load().points if p.region == region and p.category == "transfer"])

    def allowed(a, b):
        return edge(a, b) and not goto._crossed(grounds, scale, a, b, BOSS_SPARE_M)
    allowed.areas = edge.areas

    def legal(station, spot):
        icon = route_transfer(doors, region, *spot, max_m=NEAR_M, allowed=allowed)
        if icon is None or (icon.x, icon.y) != tuple(station.icon) or not allowed(station.spot, spot):
            return False
        x, y = station.spot
        around = [(x + LAND_M / scale * u, y + LAND_M / scale * v) for u, v in ((1, 0), (-1, 0), (0, 1), (0, -1))]
        return all(allowed(at, spot) for at in around if allowed(at, at))
    return legal


def sky_for(region, clearance=15.):
    """现排用的真实地图，首领领地多绕开一圈。没有本机数据包是 None。"""
    from src.kibo import goto
    from src.kibo.route_cost import open_sky
    return open_sky(region, clearance, avoid=[(*at, far + AWAY_M) for at, far in goto._grounds(region)])


def plan(sky, places, legal=None, options=None, left_s=math.inf):
    """排一套：(route_design.Plan, 飞进洞里、传送到首领旁边去看的有几处)。那几处跑完主线由补漏去看，这里不排。"""
    from src.kibo import route_design as rd
    shut = {k for _, seen in rd.shut_in(sky.region, [(p.x, p.y) for p in places]) for k in seen}
    made = rd.catch_up(sky, [p for k, p in enumerate(places) if k not in shut], left_s=left_s, legal=legal, options=options or live_options())
    return replace(made, blocks=tuple(rd.in_order(made.blocks, sky.scale))), len(shut)


def bundled(sky, home=None):
    """随包那套在这张图上估出来是什么样，和现排的比谁快。随包的在模拟里一趟趟磨过，范围只大一点点时常常还是它快；照 100 米排的，飞得不比那时高多少就一处不少。
    没有、对不上传送点的是 None。"""
    from src.kibo import route_design as rd, route_optimizer
    from src.kibo.route import Route
    from src.kibo.route_cost import transfer_s
    gates, blocks = {gate.name: gate for gate in sky.stations}, []
    for path in route_optimizer.shipped(route_optimizer.ROOT if home is None else home, route_optimizer.DESIGNED, sky.region):
        route = Route.load(path)
        gate = gates.get((route.mesh_metadata or {}).get("station"))
        if gate is None:
            return None
        points = tuple((point.x, point.y) for point in route.waypoints)
        flight = rd.coast(sky, gate, points)
        blocks.append(rd.Block(gate, points, flight.seconds + transfer_s(sky.region), flight.metres))
    return rd.Plan(sky.region, tuple(blocks), ()) if blocks else None


def live_options():
    """现排用的设置：一块不超过 2.5 公里，找两遍。范围大了路短，多改几次也不慢。"""
    from src.kibo import route_design as rd
    return replace(rd.CATCH_UP, block_m=rd.Options.block_m, search=16000)


def make(region, clearance=15., root=None) -> Kept | None:
    """现排一套，存好。没有真实地形返回 None。要十来秒，放后台线程；同时只排一张，后来的等着，等到了条件没变就用现成的。
    范围开头取一次，一直用到排完；排到一半改了的，排出来的不要，照新的再排。"""
    from src.kibo.exact_ground import ground_for
    from src.kibo import snap, swept
    with _lock:
        if (kept := ready(region, clearance, root)) is not None:
            return kept
        ground, began = ground_for(region, clearance), time.monotonic()
        if ground is None:
            return None
        sky = sky_for(region, clearance)
        for _ in range(3):
            rule = swept.rule_now()
            tag = _tag(region, ground, clearance, rule.ball)
            found, _ = plan(sky, snap.places(region), chooser(sky), replace(live_options(), rule=rule))
            if rule.ball == scan_range.metres():
                break
            if not wanted():
                return None
        else:
            return None
        if not found.blocks:
            return None
        flat = rule.ball ** 2 - float(clearance) ** 2 >= MADE_FOR ** 2 - MADE_LOW_M ** 2        # 飞得高了，平着看不到随包那套要的那么远
        if flat and (old := bundled(sky)) is not None and old.seconds <= found.seconds:
            found = replace(found, blocks=old.blocks)
        kept = _save(region, tag, found, ground.data.version, Path(ROOT if root is None else root), rule.ball, float(clearance))
        if kept is None:                                   # 刚存完又改了范围
            return None
        logger.info("照 %.0f 米排好了 %s：%d 段，约 %.1f 分钟，扫不到 %d 处；用了 %.1f 秒", kept.reach, region, len(kept.files), kept.minutes, len(kept.missed), time.monotonic() - began)
        return kept


def _save(region, tag, made, version, root, reach, clearance):
    """先写在旁边的文件夹里，写全了再整个换过去：断在哪一步，都不会留下半套。别的几套先留着，可能正有一趟在飞。"""
    folder, draft = root / region, root / f"{region}.new"
    from src.kibo.ai_control import retry_busy          # 刚写好的文件常被杀毒软件扫着，一下子改不了名
    draft.mkdir(parents=True, exist_ok=True)
    for path in draft.iterdir():
        retry_busy(path.unlink)
    names = []
    for k, route in enumerate(made.routes(data_version=version, scan_m=reach), 1):
        names.append(f"full-{region}-{tag}-{k:02d}.json")
        route.name = names[-1][:-5]
        route.save(draft / names[-1])
    note = dict(tag=tag, reach=reach, clearance=clearance, minutes=round(made.seconds / 60, 1), metres=round(sum(b.metres for b in made.blocks)), files=names,
                missed=[(s.name, round(s.x), round(s.y), why) for s, why in made.missed], stations=[b.station.name for b in made.blocks])
    (draft / "plan.json").write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    folder.mkdir(parents=True, exist_ok=True)
    with suppress(FileNotFoundError):
        retry_busy((folder / "plan.json").unlink)          # 先撕掉说明：换到一半断了，下次当没排过
    for path in folder.glob("full-*.json"):
        with suppress(OSError):                            # 删不掉的留到下次
            if path.name not in names and time.time() - path.stat().st_mtime > OLD_S:
                path.unlink()
    for name in (*names, "plan.json"):
        retry_busy(os.replace, draft / name, folder / name)
    with suppress(OSError):
        draft.rmdir()
    global _made
    _made += 1
    return current(region, root)


def unseen(region) -> set:
    """今天这张图还没确认看过的刷新点编号。有几个站位的，有一个没看过就算。"""
    from datetime import datetime
    from src.kibo import swept
    from src.kibo.records import BEIJING
    return {one.id for one in swept.unseen(swept.open_day(swept.game_day(datetime.now(BEIJING)), region))}


@dataclass
class Left:
    """「让软件规划」排的那一刻看到的。ids：这一趟要去看的刷新点，补漏只补这里头的；山洞里、首领旁边从天上看不到的也在里面，补漏会去。
    unseen：今天一共还有几处没看过。late：其中时间不够、这一趟不去的几处。"""
    ids: frozenset = frozenset()
    unseen: int = 0
    late: int = 0


def left_files(region, clearance=15., minutes=20., log=logger.info, root=None, about=None) -> list | None:
    """「让软件规划」这一趟飞哪几个文件，见 _left。都看过了、剩下的都飞不过去看的是空的，看 about（Left）分得出来；没排成是 None，照旧飞默认路线。"""
    try:
        found = _left(region, clearance, minutes, log, root, Left() if about is None else about)
    except Exception:                                      # 同 files：出什么错都不能拦着跑图
        logger.warning("排没看过的那些地方出错", exc_info=True)
        found = None
    if found is None:
        log("没排成，这一趟飞默认路线。")
    return found


def _left(region, clearance, minutes, log, root, about) -> list | None:
    """只飞今天还没看过的，照现在的扫描范围现排，最多 minutes 分钟。
    每一趟都重排：刚看过的不再去。文件名不是 full- 开头，跑图记录里就不会当成飞整张图，第几段也不会和整图的混起来。"""
    from src.kibo import route_design as rd, snap, swept
    from src.kibo.exact_ground import ground_for
    with _lock:
        todo, ground = unseen(region), ground_for(region, clearance)
        spots = [spot for spot in snap.places(region) if spot.id in todo]
        if ground is None:
            return None
        if not spots:
            return []
        about.unseen = len({spot.id for spot in spots})
        log(f"今天还有 {about.unseen} 处没看过，正在排路线，十来秒。")
        rule = swept.rule_now()
        sky = sky_for(region, clearance)
        found, _ = plan(sky, spots, chooser(sky), replace(live_options(), rule=rule), max(1., float(minutes)) * 60.)
        late = {spot.key for spot, why in found.missed if why == rd.NO_TIME}
        about.ids, about.late = frozenset({spot.id for spot in spots} - late), len(late)
        if not found.blocks:
            return []                                      # 剩下的都在山洞里、贴着首领，从天上看不到；或者一处都来不及
        folder = Path(ROOT if root is None else root).parent / "left" / region
        folder.mkdir(parents=True, exist_ok=True)
        for path in folder.glob("left-*.json"):
            with suppress(OSError):
                if time.time() - path.stat().st_mtime > OLD_S:
                    path.unlink()
        stamp, out = f"{time.time_ns() // 1_000_000:x}", []
        for k, route in enumerate(found.routes(data_version=ground.data.version, scan_m=rule.ball), 1):
            route.name = f"left-{region}-{stamp}-{k:02d}"
            out.append(folder / f"{route.name}.json")
            route.save(out[-1])
        log(f"排好了：{len(out)} 段，大约 {max(1, math.ceil(found.seconds / 60))} 分钟" + (f"，时间不够，还有 {len(late)} 处这次不去" if late else "") + "。")
        return out


def files(region, clearance=15., log=logger.info, root=None) -> list:
    """这一趟飞哪几个文件。范围就是随包那套的、排不出来的是空的：照旧飞随包那套。"""
    if not wanted():
        return []
    try:
        kept = ready(region, clearance, root)
        if kept is None:
            log(f"扫描范围是 {scan_range.metres():.0f} 米，正在照它排路线，十来秒。")
            kept = make(region, clearance, root)
    except Exception:                                      # 排路线是锦上添花，出什么错都不能拦着跑图
        logger.warning("照扫描范围排路线出错，飞随包那套", exc_info=True)
        kept = None
    if kept is None:
        log("没排成，这一趟照旧飞默认路线：一样能扫全，只是多飞一些路。")
        return []
    log(f"照 {kept.reach:.0f} 米的扫描范围排好了：{len(kept.files)} 段，大约 {max(1, math.ceil(kept.minutes))} 分钟。")
    return list(kept.files)
