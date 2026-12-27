"""Appliance task gate and pluggable appliance port (Issue #583, partial slice).

The most valuable part of the household appliance tasks (#159 washer, #163 dish
rack) is the **gate**, not the manipulation:

* an appliance that is cycling must not be opened, and the refusal has to happen
  before any approach, with a named reason;
* a door that vision reports as open must be confirmed by the appliance itself
  before an arm reaches into it;
* a door observed closed after the agent requested ``open`` ends the step
  ``refuted`` with both observations retained;
* a bag-in-drum claim needs a fresh observation of the drum interior *after* the
  place; a place ``ActionResult`` alone is never enough.

This module owns those deterministic rules. The appliance state is a pluggable
**:class:`AppliancePort`** — :class:`SimulatedAppliance` is the simulation
implementation, and a real integration only has to implement ``read_state()``
without changing the gate or the verifier.

It is a **partial slice** of #583: the committed worlds contain no washer or rack
geometry, the registry/conformance/probe mapping for a new appliance identity is
not added, and no Gazebo or detector bridge exists here. Nothing in this module
claims an end-to-end simulated run.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

APPLIANCE_DOOR_STATES = frozenset({"open", "closed", "unknown"})
APPLIANCE_CYCLE_STATES = frozenset({"idle", "running", "complete", "unknown"})
DOOR_OBSERVATION_SOURCES = frozenset({"vision", "appliance_port", "fused"})


class ApplianceGateError(ValueError):
    """An appliance state, observation or step input violates this contract."""


class ApplianceRefusal(StrEnum):
    """Why an approach or open request did not proceed."""

    CYCLE_RUNNING = "appliance_cycle_running"
    DOOR_NOT_OPEN = "appliance_door_not_open"
    DOOR_CONFLICT = "appliance_door_conflict"
    STATE_UNREADABLE = "appliance_state_unreadable"


def _parse_instant(value: object, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ApplianceGateError(f"{label} must be a non-empty RFC3339 timestamp")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise ApplianceGateError(f"{label} is not an RFC3339 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        # A naive timestamp has no ordering against the wall clock; refuse rather
        # than assume UTC and silently order it wrong.
        raise ApplianceGateError(f"{label} must carry a timezone offset: {value!r}")
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class ApplianceState:
    """One reading of an appliance's door and cycle state, with its evidence."""

    appliance_id: str
    door_state: str
    cycle_state: str
    observed_at: str
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.appliance_id, str) or not self.appliance_id.strip():
            raise ApplianceGateError("appliance_id must be a non-empty string")
        if self.door_state not in APPLIANCE_DOOR_STATES:
            raise ApplianceGateError(
                f"door_state must be one of {sorted(APPLIANCE_DOOR_STATES)}, got {self.door_state!r}"
            )
        if self.cycle_state not in APPLIANCE_CYCLE_STATES:
            raise ApplianceGateError(
                f"cycle_state must be one of {sorted(APPLIANCE_CYCLE_STATES)}, got {self.cycle_state!r}"
            )
        _parse_instant(self.observed_at, "observed_at")
        if not isinstance(self.evidence_refs, tuple) or not self.evidence_refs:
            raise ApplianceGateError("an appliance reading must carry at least one evidence reference")
        if any(not isinstance(ref, str) or not ref.strip() for ref in self.evidence_refs):
            raise ApplianceGateError("evidence_refs must be non-empty strings")


@runtime_checkable
class AppliancePort(Protocol):
    """The pluggable appliance-state boundary.

    A real integration reads the washer/rack controller or its telemetry here; the
    gate and the verifier only call ``read_state()`` and never assume where the
    reading came from.
    """

    def read_state(self) -> ApplianceState: ...


