"""本机巡游路线库及只读三维预检。"""
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
import json
from math import dist
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from types import SimpleNamespace
from uuid import uuid4

from src.kibo.air_line import crosses_caution
from src.kibo.mesh_sketch import Sketch, compile_line
from src.kibo.patrol_mesh.apc_flight import Hold, coordinate, require
from src.kibo.patrol_mesh.apc_local import VERSION


REGIONS = {"xysg": "新芽山谷", "fls": "弗利斯城邦"}
PROJECTIONS = {"xysg": (11., -44., 2100.), "fls": (600., 600., 2500.)}
DATA = Path(__file__).resolve().parents[2] / "user_data"
MAX_BYTES = 8 * 1024 * 1024
_edit_lock = Lock()


def _edit(operation):
    """同一进程的窗口先取得编辑权，再读旧快照。文件替换前另验磁盘内容。"""
    @wraps(operation)
    def locked(*args, **kwargs):
        with _edit_lock:
            return operation(*args, **kwargs)
    return locked


def _unique_fields(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), "巡游文件存在重复字段或编号，请检查原文件")
    return data


def title(value):
    require(isinstance(value, str) and value.isprintable() and 0 < len(value.strip()) <= 36,
            "请输入 1 至 36 个可见字符")
    return value.strip()


@dataclass(frozen=True)
class Route:
    key: str
    name: str
    region: str
    points: tuple
    stops: tuple = ()
    area: int = 0
    targets: int = 0

    def __post_init__(self):
        require(self.region in REGIONS and 2 <= len(self.points) <= 4096
                and all(coordinate(point) for point in self.points)
                and all(dist(start, end) > 1e-5 for start, end in zip(self.points, self.points[1:])),
                "请选择有效区域，路线至少需要两个不同的点")
        title(self.name)

    @property
    def metres(self):
        return sum(dist(start, end) for start, end in zip(self.points, self.points[1:])) * PROJECTIONS[self.region][2] / 8192

    @property
    def preview_kind(self):
        """只用于视图布局。临时路段保留原路网标识，不加入路线库。"""
        if type(self.key) is str and self.key.startswith(("target-preview/", "network-preview/",
                                                        "drawn-preview/", "egg-preview/")):
            return self.key.partition("/")[0]
        return self.key


def read_file(path):
    require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= MAX_BYTES,
            "路线文件缺失或大小异常")
    return path.read_bytes()


class Library:
    def __init__(self, path):
        self.path = Path(path)
        self.raw = None
        self.routes = {}
        self.plans = {"默认巡游": ()}
        if self.path.exists():
            self.raw = read_file(self.path)
            data = json.loads(self.raw, object_pairs_hook=_unique_fields)
            require(isinstance(data, dict) and type(data.get("version")) is int and data["version"] == 1
                    and isinstance(data.get("routes"), dict) and isinstance(data.get("plans"), dict)
                    and 1 <= len(data["plans"]) <= 64, "巡游文件版本或内容不支持")
            names = set()
            for key, record in data["routes"].items():
                require(len(key) == 32 and all(char in "0123456789abcdef" for char in key), "路线编号无效")
                require(isinstance(record, dict) and isinstance(record.get("points"), list)
                        and all(coordinate(point) for point in record["points"])
                        and isinstance(record.get("region"), str), "路线数据无效")
                name = title(record.get("name"))
                require(name not in names, "路线名称重复")
                names.add(name)
                self.routes[key] = Route(key, name, record["region"], tuple(map(tuple, record["points"])))
            self.plans = {}
            for name, keys in data["plans"].items():
                require(title(name) == name and isinstance(keys, list) and len(keys) <= 100
                        and all(isinstance(key, str) and (key in self.routes or key.startswith("pilot/")) for key in keys),
                        "巡游方案含无效路线")
                self.plans[name] = tuple(keys)

    def _save(self, routes, plans):
        data = dict(version=1, plans=plans, routes={key: dict(name=route.name, region=route.region, points=route.points)
                                                for key, route in routes.items()})
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf8")
        require(len(raw) <= MAX_BYTES, "路线库已满，请先整理路线")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = NamedTemporaryFile(dir=self.path.parent, delete=False)
        temp = Path(handle.name)
        try:
            with handle:
                handle.write(raw)
            current = read_file(self.path) if self.path.exists() else None
            require(current == self.raw and not self.path.is_symlink(), "路线库已被其他窗口更新，请重新打开")
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)
        self.raw, self.routes, self.plans = raw, routes, plans

    @_edit
    def save_route(self, name, sketch, key=None):
        require(key is None or key in self.routes, "只能编辑自己保存的路线")
        name = title(name)
        require(all(route.name != name or route.key == key for route in self.routes.values()), "已有同名路线")
        key = key or uuid4().hex
        route = Route(key, name, sketch.region, tuple(map(tuple, sketch.points)))
        self._save({**self.routes, key: route}, self.plans)
        return route

    @_edit
    def delete_route(self, key):
        require(key in self.routes, "本机示例不可删除")
        require(not any(key in queue for queue in self.plans.values()), "请先从所有巡游方案中移除此路线")
        self._save({code: route for code, route in self.routes.items() if code != key}, self.plans)

    @_edit
    def save_plan(self, name, keys):
        name = title(name)
        require(name in self.plans or len(self.plans) < 64, "最多保存 64 个方案")
        keys = tuple(keys)
        require(len(keys) <= 100 and all(type(key) is str and (key in self.routes or key.startswith("pilot/"))
                                         for key in keys),
                "队列最多 100 条，不能引用未知路线")
        self._save(self.routes, {**self.plans, name: keys})

    @_edit
    def delete_plan(self, name):
        require(name in self.plans and len(self.plans) > 1, "至少保留一个巡游方案")
        self._save(self.routes, {plan: keys for plan, keys in self.plans.items() if plan != name})


