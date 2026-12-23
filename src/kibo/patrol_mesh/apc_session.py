"""奇波寻踪与命令行共用的 PC 原生子会话只读检查。"""
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
import logging
from math import ceil, dist
from pathlib import Path
import socket
import time
from typing import TYPE_CHECKING

from apmap.bsm.locator import Matcher
from apmap.bsm.mapdata import MapData, REGIONS
from src.kibo import nearby_patrol, susu
from src.kibo.card_menu import CardObstruction, MenuProblem, describe_menu, reading_detail, verify_menu
from src.kibo.patrol import DATA, VERSION, REGIONS as REGION_NAMES, Hold, Route, require
from .apc_flight import coordinate, finite
from .apc_local import cached, load
from .apc_observer import BoundFrames, FrameLocator, observe

if TYPE_CHECKING:
    from src.kibo.foot_approach import _Prepared
    from src.kibo.habitat_patrol import Targets


def _reserve_frame(stream: socket.socket | None, width: int, height: int) -> bool:
    """只调整本次已建立连接的接收缓冲。失败时沿用原传输与时限。"""
    if (stream is None or type(width) is not int or type(height) is not int
            or width <= 0 or height <= 0 or width * height * 3 > 1 << 26):
        return False
    size = width * height * 3
    try:
        previous = stream.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        if type(previous) is not int or previous <= 0:
            return False
        if previous >= size:
            return True
        stream.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, size)
        actual = stream.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        return type(actual) is int and actual >= size
    except OSError:
        return False


@contextmanager
def connected(project, stopped):
    from ok.child_session.client import AgentClient
    from ok.child_session.win_api import child_session_id, current_session_id
    from onnxocr.onnx_paddleocr import ONNXPaddleOcr

    require(not stopped(), "已停止")
    session = child_session_id()
    require(type(session) is int and session > 0 and session != current_session_id(), "请先启动原生子会话")
    root = Path(project).resolve(strict=True)
    require(root.is_dir(), "请检查子会话所属目录")
    client = AgentClient(str(root))
    try:
        frames = BoundFrames(client, session, child_session_id, stopped=stopped)
        _reserve_frame(frames.connection, frames.window[1], frames.window[2])
        engine = ONNXPaddleOcr(use_angle_cls=False, use_npu=False, use_openvino=True,
                              logger=logging.getLogger("mesh_session"))
        frames.guard()
        yield frames, engine
    finally:
        client.close()


@dataclass(frozen=True, repr=False)
class FieldReport:
    message: str
    air: nearby_patrol.NearbyReport | None
    route: Route | None = None
    point: susu.SusuPoint | None = None
    example: susu.SusuPoint | None = None

    def summary(self):
        hint = (f"。可另看{self.example.name}公开起点，往返两档模拟通过，前往起点的路径未核实"
                if self.example is not None else "")
        return self.message + hint + (f"。空中预检 · {self.air.summary()}" if self.air is not None else "")


def target_route(route, point, stop):
    """提取单个群落对应的原始路网片段，仅供地图预览。"""
    require(type(route) is Route and type(stop) is int and stop >= 1
            and route.region == getattr(point, "region", None)
            and isinstance(getattr(point, "name", None), str)
            and type(route.stops) is tuple and stop <= len(route.stops), "目标路线片段无效")
    # 路网会折返或二次经过同一格。先按站序消费折线，不能从开头单独搜两个端点。
    end = 0
    try:
        for station in route.stops[:stop]:
            require(coordinate(station), "扫描站坐标无效")
            start = end
            end = route.points.index(station, start+1)
    except ValueError:
        raise Hold("扫描站缺失或顺序与原始路线不符") from None
    return Route(f"target-preview/{route.region}/{stop}/{route.key}",
                 f"{point.name} · 第{stop}站", route.region, route.points[start:end+1],
                 (route.points[end],), route.area, 1)


