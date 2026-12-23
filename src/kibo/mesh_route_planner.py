"""Pure adapter from the local mesh solver to the public route contract.

The solver remains a read-only planner.  This module never captures a frame,
opens a session, or sends input.  A caller must pass the resulting immutable
plan through the route-task safety gates before it can become executable.
"""

from __future__ import annotations

from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Mapping

from src.kibo.contracts import (
    MESH_ROUTE_CONTRACT_VERSION,
    MeshRouteLeg,
    MeshRoutePlan,
    MeshRouteRequest,
)
from src.kibo.patrol_mesh import apc_local, apc_network
from src.kibo.target_height_evidence import load_target_levels
from src.kibo.validated_corridors import load_validated_corridors


class MeshRoutePlanningError(ValueError):
    """Raised only for malformed planner inputs or solver results."""


Solver = Callable[..., Mapping[str, Any]]


def _missing_digest(region: str, version: str) -> str:
    return sha256(f"missing:{region}:{version}".encode("utf-8")).hexdigest()


def _mesh_digest(folder: Path, region: str) -> str:
    """Return a deterministic digest for every verified mesh input file."""

    names = apc_local.FILES.get(region)
    if not names:
        raise MeshRoutePlanningError(f"unknown mesh region: {region}")
    digest = sha256()
    for name in sorted(names):
        path = folder / name
        if not path.is_file():
            raise MeshRoutePlanningError(f"missing mesh file: {name}")
        data = path.read_bytes()
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256(data).digest())
    return digest.hexdigest()


def _blocked(request: MeshRouteRequest, reason: str, digest: str | None = None) -> MeshRoutePlan:
    return MeshRoutePlan(
        schema=MESH_ROUTE_CONTRACT_VERSION,
        region=request.region,
        mesh_version=request.mesh_version,
        mesh_digest=digest or _missing_digest(request.region, request.mesh_version),
        legs=(),
        executable=False,
        reason=reason,
    )


def _node(value: Any) -> tuple[int, int]:
    if (not isinstance(value, (tuple, list)) or len(value) != 2
            or any(type(item) is not int for item in value)
            or not all(0 <= item for item in value)):
        raise MeshRoutePlanningError("solver returned an invalid mesh node")
    return int(value[0]), int(value[1])


def _window(spans: Any) -> tuple[float, float]:
    if not isinstance(spans, (tuple, list)) or not spans:
        raise MeshRoutePlanningError("solver returned no altitude spans")
    low, high = float("-inf"), float("inf")
    for span in spans:
        if (not isinstance(span, (tuple, list)) or len(span) < 2
                or type(span[0]) not in (int, float)
                or type(span[1]) not in (int, float)
                or not isfinite(float(span[0])) or not isfinite(float(span[1]))):
            raise MeshRoutePlanningError("solver returned an invalid altitude span")
        low = max(low, float(span[0]))
        high = min(high, float(span[1]))
    if not low < high:
        raise MeshRoutePlanningError("mesh leg has no continuous altitude window")
    return low, high


def _visits(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)):
        raise MeshRoutePlanningError("solver returned invalid visits")
    result: list[str] = []
    for visit in value:
        if not isinstance(visit, Mapping):
            raise MeshRoutePlanningError("solver returned an invalid visit")
        ids = visit.get("ids", ())
        if not isinstance(ids, (tuple, list)):
            raise MeshRoutePlanningError("solver returned invalid visit ids")
        for item in ids:
            if not isinstance(item, str) or not item.strip():
                raise MeshRoutePlanningError("solver returned an invalid target id")
            if item in result:
                raise MeshRoutePlanningError("solver assigned a target twice")
            result.append(item)
    return tuple(sorted(result))