def pilots(folder, catalog):
    from src.kibo.patrol_mesh.apc_network import pixel, world
    from src.kibo.patrol_mesh.apc_pilots import NAME
    source = read_file(folder / "apc-network.json")
    raw = read_file(folder / NAME)
    data = json.loads(raw, object_pairs_hook=_unique_fields)
    require(data["version"] == VERSION and data["executable"] is False and data["scanned"] == 0
            and data["source"] == sha256(source).hexdigest(), "示例短线与当前路网版本不一致")
    entries = [p for p in catalog.points if p.category == "transfer" and p.sub != "sceneBorderTransfer"]
    gates = {(p.region, p.sid): (p.x, p.y) for p in entries}
    require(len(gates) == len(entries), "示例传送入口重复")
    routes = {}
    fingerprint = sha256(raw).hexdigest()
    for region, label in REGIONS.items():
        mesh = SimpleNamespace(map_params=PROJECTIONS[region])
        require(not data[region]["legs"] or data[region].get("region") == region, "示例所属地图错误")
        for leg in data[region]["legs"]:
            area = leg["area"]
            require((region, leg["entry"]["station"]) in gates, "示例入口与地图不符")
            origin = gates[region, leg["entry"]["station"]]
            points = (origin, *(pixel(mesh, world(node)) for node in leg["route"]))
            stops = tuple(pixel(mesh, world(visit["node"])) for visit in leg["visits"])
            key = f"pilot/{region}/{area}/{fingerprint}"
            require(type(area) is int and area > 0 and key not in routes, "示例区域无效")
            routes[key] = Route(key, f"{label} {area} 区", region, points, stops, area,
                                sum(len(visit["ids"]) for visit in leg["visits"]))
    return source, data, routes


def _pilot_model(terrain, origin, leg, scenarios, blocked, stopped):
    """用逐步避让的结果重算旧示例摘要，仍由 pilot.checked 独立复算核对。"""
    from src.kibo.patrol_mesh.apc_batch import traverse

    def check_motion(start, end):
        require(not stopped(), "已停止")
        require(not crosses_caution(terrain, blocked, start, end), "模拟位移进入避让区")

    times, errors = [], []
    for speed, delay in scenarios:
        require(not stopped(), "已停止")
        states = list(traverse(terrain, origin, leg, speed, delay, stopped=stopped, check_motion=check_motion))
        require(len(states) == len(leg["visits"]) >= 2 and states[-1][0] == len(leg["route"])-1,
                "示例短线未完整通过")
        times.append(states[-1][1])
        errors.extend(error for _, _, error in states)
    return dict(cases=len(times), max_seconds=round(max(times), 2), max_error=round(max(errors), 3))