# 公开地形的几何起点。目录更新或用户本机限制变化后仍须重新计算。
STARTS = {
    ("xysg", "kiboHabitat.4500161~500064~353.04~61.7"): (347., 40.),
    ("xysg", "kiboHabitat.6101648~500208~-421.56~236.68"): (-431., 261.),
    ("xysg", "kiboHabitat.6101719~500206~-210.73~511.8"): (-182.15, 527.85),
    ("xysg", "kiboHabitat.6101663~500206~171.9~477.8"): (126.5, 516.5),
    ("xysg", "kiboHabitat.6101499~500067~-162.0~551.8"): (-185.5, 523.5),
    ("xysg", "kiboHabitat.6101360~500037~-206.75~252.39"): (-215.5, 211.5),
    ("xysg", "kiboHabitat.6101479~500304~88.26~503.36"): (130.15, 516.5),
    ("xysg", "kiboHabitat.6101726~500084~-168.79~198.21"): (-216.85, 213.5),
    ("xysg", "kiboHabitat.6101650~500093~-370.05~291.95"): (-434.85, 262.5),
    ("xysg", "kiboHabitat.6101651~500093~-377.15~293.85"): (-433.5, 260.5),
    ("xysg", "kiboHabitat.6101427~500093~-130.28~403.54"): (-131.78, 460.21),
    ("xysg", "kiboHabitat.6101689~500035~69.54~709.26"): (55.1, 634.05),
}


def _selected(points, region, scale, targets, selection):
    from src.kibo.lineage import GroupTarget

    require(type(selection) is susu.SusuPoint and selection.region == region and region in REGION_NAMES
            and type(selection.sid) is str and selection.sid.strip() == selection.sid
            and selection.sid.isprintable() and 0 < len(selection.sid) <= 200
            and coordinate((selection.x, selection.y)) and finite(scale) and scale > 0,
            "选中群落的区域或位置无效")
    try:
        GroupTarget.select(selection, False)
    except ValueError:
        raise Hold("选中群落的名称或物种待核") from None
    require(not targets.site or targets.site == (region, selection.sid), "所选群落与上方指定范围不一致")
    require(not targets.species or targets.matches(selection), "所选群落不符合上方物种范围")
    groups = [p for p in points if p.region == region and p.category == "kiboHabitat"]
    found = [p for p in groups if p.sid == selection.sid]
    require(len(found) == 1 and found[0] == selection, "选中群落的目录已变化或编号不唯一")
    require(all(coordinate((p.x, p.y)) and (p.sid == selection.sid
                or dist((p.x, p.y), (selection.x, selection.y))*scale > .01)
                for p in groups), "同址群落不唯一或群落位置无效")
    return found[0]


def _preview(report, point, origin, scale, *, example=False):
    line = report.line
    region = point.region
    require(report.code == "candidate" and report.region == region and line.site == report.target_sid == point.sid
            and line.name == point.name and line.nominal_only is True and report.executable is False
            and report.grounded is None and report.scanned == 0 and report.return_verified is False,
            "步行候选与当前目标不符")
    points = tuple((origin[0]+x/scale, origin[1]-z/scale) for x, _, z in line.relative_xyz)
    key = "sample-preview" if example else "field-preview"
    title = "公开起点的步行首段" if example else "核对时的步行首段 · 仅试算"
    route = Route(key, title, region, points)
    require(points[0] == points[-1] == origin and len(points) == 3
            and abs(route.metres-line.roundtrip_m) < 1.e-6, "步行预览与实际比例不符")
    return route


