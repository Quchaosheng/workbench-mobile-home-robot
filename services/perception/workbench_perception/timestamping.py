"""Camera timestamp discipline for a real camera source (#598).

``docs/algorithms/world-model.md`` requires freshness reasoning to be built on a
monotonic clock, because an NTP step must not change a staleness verdict.
``Observation.clock_id`` already distinguishes ``monotonic`` and ``wall``, but a
real depth camera's own frame timestamp arrives from the driver as host wall
time with per-frame jitter and occasional reordering under USB back-pressure.

This module owns the translation between those two worlds:

* every admitted frame is stamped ``observed_at`` from *arrival time* on an
  injected monotonic clock, anchored once to UTC so a later wall-clock step
  cannot move it;
* the driver's own timestamp is kept as a query parameter on the frame's
  evidence reference, never as ``observed_at``;
* ``source`` states the timestamp basis (``<camera_id>@monotonic-arrival``);
* a frame whose driver timestamp steps backwards further than the configured
  reorder window is refused with a named reason; a frame reordered *inside* the
  window is put back in driver order rather than dropped;
* a frame whose driver timestamp is older than the freshness bound at arrival
  is refused before any observation reaches ingestion, using the existing
  :class:`~workbench_perception.ingestion.ObservationRejected` contract;
* measured jitter and drop statistics are reported per run in one shape shared
  by the hardware and simulated paths.

The bridge builds observation records but writes no World State facts; the
caller still passes every observation through
:class:`~workbench_perception.ingestion.ObservationIngestionAdapter`.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal

from workbench_contracts import ClockId

from .ingestion import ObservationRejected

TIMESTAMP_BASIS = "monotonic-arrival"
STATISTICS_SCHEMA_VERSION = "camera-timestamp-stats-v1"
CAPTURE_CLASSES = frozenset({"SIMULATED", "HARDWARE"})
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NS_PER_SECOND = 1_000_000_000
_NS_PER_MICROSECOND = 1_000
_OBSERVATION_FIELDS = frozenset({"observation_id", "run_id", "entity_id", "entity_type", "pose", "confidence"})
_BRIDGE_OWNED_FIELDS = frozenset({"observed_at", "clock_id", "source", "evidence_refs"})
_MAX_IDENTIFIER_LENGTH = 256


class CameraTimestampRefusal(StrEnum):
    """Named reasons a camera frame is refused before ingestion."""

    MALFORMED_FRAME = "malformed_frame"
    DRIVER_TIMESTAMP_REGRESSION = "driver_timestamp_regression"
    FRAME_ARRIVES_LATE = "frame_arrives_late"


class CameraFrameRejected(ObservationRejected):
    """A frame was refused at the camera boundary before any observation exists.

    Subclasses :class:`ObservationRejected` so callers that already catch the
    ingestion rejection contract treat a camera refusal the same way.
    """

    def __init__(self, reason: CameraTimestampRefusal, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


def wall_time_ns(value: datetime) -> int:
    """Return nanoseconds since the UTC epoch for a timezone-aware datetime."""
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("wall clock value must be a timezone-aware datetime")
    delta = value.astimezone(UTC) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * _NS_PER_SECOND + delta.microseconds * _NS_PER_MICROSECOND


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("wall clock must return a timezone-aware datetime")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class CameraFrame:
    """One driver frame plus the observation fields it carries.

    ``driver_timestamp_ns`` is the driver's own host wall-clock timestamp in
    nanoseconds. ``observation_fields`` holds the detection fields the caller
    owns (identity, pose, confidence and so on); the bridge owns and overwrites
    ``observed_at``, ``clock_id``, ``source`` and ``evidence_refs``.
    """

    sequence_no: int
    driver_timestamp_ns: int
    observation_fields: Mapping[str, object]
    evidence_ref: str | None = None


@dataclass(frozen=True)
class StampedCameraFrame:
    """An admitted frame stamped on the suite's monotonic arrival clock."""

    sequence_no: int
    driver_timestamp_ns: int
    arrival_monotonic_ns: int
    observed_at: str
    clock_id: ClockId
    source: str
    evidence_refs: tuple[str, ...]
    reordered: bool
    observation_fields: Mapping[str, object]

    def as_observation(self) -> dict[str, object]:
        """Return a detached observation record ready for the ingestion adapter."""
        record = copy.deepcopy(dict(self.observation_fields))
        record["observed_at"] = self.observed_at
        record["clock_id"] = self.clock_id.value
        record["source"] = self.source
        record["evidence_refs"] = list(self.evidence_refs)
        return record


