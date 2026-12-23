"""Pure planner for one bounded mesh-entry smoke segment.

The planner is deliberately stricter than the full mesh planner.  It consumes
only a confirmed location snapshot and an explicitly selected transfer station
and returns a single two-point :class:`MeshRoutePlan`.  It never captures a
frame, opens a session, or sends input.
"""

from __future__ import annotations

import json
from math import dist, isfinite
from pathlib import Path
from typing import Any, Mapping

from src.kibo.contracts import MeshEntrySmokeRequest, MeshRouteLeg, MeshRoutePlan
from src.kibo.mesh_route_planner import _mesh_digest
from src.kibo.patrol_mesh import apc_local, apc_network
from src.kibo.patrol_mesh.apc_flight import Terrain


DEFAULT_AUDIT = (Path(__file__).resolve().parents[2]
                 / "user_data/terrain_local/incoming-scene-audit/scene-entry-audit.json")


def _blocked(request: MeshEntrySmokeRequest, reason: str,
             digest: str | None = None) -> MeshRoutePlan:
    return MeshRoutePlan(
        schema=1,
        region=request.region,
        mesh_version=request.mesh_version,
        mesh_digest=digest or _missing_digest(request.region, request.mesh_version),
        legs=(),
        executable=False,
        reason=reason,
    )


def _missing_digest(region: str, version: str) -> str:
    from hashlib import sha256

    return sha256(f"missing-entry:{region}:{version}".encode("utf-8")).hexdigest()


def _read_audit(path: str | Path) -> Mapping[str, Any]:
    path = Path(path)
    if not path.is_file():
        raise ValueError("scene entry audit is missing")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, Mapping):
        raise ValueError("scene entry audit is not an object")
    return value


def _audit_allows(audit: Mapping[str, Any], region: str, station: str,
                  version: str, digest: str) -> bool:
    if (audit.get("schema") != 1
            or audit.get("version") != version
            or Path(str(audit.get("mesh_root", ""))).name != version
            or audit.get("scene_binding_verified") is not True
            or audit.get("entry_mapping_verified") is not True
            or audit.get("bounded_entry_smoke_ready") is not True):
        return False
    item = audit.get("regions", {}).get(region) if isinstance(audit.get("regions"), Mapping) else None
    if (not isinstance(item, Mapping)
            or item.get("region") != region
            or item.get("mesh_digest") != digest
            or item.get("bounded_entry_smoke_ready") is not True):
        return False
    candidates = item.get("safe_entry_candidates")
    if not isinstance(candidates, list):
        return False
    selected = [candidate for candidate in candidates
                if isinstance(candidate, Mapping) and candidate.get("station") == station]
    if len(selected) != 1:
        return False
    entries = item.get("entries")
    if not isinstance(entries, list):
        return False
    entry = [row for row in entries
             if isinstance(row, Mapping) and row.get("sid") == station]
    return len(entry) == 1 and entry[0].get("surface_anchor_verified") is True


def _station(catalog: Any, region: str, station: str) -> Any:
    points = [point for point in getattr(catalog, "points", ())
              if getattr(point, "region", None) == region
              and getattr(point, "category", None) == "transfer"
              and getattr(point, "sid", None) == station
              and getattr(point, "sub", None) != "sceneBorderTransfer"]
    if len(points) != 1:
        raise ValueError("selected entry station is not unique")
    return points[0]


def _candidate(terrain: Any, catalog: Any, station: str) -> tuple[tuple[int, int], float]:
    cells = apc_network.nodes(terrain, terrain.volumes, catalog)
    caution = apc_network.caution_cells(terrain, catalog)
    groups = apc_network.components(apc_network.edges(cells, caution))
    entries = apc_network.entrances(terrain, catalog, cells, groups, caution)
    found = []
    for options in entries.values():
        for node, (gap, selected, height) in options.items():
            if selected == station:
                found.append((node, float(gap), float(height)))
    if len(found) != 1:
        raise ValueError("selected entry station has no unique candidate")
    node, _, entry_y = found[0]
    if not isfinite(entry_y):
        raise ValueError("selected entry height is invalid")
    return node, entry_y


