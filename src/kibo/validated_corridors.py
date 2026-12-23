"""Read-only, mesh-bound short-corridor evidence.

The artifact handled here is a diagnostic supplement.  Every edge is checked
again against the current terrain profile before it is returned to the solver.
It cannot change execution permissions or turn an incomplete mesh plan into a
full-map plan.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

from src.kibo.patrol_mesh import apc_network
from src.kibo.patrol_mesh.apc_flight import Hold


SCHEMA = 1
DEFAULT_REPORT = "validated-corridors.json"
MAX_EDGE_M = 45.0
MIN_WINDOW_M = 3.0


def _node(value: Any) -> tuple[int, int] | None:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(item) is not int for item in value)):
        return None
    return int(value[0]), int(value[1])


def _joint(values: Iterable[tuple[float, float]]) -> tuple[float, float] | None:
    ranges = tuple(values)
    if not ranges:
        return None
    low = max(item[0] for item in ranges)
    high = min(item[1] for item in ranges)
    if not all(math.isfinite(item) for item in (low, high)) or high - low < MIN_WINDOW_M:
        return None
    return float(low), float(high)


def profile_joint(terrain: Any, cells: Mapping[tuple[int, int], tuple[float, float]],
                  a: tuple[int, int], b: tuple[int, int]) -> tuple[float, float] | None:
    """Return the conservative common window for one current-mesh edge."""

    if a == b or a not in cells or b not in cells:
        return None
    wa, wb = apc_network.world(a), apc_network.world(b)
    distance = math.dist(wa, wb) * float(terrain.scale)
    if not math.isfinite(distance) or distance > MAX_EDGE_M + 1e-4:
        return None
    try:
        start = apc_network.pixel(terrain.mesh, wa)
        end = apc_network.pixel(terrain.mesh, wb)
        profile = terrain.profile(start, end)
    except (Hold, AttributeError, TypeError, ValueError, OverflowError):
        return None
    vertical = tuple(profile.vertical)
    for band in profile.bands:
        joint = _joint((cells[a], cells[b], tuple(band), *vertical))
        if joint is not None:
            return joint
    return None


def _region_report(data: Mapping[str, Any], region: str) -> Mapping[str, Any] | None:
    regions = data.get("regions")
    if isinstance(regions, Mapping):
        value = regions.get(region)
        return value if isinstance(value, Mapping) else None
    return data


def _matches_header(data: Mapping[str, Any], report: Mapping[str, Any], *,
                    region: str, mesh_version: str, mesh_digest: str) -> bool:
    return (data.get("schema") == SCHEMA
            and str(report.get("region", region)) == region
            and str(report.get("mesh_version", data.get("mesh_version"))) == str(mesh_version)
            and report.get("mesh_digest") == mesh_digest)


def load_validated_corridors(path: str | Path, *, region: str, mesh_version: str,
                             mesh_digest: str, terrain: Any,
                             cells: Mapping[tuple[int, int], tuple[float, float]]) -> tuple[tuple[tuple[int, int], tuple[int, int], tuple[float, float]], ...]:
    """Load only individually revalidated, current-mesh corridor edges."""

    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(data, Mapping):
        return ()
    report = _region_report(data, region)
    if report is None or not _matches_header(
            data, report, region=region, mesh_version=mesh_version, mesh_digest=mesh_digest):
        return ()
    raw_edges = report.get("edges")
    if not isinstance(raw_edges, list):
        return ()
    result = []
    seen: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    for raw in raw_edges:
        if not isinstance(raw, Mapping):
            continue
        a, b = _node(raw.get("a")), _node(raw.get("b"))
        if a is None or b is None or a == b:
            continue
        key = (a, b) if a < b else (b, a)
        if key in seen:
            continue
        joint = profile_joint(terrain, cells, a, b)
        if joint is None:
            continue
        seen.add(key)
        result.append((a, b, joint))
    return tuple(result)


def _candidate_components(terrain: Any, volumes: Any, catalog: Any,
                          target_levels: Mapping[str, tuple[float, ...]]) -> tuple[
                              Mapping[tuple[int, int], tuple[float, float]],
                              Mapping[tuple[int, int], tuple[int, int]],
                              set[tuple[int, int]],
                              set[tuple[int, int]]]:
    """Return cells, component labels, entry components and target components."""

    cells = apc_network.nodes(terrain, volumes, catalog)
    caution = apc_network.caution_cells(terrain, catalog)
    graph = apc_network.edges(cells, caution)
    groups = apc_network.components(graph)
    entry_components = set(apc_network.entrances(terrain, catalog, cells, groups, caution))
    points = {
        point.sid: terrain.mesh.world(point.x, point.y)
        for point in catalog.points
        if point.region == terrain.region and point.category == "kiboHabitat"
    }
    levels = {
        sid: tuple(target_levels.get(sid, terrain.mesh.levels(*point)))
        for sid, point in points.items()
    }
    target_sets = apc_network.cover_sets(terrain.mesh, cells, points, levels)
    result = apc_network.solve(terrain, volumes, catalog, target_levels=target_levels)
    missing = set(result.get("missing", ()))
    target_components = {
        groups[cell]
        for cell, ids in target_sets.items()
        if any(target in missing for target in ids)
    }
    return cells, groups, entry_components, target_components


def discover_validated_corridors(terrain: Any, volumes: Any, catalog: Any,
                                 target_levels: Mapping[str, tuple[float, ...]]) -> list[dict[str, Any]]:
    """Discover a bounded set of mesh-profile-validated component bridges.

    This is an offline audit helper.  It records one nearest successful edge
    per interesting component pair.  It never claims the set is exhaustive.
    """

    cells, groups, entry_components, target_components = _candidate_components(
        terrain, volumes, catalog, target_levels
    )
    interesting = entry_components | target_components
    component_cells = {component: [] for component in interesting}
    for cell, component in groups.items():
        if component in component_cells:
            component_cells[component].append(cell)
    radius = math.ceil(MAX_EDGE_M / (8.0 * float(terrain.scale)))
    candidates: dict[tuple[Any, Any], list[tuple[float, tuple[int, int], tuple[int, int]]]] = {}
    for component, cells_in_component in component_cells.items():
        if component in entry_components:
            continue
        by_other: dict[Any, list[tuple[float, tuple[int, int], tuple[int, int]]]] = {}
        for cell in cells_in_component:
            x, z = cell
            for dx in range(-radius, radius + 1):
                for dz in range(-radius, radius + 1):
                    other = (x + dx, z + dz)
                    if other not in cells or groups.get(other) in (None, component):
                        continue
                    other_component = groups[other]
                    if other_component not in interesting:
                        continue
                    distance = math.hypot(dx, dz) * 8.0 * float(terrain.scale)
                    if distance <= MAX_EDGE_M + 1e-4:
                        by_other.setdefault(other_component, []).append((distance, other, cell))
        for other_component, values in by_other.items():
            candidates[(component, other_component)] = sorted(values)[:200]

    chosen: dict[tuple[tuple[int, int], tuple[int, int]], dict[str, Any]] = {}
    for values in candidates.values():
        for distance, a, b in values:
            joint = profile_joint(terrain, cells, a, b)
            if joint is None:
                continue
            key = (a, b) if a < b else (b, a)
            chosen.setdefault(key, {
                "a": list(a),
                "b": list(b),
                "distance_m": round(float(distance), 6),
                "joint": [round(joint[0], 6), round(joint[1], 6)],
            })
            break
    return [chosen[key] for key in sorted(chosen)]


__all__ = [
    "DEFAULT_REPORT",
    "MAX_EDGE_M",
    "MIN_WINDOW_M",
    "discover_validated_corridors",
    "load_validated_corridors",
    "profile_joint",
]