def target_air_route(folder, selection, targets, *, stopped=lambda: False, progress=lambda text: None) -> FieldReport:
    """只试算选中群落的独立空中往返。地图线为水平投影，不推断起点可达。"""
    from dataclasses import replace
    from src.kibo.habitat_patrol import Targets
    from src.kibo.patrol import PROJECTIONS
    from . import apc_remote
    from .apc_flight import Terrain

    started = time.monotonic()
    cancelled = False

    def expired():
        nonlocal cancelled
        cancelled = cancelled or stopped() is not False or not (started <= time.monotonic() < started + 20.)
        return cancelled

    def guard():
        require(not expired(), "定向空中试算超时或已取消")
        require(selected == selection and scope == targets, "试算期间群落或选择范围已变化")

    require(type(selection) is susu.SusuPoint and type(selection.region) is str
            and selection.region in REGION_NAMES and type(targets) is Targets, "请选择有效的群落和范围")
    selected, scope = replace(selection), replace(targets)
    region = selected.region
    scale = PROJECTIONS[region][2] / 8192
    guard()
    require(getattr(folder, "name", None) == VERSION and folder.is_dir(), "本机缺少对应版本的三维网格")
    catalog = susu.load()
    points = tuple(catalog.points)
    point = _selected(points, region, scale, scope, selected)
    excluded = frozenset(p.sid for p in points if p.region == region and p.category == "kiboHabitat"
                         and p.sid != point.sid)
    models = apc_remote.SCENARIOS + apc_remote.EXTRA
    require(len(models) == len(set(models)) == 9 and set(models) == set(nearby_patrol.SCENES),
            "九组模拟模型不完整")
    guard()
    progress(f"正在核对{REGION_NAMES[region]}的三维网格、体素和避让区…")
    guard()
    terrain, volumes = apc_remote.load_local(folder, region, catalog)
    guard()
    require(terrain.region == region and terrain.scale == scale, "所选群落与地形区域或比例不符")
    prepared = nearby_patrol.prepare(terrain, volumes, catalog, expired)
    guard()
    progress(f"{point.name} · 正在试算假设起点的往返路线，核对 9 个起点和 9 组模型…")
    guard()
    require(points == tuple(catalog.points), "试算期间群落目录已变化")
    rows = apc_remote.check(terrain, prepared, catalog, exclude=excluded, stopped=expired, limit=1)
    guard()
    require(type(rows) is tuple and len(rows) <= 1, "定向空中试算返回的候选数量无效")
    route = None
    message = f"{point.name} · 未找到通过全部模拟的空中往返候选，仅标出所选群落。未实飞或实扫。"
    if rows:
        row, = rows
        require(type(row) is apc_remote.RemoteCandidate and row.region == region and row.covered == (point.sid,)
                and type(row.groups) is int and row.groups == 81 and row.executable is False
                and row.grounded is False and type(row.scanned) is int and row.scanned == 0,
                "空中候选与所选群落、模拟组数或用途不符")
        require(type(row.origin) is tuple and type(row.scan) is tuple and coordinate(row.origin)
                and coordinate(row.scan) and finite(row.height)
                and dist(row.origin, row.scan)*scale <= Terrain.max_segment
                and dist(row.scan, (point.x, point.y))*scale + 5. <= 82., "空中候选的位置或世界高度无效")
        route = Route("air-preview", f"{point.name} · 空中往返试算", region,
                      (row.origin, row.scan, row.origin), (row.scan,), targets=1)
        message = (f"{point.name} · 假设起点，静态模拟 81/81 组通过。水平单程 {route.metres/2:.2f} 米，"
                   f"水平往返 {route.metres:.2f} 米，计划世界高度 {row.height:.2f} 米。"
                   "地图仅显示水平投影，起点可达性和触地未验证，未实飞或实扫。")
    # 计算期间既可能替换内存中的点表，也可能更新磁盘目录。无候选时同样复核。
    current = tuple(susu.load().points)
    require(point == selected and points == tuple(catalog.points) == current, "试算期间群落目录已变化")
    require(models == apc_remote.SCENARIOS + apc_remote.EXTRA, "试算期间模拟模型已变化")
    guard()
    return FieldReport(message, None, route, point)


def example_route(folder, selection, targets, *, stopped=lambda: False, progress=lambda text: None):
    """从公开点重新试算，不连接游戏，不读取玩家定位。"""
    return example_routes(folder, (selection,), targets, stopped=stopped, progress=progress)[0]


