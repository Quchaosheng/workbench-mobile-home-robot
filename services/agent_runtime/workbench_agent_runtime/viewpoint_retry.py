"""Enumerated, bounded viewpoint changes for an insufficient-evidence retry (#549).

The post-action gate already re-observed within a budget when verification
returned ``insufficient_evidence``, but nothing between two observations changed
the robot's viewpoint: the retry was a same-view repeat (issue #410 made the
*proposal* reason-specific; the motion side was absent). This module supplies the
bounded motion vocabulary and the one selection rule the retry policy needs.

What it deliberately is:

* **An enumerated set.** A retry may command one of six named changes: four neck
  moves and two small base moves. The verifier's reason selects among them; no
  model output and no free-form pose enters this path.
* **A caller-owned motion port.** This module does not import Motion, ROS or a
  neck controller, and it invents no joint values or gains. The injected
  :class:`ViewpointController` owns which changes are currently permitted (so a
  base move is never selected while a grasp is held) and reports the *measured*
  pose after moving; the retry records the measured delta, not the requested one.
* **Read-only on the verifier.** Reasons are consumed as-is from
  ``VerificationResult.reason``; no World Model or contract vocabulary changes.

No neck controller or detection adapter exists in this repository yet, so the
integration evidence below uses injected deterministic fakes. That proves the
retry policy and its evidence record; it is not physical motion or camera
evidence.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

VIEWPOINT_RETRY_VERSION = "viewpoint-retry-v1"

#: Bounds on how many viewpoint changes a retry may spend. Fixed here rather than
#: per call so a misconfiguration cannot turn the retry into an unbounded sweep.
MAX_VIEWPOINT_CHANGES_PER_STEP = 4
MAX_VIEWPOINT_CHANGES_PER_RUN = 8


class ViewpointError(ValueError):
    """A viewpoint request, controller result or pose measurement is not usable."""


class ViewpointChange(StrEnum):
    """The complete enumerated set of viewpoint changes a retry may command."""

    NECK_PAN_LEFT = "neck_pan_left"
    NECK_PAN_RIGHT = "neck_pan_right"
    NECK_TILT_UP = "neck_tilt_up"
    NECK_TILT_DOWN = "neck_tilt_down"
    BASE_ADVANCE_SMALL = "base_advance_small"
    BASE_RETREAT_SMALL = "base_retreat_small"


NECK_CHANGES: frozenset[ViewpointChange] = frozenset(
    {
        ViewpointChange.NECK_PAN_LEFT,
        ViewpointChange.NECK_PAN_RIGHT,
        ViewpointChange.NECK_TILT_UP,
        ViewpointChange.NECK_TILT_DOWN,
    }
)
BASE_CHANGES: frozenset[ViewpointChange] = frozenset(
    {ViewpointChange.BASE_ADVANCE_SMALL, ViewpointChange.BASE_RETREAT_SMALL}
)
ENUMERATED_VIEWPOINT_CHANGES: tuple[ViewpointChange, ...] = tuple(ViewpointChange)

#: Why a view is unlikely to settle the claim, keyed by the verifier's own
#: reason. An empty tuple means "do not spend a motion": a stale, missing or
#: contradicted sample is not fixed by moving the camera.
GAP_BY_REASON: dict[str, str] = {
    "target_not_observed": "the target was outside the current view",
    "confidence_below_threshold": "the target was too far or too small to detect confidently",
    "conflicting_observations": "two samples disagree and a different angle may separate them",
    "evidence_conflicting": "two samples disagree and a different angle may separate them",
    "insufficient_evidence": "the relation could not be resolved from the current view",
}

#: Ranked candidates per reason, drawn only from the enumerated set. Cheapest,
#: least-invasive first; the controller's permission set can veto any entry.
CANDIDATES_BY_REASON: dict[str, tuple[ViewpointChange, ...]] = {
    "target_not_observed": (
        ViewpointChange.NECK_PAN_LEFT,
        ViewpointChange.NECK_PAN_RIGHT,
        ViewpointChange.BASE_RETREAT_SMALL,
    ),
    "confidence_below_threshold": (
        ViewpointChange.BASE_ADVANCE_SMALL,
        ViewpointChange.NECK_TILT_DOWN,
    ),
    "conflicting_observations": (
        ViewpointChange.NECK_PAN_RIGHT,
        ViewpointChange.NECK_PAN_LEFT,
    ),
    "evidence_conflicting": (
        ViewpointChange.NECK_PAN_RIGHT,
        ViewpointChange.NECK_PAN_LEFT,
    ),
    "insufficient_evidence": (
        ViewpointChange.NECK_PAN_LEFT,
        ViewpointChange.NECK_PAN_RIGHT,
    ),
}


def reason_text(reason_code: object) -> str:
    """Resolve a reason enum or string to its stable text."""
    value = getattr(reason_code, "value", reason_code)
    if not isinstance(value, str) or not value.strip():
        raise ViewpointError("a viewpoint reason code must be a non-empty string")
    return value.strip()


def candidates_for_reason(reason_code: object) -> tuple[ViewpointChange, ...]:
    """Ranked enumerated changes for a verifier reason; empty means no gap to close."""
    return CANDIDATES_BY_REASON.get(reason_text(reason_code), ())


def is_recoverable_reason(reason_code: object) -> bool:
    """Whether the verifier reason names a gap a viewpoint change can address."""
    return bool(candidates_for_reason(reason_code))


def select_viewpoint_change(
    reason_code: object,
    *,
    permitted: Iterable[ViewpointChange],
    tried: Iterable[ViewpointChange] = (),
) -> ViewpointChange | None:
    """Pick the first permitted, untried enumerated change for this reason.

    ``None`` covers both "this reason names no recoverable gap" and "nothing
    permitted and untried remains"; callers distinguish them with
    :func:`is_recoverable_reason`. No input here can name an arbitrary pose: the
    returned value is always a member of :class:`ViewpointChange`.
    """
    allowed: set[ViewpointChange] = set()
    for item in permitted:
        if not isinstance(item, ViewpointChange):
            raise ViewpointError(f"permitted changes must be ViewpointChange members, got {item!r}")
        allowed.add(item)
    used: set[ViewpointChange] = set()
    for item in tried:
        if not isinstance(item, ViewpointChange):
            raise ViewpointError(f"tried changes must be ViewpointChange members, got {item!r}")
        used.add(item)
    for change in candidates_for_reason(reason_code):
        if change in allowed and change not in used:
            return change
    return None


def _finite(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ViewpointError(f"{field} must be a finite number")
    return float(value)


@dataclass(frozen=True)
class ViewpointPose:
    """The measured neck/base pose the controller reports, in declared units."""

    neck_pan_deg: float = 0.0
    neck_tilt_deg: float = 0.0
    base_x_m: float = 0.0

    def __post_init__(self) -> None:
        for field in ("neck_pan_deg", "neck_tilt_deg", "base_x_m"):
            object.__setattr__(self, field, _finite(getattr(self, field), field))

    def delta_from(self, before: ViewpointPose) -> PoseDelta:
        if not isinstance(before, ViewpointPose):
            raise ViewpointError("a pose delta requires a ViewpointPose baseline")
        return PoseDelta(
            neck_pan_deg=self.neck_pan_deg - before.neck_pan_deg,
            neck_tilt_deg=self.neck_tilt_deg - before.neck_tilt_deg,
            base_x_m=self.base_x_m - before.base_x_m,
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "neck_pan_deg": self.neck_pan_deg,
            "neck_tilt_deg": self.neck_tilt_deg,
            "base_x_m": self.base_x_m,
        }


@dataclass(frozen=True)
class PoseDelta:
    """Measured pose change between the before and after controller readings."""

    neck_pan_deg: float
    neck_tilt_deg: float
    base_x_m: float

    def __post_init__(self) -> None:
        for field in ("neck_pan_deg", "neck_tilt_deg", "base_x_m"):
            object.__setattr__(self, field, _finite(getattr(self, field), field))

    @property
    def is_zero(self) -> bool:
        return self.neck_pan_deg == 0.0 and self.neck_tilt_deg == 0.0 and self.base_x_m == 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "neck_pan_deg": self.neck_pan_deg,
            "neck_tilt_deg": self.neck_tilt_deg,
            "base_x_m": self.base_x_m,
        }


@dataclass(frozen=True)
class ViewpointMoveResult:
    """One controller result: whether the move happened and the measured pose after it."""

    moved: bool
    after_pose: ViewpointPose | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.moved, bool):
            raise ViewpointError("moved must be a boolean")
        if self.moved and self.after_pose is None:
            raise ViewpointError("a moved result must carry the measured after_pose")
        if not self.moved and self.after_pose is not None:
            raise ViewpointError("a refused move cannot carry an after_pose")
        if not isinstance(self.detail, str):
            raise ViewpointError("detail must be a string")

    @classmethod
    def moved_to(cls, after_pose: ViewpointPose, detail: str = "") -> ViewpointMoveResult:
        return cls(True, after_pose=after_pose, detail=detail)

    @classmethod
    def refused(cls, detail: str = "") -> ViewpointMoveResult:
        return cls(False, detail=detail)


@runtime_checkable
class ViewpointController(Protocol):
    """The Motion-owned port the retry asks to move one viewpoint.

    ``permitted_changes`` is the safety filter: while a grasp is held Motion must
    omit the base changes, and the retry can then only select a neck change.
    ``move`` returns the *measured* pose; the retry never fabricates the delta.
    """

    def current_pose(self) -> ViewpointPose:
        """Return the current measured neck/base pose."""

    def permitted_changes(self) -> frozenset[ViewpointChange]:
        """Return the enumerated changes that may be commanded right now."""

    def move(self, change: ViewpointChange) -> ViewpointMoveResult:
        """Command one enumerated change and report what was measured."""


@dataclass(frozen=True)
class ViewpointAttemptRecord:
    """Reviewable evidence for one attempted viewpoint change within a retry."""

    version: str
    attempt_index: int
    reason_code: str
    change: ViewpointChange
    before_pose: ViewpointPose
    after_pose: ViewpointPose | None
    measured_delta: PoseDelta | None
    before_observation_id: str | None
    after_observation_id: str | None
    moved: bool
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.change, ViewpointChange):
            raise ViewpointError("a viewpoint record must name an enumerated ViewpointChange")
        if self.moved and (self.after_pose is None or self.measured_delta is None):
            raise ViewpointError("a moved viewpoint record requires an after_pose and measured_delta")
        if not self.moved and self.after_pose is not None:
            raise ViewpointError("an unmoved viewpoint record cannot carry an after_pose")

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "attempt_index": self.attempt_index,
            "reason_code": self.reason_code,
            "change": self.change.value,
            "before_pose": self.before_pose.as_dict(),
            "after_pose": None if self.after_pose is None else self.after_pose.as_dict(),
            "measured_delta": None if self.measured_delta is None else self.measured_delta.as_dict(),
            "before_observation_id": self.before_observation_id,
            "after_observation_id": self.after_observation_id,
            "moved": self.moved,
            "detail": self.detail,
        }


__all__ = [
    "BASE_CHANGES",
    "CANDIDATES_BY_REASON",
    "ENUMERATED_VIEWPOINT_CHANGES",
    "GAP_BY_REASON",
    "MAX_VIEWPOINT_CHANGES_PER_RUN",
    "MAX_VIEWPOINT_CHANGES_PER_STEP",
    "NECK_CHANGES",
    "VIEWPOINT_RETRY_VERSION",
    "PoseDelta",
    "ViewpointAttemptRecord",
    "ViewpointChange",
    "ViewpointController",
    "ViewpointError",
    "ViewpointMoveResult",
    "ViewpointPose",
    "candidates_for_reason",
    "is_recoverable_reason",
    "reason_text",
    "select_viewpoint_change",
]
