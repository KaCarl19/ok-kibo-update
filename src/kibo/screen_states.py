"""Offline-only shadow checks for minimap, party slots and loading ornament frames.

The module never captures frames, sends input, or reads game state. Callers pass a
frame that they already own and receive immutable observations suitable for logs
and diagnostics. The checks are conservative and deliberately do not grant an
execution decision.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import numpy as np

from src.kibo.contracts import ABSORB_MODES, AbsorbObservation


FRAME_RATIO = 16 / 9
RATIO_TOLERANCE = 0.02
DEFAULT_BOXES = {
    "minimap": (0.00, 0.00, 0.29, 0.34),
    "party": (0.80, 0.12, 0.995, 0.62),
    "loading": (0.30, 0.20, 0.70, 0.80),
}


def _frame_array(frame: Any) -> np.ndarray | None:
    if frame is None:
        return None
    try:
        array = np.asarray(frame)
    except (TypeError, ValueError):
        return None
    if array.ndim not in (2, 3) or array.size == 0:
        return None
    if array.ndim == 3 and array.shape[2] < 1:
        return None
    if not np.issubdtype(array.dtype, np.number):
        return None
    return array


def _gray(frame: np.ndarray) -> np.ndarray:
    if frame.ndim == 2:
        gray = frame.astype(np.float32, copy=False)
    else:
        gray = frame[..., :3].astype(np.float32, copy=False).mean(axis=2)
    return np.nan_to_num(gray, nan=0.0, posinf=255.0, neginf=0.0)


def _frame_reason(frame: np.ndarray | None) -> str | None:
    if frame is None:
        return "empty_frame"
    height, width = frame.shape[:2]
    if height < 16 or width < 16:
        return "frame_too_small"
    if abs((width / height) - FRAME_RATIO) > RATIO_TOLERANCE:
        return "unsupported_aspect_ratio"
    gray = _gray(frame)
    if float(np.std(gray)) < 2.0 or float(np.count_nonzero(gray)) / gray.size < 0.01:
        return "low_quality_frame"
    return None


def _box_pixels(frame: np.ndarray, box: tuple[float, float, float, float] | None) -> tuple[int, int, int, int] | None:
    if box is None:
        return None
    if len(box) != 4 or any(not isinstance(value, (int, float)) for value in box):
        return None
    left, top, right, bottom = (float(value) for value in box)
    height, width = frame.shape[:2]
    if max(abs(left), abs(top), abs(right), abs(bottom)) <= 1.0:
        left, right = left * width, right * width
        top, bottom = top * height, bottom * height
    values = (left, top, right, bottom)
    if any(not np.isfinite(value) for value in values):
        return None
    x0, y0, x1, y1 = (round(value) for value in values)
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        return None
    return x0, y0, x1, y1


def _edge_density(gray: np.ndarray) -> float:
    if gray.shape[0] < 2 or gray.shape[1] < 2:
        return 0.0
    dx = np.abs(np.diff(gray, axis=1))
    dy = np.abs(np.diff(gray, axis=0))
    return float((np.count_nonzero(dx > 12) + np.count_nonzero(dy > 12)) / (dx.size + dy.size))


def _region_observation(
    frame: np.ndarray | None,
    *,
    feature_id: str,
    kind: str,
    box: tuple[float, float, float, float] | None,
    generation: int,
    frame_id: str | None,
    mode: str,
) -> AbsorbObservation:
    if mode == "off":
        return AbsorbObservation(feature_id, generation, "disabled", 0.0, frame_id, f"{kind}:off")
    reason = _frame_reason(frame)
    if reason is not None:
        return AbsorbObservation(feature_id, generation, "rejected", 0.0, frame_id, f"{kind}:{reason}")
    pixels = _box_pixels(frame, box)
    if pixels is None:
        return AbsorbObservation(feature_id, generation, "rejected", 0.0, frame_id, f"{kind}:invalid_box")
    x0, y0, x1, y1 = pixels
    crop = _gray(frame[y0:y1, x0:x1])
    if crop.size == 0:
        return AbsorbObservation(feature_id, generation, "rejected", 0.0, frame_id, f"{kind}:empty_region")
    contrast = float(np.std(crop))
    edges = _edge_density(crop)
    nonzero = float(np.count_nonzero(crop > 8) / crop.size)
    if contrast < 4.0 or nonzero < 0.03:
        return AbsorbObservation(feature_id, generation, "occluded", min(0.25, contrast / 16), frame_id, f"{kind}:low_signal")
    score = min(1.0, 0.45 * min(contrast / 32, 1.0) + 0.40 * min(edges / 0.22, 1.0) + 0.15 * nonzero)
    threshold = 0.34 if kind == "loading" else 0.30
    status = "visible" if score >= threshold else "uncertain"
    label = "ornament" if kind == "loading" else kind
    return AbsorbObservation(feature_id, generation, status, round(score, 4), frame_id, f"{label}:texture")


def observe_screen_states(
    frame: Any,
    *,
    generation: int = 0,
    frame_id: str | None = None,
    minimap_box: tuple[float, float, float, float] | None = None,
    party_box: tuple[float, float, float, float] | None = None,
    loading_box: tuple[float, float, float, float] | None = None,
    mode: str = "off",
) -> tuple[AbsorbObservation, AbsorbObservation, AbsorbObservation]:
    """Return minimap, party and loading shadow observations in fixed order.

    ``mode=off`` performs no image classification and returns disabled records.
    In other modes, a loading texture that coincides with visible map/party
    textures marks those records as ``conflict`` rather than accepting either
    state.
    """
    if mode not in ABSORB_MODES:
        raise ValueError("unsupported absorption mode")
    array = _frame_array(frame)
    minimap = _region_observation(array, feature_id="minimap_shadow", kind="minimap", box=minimap_box or DEFAULT_BOXES["minimap"], generation=generation, frame_id=frame_id, mode=mode)
    party = _region_observation(array, feature_id="party_shadow", kind="party", box=party_box or DEFAULT_BOXES["party"], generation=generation, frame_id=frame_id, mode=mode)
    loading = _region_observation(array, feature_id="loading_shadow", kind="loading", box=loading_box or DEFAULT_BOXES["loading"], generation=generation, frame_id=frame_id, mode=mode)
    if loading.status == "visible" and (minimap.status == "visible" or party.status == "visible"):
        if minimap.status == "visible":
            minimap = replace(minimap, status="conflict", detail="minimap:loading_conflict")
        if party.status == "visible":
            party = replace(party, status="conflict", detail="party:loading_conflict")
    return minimap, party, loading


__all__ = ["DEFAULT_BOXES", "observe_screen_states"]