def example_routes(folder, selections, targets, *, stopped=lambda: False, progress=lambda text: None):
    """一批只复用已校验的静态资源。每处独立检查，不推断群落间可通行。"""
    from src.kibo import foot_approach
    from src.kibo.habitat_patrol import Targets
    from .apc_network import pixel

    require(type(selections) is tuple and 0 < len(selections) <= len(STARTS)
            and type(targets) is Targets and all(type(p) is susu.SusuPoint and type(p.region) is str
            and type(p.sid) is str and (p.region, p.sid) in STARTS for p in selections),
            "当前群落没有公开试算起点")
    keys = tuple((p.region, p.sid) for p in selections)
    require(len(set(keys)) == len(keys), "请勿重复选择同一群落")
    starts = tuple(STARTS[key] for key in keys)
    require(folder.name == VERSION and folder.is_dir(), "本机缺少对应版本的三维网格")
    deadline = time.monotonic()+20.

    def expired():
        return stopped() is not False or time.monotonic() >= deadline

    require(not expired(), "公开路线试算已停止")
    progress("正在核对公开起点的地形、体素和避让区…")
    catalog = susu.load()
    points = tuple(catalog.points)
    prepared = {}
    results = []
    for index, (selection, start) in enumerate(zip(selections, starts, strict=True), 1):
        require(not expired(), "公开路线试算超时或已取消")
        if index > 1:
            deadline = time.monotonic()+20.
        region = selection.region
        if region not in prepared:
            terrain = load(folder, region, catalog)
            prepared[region] = foot_approach.prepare(terrain, cached(folder, region), catalog, stopped=expired)
        terrain = prepared[region].terrain
        point = _selected(points, region, terrain.scale, targets, selection)
        origin = pixel(terrain.mesh, start)
        progress(f"{index}/{len(selections)} · {point.name} · 复核往返路线和额外 150 毫秒制动距离…")
        report = foot_approach.diagnose(prepared[region], region, origin, target=point.sid,
                                        stopped=stopped, deadline=deadline, paired=True)
        require(not expired(), "公开路线试算超时或已取消")
        if report.line is None:
            require(report.code in ("blocked", "rejected"), report.summary())
            results.append(FieldReport(f"{point.name} · 公开起点 · {report.summary()}", None, point=point))
            continue
        route = _preview(report, point, origin, terrain.scale, example=True)
        line = report.line
        require(line.upper_3d_m <= 82. and line.horizontal_near is False, "超出观察距离")
        message = (f"{point.name} · 静态往返 {route.metres:.2f} 米，两档通过。"
                   f"折返点距群落上界 {ceil(line.upper_3d_m*10)/10:.1f} 米。未实走或扫描。")
        results.append(FieldReport(message, None, route, point))
    require(points == tuple(catalog.points) and starts == tuple(STARTS.get(key) for key in keys),
            "试算期间目录或起点已变化")
    require(not expired(), "公开路线试算超时或已取消")
    return tuple(results)


def _nearest(points, region, origin, scale, targets, selection=None):
    """只在所选范围内按原始距离排序。选定后不因地形拒绝而改选。"""
    require(not targets.site or targets.site[0] == region, "指定群落不在当前地图")
    if selection is not None:
        point = _selected(points, region, scale, targets, selection)
        require(dist(origin, (point.x, point.y))*scale <= 100., "选中群落超出 100 米试算范围")
        return point
    candidates = []
    for p in points:
        if p.region != region or p.category != "kiboHabitat":
            continue
        require(coordinate((p.x, p.y)), "群落位置无效")
        if not targets.species or targets.matches(p):
            candidates.append((dist(origin, (p.x, p.y))*scale, p))
    require(candidates, "本区没有匹配的群落")
    distance, point = min(candidates, key=lambda row: row[0])
    require(sum(d-distance <= 1.e-7 for d, _ in candidates) == 1, "同距群落不唯一，请指定一处")
    require(distance <= 100., "所选范围内 100 米没有匹配的群落")
    return point


def _walk_example(prepared: "_Prepared", origin: tuple[float, float], targets: "Targets",
                  selection: susu.SusuPoint | None, stopped: Callable[[], bool],
                  deadline: float) -> susu.SusuPoint | None:
    """受阻时只推荐独立公开示例。不能从角色位置连线过去。"""
    from src.kibo import foot_approach
    from src.kibo.habitat_patrol import Targets
    from .apc_network import pixel

    require(type(targets) is Targets and coordinate(origin) and finite(deadline), "复测范围无效")
    terrain = prepared.terrain
    region = terrain.region
    entries = []
    for p in prepared.habitats:
        key = region, p.sid
        if (p.region != region or key not in STARTS or (selection is not None and selection != p)
                or (targets.species and not targets.matches(p))):
            continue
        start = STARTS[key]
        require(type(start) is tuple and len(start) == 2 and finite(*start), "公开起点无效")
        xy = pixel(terrain.mesh, start)
        require(coordinate(xy), "公开起点超出本区")
        entries.append((dist(xy, origin), p, xy, start))
    for _, point, xy, start in sorted(entries, key=lambda row: (row[0], row[1].sid)):
        require(stopped() is False and time.monotonic() < deadline, "已停止或步行试算超时")
        _selected(prepared.points, region, terrain.scale, targets, point)
        trial = foot_approach.diagnose(prepared, region, xy, target=point.sid,
                                       stopped=stopped, deadline=deadline, paired=True)
        require(stopped() is False and time.monotonic() < deadline, "已停止或步行试算超时")
        require(tuple(getattr(prepared.catalog, "points", ())) == prepared.points
                and STARTS.get((region, point.sid)) == start,
                "目录或起点已变化")
        if trial.line is None:
            require(trial.code in ("blocked", "rejected"), "公开起点复核中止")
            continue
        _preview(trial, point, xy, terrain.scale, example=True)
        require(not trial.line.horizontal_near and 0 < trial.line.upper_3d_m <= 82., "超出观察距离")
        return point
    return None