@dataclass(frozen=True)
class TimestampStatistics:
    """Measured timestamp health for one camera run (hardware or simulated)."""

    capture_class: str
    frames_received: int
    frames_admitted: int
    frames_refused: int
    frames_reordered: int
    frames_pending: int
    max_backwards_step_ns: int
    jitter_ns: int | None
    jitter_sample_count: int
    refusal_reasons: tuple[tuple[str, int], ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": STATISTICS_SCHEMA_VERSION,
            "capture_class": self.capture_class,
            "frames_received": self.frames_received,
            "frames_admitted": self.frames_admitted,
            "frames_refused": self.frames_refused,
            "frames_reordered": self.frames_reordered,
            "frames_pending": self.frames_pending,
            "max_backwards_step_ns": self.max_backwards_step_ns,
            "jitter_ns": self.jitter_ns,
            "jitter_sample_count": self.jitter_sample_count,
            "refusal_reasons": {reason: count for reason, count in self.refusal_reasons},
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), allow_nan=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, payload: str) -> TimestampStatistics:
        """Parse one statistics document; the same parser reads both paths."""
        try:
            decoded = json.loads(payload, object_pairs_hook=_reject_duplicate_keys)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"timestamp statistics are not valid JSON: {exc}") from exc
        return cls.from_dict(decoded)

    @classmethod
    def from_dict(cls, payload: object) -> TimestampStatistics:
        if not isinstance(payload, Mapping):
            raise ValueError("timestamp statistics must be a JSON object")
        expected = {
            "schema_version",
            "capture_class",
            "frames_received",
            "frames_admitted",
            "frames_refused",
            "frames_reordered",
            "frames_pending",
            "max_backwards_step_ns",
            "jitter_ns",
            "jitter_sample_count",
            "refusal_reasons",
        }
        if set(payload) != expected:
            missing = sorted(expected - set(payload))
            unexpected = sorted(set(payload) - expected)
            raise ValueError(f"timestamp statistics fields differ: missing={missing} unexpected={unexpected}")
        if payload["schema_version"] != STATISTICS_SCHEMA_VERSION:
            raise ValueError(f"unsupported timestamp statistics schema_version {payload['schema_version']!r}")
        capture_class = payload["capture_class"]
        if capture_class not in CAPTURE_CLASSES:
            raise ValueError(f"capture_class must be one of {sorted(CAPTURE_CLASSES)}")
        counters: dict[str, int] = {}
        for name in (
            "frames_received",
            "frames_admitted",
            "frames_refused",
            "frames_reordered",
            "frames_pending",
            "max_backwards_step_ns",
            "jitter_sample_count",
        ):
            value = payload[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
            counters[name] = value
        jitter = payload["jitter_ns"]
        if jitter is not None and (isinstance(jitter, bool) or not isinstance(jitter, int) or jitter < 0):
            raise ValueError("jitter_ns must be a non-negative integer or null")
        refusal_reasons = payload["refusal_reasons"]
        if not isinstance(refusal_reasons, Mapping):
            raise ValueError("refusal_reasons must be an object")
        reasons: list[tuple[str, int]] = []
        for reason, count in refusal_reasons.items():
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("refusal_reasons keys must be non-empty strings")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("refusal_reasons counts must be non-negative integers")
            reasons.append((reason, count))
        reasons.sort()
        return cls(
            capture_class=capture_class,
            frames_received=counters["frames_received"],
            frames_admitted=counters["frames_admitted"],
            frames_refused=counters["frames_refused"],
            frames_reordered=counters["frames_reordered"],
            frames_pending=counters["frames_pending"],
            max_backwards_step_ns=counters["max_backwards_step_ns"],
            jitter_ns=jitter,
            jitter_sample_count=counters["jitter_sample_count"],
            refusal_reasons=tuple(reasons),
        )


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


@dataclass
class _PendingFrame:
    frame: CameraFrame
    arrival_monotonic_ns: int
    observed_at: str
    reordered: bool


class CameraTimestampBridge:
    """Stamp camera observations from monotonic arrival time with reorder handling."""

    def __init__(
        self,
        *,
        camera_id: str,
        monotonic_ns: Callable[[], int],
        wall_now: Callable[[], datetime],
        reorder_window: timedelta = timedelta(milliseconds=20),
        freshness_bound: timedelta = timedelta(milliseconds=250),
        capture_class: Literal["SIMULATED", "HARDWARE"] = "SIMULATED",
    ) -> None:
        _require_non_empty_string(camera_id, "camera_id")
        if not callable(monotonic_ns) or not callable(wall_now):
            raise ValueError("camera clocks must be callables")
        _require_duration(reorder_window, "reorder_window", allow_zero=True)
        _require_duration(freshness_bound, "freshness_bound", allow_zero=False)
        if capture_class not in CAPTURE_CLASSES:
            raise ValueError(f"capture_class must be one of {sorted(CAPTURE_CLASSES)}")

        self._camera_id = camera_id
        self._monotonic_ns = monotonic_ns
        self._wall_now = wall_now
        self._reorder_window_ns = _duration_ns(reorder_window)
        self._freshness_bound_ns = _duration_ns(freshness_bound)
        self._capture_class = capture_class
        self._source = f"{camera_id}@{TIMESTAMP_BASIS}"

        # Anchor monotonic elapsed time to UTC once. Later NTP steps change
        # wall_now() but cannot move an observed_at already anchored here.
        self._anchor_monotonic_ns = self._read_monotonic()
        self._anchor_wall = self._read_wall()

        self._pending: list[_PendingFrame] = []
        self._previous_received_driver_ts_ns: int | None = None
        self._highest_driver_ts_ns: int | None = None
        self._last_arrival_monotonic_ns: int | None = None
        self._last_emitted_driver_ts_ns: int | None = None
        self._driver_intervals_ns: list[int] = []

        self._frames_received = 0
        self._frames_admitted = 0
        self._frames_refused = 0
        self._frames_reordered = 0
        self._max_backwards_step_ns = 0
        self._refusal_counts: dict[str, int] = {}

    @property
    def camera_id(self) -> str:
        return self._camera_id

    @property
    def source(self) -> str:
        """The source string every observation from this bridge carries."""
        return self._source

    @property
    def reorder_window_ns(self) -> int:
        return self._reorder_window_ns

    @property
    def freshness_bound_ns(self) -> int:
        return self._freshness_bound_ns

    def now_utc(self) -> datetime:
        """Current UTC instant mapped from the monotonic clock, for replay-safe ``now``."""
        return self._mapped_utc(self._read_monotonic())

    def submit(self, frame: CameraFrame) -> list[StampedCameraFrame]:
        """Accept one frame and return any frames released in driver order.

        Frames are released once the highest driver timestamp seen is at least
        ``reorder_window`` ahead of them, so a frame reordered inside the window
        is placed back in order rather than dropped. Call :meth:`flush` at the
        end of a run to release the remaining tail.
        """
        self._frames_received += 1
        try:
            _validate_frame(frame)
        except CameraFrameRejected as exc:
            self._record_refusal(exc.reason)
            raise

        arrival_monotonic_ns = self._read_monotonic()
        arrival_wall = self._read_wall()
        arrival_wall_ns = wall_time_ns(arrival_wall)
        if self._last_arrival_monotonic_ns is not None and arrival_monotonic_ns < self._last_arrival_monotonic_ns:
            self._refuse(
                CameraTimestampRefusal.MALFORMED_FRAME,
                "monotonic arrival clock moved backwards",
            )

        lag_ns = arrival_wall_ns - frame.driver_timestamp_ns
        if lag_ns > self._freshness_bound_ns:
            self._refuse(
                CameraTimestampRefusal.FRAME_ARRIVES_LATE,
                f"frame {frame.sequence_no} arrived {lag_ns} ns after its driver timestamp "
                f"(bound {self._freshness_bound_ns} ns)",
            )

        reordered = False
        previous_driver_ts = self._previous_received_driver_ts_ns
        if previous_driver_ts is not None and frame.driver_timestamp_ns < previous_driver_ts:
            backwards_ns = previous_driver_ts - frame.driver_timestamp_ns
            self._max_backwards_step_ns = max(self._max_backwards_step_ns, backwards_ns)
            if backwards_ns > self._reorder_window_ns:
                self._refuse(
                    CameraTimestampRefusal.DRIVER_TIMESTAMP_REGRESSION,
                    f"frame {frame.sequence_no} driver timestamp went backwards by {backwards_ns} ns, "
                    f"beyond the reorder window {self._reorder_window_ns} ns",
                )
            reordered = True
        highest_before = self._highest_driver_ts_ns
        if highest_before is not None and frame.driver_timestamp_ns < highest_before:
            reordered = True

        self._previous_received_driver_ts_ns = frame.driver_timestamp_ns
        if highest_before is None or frame.driver_timestamp_ns > highest_before:
            self._highest_driver_ts_ns = frame.driver_timestamp_ns
        self._last_arrival_monotonic_ns = arrival_monotonic_ns
        if reordered:
            self._frames_reordered += 1

        pending = _PendingFrame(
            frame=frame,
            arrival_monotonic_ns=arrival_monotonic_ns,
            observed_at=_format_utc(self._mapped_utc(arrival_monotonic_ns)),
            reordered=reordered,
        )
        self._insert_pending(pending)
        assert self._highest_driver_ts_ns is not None
        return self._drain(self._highest_driver_ts_ns - self._reorder_window_ns)

    def flush(self) -> list[StampedCameraFrame]:
        """Release every buffered frame in driver timestamp order."""
        return self._drain(None)

    def statistics(self) -> TimestampStatistics:
        return TimestampStatistics(
            capture_class=self._capture_class,
            frames_received=self._frames_received,
            frames_admitted=self._frames_admitted,
            frames_refused=self._frames_refused,
            frames_reordered=self._frames_reordered,
            frames_pending=len(self._pending),
            max_backwards_step_ns=self._max_backwards_step_ns,
            jitter_ns=_jitter_ns(self._driver_intervals_ns),
            jitter_sample_count=len(self._driver_intervals_ns),
            refusal_reasons=tuple(sorted(self._refusal_counts.items())),
        )

    def _mapped_utc(self, arrival_monotonic_ns: int) -> datetime:
        elapsed_ns = arrival_monotonic_ns - self._anchor_monotonic_ns
        microseconds, _remainder = divmod(elapsed_ns, _NS_PER_MICROSECOND)
        return self._anchor_wall + timedelta(microseconds=microseconds)

    def _read_monotonic(self) -> int:
        value = self._monotonic_ns()
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("monotonic clock must return a non-negative integer of nanoseconds")
        return value

    def _read_wall(self) -> datetime:
        return _utc(self._wall_now())

    def _insert_pending(self, pending: _PendingFrame) -> None:
        index = 0
        while (
            index < len(self._pending)
            and self._pending[index].frame.driver_timestamp_ns <= pending.frame.driver_timestamp_ns
        ):
            index += 1
        self._pending.insert(index, pending)

    def _drain(self, threshold_ns: int | None) -> list[StampedCameraFrame]:
        emitted: list[StampedCameraFrame] = []
        while self._pending and (threshold_ns is None or self._pending[0].frame.driver_timestamp_ns <= threshold_ns):
            emitted.append(self._emit(self._pending.pop(0)))
        return emitted

    def _emit(self, pending: _PendingFrame) -> StampedCameraFrame:
        frame = pending.frame
        evidence_refs = (_evidence_ref(self._camera_id, frame),)
        if self._last_emitted_driver_ts_ns is not None:
            self._driver_intervals_ns.append(frame.driver_timestamp_ns - self._last_emitted_driver_ts_ns)
        self._last_emitted_driver_ts_ns = frame.driver_timestamp_ns
        self._frames_admitted += 1
        return StampedCameraFrame(
            sequence_no=frame.sequence_no,
            driver_timestamp_ns=frame.driver_timestamp_ns,
            arrival_monotonic_ns=pending.arrival_monotonic_ns,
            observed_at=pending.observed_at,
            clock_id=ClockId.MONOTONIC,
            source=self._source,
            evidence_refs=evidence_refs,
            reordered=pending.reordered,
            observation_fields=copy.deepcopy(dict(frame.observation_fields)),
        )

    def _refuse(self, reason: CameraTimestampRefusal, detail: str) -> None:
        self._record_refusal(reason)
        raise CameraFrameRejected(reason, detail)

    def _record_refusal(self, reason: CameraTimestampRefusal) -> None:
        self._frames_refused += 1
        self._refusal_counts[reason.value] = self._refusal_counts.get(reason.value, 0) + 1


def _evidence_ref(camera_id: str, frame: CameraFrame) -> str:
    base = frame.evidence_ref if frame.evidence_ref is not None else f"frame://{camera_id}/{frame.sequence_no:06d}"
    return f"{base}?driver_timestamp_ns={frame.driver_timestamp_ns}&driver_clock=wall"


def _jitter_ns(intervals_ns: Sequence[int]) -> int | None:
    """Mean absolute deviation from the median inter-frame driver interval."""
    if len(intervals_ns) < 2:
        return None
    ordered = sorted(intervals_ns)
    midpoint = len(ordered) // 2
    median = ordered[midpoint] if len(ordered) % 2 else (ordered[midpoint - 1] + ordered[midpoint]) / 2.0
    deviation = sum(abs(value - median) for value in intervals_ns) / len(intervals_ns)
    return round(deviation)


def _validate_frame(frame: object) -> None:
    if not isinstance(frame, CameraFrame):
        raise CameraFrameRejected(CameraTimestampRefusal.MALFORMED_FRAME, "frame must be a CameraFrame")
    if isinstance(frame.sequence_no, bool) or not isinstance(frame.sequence_no, int) or frame.sequence_no < 0:
        raise CameraFrameRejected(CameraTimestampRefusal.MALFORMED_FRAME, "sequence_no must be a non-negative integer")
    if (
        isinstance(frame.driver_timestamp_ns, bool)
        or not isinstance(frame.driver_timestamp_ns, int)
        or frame.driver_timestamp_ns < 0
    ):
        raise CameraFrameRejected(
            CameraTimestampRefusal.MALFORMED_FRAME, "driver_timestamp_ns must be a non-negative integer"
        )
    if not isinstance(frame.observation_fields, Mapping):
        raise CameraFrameRejected(CameraTimestampRefusal.MALFORMED_FRAME, "observation_fields must be a mapping")
    fields = frame.observation_fields
    if not _OBSERVATION_FIELDS.issubset(fields):
        missing = sorted(_OBSERVATION_FIELDS - set(fields))
        raise CameraFrameRejected(
            CameraTimestampRefusal.MALFORMED_FRAME,
            f"observation_fields is missing required fields: {missing}",
        )
    owned = _BRIDGE_OWNED_FIELDS & set(fields)
    if owned:
        raise CameraFrameRejected(
            CameraTimestampRefusal.MALFORMED_FRAME,
            f"observation_fields may not supply bridge-owned fields: {sorted(owned)}",
        )
    try:
        json.dumps(dict(fields), allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise CameraFrameRejected(
            CameraTimestampRefusal.MALFORMED_FRAME, f"observation_fields are not strict JSON: {exc}"
        ) from exc
    if frame.evidence_ref is not None:
        _require_non_empty_string(frame.evidence_ref, "evidence_ref", rejection=True)
        if "?" in frame.evidence_ref:
            raise CameraFrameRejected(
                CameraTimestampRefusal.MALFORMED_FRAME, "evidence_ref may not contain a query string"
            )


def _require_non_empty_string(value: object, name: str, *, rejection: bool = False) -> None:
    error_type = CameraFrameRejected if rejection else ValueError
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_IDENTIFIER_LENGTH:
        if rejection:
            raise error_type(CameraTimestampRefusal.MALFORMED_FRAME, f"{name} must be a non-empty bounded string")
        raise error_type(f"{name} must be a non-empty bounded string")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        if rejection:
            raise error_type(CameraTimestampRefusal.MALFORMED_FRAME, f"{name} contains a control character")
        raise error_type(f"{name} contains a control character")


def _require_duration(value: object, name: str, *, allow_zero: bool) -> None:
    if not isinstance(value, timedelta):
        raise ValueError(f"{name} must be a timedelta")
    total_ns = _duration_ns(value)
    if total_ns < 0 or (not allow_zero and total_ns == 0):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")
    if total_ns > 60 * _NS_PER_SECOND:
        raise ValueError(f"{name} must be at most 60 seconds")


def _duration_ns(value: timedelta) -> int:
    return (value.days * 86400 + value.seconds) * _NS_PER_SECOND + value.microseconds * _NS_PER_MICROSECOND


# --- Simulated source -------------------------------------------------------


class SimulatedCameraClock:
    """Deterministic dual clock for the simulated camera stream."""

    def __init__(self, *, start_wall: datetime, start_monotonic_ns: int = 0) -> None:
        self._wall = _utc(start_wall)
        if isinstance(start_monotonic_ns, bool) or not isinstance(start_monotonic_ns, int) or start_monotonic_ns < 0:
            raise ValueError("start_monotonic_ns must be a non-negative integer")
        self._monotonic_ns = start_monotonic_ns

    def monotonic_ns(self) -> int:
        return self._monotonic_ns

    def wall_now(self) -> datetime:
        return self._wall

    def set(self, *, monotonic_ns: int, wall: datetime) -> None:
        if isinstance(monotonic_ns, bool) or not isinstance(monotonic_ns, int) or monotonic_ns < 0:
            raise ValueError("monotonic_ns must be a non-negative integer")
        self._monotonic_ns = monotonic_ns
        self._wall = _utc(wall)


@dataclass(frozen=True)
class SimulatedFrameSpec:
    """One scripted arrival in a simulated camera stream."""

    sequence_no: int
    driver_timestamp_ns: int
    arrival_monotonic_ns: int
    arrival_wall: datetime
    observation_fields: Mapping[str, object]
    evidence_ref: str | None = None


@dataclass(frozen=True)
class SimulatedCameraRun:
    admitted: tuple[StampedCameraFrame, ...]
    refusals: tuple[tuple[int, str], ...]
    statistics: TimestampStatistics


class SimulatedCameraSource:
    """Drive the same bridge with scripted arrivals so both paths share one stats shape."""

    def __init__(self, bridge: CameraTimestampBridge, clock: SimulatedCameraClock) -> None:
        if not isinstance(bridge, CameraTimestampBridge):
            raise ValueError("bridge must be a CameraTimestampBridge")
        if not isinstance(clock, SimulatedCameraClock):
            raise ValueError("clock must be a SimulatedCameraClock")
        self._bridge = bridge
        self._clock = clock

    def run(self, specs: Sequence[SimulatedFrameSpec]) -> SimulatedCameraRun:
        admitted: list[StampedCameraFrame] = []
        refusals: list[tuple[int, str]] = []
        for spec in specs:
            if not isinstance(spec, SimulatedFrameSpec):
                raise ValueError("simulated camera specs must be SimulatedFrameSpec values")
            self._clock.set(monotonic_ns=spec.arrival_monotonic_ns, wall=spec.arrival_wall)
            frame = CameraFrame(
                sequence_no=spec.sequence_no,
                driver_timestamp_ns=spec.driver_timestamp_ns,
                observation_fields=spec.observation_fields,
                evidence_ref=spec.evidence_ref,
            )
            try:
                admitted.extend(self._bridge.submit(frame))
            except CameraFrameRejected as exc:
                refusals.append((spec.sequence_no, exc.reason.value))
        admitted.extend(self._bridge.flush())
        admitted.sort(key=lambda stamped: stamped.driver_timestamp_ns)
        return SimulatedCameraRun(
            admitted=tuple(admitted),
            refusals=tuple(refusals),
            statistics=self._bridge.statistics(),
        )


def simulated_frame_specs(
    *,
    count: int,
    run_id: str,
    camera_id: str,
    start_wall: datetime,
    period_ns: int = 50_000_000,
    capture_lag_ns: int = 10_000_000,
    jitter_pattern_ns: Sequence[int] = (0, 4_000_000, -3_000_000, 2_000_000, -1_000_000),
    start_monotonic_ns: int = 1_000_000_000,
    entity_id: str = "red_block",
    entity_type: str = "block",
) -> list[SimulatedFrameSpec]:
    """Build a deterministic jittery frame sequence with wall driver timestamps."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("count must be a positive integer")
    if period_ns < 1 or capture_lag_ns < 1:
        raise ValueError("period_ns and capture_lag_ns must be positive")
    start = _utc(start_wall)
    start_ns = wall_time_ns(start)
    specs: list[SimulatedFrameSpec] = []
    for index in range(count):
        capture_wall_ns = start_ns + index * period_ns
        jitter = int(jitter_pattern_ns[index % len(jitter_pattern_ns)]) if jitter_pattern_ns else 0
        driver_timestamp_ns = capture_wall_ns + jitter
        arrival_wall_ns = capture_wall_ns + capture_lag_ns
        arrival_wall = _EPOCH + timedelta(microseconds=arrival_wall_ns // _NS_PER_MICROSECOND)
        specs.append(
            SimulatedFrameSpec(
                sequence_no=index,
                driver_timestamp_ns=driver_timestamp_ns,
                arrival_monotonic_ns=start_monotonic_ns + index * period_ns,
                arrival_wall=arrival_wall,
                observation_fields={
                    "observation_id": f"obs-{index:06d}",
                    "run_id": run_id,
                    "entity_id": entity_id,
                    "entity_type": entity_type,
                    "pose": {
                        "frame_id": "camera_optical",
                        "position": {"x": 0.2, "y": 0.1, "z": 0.5},
                        "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                    },
                    "confidence": 0.95,
                    "detector": "apriltag",
                },
                evidence_ref=f"frame://{camera_id}/{index:06d}",
            )
        )
    return specs


__all__ = [
    "CAPTURE_CLASSES",
    "TIMESTAMP_BASIS",
    "CameraFrame",
    "CameraFrameRejected",
    "CameraTimestampBridge",
    "CameraTimestampRefusal",
    "SimulatedCameraClock",
    "SimulatedCameraRun",
    "SimulatedCameraSource",
    "SimulatedFrameSpec",
    "StampedCameraFrame",
    "TimestampStatistics",
    "simulated_frame_specs",
    "wall_time_ns",
]