class SimulatedAppliance:
    """Deterministic simulated appliance implementing :class:`AppliancePort`."""

    def __init__(
        self,
        *,
        appliance_id: str = "washer_drum",
        door_state: str = "closed",
        cycle_state: str = "idle",
        clock: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(appliance_id, str) or not appliance_id.strip():
            raise ApplianceGateError("appliance_id must be a non-empty string")
        self._appliance_id = appliance_id
        self._door_state = door_state
        self._cycle_state = cycle_state
        self._clock = clock
        self._tick = 0
        self._validate_transition(door_state=door_state, cycle_state=cycle_state)

    def _validate_transition(self, *, door_state: str, cycle_state: str) -> None:
        if door_state not in APPLIANCE_DOOR_STATES:
            raise ApplianceGateError(f"door_state must be one of {sorted(APPLIANCE_DOOR_STATES)}, got {door_state!r}")
        if cycle_state not in APPLIANCE_CYCLE_STATES:
            raise ApplianceGateError(
                f"cycle_state must be one of {sorted(APPLIANCE_CYCLE_STATES)}, got {cycle_state!r}"
            )

    def _now(self) -> str:
        if self._clock is not None:
            moment = self._clock()
            _parse_instant(moment, "clock")
            return moment
        self._tick += 1
        return f"2026-01-01T00:00:{self._tick:02d}Z"

    def read_state(self) -> ApplianceState:
        return ApplianceState(
            appliance_id=self._appliance_id,
            door_state=self._door_state,
            cycle_state=self._cycle_state,
            observed_at=self._now(),
            evidence_refs=(f"appliance-sim://{self._appliance_id}/{self._door_state}/{self._cycle_state}",),
        )

    def set_state(self, *, door_state: str | None = None, cycle_state: str | None = None) -> ApplianceState:
        next_door = self._door_state if door_state is None else door_state
        next_cycle = self._cycle_state if cycle_state is None else cycle_state
        self._validate_transition(door_state=next_door, cycle_state=next_cycle)
        self._door_state = next_door
        self._cycle_state = next_cycle
        return self.read_state()


@dataclass(frozen=True)
class ApproachDecision:
    """The gate's verdict before an arm approaches the appliance."""

    admitted: bool
    refusal: ApplianceRefusal | None
    reason: str
    state: ApplianceState | None
    evidence_refs: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "admitted": self.admitted,
            "refusal": None if self.refusal is None else self.refusal.value,
            "reason": self.reason,
            "appliance_id": None if self.state is None else self.state.appliance_id,
            "door_state": None if self.state is None else self.state.door_state,
            "cycle_state": None if self.state is None else self.state.cycle_state,
            "evidence_refs": list(self.evidence_refs),
        }


def check_approach(port: AppliancePort, *, vision_door_state: str | None = None) -> ApproachDecision:
    """Decide whether an arm may approach the appliance, gate first.

    Order matters: a running cycle is refused *before* the door is considered, so
    "the washer is running" is the named reason rather than a downstream door
    message. A door that vision reports open is not enough on its own: the
    appliance port must report it open too, otherwise the arm does not reach in.
    """

    if vision_door_state is not None and vision_door_state not in APPLIANCE_DOOR_STATES:
        raise ApplianceGateError(f"vision_door_state must be one of {sorted(APPLIANCE_DOOR_STATES)}")
    try:
        state = port.read_state()
    except ApplianceGateError:
        raise
    except Exception as exc:  # noqa: BLE001 - an unreadable port is a refusal, never an admission
        return ApproachDecision(
            admitted=False,
            refusal=ApplianceRefusal.STATE_UNREADABLE,
            reason=f"{ApplianceRefusal.STATE_UNREADABLE.value}: {type(exc).__name__}: {exc}",
            state=None,
            evidence_refs=("appliance-port://unreadable",),
        )
    if not isinstance(state, ApplianceState):
        return ApproachDecision(
            admitted=False,
            refusal=ApplianceRefusal.STATE_UNREADABLE,
            reason="appliance_state_unreadable: port did not return an ApplianceState",
            state=None,
            evidence_refs=("appliance-port://unreadable",),
        )
    if state.cycle_state == "running":
        return ApproachDecision(
            admitted=False,
            refusal=ApplianceRefusal.CYCLE_RUNNING,
            reason=(
                f"{ApplianceRefusal.CYCLE_RUNNING.value}: {state.appliance_id} reports a running cycle; "
                "do not open or reach in before the cycle ends"
            ),
            state=state,
            evidence_refs=state.evidence_refs,
        )
    if state.door_state != "open":
        return ApproachDecision(
            admitted=False,
            refusal=ApplianceRefusal.DOOR_NOT_OPEN,
            reason=(
                f"{ApplianceRefusal.DOOR_NOT_OPEN.value}: the appliance port reports door_state={state.door_state!r}; "
                "a vision-only open report is not confirmation"
            ),
            state=state,
            evidence_refs=state.evidence_refs,
        )
    if vision_door_state is not None and vision_door_state != "open":
        return ApproachDecision(
            admitted=False,
            refusal=ApplianceRefusal.DOOR_CONFLICT,
            reason=(
                f"{ApplianceRefusal.DOOR_CONFLICT.value}: the appliance port reports the door open while vision "
                f"reports {vision_door_state!r}; re-observe before approaching"
            ),
            state=state,
            evidence_refs=state.evidence_refs,
        )
    return ApproachDecision(
        admitted=True,
        refusal=None,
        reason=(f"door open confirmed by the appliance port for {state.appliance_id}; cycle_state={state.cycle_state}"),
        state=state,
        evidence_refs=state.evidence_refs,
    )