def _field_report(snapshot, terrain, volumes, catalog, targets, stopped, selection=None):
    """观察已经结束，只以该批首帧为几何原点，静态结果不带执行能力。"""
    from src.kibo import foot_approach

    if not snapshot.walking:
        return FieldReport("步行提示不连续或发现疑似特殊图标，暂停步行试算", snapshot.air)
    origin, latest = snapshot.origin, snapshot.latest
    region = terrain.region
    require(latest.region == region and latest.valid is True and latest.mounted is False
            and coordinate(origin) and coordinate(latest.xy) and finite(latest.scale)
            and latest.scale == terrain.scale and dist(origin, latest.xy)*terrain.scale <= 1.5,
            "本次步行定位与地形不一致")
    deadline = time.monotonic()+10.

    def expired():
        return stopped() or time.monotonic() >= deadline

    try:
        point = _nearest(catalog.points, region, origin, terrain.scale, targets, selection)
        prepared = foot_approach.prepare(terrain, volumes, catalog, stopped=expired)
        report = foot_approach.diagnose(prepared, region, origin, target=point.sid,
                                        stopped=stopped, deadline=deadline)
        require(not expired(), "步行试算超时")
        if report.line is None:
            example = None
            if report.issue in ("原起点/挑战或对决", "原起点/避让格"):
                example = _walk_example(prepared, origin, targets, selection, stopped, deadline)
                require(not expired(), "步行试算超时")
            return FieldReport(f"{point.name} · {report.summary()}", snapshot.air, example=example)
        line = report.line
        route = _preview(report, point, origin, terrain.scale)
        message = (f"{point.name} · 静态首段单程 {route.metres/2:.2f} 米，往返 {route.metres:.2f} 米，"
                   f"折返点距群落中心约 {line.remaining_m:.1f} 米")
        require(not expired(), "步行试算超时")
        return FieldReport(message, snapshot.air, route, point)
    except Hold as error:
        require(not stopped(), "已停止")
        reason = "步行试算超时" if expired() else str(error)
        return FieldReport(f"步行试算 · {reason}", snapshot.air)


def check(project, *, folder=DATA/"terrain_local"/VERSION, stopped=lambda: False, progress=lambda message: None,
          targets=None, regions=None, selection=None):
    require(selection is None or (targets is not None and type(selection) is susu.SusuPoint
            and (regions is None or selection.region in regions)), "选中群落不在当前核对范围")
    require(folder.name == VERSION and folder.is_dir(), "本机缺少对应版本的三维网格")
    from src.kibo.daily_search import game_day
    observed_day = game_day()
    progress("正在连接已有子会话，核对大世界画面…")
    with connected(project, stopped) as (frames, engine):
        def recognize(crop):
            boxes = engine.ocr(crop, cls=False)[0]
            return "".join(text for _, (text, score) in boxes if .85 <= score <= 1.)

        maps = {}
        for key in REGIONS:
            frames.guard()
            maps[key] = MapData(key)
        reader = FrameLocator(frames, Matcher(maps), recognize, stationary_menu=targets is not None)
        region = reader.acquire(progress=progress)
        require(regions is None or region in regions, "当前地图不在所选范围内")
        progress(f"正在核对{REGION_NAMES[region]}的三维地形和避让区…")
        catalog = susu.load()
        if selection is not None:
            from src.kibo.patrol import PROJECTIONS
            _selected(catalog.points, region, PROJECTIONS[region][2]/8192, targets, selection)
        terrain = load(folder, region, catalog)
        frames.guard()
        volumes = cached(folder, region)
        prepared = nearby_patrol.prepare(terrain, volumes, catalog, frames.changed)
        require(reader.acquire(progress=progress) == region, "准备地形期间切图")
        progress("正在核对连续定位和动作栏，请保持角色静止…")
        if targets is None:
            return observe(reader, terrain, prepared, catalog)
        result, snapshot = observe(reader, terrain, prepared, catalog, field=True)
        frames.guard()
    require(not stopped(), "已停止")
    progress("已结束读屏，正在按本次位置复核步行首段和返回路径…")
    report = _field_report(snapshot, terrain, volumes, catalog, targets, stopped, selection)
    require(not stopped(), "已停止")
    from src.kibo.walk_session import remember
    remember(report, targets, frames, observed_day)
    return result, report


