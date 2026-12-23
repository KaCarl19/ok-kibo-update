"""Offline target-progress shadow diagnostics.

The adapter consumes anonymous numeric samples only. It has no game, file, UI,
or input dependency and always emits a non-executable observation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import time
from typing import Callable

from src.kibo.contracts import AbsorbObservation


_FEATURE = "stall_progress"


@dataclass(frozen=True, slots=True)
class ProgressState:
    """Immutable snapshot useful for tests and read-only diagnostics."""

    generation: int
    best_distance_m: float | None
    last_point: tuple[float, float] | None
    last_progress_at: float | None
    samples: int
    cancelled: bool


class TargetProgress:
    """Track deterministic progress without issuing recovery actions.

    A numeric sample means remaining distance in metres. A two-number sequence
    means an anonymous x/y point and movement between points is treated as
    progress. ``now`` is injectable so callers and tests never need wall-clock
    sleeps.
    """

    def __init__(
        self,
        *,
        stall_after_s: float = 30.0,
        improvement_epsilon_m: float = 0.5,
        movement_epsilon_m: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        for name, value in {
            "stall_after_s": stall_after_s,
            "improvement_epsilon_m": improvement_epsilon_m,
            "movement_epsilon_m": movement_epsilon_m,
        }.items():
            if type(value) not in (int, float) or not math.isfinite(float(value)) or value <= 0:
                raise ValueError(f"{name} must be positive")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.stall_after_s = float(stall_after_s)
        self.improvement_epsilon_m = float(improvement_epsilon_m)
        self.movement_epsilon_m = float(movement_epsilon_m)
        self._clock = clock
        self._generation = 0
        self._best_distance: float | None = None
        self._last_point: tuple[float, float] | None = None
        self._last_progress_at: float | None = None
        self._last_time: float | None = None
        self._samples = 0
        self._cancelled = False

    @property
    def state(self) -> ProgressState:
        return ProgressState(
            self._generation,
            self._best_distance,
            self._last_point,
            self._last_progress_at,
            self._samples,
            self._cancelled,
        )

    def reset(self, *, generation: int | None = None, now: float | None = None,
              frame_id: str | None = None) -> AbsorbObservation:
        if generation is None:
            generation = self._generation
        self._validate_generation(generation)
        timestamp = self._time(now)
        self._generation = generation
        self._best_distance = None
        self._last_point = None
        self._last_progress_at = timestamp
        self._last_time = timestamp
        self._samples = 0
        self._cancelled = False
        return self._observation("reset", frame_id, "progress state reset")

    def cancel(self, *, now: float | None = None,
               frame_id: str | None = None) -> AbsorbObservation:
        timestamp = self._time(now)
        self._last_time = timestamp
        self._cancelled = True
        return self._observation("cancelled", frame_id, "cancelled by caller")

    def observe(
        self,
        sample: float | Sequence[float],
        *,
        now: float | None = None,
        generation: int = 0,
        frame_id: str | None = None,
    ) -> AbsorbObservation:
        self._validate_generation(generation)
        timestamp = self._time(now)
        if self._cancelled:
            self._last_time = timestamp
            return self._observation("cancelled", frame_id, "cancelled by caller")
        if generation != self._generation:
            self._generation = generation
            self._best_distance = None
            self._last_point = None
            self._last_progress_at = timestamp
            self._samples = 0
        if self._last_progress_at is None:
            self._last_progress_at = timestamp
        kind, value = self._coerce_sample(sample)
        self._samples += 1
        self._last_time = timestamp
        if kind == "distance":
            distance = value
            if self._best_distance is None:
                self._best_distance = distance
                self._last_progress_at = timestamp
                return self._observation("initial", frame_id, f"distance={distance:.3f}")
            if distance <= self._best_distance - self.improvement_epsilon_m:
                self._best_distance = distance
                self._last_progress_at = timestamp
                return self._observation("progress", frame_id, f"distance={distance:.3f}")
            return self._stalled_or_holding(timestamp, frame_id)

        point = value
        if self._last_point is None:
            self._last_point = point
            self._last_progress_at = timestamp
            return self._observation("initial", frame_id, f"point={point!r}")
        moved = math.dist(self._last_point, point)
        if moved >= self.movement_epsilon_m:
            self._last_point = point
            self._last_progress_at = timestamp
            return self._observation("progress", frame_id, f"moved={moved:.3f}")
        return self._stalled_or_holding(timestamp, frame_id)

    def _stalled_or_holding(self, timestamp: float, frame_id: str | None) -> AbsorbObservation:
        anchor = timestamp if self._last_progress_at is None else self._last_progress_at
        elapsed = max(0.0, timestamp - anchor)
        if elapsed >= self.stall_after_s:
            return self._observation("stalled", frame_id, f"no progress for {elapsed:.3f}s")
        return self._observation("holding", frame_id, f"no progress for {elapsed:.3f}s")

    def _observation(self, status: str, frame_id: str | None, detail: str) -> AbsorbObservation:
        return AbsorbObservation(_FEATURE, self._generation, status, 1.0, frame_id, detail)

    def _time(self, now: float | None) -> float:
        timestamp = self._clock() if now is None else now
        if type(timestamp) not in (int, float) or not math.isfinite(float(timestamp)):
            raise ValueError("now must be a finite number")
        timestamp = float(timestamp)
        if self._last_time is not None and timestamp < self._last_time:
            raise ValueError("now cannot move backwards")
        return timestamp

    @staticmethod
    def _validate_generation(generation: int) -> None:
        if type(generation) is not int or generation < 0:
            raise ValueError("generation must be a non-negative integer")

    @staticmethod
    def _coerce_sample(sample: float | Sequence[float]) -> tuple[str, float | tuple[float, float]]:
        if type(sample) in (int, float):
            value = float(sample)
            if not math.isfinite(value) or value < 0:
                raise ValueError("distance sample must be finite and non-negative")
            return "distance", value
        if isinstance(sample, Sequence) and not isinstance(sample, (str, bytes, bytearray)):
            if len(sample) != 2:
                raise ValueError("point sample must contain two values")
            values = tuple(sample)
            if any(type(item) not in (int, float) or not math.isfinite(float(item)) for item in values):
                raise ValueError("point sample must contain finite numbers")
            return "point", (float(values[0]), float(values[1]))
        raise TypeError("sample must be a distance or a two-value point")


__all__ = ["ProgressState", "TargetProgress"]
