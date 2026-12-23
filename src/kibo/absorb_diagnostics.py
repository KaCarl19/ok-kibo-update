"""Read-only composition of the offline absorption probes.

The route task may call this adapter with a frame and an anonymous location
sample it already owns.  The adapter only returns observations and keeps a
bounded in-memory runtime.  It never chooses a route, changes a target, or
emits an input command.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Callable

from src.kibo.absorb_runtime import AbsorbRuntime
from src.kibo.badge_probe import probe_badges
from src.kibo.contract_config import load_absorb_config
from src.kibo.contracts import ABSORB_FEATURES, ABSORB_MODES, AbsorbObservation
from src.kibo.progress_shadow import TargetProgress
from src.kibo.screen_states import observe_screen_states


class AbsorbDiagnostics:
    """Collect optional shadow observations without affecting execution."""

    def __init__(
        self,
        *,
        mode: str = "off",
        runtime: AbsorbRuntime | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if mode not in ABSORB_MODES:
            raise ValueError("unsupported absorption mode")
        self.mode = mode
        self.runtime = runtime or AbsorbRuntime(
            load_absorb_config({feature: mode for feature in ABSORB_FEATURES})
        )
        self._progress = TargetProgress(clock=clock) if clock is not None else TargetProgress()

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any] | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> "AbsorbDiagnostics":
        value = "off" if not config else config.get("旁路诊断模式", "off")
        if not isinstance(value, str) or value not in ABSORB_MODES:
            value = "off"
        return cls(mode=value, clock=clock)

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    def observe_frame(
        self,
        frame: Any,
        *,
        generation: int = 0,
        frame_id: str | None = None,
    ) -> tuple[AbsorbObservation, ...]:
        """Publish frame observations when the selected mode is enabled."""

        if not self.enabled:
            return ()
        observations: list[AbsorbObservation] = []
        if self.runtime.enabled("badge_probe"):
            for hit in probe_badges(frame, generation=generation, frame_id=frame_id):
                accepted = self.runtime.publish(hit.observation)
                if accepted is not None:
                    observations.append(accepted)
        screen_features = ("minimap_shadow", "party_shadow", "loading_shadow")
        if any(self.runtime.enabled(feature) for feature in screen_features):
            for observation in observe_screen_states(
                frame,
                generation=generation,
                frame_id=frame_id,
                mode=self.mode,
            ):
                accepted = self.runtime.publish(observation)
                if accepted is not None:
                    observations.append(accepted)
        return tuple(observations)

    def observe_progress(
        self,
        sample: float | Sequence[float],
        *,
        now: float | None = None,
        generation: int = 0,
        frame_id: str | None = None,
    ) -> AbsorbObservation | None:
        """Publish anonymous progress state, without recovery side effects."""

        if not self.runtime.enabled("stall_progress"):
            return None
        observation = self._progress.observe(
            sample,
            now=now,
            generation=generation,
            frame_id=frame_id,
        )
        return self.runtime.publish(observation)

    def reset_progress(
        self,
        *,
        generation: int = 0,
        now: float | None = None,
        frame_id: str | None = None,
    ) -> AbsorbObservation | None:
        if not self.runtime.enabled("stall_progress"):
            return None
        return self.runtime.publish(
            self._progress.reset(generation=generation, now=now, frame_id=frame_id)
        )

    def cancel_progress(
        self,
        *,
        now: float | None = None,
        frame_id: str | None = None,
    ) -> AbsorbObservation | None:
        if not self.runtime.enabled("stall_progress"):
            return None
        return self.runtime.publish(self._progress.cancel(now=now, frame_id=frame_id))

    def snapshot(self) -> tuple[AbsorbObservation, ...]:
        return self.runtime.snapshot()


__all__ = ["AbsorbDiagnostics"]
