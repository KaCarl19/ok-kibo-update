"""Offline coordinator for absorption observations.

This module has no game, Qt, input, network, or persistence side effects.
Adapters publish immutable observations only when their feature is explicitly in
shadow or diagnostic mode.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Callable

from src.kibo.contract_config import load_absorb_config
from src.kibo.contracts import AbsorbFeatureConfig, AbsorbObservation


class AbsorbRuntime:
    """Bounded in-memory observation sink shared by offline adapters."""

    def __init__(
        self,
        configs: Iterable[AbsorbFeatureConfig] | Mapping[str, str] | None = None,
        *,
        max_observations: int = 128,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if type(max_observations) is not int or not 1 <= max_observations <= 4096:
            raise ValueError("max_observations must be in [1, 4096]")
        self._max_observations = max_observations
        self._clock = clock
        if isinstance(configs, Mapping):
            configs = load_absorb_config(configs)
        elif configs is None:
            configs = load_absorb_config()
        self._configs = {item.feature_id: item for item in configs}
        self._observations: list[AbsorbObservation] = []
        self._last_generation: dict[str, int] = {}

    def config(self, feature_id: str) -> AbsorbFeatureConfig:
        try:
            return self._configs[feature_id]
        except KeyError as exc:
            raise KeyError(f"unknown absorption feature: {feature_id}") from exc

    def enabled(self, feature_id: str) -> bool:
        return self.config(feature_id).mode != "off"

    def publish(self, observation: AbsorbObservation) -> AbsorbObservation | None:
        """Accept a current-generation observation, or discard it fail-closed."""

        config = self.config(observation.feature_id)
        if config.mode == "off":
            return None
        previous = self._last_generation.get(observation.feature_id, -1)
        if observation.generation < previous:
            return None
        self._last_generation[observation.feature_id] = observation.generation
        if self._clock is not None:
            # Keep the clock injectable without changing the public observation.
            self._clock()
        self._observations.append(observation)
        del self._observations[:-self._max_observations]
        return observation

    def publish_fields(
        self,
        feature_id: str,
        generation: int,
        status: str,
        confidence: float | None = None,
        *,
        frame_id: str | None = None,
        detail: str = "",
    ) -> AbsorbObservation | None:
        return self.publish(
            AbsorbObservation(feature_id, generation, status, confidence, frame_id, detail)
        )

    def snapshot(self) -> tuple[AbsorbObservation, ...]:
        return tuple(self._observations)

    def latest(self, feature_id: str) -> AbsorbObservation | None:
        self.config(feature_id)
        for observation in reversed(self._observations):
            if observation.feature_id == feature_id:
                return observation
        return None

    def clear(self) -> None:
        self._observations.clear()
        self._last_generation.clear()


__all__ = ["AbsorbRuntime"]
