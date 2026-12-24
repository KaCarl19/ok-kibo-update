"""素素地图 apmap/3 点位与视口索引。"""
import json
from heapq import merge
from operator import itemgetter
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2] / "apmap/maps/susu"
MAP_FILE = ROOT / "map.json"
SITE = "https://lsxy.susudesu.com"
REGIONS = {100: "xysg", 101: "fls", 200: "xll"}
CELL = 256


def _asset(path):
    p = PurePosixPath(path)
    folder = p.parent.name
    if not folder.isidentifier() or "\\" in p.name or ":" in p.name:
        raise ValueError(f"无效图标路径：{path}")
    name = p.stem.removeprefix("tex_icon_") if p.stem.startswith("tex_icon_") else p.stem.removeprefix("tex_")
    return PurePosixPath(folder, name + ".webp")


def icon_url(icon_path):
    return f"{SITE}/assets/icon/{_asset(icon_path)}"


def icon_file(icon_path) -> Path:
    return ROOT / "icons" / _asset(icon_path)


@dataclass(frozen=True, slots=True)
class SusuPoint:
    sid: str
    name: str
    category: str
    sub: str | None
    icon_path: str | None
    region: str
    x: float
    y: float
    prereq: str | None
    plate_path: str | None = None
    # Center offsets and dimensions as fractions of the marker square.
    plate_rect: tuple = (0, 0, 1, 1)
    icon_rect: tuple = (0, 0, .8, .8)


@dataclass
class SusuCategory:
    key: str
    name: str
    icon_path: str | None
    subs: list[tuple[str, str]]
    default_on: bool
    size_mult: float