def describe(result, report):
    return (f"{REGION_NAMES[result['region']]} · 同帧定位 {result['continuous_frames']} 帧，"
            f"持续 {result['duration']} 秒，最长取帧 {result['latency_ms']} 毫秒，"
            f"{result['label']} {result['votes']} 帧，疑似特殊图标 {result['signals']} 帧。"
            f"\n{report.summary()}。未确认触地或实扫，未操作角色。")


def _read_cards(frames, engine, progress, *, track, label, obstruction=None):
    from src.kibo import card_pages
    readings, views = [], []
    blocked = False
    start = previous = frames.clock()
    for index in range(3):
        frames.guard()
        now = frames.clock()
        require(previous <= now < start+15., "星结卡画面核对超时")
        frame = frames.read()[0]
        try:
            readings.append(verify_menu(frame, engine.ocr))
            if track and not blocked:
                try:
                    views.append(card_pages.snapshot(frame))
                except CardObstruction as problem:
                    # 只保留此屏三帧的诊断。不可提示继续滚动或执行前后页比较。
                    blocked = True
                    views.clear()
                    if obstruction is not None and problem.row is not None:
                        obstruction.append(problem.row)
        except MenuProblem:
            raise
        except ValueError:
            raise MenuProblem("无法核实选卡画面，请检查完整菜单与分辨率。禁止投掷。") from None
        frames.guard()
        previous = frames.clock()
        require(now <= previous <= start+15., "星结卡画面核对超时")
        progress(f"{label}已读取 {index+1}/3 张星结卡画面…")
    frames.guard()
    require(previous <= frames.clock() <= start+15., "星结卡画面核对超时")
    try:
        return readings, card_pages.page(views, readings) if track and not blocked else None
    except MenuProblem as error:
        detail = reading_detail(readings)
        if detail:
            raise MenuProblem(str(error) + detail + "禁止投掷。") from error
        raise


def _obstructed(readings, obstruction=()):
    row = obstruction[0] if obstruction else None
    prefix = f"第{row}行" if type(row) is int and 1 <= row <= 5 else ""
    return prefix + "卡图疑似被遮挡，未比较翻页。请移开指针后再核对。" + describe_menu(readings)


def check_menu(project, *, stopped=lambda: False, progress=lambda message: None, compare=False):
    """可选两组独立读数。翻页完全由玩家控制，此入口没有输入通道。"""
    from src.kibo import card_pages
    progress("请保持 G 菜单打开，正在核对当前可见的星结卡…")
    with connected(project, stopped) as (frames, engine):
        try:
            obstruction = []
            readings, first = _read_cards(frames, engine, progress, track=compare, label="", obstruction=obstruction)
            if not compare:
                return describe_menu(readings)
            if first is None:
                return _obstructed(readings, obstruction)
            for remaining in range(5, 0, -1):
                progress(f"可将鼠标移到左侧卡栏，滚动一格后停住。{remaining} 秒后复核，不滚动只核对本屏。")
                for _ in range(10):
                    require(not stopped(), "已停止")
                    time.sleep(.1)
                frames.guard()
            require(not stopped(), "已停止")
            latest, second = _read_cards(frames, engine, progress, track=True, label="复核中，", obstruction=obstruction)
            if second is None:
                return "复核屏" + _obstructed(latest, obstruction)
            effect = card_pages.compare(first, second)
            if effect == "unknown":
                reasons = "".join(prefix + text for prefix, items in (("首屏", readings), ("复核屏", latest))
                                  if (text := reading_detail(items)))
                return card_pages.summary(effect) + reasons
            if not (all(first.verified_counts) and all(second.verified_counts)):
                return ("仅图案可比，数量核实不全，未确认翻页。"
                        + "首屏" + describe_menu(readings) + "复核屏" + describe_menu(latest))
            if effect == "same":
                return "本屏五行图案和数量未变，" + describe_menu(latest)
            return card_pages.summary(effect)
        except MenuProblem as error:
            require(False, str(error))
