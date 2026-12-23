"""Fail-closed gate for executable mesh plans.

The planner is intentionally independent from the scene audit so it remains
useful for offline diagnostics.  This module is the small boundary used by the
task before a mesh plan can reach the input layer.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from src.kibo.mesh_route_planner import _mesh_digest


DEFAULT_AUDIT = (
    Path(__file__).resolve().parents[2]
    / "user_data/terrain_local/incoming-scene-audit/scene-entry-audit.json"
)


def _blocked(reason: str) -> tuple[bool, str]:
    return False, reason


def check_mesh_audit(
    path: str | Path,
    *,
    region: str,
    mesh_version: str,
    mesh_digest: str,
) -> tuple[bool, str]:
    """Check that the current scene audit authorizes a full mesh route.

    This function never changes the audit or mesh files.  Every malformed,
    missing, stale, cross-region, or incomplete report fails closed.
    """

    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _blocked("场景审计报告缺失或无法读取")
    if not isinstance(report, Mapping):
        return _blocked("场景审计报告格式无效")
    if str(report.get("version", "")) != str(mesh_version):
        return _blocked("场景审计版本与网格版本不一致")
    if report.get("safe_test_ready") is not True:
        return _blocked("场景审计尚未达到完整网格安全门")
    if report.get("scene_binding_verified") is not True:
        return _blocked("场景绑定审计未通过")
    if report.get("entry_mapping_verified") is not True:
        return _blocked("传送入口映射审计未通过")
    regions = report.get("regions")
    if not isinstance(regions, Mapping):
        return _blocked("场景审计缺少区域记录")
    item = regions.get(region)
    if not isinstance(item, Mapping) or item.get("region") != region:
        return _blocked("场景审计缺少当前区域记录")
    if item.get("mesh_digest") != mesh_digest:
        return _blocked("场景审计摘要与当前计划不一致")
    for key in ("entry_mapping_verified", "surface_anchor_verified", "bounded_entry_smoke_ready"):
        if item.get(key) is not True:
            return _blocked(f"当前区域未通过{key}审计")
    return True, ""


def check_mesh_snapshot(
    folder: str | Path,
    *,
    region: str,
    mesh_version: str,
    mesh_digest: str,
) -> tuple[bool, str]:
    """Recompute the local mesh digest before execution or a new mesh segment."""

    try:
        digest = _mesh_digest(Path(folder), region)
    except (OSError, KeyError, TypeError, ValueError):
        return _blocked("当前网格文件缺失或无法读取")
    if digest != mesh_digest:
        return _blocked("当前网格摘要已变化，停止执行")
    return True, ""


__all__ = ["DEFAULT_AUDIT", "check_mesh_audit", "check_mesh_snapshot"]
