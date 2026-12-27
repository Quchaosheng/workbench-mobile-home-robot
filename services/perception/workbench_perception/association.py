"""Bounded data association for open-vocabulary detections (#597).

An open-vocabulary detector returns a class and a pose, not a stable entity
identity. ``Observation`` requires a non-empty ``entity_id`` and the World Model
reducer keys entities by it, so the id space has to be *created* deterministically
rather than assumed from a fixture.

The matcher here:

* matches a detection to an existing entity only when the spatial distance is
  inside the configured bound **and** the class agrees;
* refuses a pair of same-class detections closer together than the separation
  bound as ambiguous, visibly in the result rather than merging them silently;
* consults the World Model's own aging rule (the injected
  ``ObservationFreshnessPolicy``'s ``rule_for(source, entity_type)``) instead of
  defining a second age threshold: an entity at or beyond its rule's
  ``lost_after_s`` is LOST and is never matched again;
* derives a deterministic new id from the run, class, observation instant and
  position, so two replays of the same frames produce the same ids;
* records one decision per detection (matched, new or refused, with the reason
  and distance/age), so a reviewer can see why two detections became one entity;
* never touches ``WorldState``. It proposes ids; the observation event stream
  remains the only way a fact enters the state.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal, Protocol

_UTC_WALL_TIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")
_MAX_TEXT_LENGTH = 256
_OUTCOME_VALUES = frozenset({"matched", "new", "refused"})


class AgingThresholds(Protocol):
    """The part of ``FreshnessThresholds`` the matcher reads."""

    @property
    def stale_after_s(self) -> float: ...

    @property
    def lost_after_s(self) -> float: ...


class AgingPolicy(Protocol):
    """The part of ``ObservationFreshnessPolicy`` the matcher consults."""

    def rule_for(self, source: object, entity_type: object) -> AgingThresholds | None: ...


class AssociationRefused(ValueError):
    """At least one detection could not be assigned a unique entity id."""

    def __init__(self, decisions: Sequence[AssociationDecision]) -> None:
        self.refusals = tuple(decisions)
        summary = "; ".join(f"{decision.detection_id}: {decision.reason}" for decision in self.refusals)
        super().__init__(f"association refused detections: {summary}")


def parse_utc_wall_time(value: object) -> datetime:
    """Parse the RFC3339 UTC form the World Model aging rule compares."""
    if type(value) is not str or _UTC_WALL_TIME_PATTERN.fullmatch(value) is None:
        raise ValueError("observed_at must be an RFC3339 UTC wall-clock timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as error:
        raise ValueError("observed_at must be an RFC3339 UTC wall-clock timestamp") from error
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("observed_at must use UTC")
    return parsed


@dataclass(frozen=True)
class Detection:
    """One detector result in the declared target frame."""

    detection_id: str
    entity_type: str
    position_m: tuple[float, float, float]
    observed_at: str
    confidence: float = 1.0
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.detection_id, "detection_id")
        _require_text(self.entity_type, "entity_type")
        if not isinstance(self.position_m, tuple) or len(self.position_m) != 3:
            raise ValueError("position_m must be a tuple of three finite numbers")
        if not all(_is_finite_number(value) for value in self.position_m):
            raise ValueError("position_m must be a tuple of three finite numbers")
        object.__setattr__(self, "position_m", tuple(float(value) for value in self.position_m))
        parse_utc_wall_time(self.observed_at)
        if isinstance(self.confidence, bool) or not _is_finite_number(self.confidence):
            raise ValueError("confidence must be a finite number")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if not isinstance(self.evidence_refs, tuple) or any(
            not isinstance(reference, str) or not reference.strip() or len(reference) > _MAX_TEXT_LENGTH
            for reference in self.evidence_refs
        ):
            raise ValueError("evidence_refs must be a tuple of non-empty bounded strings")


@dataclass(frozen=True)
class AssociationDecision:
    """Why one detection was matched, created a new entity, or was refused."""

    detection_id: str
    entity_type: str
    outcome: Literal["matched", "new", "refused"]
    entity_id: str | None
    reason: str
    detail: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))

    def as_dict(self) -> dict[str, object]:
        return {
            "detection_id": self.detection_id,
            "entity_type": self.entity_type,
            "outcome": self.outcome,
            "entity_id": self.entity_id,
            "reason": self.reason,
            "detail": _json_safe(dict(self.detail)),
        }


@dataclass(frozen=True)
class AssociationResult:
    """All decisions for one frame batch, in deterministic input order."""

    run_id: str
    frame_id: str
    decisions: tuple[AssociationDecision, ...]

    def assignments(self) -> dict[str, str]:
        """Map accepted detection ids to the entity id the matcher proposed."""
        return {
            decision.detection_id: decision.entity_id
            for decision in self.decisions
            if decision.outcome in {"matched", "new"} and decision.entity_id is not None
        }

    def refusals(self) -> tuple[AssociationDecision, ...]:
        return tuple(decision for decision in self.decisions if decision.outcome == "refused")

    def require_complete(self) -> dict[str, str]:
        """Return assignments, or raise when any detection was refused."""
        refusals = self.refusals()
        if refusals:
            raise AssociationRefused(refusals)
        return self.assignments()

    def as_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "frame_id": self.frame_id,
            "decisions": [decision.as_dict() for decision in self.decisions],
        }


@dataclass
class _Track:
    entity_id: str
    entity_type: str
    last_position_m: tuple[float, float, float]
    last_observed_at: str
    last_observed: datetime
    first_observed_at: str
    first_position_m: tuple[float, float, float]
    source: str


class BoundedEntityMatcher:
    """Propose deterministic ``Observation.entity_id`` values under bounded gating."""

    def __init__(
        self,
        *,
        run_id: str,
        aging_policy: AgingPolicy,
        frame_id: str = "workbench",
        source: str = "camera",
        match_radius_m: float = 0.25,
        separation_m: float = 0.06,
    ) -> None:
        _require_text(run_id, "run_id")
        _require_text(frame_id, "frame_id")
        _require_text(source, "source")
        if not hasattr(aging_policy, "rule_for") or not callable(aging_policy.rule_for):
            raise ValueError("aging_policy must expose rule_for(source, entity_type)")
        for name, value in (("match_radius_m", match_radius_m), ("separation_m", separation_m)):
            if isinstance(value, bool) or not _is_finite_number(value) or float(value) <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if float(separation_m) > float(match_radius_m):
            raise ValueError("separation_m must not exceed match_radius_m")

        self._run_id = run_id
        self._frame_id = frame_id
        self._source = source
        self._aging_policy = aging_policy
        self._match_radius_m = float(match_radius_m)
        self._separation_m = float(separation_m)
        self._tracks: dict[str, _Track] = {}

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def frame_id(self) -> str:
        return self._frame_id

    @property
    def source(self) -> str:
        return self._source

    @property
    def match_radius_m(self) -> float:
        return self._match_radius_m

    @property
    def separation_m(self) -> float:
        return self._separation_m

    def tracks(self) -> Mapping[str, _Track]:
        """Read-only view of current tracks, for diagnostics and tests."""
        return MappingProxyType(self._tracks)

    def associate(self, detections: Detection | Sequence[Detection]) -> AssociationResult:
        """Associate one frame batch and return one visible decision per detection."""
        batch = [detections] if isinstance(detections, Detection) else list(detections)
        for index, detection in enumerate(batch):
            if not isinstance(detection, Detection):
                raise ValueError(f"detections[{index}] must be a Detection")
        if len({detection.detection_id for detection in batch}) != len(batch):
            raise ValueError("detection_id values must be unique within one batch")

        ambiguous = self._ambiguous_pairs(batch)
        decisions: list[AssociationDecision | None] = [None] * len(batch)
        for index, conflicts in ambiguous.items():
            detection = batch[index]
            others = sorted(batch[other].detection_id for other, _distance in conflicts)
            decisions[index] = AssociationDecision(
                detection_id=detection.detection_id,
                entity_type=detection.entity_type,
                outcome="refused",
                entity_id=None,
                reason="ambiguous_pair",
                detail=_detail(
                    other_detection_ids=others,
                    separation_m=self._separation_m,
                    closest_m=min(distance for _other, distance in conflicts),
                ),
            )

        for index, detection in enumerate(batch):
            if decisions[index] is not None:
                continue
            decisions[index] = self._associate_one(detection)
        return AssociationResult(
            run_id=self._run_id,
            frame_id=self._frame_id,
            decisions=tuple(decision for decision in decisions if decision is not None),
        )

    def _ambiguous_pairs(self, batch: Sequence[Detection]) -> dict[int, list[tuple[int, float]]]:
        conflicts: dict[int, list[tuple[int, float]]] = {}
        for left in range(len(batch)):
            for right in range(left + 1, len(batch)):
                if batch[left].entity_type != batch[right].entity_type:
                    continue
                distance = _distance(batch[left].position_m, batch[right].position_m)
                if distance < self._separation_m:
                    conflicts.setdefault(left, []).append((right, distance))
                    conflicts.setdefault(right, []).append((left, distance))
        return conflicts

    def _associate_one(self, detection: Detection) -> AssociationDecision:
        observed = parse_utc_wall_time(detection.observed_at)
        thresholds = self._aging_policy.rule_for(self._source, detection.entity_type)
        if thresholds is None:
            # The World Model's aging rule treats an entity type with no explicit
            # rule as LOST; failing closed here means it cannot be matched either.
            return self._create_new(detection, observed, reason="new_no_aging_rule_for_class", detail={})
        aging_bound_s = float(thresholds.lost_after_s)
        if not _is_finite_number(aging_bound_s) or aging_bound_s <= 0:
            raise ValueError("aging policy lost_after_s must be a positive finite number")

        candidates: list[tuple[_Track, float, float]] = []
        aged_out: list[str] = []
        precedes: list[str] = []
        wrong_class_near = False
        nearest_same_class: tuple[float, str] | None = None
        for track in self._tracks.values():
            distance = _distance(track.last_position_m, detection.position_m)
            if track.entity_type != detection.entity_type:
                if distance <= self._match_radius_m:
                    wrong_class_near = True
                continue
            if nearest_same_class is None or distance < nearest_same_class[0]:
                nearest_same_class = (distance, track.entity_id)
            if observed < track.last_observed:
                precedes.append(track.entity_id)
                continue
            age_s = (observed - track.last_observed).total_seconds()
            if age_s >= aging_bound_s:
                aged_out.append(track.entity_id)
                continue
            if distance <= self._match_radius_m:
                candidates.append((track, distance, age_s))

        if len(candidates) == 1:
            track, distance, age_s = candidates[0]
            updated = _Track(
                entity_id=track.entity_id,
                entity_type=track.entity_type,
                last_position_m=detection.position_m,
                last_observed_at=detection.observed_at,
                last_observed=observed,
                first_observed_at=track.first_observed_at,
                first_position_m=track.first_position_m,
                source=track.source,
            )
            self._tracks[track.entity_id] = updated
            return AssociationDecision(
                detection_id=detection.detection_id,
                entity_type=detection.entity_type,
                outcome="matched",
                entity_id=track.entity_id,
                reason="matched_spatial_and_class",
                detail=_detail(
                    distance_m=distance,
                    match_radius_m=self._match_radius_m,
                    age_s=age_s,
                    aging_bound_s=aging_bound_s,
                    aging_rule_source=self._source,
                    matched_entity_id=track.entity_id,
                ),
            )
        if len(candidates) > 1:
            return AssociationDecision(
                detection_id=detection.detection_id,
                entity_type=detection.entity_type,
                outcome="refused",
                entity_id=None,
                reason="ambiguous_match",
                detail=_detail(
                    candidate_entity_ids=sorted(track.entity_id for track, _distance_value, _age in candidates),
                    match_radius_m=self._match_radius_m,
                ),
            )

        if aged_out:
            reason = "new_existing_track_aged_out"
        elif precedes:
            reason = "new_incoming_precedes_track"
        elif wrong_class_near:
            reason = "new_class_mismatch"
        elif nearest_same_class is not None:
            reason = "new_outside_match_radius"
        else:
            reason = "new_no_existing_track"
        extra: dict[str, object] = {}
        if nearest_same_class is not None:
            extra["nearest_same_class_entity_id"] = nearest_same_class[1]
            extra["nearest_same_class_distance_m"] = nearest_same_class[0]
        if aged_out:
            extra["aged_out_entity_ids"] = sorted(aged_out)
        if precedes:
            extra["preceding_entity_ids"] = sorted(precedes)
        return self._create_new(
            detection,
            observed,
            reason=reason,
            detail=_detail(
                match_radius_m=self._match_radius_m,
                aging_bound_s=aging_bound_s,
                aging_rule_source=self._source,
                **extra,
            ),
        )

    def _create_new(
        self,
        detection: Detection,
        observed: datetime,
        *,
        reason: str,
        detail: Mapping[str, object],
    ) -> AssociationDecision:
        entity_id = self._derive_entity_id(detection)
        self._tracks[entity_id] = _Track(
            entity_id=entity_id,
            entity_type=detection.entity_type,
            last_position_m=detection.position_m,
            last_observed_at=detection.observed_at,
            last_observed=observed,
            first_observed_at=detection.observed_at,
            first_position_m=detection.position_m,
            source=self._source,
        )
        merged_detail = dict(detail)
        merged_detail["derivation"] = "sha256(run_id|entity_type|observed_at|position_mm)[:12]"
        return AssociationDecision(
            detection_id=detection.detection_id,
            entity_type=detection.entity_type,
            outcome="new",
            entity_id=entity_id,
            reason=reason,
            detail=MappingProxyType(merged_detail),
        )

    def _derive_entity_id(self, detection: Detection) -> str:
        millimetres = ",".join(str(round(component * 1000.0)) for component in detection.position_m)
        identity = f"{self._run_id}|{detection.entity_type}|{detection.observed_at}|{millimetres}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
        slug = _slug(detection.entity_type)
        base = f"{slug}-{digest}"
        candidate = base
        suffix = 2
        while candidate in self._tracks:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate


def _detail(**values: object) -> Mapping[str, object]:
    return MappingProxyType(dict(values))


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def _distance(left: tuple[float, float, float], right: tuple[float, float, float]) -> float:
    return math.sqrt(sum((left[index] - right[index]) ** 2 for index in range(3)))


def _is_finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(float(value))


def _require_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT_LENGTH:
        raise ValueError(f"{name} must be a non-empty bounded string")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise ValueError(f"{name} contains a control character")


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return slug or "entity"


__all__ = [
    "AgingPolicy",
    "AgingThresholds",
    "AssociationDecision",
    "AssociationRefused",
    "AssociationResult",
    "BoundedEntityMatcher",
    "Detection",
    "parse_utc_wall_time",
]