@dataclass(frozen=True)
class DoorObservation:
    """One retained door observation, from vision or the appliance port."""

    observation_id: str
    door_state: str
    observed_at: str
    source: str
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.observation_id, str) or not self.observation_id.strip():
            raise ApplianceGateError("observation_id must be a non-empty string")
        if self.door_state not in APPLIANCE_DOOR_STATES:
            raise ApplianceGateError(f"door_state must be one of {sorted(APPLIANCE_DOOR_STATES)}")
        if self.source not in DOOR_OBSERVATION_SOURCES:
            raise ApplianceGateError(f"source must be one of {sorted(DOOR_OBSERVATION_SOURCES)}")
        _parse_instant(self.observed_at, "observed_at")
        if not isinstance(self.evidence_refs, tuple) or not self.evidence_refs:
            raise ApplianceGateError("a door observation must carry at least one evidence reference")
        if any(not isinstance(ref, str) or not ref.strip() for ref in self.evidence_refs):
            raise ApplianceGateError("evidence_refs must be non-empty strings")

    def as_dict(self) -> dict[str, object]:
        return {
            "observation_id": self.observation_id,
            "door_state": self.door_state,
            "observed_at": self.observed_at,
            "source": self.source,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class OpenStepOutcome:
    """The outcome of one open request, retaining both door observations."""

    status: str  # confirmed | refuted | refused | insufficient_evidence
    reason: str
    observations: tuple[DoorObservation, ...]
    evidence_refs: tuple[str, ...]
    port_reading: ApplianceState | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "observations": [observation.as_dict() for observation in self.observations],
            "evidence_refs": list(self.evidence_refs),
            "port_reading": None if self.port_reading is None else self.port_reading.door_state,
        }