def preflight(folder, routes, stopped, notify):
    from src.kibo import susu
    from src.kibo.air_line import air_plan, anchor_stops
    from src.kibo.habitat_patrol import safe_path
    from src.kibo.patrol_mesh import apc_pilots as pilot
    from src.kibo.patrol_mesh.apc_batch import SCENARIOS
    from src.kibo.patrol_mesh.apc_entry import vertical_issue
    from src.kibo.patrol_mesh.apc_local import load, cached
    from src.kibo.patrol_mesh.apc_network import caution_cells, nodes
    require(routes, "请选择巡游路线")
    batch = tuple(routes)
    require(batch, "请选择巡游路线")
    require(not stopped(), "已停止")
    require(folder.name == VERSION and folder.is_dir(), "本机缺少对应版本的三维网格")
    catalog = susu.load()
    loaded = {}
    pilot_source = None
    for index, route in enumerate(batch, 1):
        require(not stopped(), "已停止")
        notify(index, route, "正在核对网格和航线")
        require(not stopped(), "已停止")
        region = route.region
        if region not in loaded:
            terrain = load(folder, region, catalog)
            require(terrain.region == region and tuple(terrain.mesh.map_params) == PROJECTIONS[region],
                    "地图或比例已变化")
            loaded[region] = terrain, cached(folder, region), caution_cells(terrain, catalog)
        terrain, volumes, blocked = loaded[region]
        require(not stopped(), "已停止")
        origin = tuple(route.points[0])
        require(not crosses_caution(terrain, blocked, origin, origin), "起点与挑战或奇波对决避让区相交")
        if route.area:
            source, data, current = pilots(folder, catalog)
            require(current.get(route.key) == route, "示例已更新，请重新选择")
            digest = route.key.rsplit("/", 1)[-1]
            require(pilot_source is None or pilot_source == (source, digest), "同一批示例来自不同路网")
            pilot_source = source, digest
            subset = data[region]
            leg = next(item for item in subset["legs"] if item["area"] == route.area)
            subset["missing"].extend(uid for item in subset["legs"] if item is not leg
                                     for visit in item["visits"] for uid in visit["ids"])
            subset["legs"] = [leg]
            require(safe_path(terrain, blocked, origin, leg["route"]), "示例计划航段进入避让区")
            leg["model"] = _pilot_model(terrain, origin, leg, SCENARIOS, blocked, stopped)
            leg["cross_check"] = _pilot_model(terrain, origin, leg, pilot.EXTRA, blocked, stopped)
            require(not stopped(), "已停止")
            checked = pilot.checked(source, data, terrain, volumes, catalog)
            result = next(leg for leg in checked if leg["area"] == route.area)
            models = result["model"], result["cross_check"]
            message = f"{sum(model['cases'] for model in models)} 组模拟通过，最长 {max(model['max_seconds'] for model in models):.2f} 秒"
        else:
            issue = vertical_issue(terrain, [origin])
            require(issue is None, f"起点 · {issue}")
            sketch = Sketch(region, 0, route.points)
            network = nodes(terrain, volumes, catalog)
            require(not stopped(), "已停止")
            line = air_plan(sketch, terrain, network, stopped)
            require(line, "手绘路线缺少空中通道")
            start = origin
            for step in line:
                require(not stopped(), "已停止")
                require(not crosses_caution(terrain, blocked, start, step.point),
                        f"第 {step.source} 段手绘航段进入避让区")
                start = step.point
            anchors = anchor_stops(terrain, sketch, line, stopped)
            require(anchors is not None, "缺少可连续接入的落点，请缩短或调整路线")
            legs = compile_line(sketch, terrain, stopped)
            message = f"{len(legs)} 段静态检查通过，{len(anchors)} 处候选落点"
        require(not stopped(), "已停止")
        notify(index, route, message)
    require(not stopped(), "已停止")
    if pilot_source:
        source, digest = pilot_source
        require(read_file(folder / "apc-network.json") == source
                and sha256(read_file(folder / pilot.NAME)).hexdigest() == digest,
                "示例或路网已更新，请重新核对")
    require(not isinstance(routes, list) or tuple(routes) == batch, "所选路线已变化，请重新核对")
    require(not stopped(), "已停止")