def _surface_anchor(terrain: Any, point: Any) -> None:
    hits = terrain.mesh.hits(*terrain.mesh.world(float(point.x), float(point.y)))
    if (not hits or any(tag == 1 or not isfinite(float(height)) for height, tag in hits)
            or len({float(height) for height, _ in hits}) != 1):
        raise ValueError("selected entry has no unique surface anchor")


def _window(profile: Any) -> tuple[float, float]:
    spans = tuple(profile.bands)
    if not spans:
        raise ValueError("entry corridor has no altitude window")
    low = max(float(span[0]) for span in spans)
    high = min(float(span[1]) for span in spans)
    if not isfinite(low) or not isfinite(high) or not low < high:
        raise ValueError("entry corridor has no continuous altitude window")
    return low, high


def plan_mesh_entry_smoke(
    request: MeshEntrySmokeRequest,
    folder: str | Path,
    catalog: Any,
    *,
    audit_path: str | Path = DEFAULT_AUDIT,
) -> MeshRoutePlan:
    """Build one local entry plan and fail closed on every mismatch."""

    if not isinstance(request, MeshEntrySmokeRequest):
        raise TypeError("request must be MeshEntrySmokeRequest")
    if request.mesh_version != apc_local.VERSION:
        return _blocked(request, "mesh version mismatch")
    digest = None
    try:
        digest = _mesh_digest(Path(folder), request.region)
        audit = _read_audit(audit_path)
        if not _audit_allows(audit, request.region, request.station,
                             request.mesh_version, digest):
            return _blocked(request, "scene entry audit does not authorize this station", digest)
        terrain = apc_local.load(folder, request.region, catalog)
        point = _station(catalog, request.region, request.station)
        _surface_anchor(terrain, point)
        node, entry_y = _candidate(terrain, catalog, request.station)
        audited = [candidate for candidate in audit["regions"][request.region]["safe_entry_candidates"]
                   if isinstance(candidate, Mapping) and candidate.get("station") == request.station]
        if (len(audited) != 1
                or tuple(audited[0].get("node", ())) != tuple(node)
                or abs(float(audited[0].get("entry_y")) - entry_y) > 1e-3):
            return _blocked(request, "entry candidate differs from the audited candidate", digest)
        target = tuple(float(value) for value in apc_network.pixel(
            terrain.mesh, apc_network.world(node)))
        origin = tuple(float(value) for value in request.origin_pixel)
        station_pixel = (float(point.x), float(point.y))
        segment_m = dist(origin, target) * terrain.scale
        station_m = dist(origin, station_pixel) * terrain.scale
        if (segment_m > Terrain.max_segment + 1e-4
                or segment_m > request.max_distance_m
                or station_m > request.max_distance_m):
            return _blocked(
                request,
                "current location is outside the bounded entry radius: "
                f"station={station_m:.2f}m segment={segment_m:.2f}m "
                f"limit={request.max_distance_m:.2f}m",
                digest,
            )
        profile = terrain.profile(origin, target)
        window = _window(profile)
        if not window[0] <= entry_y <= window[1]:
            return _blocked(request, "selected entry height is outside the continuous corridor window", digest)
        executable = bool(request.risk_ack and request.allow_input)
        reason = "" if executable else "risk acknowledgement and input permission are required"
        leg = MeshRouteLeg(
            points=(
                {"x": origin[0], "y": origin[1], "scan": False, "entry_smoke": True},
                {"x": target[0], "y": target[1], "scan": False, "entry_smoke": True},
            ),
            altitude_window=window,
            visits=(),
        )
        return MeshRoutePlan(
            schema=1,
            region=request.region,
            mesh_version=request.mesh_version,
            mesh_digest=digest,
            legs=(leg,),
            executable=executable,
            reason=reason,
        )
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
        return _blocked(request, f"entry planning failed: {type(exc).__name__}", digest)


__all__ = ["DEFAULT_AUDIT", "plan_mesh_entry_smoke"]