def _leg(terrain: Any, raw: Mapping[str, Any]) -> MeshRouteLeg:
    nodes = raw.get("route")
    if not isinstance(nodes, (tuple, list)) or len(nodes) < 2:
        raise MeshRoutePlanningError("solver returned a short mesh leg")
    checked = tuple(_node(item) for item in nodes)
    if any(a == b for a, b in zip(checked, checked[1:])):
        raise MeshRoutePlanningError("solver returned duplicate adjacent mesh nodes")
    points = []
    for node in checked:
        try:
            x, y = apc_network.pixel(terrain.mesh, apc_network.world(node))
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise MeshRoutePlanningError("mesh node cannot be converted to map pixels") from exc
        if (not isfinite(float(x)) or not isfinite(float(y))
                or not (0 <= float(x) < 8192 and 0 <= float(y) < 8192)):
            raise MeshRoutePlanningError("mesh route point is outside the map")
        points.append({"x": float(x), "y": float(y), "node": node})
    return MeshRouteLeg(
        points=tuple(points),
        altitude_window=_window(raw.get("spans")),
        visits=_visits(raw.get("visits", ())),
    )


def plan_mesh_route(
    request: MeshRouteRequest,
    folder: str | Path,
    catalog: Any,
    *,
    solver: Solver | None = None,
) -> MeshRoutePlan:
    """Build one deterministic mesh plan, failing closed on any mismatch.

    ``solver`` is injectable for offline tests.  The production default is the
    local ``apc_network.solve`` implementation after ``apc_local.load`` has
    independently verified every mesh and volume file.
    """

    if not isinstance(request, MeshRouteRequest):
        raise TypeError("request must be MeshRouteRequest")
    folder = Path(folder)
    if request.mesh_version != apc_local.VERSION:
        return _blocked(request, "mesh version mismatch")
    if len(set(request.targets)) != len(request.targets):
        return _blocked(request, "duplicate requested target")
    try:
        digest = _mesh_digest(folder, request.region)
        terrain = apc_local.load(folder, request.region, catalog)
        solve = solver or apc_network.solve
        if solver is None:
            evidence_path = folder.parent / "incoming-scene-audit" / "target-height-evidence.json"
            target_levels = load_target_levels(
                evidence_path,
                region=request.region,
                mesh_version=request.mesh_version,
                mesh_digest=digest,
                catalog=catalog,
                mesh=terrain.mesh,
            )
            corridor_path = folder.parent / "incoming-scene-audit" / "validated-corridors.json"
            corridor_edges = ()
            if corridor_path.is_file():
                cells = apc_network.nodes(terrain, terrain.volumes, catalog)
                corridor_edges = load_validated_corridors(
                    corridor_path,
                    region=request.region,
                    mesh_version=request.mesh_version,
                    mesh_digest=digest,
                    terrain=terrain,
                    cells=cells,
                )
            result = solve(terrain, terrain.volumes, catalog,
                           target_levels=target_levels or None,
                           corridor_edges=corridor_edges)
        else:
            result = solve(terrain, terrain.volumes, catalog)
        if not isinstance(result, Mapping) or result.get("region") != request.region:
            raise MeshRoutePlanningError("solver returned the wrong region")
        if result.get("missing"):
            return _blocked(request, "mesh plan leaves targets uncovered", digest)
        legs = tuple(_leg(terrain, raw) for raw in result.get("legs", ()))
        if not legs:
            return _blocked(request, "solver returned no executable legs", digest)
        assigned = tuple(target for leg in legs for target in leg.visits)
        if len(set(assigned)) != len(assigned):
            raise MeshRoutePlanningError("solver assigned a target twice")
        if request.targets and not set(request.targets).issubset(assigned):
            return _blocked(request, "requested targets are not covered", digest)
        executable = bool(request.risk_ack and request.allow_input)
        reason = "" if executable else "risk acknowledgement and input permission are required"
        return MeshRoutePlan(
            schema=MESH_ROUTE_CONTRACT_VERSION,
            region=request.region,
            mesh_version=request.mesh_version,
            mesh_digest=digest,
            legs=legs,
            executable=executable,
            reason=reason,
        )
    except MeshRoutePlanningError:
        raise
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        return _blocked(request, f"mesh planning failed: {type(exc).__name__}", locals().get("digest"))


build_plan = plan_mesh_route


__all__ = ["MeshRoutePlanningError", "plan_mesh_route", "build_plan"]
