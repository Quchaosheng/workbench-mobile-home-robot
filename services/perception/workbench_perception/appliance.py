"""Appliance-reported state as an independent second evidence source (#567).

An appliance can report facts about itself (`door_state`, `rack_state`) that a
camera reads badly. This adapter turns one bounded appliance report into a
contract-shaped ``Observation`` with its own ``source``, timestamp, confidence
and per-attribute ``belief``, so the World Model sees a second observation
source next to the camera. It is read-only toward the appliance: it parses a
document and builds an Observation; it holds no client and can command nothing.

Scope of this slice
-------------------
What this adapter delivers:

* a bounded, strict parser and Observation builder for appliance reports;
* a distinct ``source`` value and its own freshness bounds
  (:class:`ApplianceFreshnessBounds`) that are supplied to the World Model's
  existing ``ObservationFreshnessPolicy`` rules, so an appliance that stops
  reporting ages on its own thresholds rather than the camera's;
* refusal of a report naming an entity the World Model does not hold, and of a
  malformed or oversized report, with named reasons;
* per-attribute metadata carrying ``source``, ``belief: observed``, timestamp,
  confidence and evidence reference.

What it does not do (and why):

* it does **not** make the verifier report a cross-source conflict. The World
  Model reducer currently keeps one value per attribute key and has no
  two-source comparison; adding one is a ``services/world_model`` change, which
  this issue's allowed paths forbid. That remains a blocker on #567, recorded in
  the report rather than simulated here.
* it does not add an appliance value to ``Detector``. ``Observation.detector``
  stays at the contract's existing vocabulary; the observation carries the
  default ``mock`` and the real provenance is ``source`` plus attribute
  metadata. A non-camera detector/source value is a contract decision (#599).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from pydantic import ValidationError
from workbench_contracts import (
    ATTRIBUTE_SCHEMA_VERSION,
    AttributeUpdateMode,
    ClockId,
    Observation,
    materialize_attribute_metadata,
    validate_observed_attributes,
)

DEFAULT_MAX_REPORT_BYTES = 16 * 1024
_MAX_TEXT_LENGTH = 256
_MAX_REPORT_ID_LENGTH = 128
_UTC_WALL_TIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")
_REQUIRED_REPORT_KEYS = frozenset({"report_id", "run_id", "entity_id", "reported_at", "attributes"})
_OPTIONAL_REPORT_KEYS = frozenset({"confidence", "evidence_ref"})
_DEFAULT_CONFIDENCE = 0.99


class ApplianceReportRefusal(StrEnum):
    """Named reasons an appliance report is refused at the adapter boundary."""

    OVERSIZED_REPORT = "oversized_report"
    MALFORMED_REPORT = "malformed_report"
    UNKNOWN_ENTITY = "unknown_entity"
    UNSUPPORTED_ATTRIBUTE = "unsupported_attribute"


class ApplianceReportRejected(ValueError):
    """An appliance report failed a fail-closed boundary check."""

    def __init__(self, reason: ApplianceReportRefusal, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class ApplianceFreshnessBounds:
    """Freshness bounds owned by the appliance source, not by the camera."""

    stale_after_s: float = 120.0
    lost_after_s: float = 600.0

    def __post_init__(self) -> None:
        for name in ("stale_after_s", "lost_after_s"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"{name} must be a positive finite number of seconds")
            if float(value) <= 0:
                raise ValueError(f"{name} must be greater than zero")
        if float(self.stale_after_s) > float(self.lost_after_s):
            raise ValueError("stale_after_s must be less than or equal to lost_after_s")


@dataclass(frozen=True)
class ApplianceEntity:
    """A known World Model entity the appliance may report about."""

    entity_id: str
    entity_type: str
    pose: Mapping[str, object]

    def __post_init__(self) -> None:
        _require_text(self.entity_id, "entity_id")
        _require_text(self.entity_type, "entity_type")
        if not isinstance(self.pose, Mapping):
            raise ValueError("pose must be a mapping")
        try:
            json.dumps(dict(self.pose), allow_nan=False, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"pose must be strict JSON: {exc}") from exc
        object.__setattr__(self, "pose", deepcopy(dict(self.pose)))


@dataclass(frozen=True)
class ApplianceReport:
    """One parsed, structurally valid appliance report."""

    report_id: str
    run_id: str
    entity: ApplianceEntity
    reported_at: str
    confidence: float
    evidence_ref: str
    attributes: Mapping[str, str]


class ApplianceObservationAdapter:
    """Turn one appliance report into an Observation with its own source and belief."""

    def __init__(
        self,
        *,
        source: str,
        known_entities: Iterable[ApplianceEntity],
        freshness_bounds: ApplianceFreshnessBounds | None = None,
        maximum_report_bytes: int = DEFAULT_MAX_REPORT_BYTES,
    ) -> None:
        _require_text(source, "source")
        if freshness_bounds is not None and not isinstance(freshness_bounds, ApplianceFreshnessBounds):
            raise ValueError("freshness_bounds must be ApplianceFreshnessBounds")
        if (
            isinstance(maximum_report_bytes, bool)
            or not isinstance(maximum_report_bytes, int)
            or not 1 <= maximum_report_bytes <= 64 * 1024
        ):
            raise ValueError("maximum_report_bytes must be an integer between 1 and 65536")
        entities: dict[str, ApplianceEntity] = {}
        for entity in known_entities:
            if not isinstance(entity, ApplianceEntity):
                raise ValueError("known_entities must contain ApplianceEntity values")
            if entity.entity_id in entities:
                raise ValueError(f"duplicate known entity {entity.entity_id!r}")
            entities[entity.entity_id] = entity
        if not entities:
            raise ValueError("at least one known entity is required")

        self._source = source
        self._entities = entities
        self._freshness_bounds = freshness_bounds or ApplianceFreshnessBounds()
        self._maximum_report_bytes = maximum_report_bytes

    @property
    def source(self) -> str:
        return self._source

    @property
    def freshness_bounds(self) -> ApplianceFreshnessBounds:
        return self._freshness_bounds

    @property
    def known_entity_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._entities))

    def parse_report(self, raw_report: bytes | str) -> ApplianceReport:
        """Bound-parse one report; never touches the appliance or the World State."""
        payload = self._decode(raw_report)
        missing = _REQUIRED_REPORT_KEYS - set(payload)
        unexpected = set(payload) - _REQUIRED_REPORT_KEYS - _OPTIONAL_REPORT_KEYS
        if missing or unexpected:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT,
                f"report fields differ: missing={sorted(missing)} unexpected={sorted(unexpected)}",
            )
        report_id = _require_text(payload["report_id"], "report_id", max_length=_MAX_REPORT_ID_LENGTH, rejection=True)
        run_id = _require_text(payload["run_id"], "run_id", rejection=True)
        entity_id = _require_text(payload["entity_id"], "entity_id", rejection=True)
        reported_at = _parse_utc(payload["reported_at"], "reported_at")
        confidence_raw = payload.get("confidence", _DEFAULT_CONFIDENCE)
        if (
            isinstance(confidence_raw, bool)
            or not isinstance(confidence_raw, (int, float))
            or not math.isfinite(float(confidence_raw))
            or not 0.0 <= float(confidence_raw) <= 1.0
        ):
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT, "confidence must be a finite number between 0 and 1"
            )
        entity = self._entities.get(entity_id)
        if entity is None:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.UNKNOWN_ENTITY,
                f"entity {entity_id!r} is not held by the World Model; refusing to create it",
            )
        raw_attributes = payload["attributes"]
        if not isinstance(raw_attributes, Mapping) or not raw_attributes:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT, "attributes must be a non-empty mapping"
            )
        for key, value in raw_attributes.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ApplianceReportRejected(
                    ApplianceReportRefusal.MALFORMED_REPORT, "attribute keys and values must be strings"
                )
        try:
            attributes = validate_observed_attributes(dict(raw_attributes), entity_type=entity.entity_type)
        except (TypeError, ValueError) as exc:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.UNSUPPORTED_ATTRIBUTE,
                f"attributes are not valid for entity_type {entity.entity_type!r}: {exc}",
            ) from exc
        evidence_ref = payload.get("evidence_ref")
        if evidence_ref is None:
            evidence_ref = f"{self._source}/reports/{report_id}"
        else:
            evidence_ref = _require_text(evidence_ref, "evidence_ref", rejection=True)
        return ApplianceReport(
            report_id=report_id,
            run_id=run_id,
            entity=entity,
            reported_at=reported_at,
            confidence=float(confidence_raw),
            evidence_ref=evidence_ref,
            attributes=attributes,
        )

    def to_observation(self, report: ApplianceReport) -> dict[str, object]:
        """Build a detached Observation record with per-attribute source and belief."""
        if not isinstance(report, ApplianceReport):
            raise TypeError("to_observation expects an ApplianceReport")
        observed_at = report.reported_at
        evidence_refs = [report.evidence_ref]
        metadata = materialize_attribute_metadata(
            dict(report.attributes),
            None,
            observed_at=observed_at,
            confidence=report.confidence,
            evidence_refs=evidence_refs,
            clock_id=ClockId.WALL,
            source=self._source,
            entity_type=report.entity.entity_type,
        )
        record: dict[str, object] = {
            "observation_id": f"appliance:{report.entity.entity_id}:{report.report_id}",
            "run_id": report.run_id,
            "entity_id": report.entity.entity_id,
            "entity_type": report.entity.entity_type,
            "pose": deepcopy(dict(report.entity.pose)),
            "confidence": report.confidence,
            "observed_at": observed_at,
            "clock_id": ClockId.WALL.value,
            "source": self._source,
            "evidence_refs": evidence_refs,
            "attributes": dict(report.attributes),
            "attributes_mode": AttributeUpdateMode.PARTIAL.value,
            "attributes_schema_version": ATTRIBUTE_SCHEMA_VERSION,
            "attribute_metadata": metadata,
        }
        try:
            validated = Observation.model_validate_json(
                json.dumps(record, allow_nan=False, ensure_ascii=False), strict=True
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT, f"report does not form a contract Observation: {exc}"
            ) from exc
        return validated.model_dump(mode="json", exclude_none=True)

    def make_observation(self, raw_report: bytes | str) -> dict[str, object]:
        """Parse and build in one call."""
        return self.to_observation(self.parse_report(raw_report))

    def _decode(self, raw_report: bytes | str) -> dict[str, object]:
        if isinstance(raw_report, str):
            try:
                raw_bytes = raw_report.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ApplianceReportRejected(
                    ApplianceReportRefusal.MALFORMED_REPORT, f"report is not valid UTF-8: {exc}"
                ) from exc
        elif isinstance(raw_report, (bytes, bytearray)):
            raw_bytes = bytes(raw_report)
        else:
            raise ApplianceReportRejected(ApplianceReportRefusal.MALFORMED_REPORT, "report must be bytes or text")
        if len(raw_bytes) > self._maximum_report_bytes:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.OVERSIZED_REPORT,
                f"report is {len(raw_bytes)} bytes, over the {self._maximum_report_bytes}-byte limit",
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT, f"report is not valid UTF-8: {exc}"
            ) from exc
        try:
            decoded = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_finite,
            )
        except (TypeError, ValueError) as exc:
            raise ApplianceReportRejected(
                ApplianceReportRefusal.MALFORMED_REPORT, f"report is not strict JSON: {exc}"
            ) from exc
        if not isinstance(decoded, dict):
            raise ApplianceReportRejected(ApplianceReportRefusal.MALFORMED_REPORT, "report must be a JSON object")
        return decoded


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"non-finite JSON constant {token!r} is not allowed")


def _parse_utc(value: object, label: str) -> str:
    if type(value) is not str or _UTC_WALL_TIME_PATTERN.fullmatch(value) is None:
        raise ApplianceReportRejected(
            ApplianceReportRefusal.MALFORMED_REPORT, f"{label} must be an RFC3339 UTC wall-clock timestamp"
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise ApplianceReportRejected(
            ApplianceReportRefusal.MALFORMED_REPORT, f"{label} must be an RFC3339 UTC wall-clock timestamp"
        ) from exc
    if parsed.utcoffset() != timedelta(0):
        raise ApplianceReportRejected(ApplianceReportRefusal.MALFORMED_REPORT, f"{label} must use UTC")
    return value


def _require_text(value: object, label: str, *, max_length: int = _MAX_TEXT_LENGTH, rejection: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        message = f"{label} must be a non-empty string of at most {max_length} characters"
        if rejection:
            raise ApplianceReportRejected(ApplianceReportRefusal.MALFORMED_REPORT, message)
        raise ValueError(message)
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        message = f"{label} contains a control character"
        if rejection:
            raise ApplianceReportRejected(ApplianceReportRefusal.MALFORMED_REPORT, message)
        raise ValueError(message)
    return value


def load_known_entities(manifest_path: Path | str) -> tuple[ApplianceEntity, ...]:
    """Read a bounded fixed-mount entity manifest for binding an appliance source.

    This is a read-only configuration file, not World State. In a live run the
    caller derives known entities from the reduced World State instead.
    """
    path = Path(manifest_path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ValueError(f"cannot read known-entity manifest {path}: {exc}") from exc
    if size > 64 * 1024:
        raise ValueError(f"known-entity manifest {path} is {size} bytes, over the 65536-byte limit")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"cannot parse known-entity manifest {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError("known-entity manifest must be a JSON list")
    entities: list[ApplianceEntity] = []
    for index, entry in enumerate(payload):
        if not isinstance(entry, Mapping) or set(entry) != {"entity_id", "entity_type", "pose"}:
            raise ValueError(f"known-entity manifest entry {index} must have entity_id, entity_type and pose")
        entities.append(
            ApplianceEntity(
                entity_id=entry["entity_id"],
                entity_type=entry["entity_type"],
                pose=entry["pose"],  # type: ignore[arg-type]
            )
        )
    return tuple(entities)


__all__ = [
    "DEFAULT_MAX_REPORT_BYTES",
    "ApplianceEntity",
    "ApplianceFreshnessBounds",
    "ApplianceObservationAdapter",
    "ApplianceReport",
    "ApplianceReportRefusal",
    "ApplianceReportRejected",
    "load_known_entities",
]