class SusuData:
    def __init__(self, categories, points, sizes):
        self.categories = categories
        self.points = points
        self.sizes = sizes
        self.by_region = {r: defaultdict(list) for r in REGIONS.values()}
        self._counts = defaultdict(Counter)
        order = {c.key: i for i, c in enumerate(categories)}
        self._filter_keys = {}
        self._terms = {}
        self.sub_icons = {}
        names = {c.key: c.name for c in categories}
        other_terms = {c.key: c.name + "其他" for c in categories if c.subs}
        self.sub_names = {(c.key, k): n for c in categories for k, n in c.subs}
        self.keys = {(c.key, k) for c in categories for k, _ in (c.subs or [(None, "")])}
        for p in points:
            key = (p.category, p.sub)
            if key not in self.sub_names:
                key = (p.category, None)
            self._filter_keys[p.sid] = key
            if p.icon_path:
                self.sub_icons.setdefault(key, p.icon_path)
            self.keys.add(key)
            self.by_region[p.region][int(p.x // CELL), int(p.y // CELL)].append(((order[p.category], p.sid), key, p))
            self._counts[p.region][key] += 1
            term = self.sub_names.get(key, other_terms.get(p.category, ""))
            self._terms[p.sid] = "\n".join((p.name, term, names[p.category])).casefold()
        for grid in self.by_region.values():
            for entries in grid.values():
                entries.sort(key=itemgetter(0))
        default_cats = {c.key for c in categories if c.default_on}
        self.defaults = {key for key in self.keys if key[0] in default_cats}

    def filter_key(self, p):
        return self._filter_keys[p.sid]

    def counts(self, region):
        return self._counts.get(region, Counter())

    def search(self, text):
        query = text.strip().casefold()
        return [p for p in self.points if query in self._terms[p.sid]]

    def visible(self, region, center, zoom, w, h, enabled, matches=None, skip=frozenset()):
        """这一屏画哪些，24 像素里只留一个。skip 是别处来画的：先跳过，不占格子，不然旁边那个会跟着没了。"""
        if not enabled or region not in self.by_region or zoom <= 0:
            return []
        left, top = center[0] - w / (2 * zoom), center[1] - h / (2 * zoom)
        right, bottom = left + w / zoom, top + h / zoom
        grid = self.by_region[region]
        candidates = []
        for ix in range(max(0, int(left // CELL)), min(8192 // CELL, int(right // CELL)) + 1):
            for iy in range(max(0, int(top // CELL)), min(8192 // CELL, int(bottom // CELL)) + 1):
                if entries := grid.get((ix, iy)):
                    candidates.append(entries)
        occupied = set()
        result = []
        for _, key, p in merge(*candidates, key=itemgetter(0)):
            if not (left <= p.x <= right and top <= p.y <= bottom and key in enabled
                    and (matches is None or p.sid in matches) and p.sid not in skip):
                continue
            cell = (int(p.x * zoom // 24), int(p.y * zoom // 24))
            if cell not in occupied:
                result.append(p)
                occupied.add(cell)
                if len(result) == 600:
                    break
        return result


def _rows(table):
    for values in zip(*table["c"], strict=True):
        yield dict(zip(table["$col"], values, strict=True))


def _node_style(node):
    layers = node.get("layers") or ()
    plates = [layer for layer in layers if layer.get("role") == "plate"]
    plate = next((layer for layer in plates if layer.get("code") == "row:iconBg"),
                 next((layer for layer in plates if layer.get("img")), {}))
    icon = next((layer for layer in layers if layer.get("role") == "icon"), {})
    rw, rh = node["root"]
    px, py, pw, ph = plate.get("rect", (0, 0, rw, rh))
    ix, iy, iw, ih = icon.get("rect", (px, py, .8 * pw, .8 * ph))
    scale = max(rw, rh, pw + 2 * abs(px), ph + 2 * abs(py))
    return (plate.get("img"), (px / scale, -py / scale, pw / scale, ph / scale),
            (ix / scale, -iy / scale, iw / scale, ih / scale))


def load(path=MAP_FILE) -> SusuData:
    with Path(path).open(encoding="utf-8") as stream:
        data = json.load(stream)
    sizes = {key: value for keys, value in data["meta"]["nodeSizeMult"].items() for key in keys.split("/")}
    categories = [SusuCategory(c["key"], c["name"], c.get("icon"), [(s["key"], s["name"]) for s in c.get("subs") or ()],
                               c.get("dflt") == 1, sizes.get(c["key"], 1)) for c in data["categories"]]
    areas = {a["id"]: a["sceneId"] for a in data["map"]["areas"]}
    entities = list(_rows(data["entities"]))
    variants = list(_rows(data["variants"]))
    nodes = {(c["key"], sub): _node_style(node) for c in data["categories"]
             for sub, node in (c.get("node") or {}).items()}
    plates = {layer["img"] for c in data["categories"] for node in (c.get("node") or {}).values()
              for layer in node.get("layers") or () if layer.get("role") == "plate" and layer.get("img")}
    plates.update(r["iconBg"] for r in entities + variants if r.get("iconBg"))
    points = []
    category_keys = {c.key for c in categories}
    for category, table in data["spots"].items():
        if category not in category_keys:
            continue
        for row in _rows(table):
            if row.get("iconBg"):
                plates.add(row["iconBg"])
            scene = row.get("scene")
            region = REGIONS.get(scene if scene is not None else areas.get(row.get("area")))
            if region is None:
                continue
            entity = entities[row["e"]]
            style = variants[row["v"]] if isinstance(row.get("v"), int) else entity
            offset = 3072 if region == "xll" else 0
            sub = style.get("sub")
            if sub is None:
                sub = entity.get("sub")
            node = nodes.get((category, sub))
            if node is None:
                node = next((nodes[category, fam] for fam in style.get("fam") or ()
                             if (category, fam) in nodes), (None, (0, 0, 1, 1), (0, 0, .8, .8)))
            plate = row.get("iconBg") or style.get("iconBg") or entity.get("iconBg") or node[0]
            points.append(SusuPoint(row["sid"], entity["name"], category, sub,
                                    style["icon"] or entity["icon"], region, row["x"] + offset,
                                    row["y"] + offset, row.get("prereq") or None, plate, node[1], node[2]))
    result = SusuData(categories, points, sizes)
    result.plate_assets = plates
    return result

