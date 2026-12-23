"""Fail-closed loader for same-version target-height evidence.

The evidence is a read-only diagnostic artifact generated from the reference
project's version-bound object tables.  It can supply a target Y when a
catalogue marker falls exactly in a nav-mesh hole.  It never changes the mesh
or grants execution permission.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping


DEFAULT_EVIDENCE = (
    Path(__file__).resolve().parents[2]
    / "user_data/terrain_local/incoming-scene-audit/target-height-evidence.json"
)
SCHEMA = 1
MAX_DISTANCE_M = 1.0


def _invalid() -> dict[str, tuple[float, ...]]:
    return {}


def load_target_levels(
    path: str | Path,
    *,
    region: str,
    mesh_version: str,
    mesh_digest: str,
    catalog: Any,
    mesh: Any,
) -> dict[str, tuple[float, ...]]:
    """Load validated target heights for one region, or return an empty map.

    Missing and malformed evidence deliberately behaves like absent evidence.
    The caller therefore keeps the original mesh-only result and fail-closed
    behavior when the artifact is unavailable or stale.
    """

    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _invalid()
    if not isinstance(report, Mapping) or report.get("schema") != SCHEMA:
        return _invalid()
    if str(report.get("version", "")) != str(mesh_version):
        return _invalid()
    regions = report.get("regions")
    if not isinstance(regions, Mapping):
        return _invalid()
    item = regions.get(region)
    if not isinstance(item, Mapping) or item.get("region") != region:
        return _invalid()
    if item.get("mesh_digest") != mesh_digest:
        return _invalid()
    raw_entries = item.get("entries")
    if not isinstance(raw_entries, list):
        return _invalid()

    points = {
        point.sid: point
        for point in getattr(catalog, "points", ())
        if getattr(point, "category", None) == "kiboHabitat"
        and getattr(point, "region", None) == region
    }
    result: dict[str, tuple[float, ...]] = {}
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            return _invalid()
        sid = entry.get("sid")
        if not isinstance(sid, str) or sid not in points or sid in result:
            return _invalid()
        if entry.get("unique") is not True:
            continue
        try:
            distance = float(entry["distance_m"])
            x = float(entry["x"])
            z = float(entry["z"])
            height = float(entry["y"])
        except (KeyError, TypeError, ValueError):
            return _invalid()
        if (not all(math.isfinite(value) for value in (distance, x, z, height))
                or distance < 0 or distance > MAX_DISTANCE_M):
            return _invalid()
        point = points[sid]
        try:
            expected_x, expected_z = mesh.world(point.x, point.y)
        except (AttributeError, TypeError, ValueError, OverflowError):
            return _invalid()
        if math.hypot(expected_x - x, expected_z - z) > MAX_DISTANCE_M:
            return _invalid()
        result[sid] = (height,)
    return result


__all__ = ["DEFAULT_EVIDENCE", "MAX_DISTANCE_M", "SCHEMA", "load_target_levels"]