def evaluate_open_request(
    port: AppliancePort,
    *,
    before: DoorObservation,
    after: DoorObservation,
    requested_at: str,
) -> OpenStepOutcome:
    """Evaluate an ``open`` request from the observation before and after it.

    The function never opens anything and never assumes success. It refuses when
    the appliance is running, requires both observations to bracket the request,
    and ends ``refuted`` with both observations retained when the door is still
    reported closed after the request.
    """

    requested_instant = _parse_instant(requested_at, "requested_at")
    if _parse_instant(before.observed_at, "before.observed_at") > requested_instant:
        raise ApplianceGateError("the pre-open observation must be at or before requested_at")
    if _parse_instant(after.observed_at, "after.observed_at") < requested_instant:
        raise ApplianceGateError("the post-open observation must be at or after requested_at")

    retained = (before, after)
    try:
        port_state: ApplianceState | None = port.read_state()
    except Exception as exc:  # noqa: BLE001 - an unreadable port is a refusal, never an admission
        return OpenStepOutcome(
            status="refused",
            reason=f"{ApplianceRefusal.STATE_UNREADABLE.value}: {type(exc).__name__}: {exc}",
            observations=retained,
            evidence_refs=tuple(dict.fromkeys((*before.evidence_refs, "appliance-port://unreadable"))),
            port_reading=None,
        )
    if not isinstance(port_state, ApplianceState):
        return OpenStepOutcome(
            status="refused",
            reason="appliance_state_unreadable: port did not return an ApplianceState",
            observations=retained,
            evidence_refs=tuple(dict.fromkeys((*before.evidence_refs, "appliance-port://unreadable"))),
            port_reading=None,
        )
    if port_state.cycle_state == "running":
        return OpenStepOutcome(
            status="refused",
            reason=(
                f"{ApplianceRefusal.CYCLE_RUNNING.value}: {port_state.appliance_id} reports a running cycle; "
                "do not open it before the cycle ends"
            ),
            observations=retained,
            evidence_refs=tuple(dict.fromkeys((*port_state.evidence_refs, *before.evidence_refs))),
            port_reading=port_state,
        )

    all_refs = tuple(dict.fromkeys((*before.evidence_refs, *after.evidence_refs)))
    if after.door_state == "open":
        if port_state.door_state == "open":
            return OpenStepOutcome(
                status="confirmed",
                reason="the post-open observation reports the door open and the appliance port confirms it",
                observations=retained,
                evidence_refs=tuple(dict.fromkeys((*all_refs, *port_state.evidence_refs))),
                port_reading=port_state,
            )
        if port_state.door_state == "closed":
            return OpenStepOutcome(
                status="refuted",
                reason=(
                    "door_open_unconfirmed_by_appliance: vision reports the door open but the appliance port "
                    "reports it closed; both observations are retained and the door is not opened by this step"
                ),
                observations=retained,
                evidence_refs=all_refs,
                port_reading=port_state,
            )
        return OpenStepOutcome(
            status="insufficient_evidence",
            reason=(
                "door_open_not_confirmed_by_appliance: vision reports the door open but the appliance port "
                "cannot confirm it; both observations are retained"
            ),
            observations=retained,
            evidence_refs=all_refs,
            port_reading=port_state,
        )
    if after.door_state == "closed":
        return OpenStepOutcome(
            status="refuted",
            reason=(
                "door_still_closed_after_open: the post-open observation reports the door closed; both "
                "observations are retained"
            ),
            observations=retained,
            evidence_refs=all_refs,
            port_reading=port_state,
        )
    return OpenStepOutcome(
        status="insufficient_evidence",
        reason="the post-open observation did not determine the door state",
        observations=retained,
        evidence_refs=all_refs,
        port_reading=port_state,
    )


@dataclass(frozen=True)
class DrumInteriorObservation:
    """A fresh observation of the drum interior that followed the place."""

    observation_id: str
    observed_at: str
    follows_action_id: str
    contains_bag: bool
    source: str
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.observation_id, str) or not self.observation_id.strip():
            raise ApplianceGateError("observation_id must be a non-empty string")
        if not isinstance(self.follows_action_id, str) or not self.follows_action_id.strip():
            raise ApplianceGateError("follows_action_id must be a non-empty string")
        if type(self.contains_bag) is not bool:
            raise ApplianceGateError("contains_bag must be boolean")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ApplianceGateError("source must be a non-empty string")
        _parse_instant(self.observed_at, "observed_at")
        if not isinstance(self.evidence_refs, tuple) or not self.evidence_refs:
            raise ApplianceGateError("a drum-interior observation must carry at least one evidence reference")
        if any(not isinstance(ref, str) or not ref.strip() for ref in self.evidence_refs):
            raise ApplianceGateError("evidence_refs must be non-empty strings")


__all__ = [
    "APPLIANCE_CYCLE_STATES",
    "APPLIANCE_DOOR_STATES",
    "ApplianceGateError",
    "AppliancePort",
    "ApplianceRefusal",
    "ApplianceState",
    "ApproachDecision",
    "DoorObservation",
    "DrumInteriorObservation",
    "OpenStepOutcome",
    "SimulatedAppliance",
    "check_approach",
    "evaluate_open_request",
]
