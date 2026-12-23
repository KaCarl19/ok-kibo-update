"""Coordinator-owned public contracts for offline ok-kibo adapters.

The types in this module deliberately contain no Qt, game, socket, or input
side effects. Adapter modules may translate existing implementation objects to
these records while preserving their historical call signatures.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Mapping, Protocol


CONTRACT_VERSION = 1
MESH_ROUTE_CONTRACT_VERSION = 1
ABSORB_CONTRACT_VERSION = 1
ABSORB_FEATURES = frozenset({"badge_probe", "minimap_shadow", "party_shadow", "loading_shadow", "stall_progress"})
ABSORB_MODES = frozenset({"off", "shadow", "diagnostic"})

__all__ = [
    "CONTRACT_VERSION",
    "MESH_ROUTE_CONTRACT_VERSION",
    "ABSORB_CONTRACT_VERSION",
    "ABSORB_FEATURES",
    "ABSORB_MODES",
    "MapSnapshot",
    "MapEvent",
    "FlightRoutePlan",
    "PatrolRoutePlan",
    "RegionPlanFailure",
    "AgentRegistration",
    "AgentReceipt",
    "WorkerLifecycle",
    "TimeoutConfig",
    "MeshRouteRequest",
    "MeshEntrySmokeRequest",
    "MeshRouteLeg",
    "MeshRoutePlan",
    "AbsorbFeatureConfig",
    "AbsorbObservation",
    "AbsorbProvenance",
]


@dataclass(frozen=True, slots=True)
class MapSnapshot:
    """Immutable read-only location state delivered to consumers."""

    session_id: str | None
    generation: int
    region: str | None
    x: float | None
    y: float | None
    heading: float | None
    captured_at: float | None
    frame_id: str | None
    located: bool
    stale_reason: str | None = None
    mounted: bool | None = None
    notice: str | None = None
    score: float | None = None
    m_per_px: float | None = None
    provisional: bool | None = None


@dataclass(frozen=True, slots=True)
class MapEvent:
    """A state notification with the generation that produced it."""

    name: str
    generation: int
    snapshot: MapSnapshot | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FlightRoutePlan:
    """Read-only flight route representation for diagnostics and previews."""

    route_id: str
    region: str
    waypoints: tuple[Mapping[str, Any], ...] = ()
    source_digest: str | None = None


@dataclass(frozen=True, slots=True)
class PatrolRoutePlan:
    """Read-only patrol route representation."""

    route_id: str
    region: str
    points: tuple[Mapping[str, Any], ...] = ()
    source_digest: str | None = None


@dataclass(frozen=True, slots=True)
class RegionPlanFailure:
    """Stable per-region diagnostic returned by isolated preview planning."""

    region: str
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class AgentRegistration:
    """A project-scoped child-session registration snapshot."""

    agent_file: str
    session_id: str
    pid: int
    started_at: float | None
    elevated: bool
    registration_generation: int = 0


@dataclass(frozen=True, slots=True)
class AgentReceipt:
    """A request result scoped to a session and request generation."""

    request_id: str
    session_id: str
    registration_generation: int
    status: str
    error_type: str | None = None
    detail: str | None = None


class WorkerLifecycle(Protocol):
    """Minimum lifecycle required by UI and background adapters."""

    def cancel(self) -> None:
        """Request cooperative cancellation."""

    def retire(self, timeout_ms: int) -> bool:
        """Stop and release the worker within a bounded wait."""

    def is_alive(self) -> bool:
        """Report whether the worker still owns execution resources."""


@dataclass(frozen=True, slots=True)
class TimeoutConfig:
    """Positive phase-specific limits shared by cold-start adapters."""

    start_timeout: float = 60.0
    registration_timeout: float = 30.0
    probe_timeout: float = 3.0
    refresh_timeout: float = 5.0

    def __post_init__(self) -> None:
        values = {
            "start_timeout": self.start_timeout,
            "registration_timeout": self.registration_timeout,
            "probe_timeout": self.probe_timeout,
            "refresh_timeout": self.refresh_timeout,
        }
        for name, value in values.items():
            if type(value) not in (int, float) or not math.isfinite(float(value)) or value <= 0:
                raise ValueError(f"{name} must be positive")


@dataclass(frozen=True, slots=True)
class MeshRouteRequest:
    """Coordinator-owned request for a mesh route.

    The request is data only. It carries the authorization facts needed by the
    planner without granting it an input channel.
    """

    region: str
    targets: tuple[str, ...] = ()
    mesh_version: str = ""
    risk_ack: bool = False
    allow_input: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.region, str) or not self.region.strip():
            raise ValueError("region must be a non-empty string")
        if not isinstance(self.targets, tuple) or any(
            not isinstance(item, str) or not item.strip() for item in self.targets
        ):
            raise ValueError("targets must be a tuple of non-empty strings")
        if not isinstance(self.mesh_version, str) or not self.mesh_version.strip():
            raise ValueError("mesh_version must be a non-empty string")
        if type(self.risk_ack) is not bool or type(self.allow_input) is not bool:
            raise ValueError("risk_ack and allow_input must be bool")


@dataclass(frozen=True, slots=True)
class MeshEntrySmokeRequest:
    """Bounded request for one local entry smoke segment.

    The planner receives a pre-confirmed location snapshot and may only return
    a two-point plan to one selected transfer station.  It never owns an input
    channel.  ``max_distance_m`` has a hard upper bound so callers cannot turn
    this request into a short full-map route by configuration alone.
    """

    region: str
    station: str
    origin_pixel: tuple[float, float]
    mesh_version: str
    risk_ack: bool = False
    allow_input: bool = False
    max_distance_m: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.region, str) or not self.region.strip():
            raise ValueError("region must be a non-empty string")
        if not isinstance(self.station, str) or not self.station.strip():
            raise ValueError("station must be a non-empty string")
        if (not isinstance(self.origin_pixel, tuple) or len(self.origin_pixel) != 2
                or any(type(value) not in (int, float) or not math.isfinite(float(value))
                       for value in self.origin_pixel)
                or not all(0 <= float(value) < 8192 for value in self.origin_pixel)):
            raise ValueError("origin_pixel must contain two map pixels")
        if not isinstance(self.mesh_version, str) or not self.mesh_version.strip():
            raise ValueError("mesh_version must be a non-empty string")
        if type(self.risk_ack) is not bool or type(self.allow_input) is not bool:
            raise ValueError("risk_ack and allow_input must be bool")
        if (type(self.max_distance_m) not in (int, float)
                or not math.isfinite(float(self.max_distance_m))
                or not 0 < float(self.max_distance_m) <= 30.0):
            raise ValueError("max_distance_m must be in (0, 30]")


@dataclass(frozen=True, slots=True)
class MeshRouteLeg:
    """One verified mesh leg with its continuous altitude window."""

    points: tuple[Mapping[str, Any], ...]
    altitude_window: tuple[float, float]
    visits: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.points, tuple) or len(self.points) < 2:
            raise ValueError("mesh leg needs at least two points")
        if (not isinstance(self.altitude_window, tuple)
                or len(self.altitude_window) != 2
                or any(type(value) not in (int, float) or not math.isfinite(float(value))
                       for value in self.altitude_window)
                or self.altitude_window[0] >= self.altitude_window[1]):
            raise ValueError("invalid mesh altitude window")
        if not isinstance(self.visits, tuple) or any(not isinstance(item, str) for item in self.visits):
            raise ValueError("visits must be a tuple of strings")


@dataclass(frozen=True, slots=True)
class MeshRoutePlan:
    """Immutable mesh plan handed from the planner to the route task."""

    schema: int
    region: str
    mesh_version: str
    mesh_digest: str
    legs: tuple[MeshRouteLeg, ...]
    executable: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if self.schema != MESH_ROUTE_CONTRACT_VERSION:
            raise ValueError("unsupported mesh route schema")
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.region, self.mesh_version, self.mesh_digest)):
            raise ValueError("mesh route identity is incomplete")
        if not isinstance(self.legs, tuple) or any(not isinstance(leg, MeshRouteLeg) for leg in self.legs):
            raise ValueError("legs must contain MeshRouteLeg values")
        if type(self.executable) is not bool or not isinstance(self.reason, str):
            raise ValueError("invalid mesh route execution status")

@dataclass(frozen=True, slots=True)
class AbsorbFeatureConfig:
    """Coordinator-owned mode for one offline absorption feature.

    Modes never grant an input channel. ``shadow`` and ``diagnostic`` only
    publish read-only observations to the caller.
    """

    feature_id: str
    mode: str = "off"

    def __post_init__(self) -> None:
        if self.feature_id not in ABSORB_FEATURES:
            raise ValueError("unknown absorption feature")
        if self.mode not in ABSORB_MODES:
            raise ValueError("unsupported absorption mode")

    @property
    def executable(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class AbsorbObservation:
    """Read-only frame observation emitted by a shadow adapter."""

    feature_id: str
    generation: int
    status: str
    confidence: float | None = None
    frame_id: str | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if self.feature_id not in ABSORB_FEATURES:
            raise ValueError("unknown absorption feature")
        if type(self.generation) is not int or self.generation < 0:
            raise ValueError("generation must be a non-negative integer")
        if not isinstance(self.status, str) or not self.status.strip():
            raise ValueError("status must be a non-empty string")
        if self.confidence is not None and (type(self.confidence) not in (int, float)
                or not math.isfinite(float(self.confidence)) or not 0 <= float(self.confidence) <= 1):
            raise ValueError("confidence must be between 0 and 1")
        if self.frame_id is not None and not isinstance(self.frame_id, str):
            raise ValueError("frame_id must be text or None")
        if not isinstance(self.detail, str):
            raise ValueError("detail must be text")


@dataclass(frozen=True, slots=True)
class AbsorbProvenance:
    """Local provenance record for a rewritten adapter.

    It is metadata only and never loads or executes a reference module.
    """

    feature_id: str
    source_project: str
    derivation: str
    license_scope: str
    source_files: tuple[str, ...] = ()
    source_digest: str | None = None

    def __post_init__(self) -> None:
        if self.feature_id not in ABSORB_FEATURES:
            raise ValueError("unknown absorption feature")
        for value in (self.source_project, self.derivation, self.license_scope):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("provenance text is required")
        if not isinstance(self.source_files, tuple) or any(not isinstance(v, str) or not v for v in self.source_files):
            raise ValueError("source_files must be a tuple of non-empty strings")
        if self.source_digest is not None and (not isinstance(self.source_digest, str) or not self.source_digest.strip()):
            raise ValueError("source_digest must be text or None")
