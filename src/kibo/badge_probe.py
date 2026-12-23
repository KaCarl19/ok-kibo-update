"""Offline badge-shadow probe.

This module only classifies pixels from a supplied frame.  It never captures a
frame, opens a window, writes a record, or emits an input command.  The result
is an observation for a caller that may decide to keep it as a shadow note.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import numpy as np

from src.kibo.contracts import AbsorbObservation


FEATURE_ID = "badge_probe"
_RATIO = 16.0 / 9.0
_RATIO_TOLERANCE = 0.035
_MAX_SIDE = 512
_MIN_BRIGHTNESS = 145.0
_MIN_CHROMA = 26.0


@dataclass(frozen=True, slots=True)
class BadgeHit:
    """One deduplicated badge candidate in original-frame coordinates."""

    box: tuple[int, int, int, int]
    score: float
    observation: AbsorbObservation


def _frame_array(frame: Any) -> np.ndarray | None:
    try:
        array = np.asarray(frame)
    except (TypeError, ValueError):
        return None
    if array.ndim != 3 or array.shape[2] < 3:
        return None
    height, width = array.shape[:2]
    if height < 9 or width < 16 or abs(width / height - _RATIO) > _RATIO_TOLERANCE:
        return None
    if not np.issubdtype(array.dtype, np.number):
        return None
    if not np.isfinite(array[..., :3]).all():
        return None
    return array[..., :3]


def _sample(array: np.ndarray) -> tuple[np.ndarray, float, float]:
    height, width = array.shape[:2]
    scale = min(1.0, _MAX_SIDE / max(height, width))
    if scale == 1.0:
        return array.astype(np.float32, copy=False), 1.0, 1.0
    out_h = max(1, round(height * scale))
    out_w = max(1, round(width * scale))
    ys = np.linspace(0, height - 1, out_h).astype(int)
    xs = np.linspace(0, width - 1, out_w).astype(int)
    return array[np.ix_(ys, xs)].astype(np.float32, copy=False), width / out_w, height / out_h


def _components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """Return connected components as x, y, width, height, area."""

    height, width = mask.shape
    seen = np.zeros(mask.shape, dtype=bool)
    found: list[tuple[int, int, int, int, int]] = []
    for y in range(height):
        for x in range(width):
            if not mask[y, x] or seen[y, x]:
                continue
            stack = [(x, y)]
            seen[y, x] = True
            points: list[tuple[int, int]] = []
            while stack:
                px, py = stack.pop()
                points.append((px, py))
                for nx in range(max(0, px - 1), min(width, px + 2)):
                    for ny in range(max(0, py - 1), min(height, py + 2)):
                        if not seen[ny, nx] and mask[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((nx, ny))
            xs = [point[0] for point in points]
            ys = [point[1] for point in points]
            found.append((min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1, len(points)))
    return found


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    overlap = max(0, right - left) * max(0, bottom - top)
    union = aw * ah + bw * bh - overlap
    return overlap / union if union else 0.0


def _deduplicate(hits: list[BadgeHit]) -> tuple[BadgeHit, ...]:
    kept: list[BadgeHit] = []
    for hit in sorted(hits, key=lambda item: item.score, reverse=True):
        if any(_iou(hit.box, prior.box) >= 0.25 for prior in kept):
            continue
        kept.append(hit)
    return tuple(kept)


def probe_badges(
    frame: Any,
    *,
    generation: int = 0,
    frame_id: str | None = None,
    threshold: float = 0.52,
) -> tuple[BadgeHit, ...]:
    """Return bright, chromatic badge candidates from a 16:9 frame.

    The detector is intentionally conservative and is a shadow diagnostic.  A
    malformed frame or invalid threshold produces no candidates.  Multiple
    overlapping components are collapsed to the highest-scoring candidate.
    """

    if type(generation) is not int or generation < 0:
        return ()
    if type(threshold) not in (int, float) or not math.isfinite(float(threshold)):
        return ()
    threshold = float(threshold)
    if not 0.0 <= threshold <= 1.0:
        return ()
    array = _frame_array(frame)
    if array is None:
        return ()
    sample, sx, sy = _sample(array)
    brightness = sample.mean(axis=2)
    chroma = sample.max(axis=2) - sample.min(axis=2)
    mask = (brightness >= _MIN_BRIGHTNESS) & (chroma >= _MIN_CHROMA)
    minimum_area = max(2, int(mask.size * 0.00002))
    hits: list[BadgeHit] = []
    for x, y, width, height, area in _components(mask):
        if area < minimum_area or area > mask.size * 0.08:
            continue
        if width < 2 or height < 2 or width > height * 5 or height > width * 5:
            continue
        region_brightness = float(brightness[y:y + height, x:x + width][mask[y:y + height, x:x + width]].mean())
        region_chroma = float(chroma[y:y + height, x:x + width][mask[y:y + height, x:x + width]].mean())
        compactness = min(1.0, area / max(1, width * height))
        score = min(1.0, 0.45 * region_brightness / 255.0 + 0.35 * region_chroma / 255.0 + 0.20 * compactness)
        if score < threshold:
            continue
        box = (round(x * sx), round(y * sy), max(1, round(width * sx)), max(1, round(height * sy)))
        observation = AbsorbObservation(
            FEATURE_ID,
            generation,
            "candidate",
            score,
            frame_id,
            f"bbox={box[0]},{box[1]},{box[2]},{box[3]}",
        )
        hits.append(BadgeHit(box, score, observation))
    return _deduplicate(hits)


__all__ = ["BadgeHit", "FEATURE_ID", "probe_badges"]
