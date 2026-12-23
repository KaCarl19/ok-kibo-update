"""Validated defaults for the coordinator-owned public contracts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.kibo.contracts import ABSORB_FEATURES, AbsorbFeatureConfig, TimeoutConfig


ABSORB_MODE_KEY = "旁路诊断模式"

__all__ = [
    "DEFAULT_TIMEOUTS",
    "load_timeout_config",
    "DEFAULT_ABSORB_FEATURES",
    "load_absorb_config",
    "ABSORB_MODE_KEY",
]


DEFAULT_TIMEOUTS = TimeoutConfig()

DEFAULT_ABSORB_FEATURES = tuple(
    AbsorbFeatureConfig(feature_id) for feature_id in sorted(ABSORB_FEATURES)
)


def load_absorb_config(overrides: Mapping[str, Any] | None = None) -> tuple[AbsorbFeatureConfig, ...]:
    """Return validated read-only absorption modes, all off by default."""

    if not overrides:
        return DEFAULT_ABSORB_FEATURES
    unknown = set(overrides) - ABSORB_FEATURES
    if unknown:
        names = ", ".join(sorted(str(name) for name in unknown))
        raise KeyError(f"unknown absorption features: {names}")
    modes = {item.feature_id: item.mode for item in DEFAULT_ABSORB_FEATURES}
    modes.update(overrides)
    return tuple(AbsorbFeatureConfig(feature_id, modes[feature_id])
                 for feature_id in sorted(ABSORB_FEATURES))


def load_timeout_config(overrides: Mapping[str, Any] | None = None) -> TimeoutConfig:
    """Return validated phase limits without mutating application config."""

    if not overrides:
        return DEFAULT_TIMEOUTS
    allowed = {
        "start_timeout",
        "registration_timeout",
        "probe_timeout",
        "refresh_timeout",
    }
    unknown = set(overrides) - allowed
    if unknown:
        names = ", ".join(sorted(str(name) for name in unknown))
        raise KeyError(f"unknown timeout fields: {names}")
    values = {
        name: getattr(DEFAULT_TIMEOUTS, name)
        for name in allowed
    }
    values.update(overrides)
    return TimeoutConfig(**values)

