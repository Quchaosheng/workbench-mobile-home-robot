"""Reproducible calibration producer for camera extrinsics and intrinsics (#554).

The ingestion boundary (:mod:`workbench_perception.ingestion`) already accepts a
``CalibrationRecord`` and refuses an observation naming a revision it does not
hold. Nothing produced such a record, so every run hand-typed one.

This module produces one from a recorded capture set and a written procedure:

* a pinhole intrinsics fit and a rigid camera-to-target transform are computed
  in pure Python from the capture's pixel / camera-point / target-point
  correspondences; the same capture bytes reproduce the same record bytes;
* the record carries the existing ``CalibrationRecord`` shape unchanged; its
  raw capture reference, capture and record digests, residual, sample count,
  view count, pose coverage and expiry live beside it in a canonical evidence
  document, so nothing in the ingestion contract has to change;
* a revision id is derived from ``(camera, procedure, capture digest)``; a
  producer run that would overwrite an existing revision with different bytes
  is refused rather than silently replaced;
* a simulated capture is marked ``simulated`` and cannot be promoted to a
  physical calibration; only a capture declared ``physical`` with instrument
  metadata produces a physical record;
* the procedure names the required target type, pose coverage and acceptance
  residual *before* data is collected, and a capture below coverage or above
  residual is refused with the measured value rather than a relaxed threshold.

The producer makes no claim about a physical camera: no hardware capture is
committed and every committed capture here is labelled ``simulated``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

from workbench_contracts import ClockId

from .ingestion import CalibrationRecord

PROCEDURE_SCHEMA_VERSION = "calibration-procedure-v1"
CAPTURE_SCHEMA_VERSION = "calibration-capture-v1"
EVIDENCE_SCHEMA_VERSION = "calibration-evidence-v1"
CAPTURE_CLASSES = ("simulated", "physical")
MAX_CAPTURE_BYTES = 1024 * 1024
MAX_PROCEDURE_BYTES = 64 * 1024
MAX_EVIDENCE_BYTES = 64 * 1024
MAX_RECORD_BYTES = 16 * 1024
MAX_SAMPLES = 4096
_RECORD_FILENAME = "record.json"
_EVIDENCE_FILENAME = "evidence.json"
_RAW_CAPTURE_FILENAME = "raw_capture.json"
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_UTC_WALL_TIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")
_REPO_ROOT = Path(__file__).resolve().parents[3]


class CalibrationError(ValueError):
    """Base class for fail-closed calibration producer and loader errors."""


class CalibrationProcedureError(CalibrationError):
    """The calibration procedure document is malformed or incomplete."""


class CalibrationCaptureError(CalibrationError):
    """A capture set is malformed, incomplete or does not meet the procedure."""


class CalibrationResidualExceeded(CalibrationError):
    """The fit is worse than the procedure's acceptance residual."""

    def __init__(self, message: str, *, reprojection_residual_px: float, transform_residual_m: float) -> None:
        super().__init__(message)
        self.reprojection_residual_px = reprojection_residual_px
        self.transform_residual_m = transform_residual_m


class CalibrationRevisionCollision(CalibrationError):
    """A revision already exists with different bytes."""


class CalibrationBundleError(CalibrationError):
    """A produced calibration bundle fails its integrity or provenance checks."""


class CalibrationPromotionError(CalibrationError):
    """A simulated calibration cannot be relabelled as physical."""


# ---------------------------------------------------------------------------
# Strict bounded JSON helpers
# ---------------------------------------------------------------------------


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _loads_strict(text: str, label: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except (TypeError, ValueError) as exc:
        raise CalibrationError(f"{label} is not valid JSON: {exc}") from exc


def _read_bounded(path: Path, limit: int, label: str) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise CalibrationError(f"cannot read {label} {path}: {exc}") from exc
    if size > limit:
        raise CalibrationError(f"{label} {path} is {size} bytes, over the {limit}-byte limit")
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise CalibrationError(f"cannot read {label} {path}: {exc}") from exc
    if len(payload) > limit:
        raise CalibrationError(f"{label} {path} grew to {len(payload)} bytes, over the {limit}-byte limit")
    return payload


def _decode_json_bytes(payload: bytes, label: str) -> dict[str, object]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CalibrationError(f"{label} is not valid UTF-8: {exc}") from exc
    decoded = _loads_strict(text, label)
    if not isinstance(decoded, dict):
        raise CalibrationError(f"{label} must be a JSON object")
    return decoded


def _canonical_json(payload: object) -> bytes:
    try:
        text = json.dumps(payload, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise CalibrationError(f"payload is not canonical JSON: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _parse_utc(value: object, label: str) -> datetime:
    if type(value) is not str or _UTC_WALL_TIME_PATTERN.fullmatch(value) is None:
        raise CalibrationError(f"{label} must be an RFC3339 UTC wall-clock timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise CalibrationError(f"{label} must be an RFC3339 UTC wall-clock timestamp") from exc
    if parsed.utcoffset() != timedelta(0):
        raise CalibrationError(f"{label} must use UTC")
    return parsed


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _require_text(value: object, label: str, *, max_length: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise CalibrationError(f"{label} must be a non-empty string of at most {max_length} characters")
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        raise CalibrationError(f"{label} contains a control character")
    return value


def _require_positive_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationError(f"{label} must be a positive finite number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise CalibrationError(f"{label} must be a positive finite number")
    return number


def _require_non_negative_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CalibrationError(f"{label} must be a non-negative integer")
    return value


def _rounded(value: float, digits: int = 9) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return slug[:48] or "value"


# ---------------------------------------------------------------------------
# Procedure
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CalibrationProcedure:
    """The written plan a capture set is judged against before fitting."""

    procedure: str
    required_target_type: str
    minimum_view_count: int
    minimum_sample_count: int
    minimum_extrinsic_sample_count: int
    minimum_x_span_m: float
    minimum_y_span_m: float
    minimum_z_span_m: float
    acceptance_residual_px: float
    acceptance_residual_m: float
    expiry_days: int
    source_frame: str
    target_frame: str
    clock_id: ClockId = ClockId.WALL

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> CalibrationProcedure:
        expected = {
            "schema_version",
            "procedure",
            "required_target_type",
            "minimum_view_count",
            "minimum_sample_count",
            "minimum_extrinsic_sample_count",
            "minimum_x_span_m",
            "minimum_y_span_m",
            "minimum_z_span_m",
            "acceptance_residual_px",
            "acceptance_residual_m",
            "expiry_days",
            "source_frame",
            "target_frame",
            "clock_id",
        }
        if set(payload) != expected:
            missing = sorted(expected - set(payload))
            unexpected = sorted(set(payload) - expected)
            raise CalibrationProcedureError(
                f"calibration procedure fields differ: missing={missing} unexpected={unexpected}"
            )
        if payload["schema_version"] != PROCEDURE_SCHEMA_VERSION:
            raise CalibrationProcedureError(
                f"unsupported calibration procedure schema_version {payload['schema_version']!r}"
            )
        try:
            procedure = _require_text(payload["procedure"], "procedure")
            target_type = _require_text(payload["required_target_type"], "required_target_type")
            source_frame = _require_text(payload["source_frame"], "source_frame")
            target_frame = _require_text(payload["target_frame"], "target_frame")
            clock_value = payload["clock_id"]
            if clock_value != ClockId.WALL.value:
                raise CalibrationProcedureError("calibration procedure clock_id must be 'wall'")
            view_count = _require_non_negative_int(payload["minimum_view_count"], "minimum_view_count")
            sample_count = _require_non_negative_int(payload["minimum_sample_count"], "minimum_sample_count")
            extrinsic_sample_count = _require_non_negative_int(
                payload["minimum_extrinsic_sample_count"], "minimum_extrinsic_sample_count"
            )
            expiry_days = _require_non_negative_int(payload["expiry_days"], "expiry_days")
            if view_count < 3:
                raise CalibrationProcedureError("minimum_view_count must be at least 3")
            if sample_count < 6:
                raise CalibrationProcedureError("minimum_sample_count must be at least 6")
            if extrinsic_sample_count < 6:
                raise CalibrationProcedureError("minimum_extrinsic_sample_count must be at least 6")
            if not 1 <= expiry_days <= 3650:
                raise CalibrationProcedureError("expiry_days must be between 1 and 3650")
            return cls(
                procedure=procedure,
                required_target_type=target_type,
                minimum_view_count=view_count,
                minimum_sample_count=sample_count,
                minimum_extrinsic_sample_count=extrinsic_sample_count,
                minimum_x_span_m=_require_positive_number(payload["minimum_x_span_m"], "minimum_x_span_m"),
                minimum_y_span_m=_require_positive_number(payload["minimum_y_span_m"], "minimum_y_span_m"),
                minimum_z_span_m=_require_positive_number(payload["minimum_z_span_m"], "minimum_z_span_m"),
                acceptance_residual_px=_require_positive_number(
                    payload["acceptance_residual_px"], "acceptance_residual_px"
                ),
                acceptance_residual_m=_require_positive_number(
                    payload["acceptance_residual_m"], "acceptance_residual_m"
                ),
                expiry_days=expiry_days,
                source_frame=source_frame,
                target_frame=target_frame,
                clock_id=ClockId.WALL,
            )
        except CalibrationProcedureError:
            raise
        except CalibrationError as exc:
            raise CalibrationProcedureError(str(exc)) from exc

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": PROCEDURE_SCHEMA_VERSION,
            "procedure": self.procedure,
            "required_target_type": self.required_target_type,
            "minimum_view_count": self.minimum_view_count,
            "minimum_sample_count": self.minimum_sample_count,
            "minimum_extrinsic_sample_count": self.minimum_extrinsic_sample_count,
            "minimum_x_span_m": self.minimum_x_span_m,
            "minimum_y_span_m": self.minimum_y_span_m,
            "minimum_z_span_m": self.minimum_z_span_m,
            "acceptance_residual_px": self.acceptance_residual_px,
            "acceptance_residual_m": self.acceptance_residual_m,
            "expiry_days": self.expiry_days,
            "source_frame": self.source_frame,
            "target_frame": self.target_frame,
            "clock_id": self.clock_id.value,
        }


def load_procedure(path: Path | str) -> tuple[CalibrationProcedure, bytes]:
    procedure_path = Path(path)
    raw_bytes = _read_bounded(procedure_path, MAX_PROCEDURE_BYTES, "calibration procedure")
    payload = _decode_json_bytes(raw_bytes, "calibration procedure")
    try:
        return CalibrationProcedure.from_dict(payload), raw_bytes
    except CalibrationError as exc:
        raise CalibrationProcedureError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CaptureSample:
    view_id: str
    target_id: str
    target_point_m: tuple[float, float, float]
    camera_point_m: tuple[float, float, float]
    pixel: tuple[float, float]


@dataclass(frozen=True)
class _ParsedCapture:
    camera_id: str
    procedure: str
    capture_class: str
    captured_at: datetime
    target_type: str
    extrinsic_view_id: str
    instrument: Mapping[str, object] | None
    samples: tuple[_CaptureSample, ...]

    @property
    def view_count(self) -> int:
        return len({sample.view_id for sample in self.samples})

    @property
    def extrinsic_samples(self) -> tuple[_CaptureSample, ...]:
        return tuple(sample for sample in self.samples if sample.view_id == self.extrinsic_view_id)

    @property
    def pose_coverage_m(self) -> Mapping[str, float]:
        """Camera-frame spatial spread of the target at the calibrated mounting pose."""
        extrinsic = self.extrinsic_samples or self.samples
        return MappingProxyType(
            {
                "x_span_m": _span([sample.camera_point_m[0] for sample in extrinsic]),
                "y_span_m": _span([sample.camera_point_m[1] for sample in extrinsic]),
                "z_span_m": _span([sample.camera_point_m[2] for sample in extrinsic]),
            }
        )


_CAPTURE_REQUIRED = {
    "schema_version",
    "camera_id",
    "procedure",
    "capture_class",
    "captured_at",
    "target_type",
    "extrinsic_view_id",
    "instrument",
    "samples",
}
_CAPTURE_OPTIONAL = {"notes"}
_SAMPLE_KEYS = {"view_id", "target_id", "target_point_m", "camera_point_m", "pixel"}
_INSTRUMENT_KEYS = {"instrument_id", "fixture_id", "operator", "measured_at"}


def _span(values: Sequence[float]) -> float:
    return max(values) - min(values)


def _parse_point(value: object, length: int, label: str) -> tuple[float, ...]:
    if not isinstance(value, list | tuple) or len(value) != length:
        raise CalibrationCaptureError(f"{label} must be a list of {length} finite numbers")
    numbers: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int | float) or not math.isfinite(float(item)):
            raise CalibrationCaptureError(f"{label} must be a list of {length} finite numbers")
        numbers.append(float(item))
    return tuple(numbers)


def _parse_capture(payload: object, procedure: CalibrationProcedure | None) -> _ParsedCapture:
    if not isinstance(payload, Mapping):
        raise CalibrationCaptureError("calibration capture must be a JSON object")
    keys = set(payload)
    missing = _CAPTURE_REQUIRED - keys
    unexpected = keys - _CAPTURE_REQUIRED - _CAPTURE_OPTIONAL
    if missing or unexpected:
        raise CalibrationCaptureError(
            f"calibration capture fields differ: missing={sorted(missing)} unexpected={sorted(unexpected)}"
        )
    if payload["schema_version"] != CAPTURE_SCHEMA_VERSION:
        raise CalibrationCaptureError(f"unsupported calibration capture schema_version {payload['schema_version']!r}")
    camera_id = _require_text(payload["camera_id"], "camera_id")
    procedure_name = _require_text(payload["procedure"], "procedure")
    capture_class = payload["capture_class"]
    if capture_class not in CAPTURE_CLASSES:
        raise CalibrationCaptureError(f"capture_class must be one of {list(CAPTURE_CLASSES)}")
    captured_at = _parse_utc(payload["captured_at"], "captured_at")
    target_type = _require_text(payload["target_type"], "target_type")
    extrinsic_view_id = _require_text(payload["extrinsic_view_id"], "extrinsic_view_id", max_length=64)
    instrument_raw = payload["instrument"]
    instrument: Mapping[str, object] | None
    if capture_class == "physical":
        if not isinstance(instrument_raw, Mapping) or set(instrument_raw) != _INSTRUMENT_KEYS:
            raise CalibrationCaptureError(
                f"a physical capture requires instrument metadata with exactly {sorted(_INSTRUMENT_KEYS)}"
            )
        instrument = {key: _require_text(instrument_raw[key], f"instrument.{key}") for key in sorted(_INSTRUMENT_KEYS)}
        _parse_utc(instrument["measured_at"], "instrument.measured_at")
    else:
        if instrument_raw is not None:
            raise CalibrationCaptureError("a simulated capture may not carry physical instrument metadata")
        instrument = None

    raw_samples = payload["samples"]
    if not isinstance(raw_samples, list) or not raw_samples:
        raise CalibrationCaptureError("calibration capture requires a non-empty samples list")
    if len(raw_samples) > MAX_SAMPLES:
        raise CalibrationCaptureError(f"calibration capture has {len(raw_samples)} samples, over {MAX_SAMPLES}")
    samples: list[_CaptureSample] = []
    for index, raw_sample in enumerate(raw_samples):
        if not isinstance(raw_sample, Mapping) or set(raw_sample) != _SAMPLE_KEYS:
            raise CalibrationCaptureError(f"samples[{index}] must have exactly the fields {sorted(_SAMPLE_KEYS)}")
        view_id = _require_text(raw_sample["view_id"], f"samples[{index}].view_id", max_length=64)
        target_id = _require_text(raw_sample["target_id"], f"samples[{index}].target_id", max_length=64)
        target_point = _parse_point(raw_sample["target_point_m"], 3, f"samples[{index}].target_point_m")
        camera_point = _parse_point(raw_sample["camera_point_m"], 3, f"samples[{index}].camera_point_m")
        pixel = _parse_point(raw_sample["pixel"], 2, f"samples[{index}].pixel")
        if camera_point[2] <= 0:
            raise CalibrationCaptureError(f"samples[{index}] camera_point_m.z must be positive")
        samples.append(
            _CaptureSample(
                view_id=view_id,
                target_id=target_id,
                target_point_m=tuple(target_point),  # type: ignore[arg-type]
                camera_point_m=tuple(camera_point),  # type: ignore[arg-type]
                pixel=tuple(pixel),  # type: ignore[arg-type]
            )
        )

    parsed = _ParsedCapture(
        camera_id=camera_id,
        procedure=procedure_name,
        capture_class=capture_class,
        captured_at=captured_at,
        target_type=target_type,
        extrinsic_view_id=extrinsic_view_id,
        instrument=instrument,
        samples=tuple(samples),
    )
    if not parsed.extrinsic_samples:
        raise CalibrationCaptureError(f"extrinsic_view_id {extrinsic_view_id!r} names no samples in the capture")
    if procedure is not None:
        _validate_capture_against_procedure(parsed, procedure)
    return parsed


def _validate_capture_against_procedure(capture: _ParsedCapture, procedure: CalibrationProcedure) -> None:
    if capture.procedure != procedure.procedure:
        raise CalibrationCaptureError(
            f"capture procedure {capture.procedure!r} does not match procedure document {procedure.procedure!r}"
        )
    if capture.target_type != procedure.required_target_type:
        raise CalibrationCaptureError(
            f"capture target_type {capture.target_type!r} does not match required {procedure.required_target_type!r}"
        )
    if len(capture.samples) < procedure.minimum_sample_count:
        raise CalibrationCaptureError(
            f"capture has {len(capture.samples)} samples, below the minimum {procedure.minimum_sample_count}"
        )
    if capture.view_count < procedure.minimum_view_count:
        raise CalibrationCaptureError(
            f"capture has {capture.view_count} views, below the minimum {procedure.minimum_view_count}"
        )
    if len(capture.extrinsic_samples) < procedure.minimum_extrinsic_sample_count:
        raise CalibrationCaptureError(
            f"capture has {len(capture.extrinsic_samples)} samples in extrinsic view "
            f"{capture.extrinsic_view_id!r}, below the minimum {procedure.minimum_extrinsic_sample_count}"
        )
    coverage = capture.pose_coverage_m
    checks = (
        ("x_span_m", procedure.minimum_x_span_m),
        ("y_span_m", procedure.minimum_y_span_m),
        ("z_span_m", procedure.minimum_z_span_m),
    )
    for axis, minimum in checks:
        if coverage[axis] < minimum:
            raise CalibrationCaptureError(
                f"capture pose coverage {axis}={coverage[axis]:.6f} m is below the required {minimum} m"
            )


# ---------------------------------------------------------------------------
# Fitting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinholeIntrinsics:
    fx: float
    fy: float
    cx: float
    cy: float
    model: str = "pinhole"

    def as_dict(self) -> dict[str, object]:
        return {
            "model": self.model,
            "fx": _rounded(self.fx),
            "fy": _rounded(self.fy),
            "cx": _rounded(self.cx),
            "cy": _rounded(self.cy),
        }


@dataclass(frozen=True)
class RigidTransform:
    translation_m: tuple[float, float, float]
    rotation_xyzw: tuple[float, float, float, float]


def _fit_slope_intercept(pairs: Sequence[tuple[float, float]], label: str) -> tuple[float, float]:
    count = len(pairs)
    sum_x = sum(x for x, _y in pairs)
    sum_y = sum(y for _x, y in pairs)
    sum_xx = sum(x * x for x, _y in pairs)
    sum_xy = sum(x * y for x, y in pairs)
    denominator = count * sum_xx - sum_x * sum_x
    if abs(denominator) < 1e-12:
        raise CalibrationCaptureError(f"capture points are degenerate for {label}")
    slope = (count * sum_xy - sum_x * sum_y) / denominator
    intercept = (sum_y - slope * sum_x) / count
    if not math.isfinite(slope) or not math.isfinite(intercept):
        raise CalibrationCaptureError(f"{label} fit did not converge to finite numbers")
    return slope, intercept


def _fit_intrinsics(samples: Sequence[_CaptureSample]) -> tuple[PinholeIntrinsics, float]:
    x_pairs = [(sample.camera_point_m[0] / sample.camera_point_m[2], sample.pixel[0]) for sample in samples]
    y_pairs = [(sample.camera_point_m[1] / sample.camera_point_m[2], sample.pixel[1]) for sample in samples]
    fx, cx = _fit_slope_intercept(x_pairs, "fx/cx intrinsics")
    fy, cy = _fit_slope_intercept(y_pairs, "fy/cy intrinsics")
    if fx <= 0 or fy <= 0:
        raise CalibrationCaptureError("fitted focal lengths must be positive")
    intrinsics = PinholeIntrinsics(fx=fx, fy=fy, cx=cx, cy=cy)
    squared = 0.0
    for sample in samples:
        x, y, z = sample.camera_point_m
        predicted_u = fx * (x / z) + cx
        predicted_v = fy * (y / z) + cy
        squared += (predicted_u - sample.pixel[0]) ** 2 + (predicted_v - sample.pixel[1]) ** 2
    residual_px = math.sqrt(squared / len(samples))
    return intrinsics, residual_px


def _jacobi_eigen(matrix: Sequence[Sequence[float]], iterations: int = 100) -> tuple[list[float], list[list[float]]]:
    """Symmetric Jacobi eigendecomposition; eigenvectors are the columns of V."""
    size = len(matrix)
    values = [list(map(float, row)) for row in matrix]
    vectors = [[1.0 if row == column else 0.0 for column in range(size)] for row in range(size)]
    for _ in range(iterations):
        pivot_row, pivot_column = max(
            ((row, column) for row in range(size) for column in range(row + 1, size)),
            key=lambda pair: abs(values[pair[0]][pair[1]]),
        )
        if abs(values[pivot_row][pivot_column]) < 1e-15:
            break
        theta = 0.5 * math.atan2(
            2.0 * values[pivot_row][pivot_column],
            values[pivot_column][pivot_column] - values[pivot_row][pivot_row],
        )
        cosine = math.cos(theta)
        sine = math.sin(theta)
        for index in range(size):
            left = values[index][pivot_row]
            right = values[index][pivot_column]
            values[index][pivot_row] = cosine * left - sine * right
            values[index][pivot_column] = sine * left + cosine * right
        for index in range(size):
            top = values[pivot_row][index]
            bottom = values[pivot_column][index]
            values[pivot_row][index] = cosine * top - sine * bottom
            values[pivot_column][index] = sine * top + cosine * bottom
        for index in range(size):
            left = vectors[index][pivot_row]
            right = vectors[index][pivot_column]
            vectors[index][pivot_row] = cosine * left - sine * right
            vectors[index][pivot_column] = sine * left + cosine * right
    return [values[index][index] for index in range(size)], vectors


def _rotation_from_quaternion(quaternion_xyzw: tuple[float, float, float, float]) -> list[list[float]]:
    x, y, z, w = quaternion_xyzw
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]


def _fit_rigid_transform(samples: Sequence[_CaptureSample]) -> tuple[RigidTransform, float]:
    count = len(samples)
    source = [sample.camera_point_m for sample in samples]
    target = [sample.target_point_m for sample in samples]
    source_centroid = [sum(point[axis] for point in source) / count for axis in range(3)]
    target_centroid = [sum(point[axis] for point in target) / count for axis in range(3)]
    covariance = [
        [
            sum(
                (point[axis] - source_centroid[axis]) * (other[column] - target_centroid[column])
                for point, other in zip(source, target, strict=True)
            )
            for column in range(3)
        ]
        for axis in range(3)
    ]
    sxx, sxy, sxz = covariance[0]
    syx, syy, syz = covariance[1]
    szx, szy, szz = covariance[2]
    davenport = [
        [sxx + syy + szz, syz - szy, szx - sxz, sxy - syx],
        [syz - szy, sxx - syy - szz, sxy + syx, szx + sxz],
        [szx - sxz, sxy + syx, -sxx + syy - szz, syz + szy],
        [sxy - syx, szx + sxz, syz + szy, -sxx - syy + szz],
    ]
    eigenvalues, eigenvectors = _jacobi_eigen(davenport)
    best = max(range(4), key=lambda index: eigenvalues[index])
    quaternion_wxyz = [eigenvectors[row][best] for row in range(4)]
    norm = math.sqrt(sum(component * component for component in quaternion_wxyz))
    if not math.isfinite(norm) or norm < 1e-12:
        raise CalibrationCaptureError("rigid transform fit produced a degenerate quaternion")
    quaternion_wxyz = [component / norm for component in quaternion_wxyz]
    if quaternion_wxyz[0] < 0:
        quaternion_wxyz = [-component for component in quaternion_wxyz]
    w, x, y, z = quaternion_wxyz
    quaternion_xyzw = (x, y, z, w)
    rotation = _rotation_from_quaternion(quaternion_xyzw)
    translation = tuple(
        target_centroid[axis] - sum(rotation[axis][column] * source_centroid[column] for column in range(3))
        for axis in range(3)
    )
    squared = 0.0
    for point, expected in zip(source, target, strict=True):
        predicted = [
            sum(rotation[axis][column] * point[column] for column in range(3)) + translation[axis] for axis in range(3)
        ]
        squared += sum((predicted[axis] - expected[axis]) ** 2 for axis in range(3))
    residual_m = math.sqrt(squared / count)
    return (
        RigidTransform(
            translation_m=tuple(_rounded(value) for value in translation),  # type: ignore[arg-type]
            rotation_xyzw=tuple(_rounded(value) for value in quaternion_xyzw),  # type: ignore[arg-type]
        ),
        residual_m,
    )


# ---------------------------------------------------------------------------
# Evidence and bundle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CalibrationEvidence:
    """Provenance and measured residuals beside the unchanged record."""

    camera_id: str
    revision: str
    procedure: str
    capture_class: str
    raw_capture_ref: str
    raw_capture_sha256: str
    record_sha256: str
    captured_at: str
    expires_at: str
    sample_count: int
    extrinsic_sample_count: int
    view_count: int
    pose_coverage_m: Mapping[str, float]
    intrinsics: Mapping[str, object]
    reprojection_residual_px: float
    transform_residual_m: float
    content_digest: str
    instrument_id: str | None = None
    schema_version: str = EVIDENCE_SCHEMA_VERSION

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "camera_id": self.camera_id,
            "revision": self.revision,
            "procedure": self.procedure,
            "capture_class": self.capture_class,
            "raw_capture_ref": self.raw_capture_ref,
            "raw_capture_sha256": self.raw_capture_sha256,
            "record_sha256": self.record_sha256,
            "captured_at": self.captured_at,
            "expires_at": self.expires_at,
            "sample_count": self.sample_count,
            "extrinsic_sample_count": self.extrinsic_sample_count,
            "view_count": self.view_count,
            "pose_coverage_m": dict(self.pose_coverage_m),
            "intrinsics": dict(self.intrinsics),
            "reprojection_residual_px": self.reprojection_residual_px,
            "transform_residual_m": self.transform_residual_m,
            "content_digest": self.content_digest,
            "instrument_id": self.instrument_id,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> CalibrationEvidence:
        expected = {
            "schema_version",
            "camera_id",
            "revision",
            "procedure",
            "capture_class",
            "raw_capture_ref",
            "raw_capture_sha256",
            "record_sha256",
            "captured_at",
            "expires_at",
            "sample_count",
            "extrinsic_sample_count",
            "view_count",
            "pose_coverage_m",
            "intrinsics",
            "reprojection_residual_px",
            "transform_residual_m",
            "content_digest",
            "instrument_id",
        }
        if set(payload) != expected:
            missing = sorted(expected - set(payload))
            unexpected = sorted(set(payload) - expected)
            raise CalibrationBundleError(
                f"calibration evidence fields differ: missing={missing} unexpected={unexpected}"
            )
        if payload["schema_version"] != EVIDENCE_SCHEMA_VERSION:
            raise CalibrationBundleError(
                f"unsupported calibration evidence schema_version {payload['schema_version']!r}"
            )
        try:
            camera_id = _require_text(payload["camera_id"], "camera_id")
            revision = _require_text(payload["revision"], "revision")
            procedure = _require_text(payload["procedure"], "procedure")
            capture_class = payload["capture_class"]
            if capture_class not in CAPTURE_CLASSES:
                raise CalibrationBundleError(f"capture_class must be one of {list(CAPTURE_CLASSES)}")
            raw_capture_ref = _require_text(payload["raw_capture_ref"], "raw_capture_ref", max_length=512)
            raw_capture_sha256 = _require_sha(payload["raw_capture_sha256"], "raw_capture_sha256")
            record_sha256 = _require_sha(payload["record_sha256"], "record_sha256")
            content_digest = _require_sha(payload["content_digest"], "content_digest")
            captured_at = _format_utc(_parse_utc(payload["captured_at"], "captured_at"))
            expires_at = _format_utc(_parse_utc(payload["expires_at"], "expires_at"))
            sample_count = _require_non_negative_int(payload["sample_count"], "sample_count")
            extrinsic_sample_count = _require_non_negative_int(
                payload["extrinsic_sample_count"], "extrinsic_sample_count"
            )
            view_count = _require_non_negative_int(payload["view_count"], "view_count")
            coverage = payload["pose_coverage_m"]
            if not isinstance(coverage, Mapping) or set(coverage) != {"x_span_m", "y_span_m", "z_span_m"}:
                raise CalibrationBundleError("pose_coverage_m must carry x_span_m, y_span_m and z_span_m")
            pose_coverage = {
                axis: _require_non_negative_number(coverage[axis], f"pose_coverage_m.{axis}")
                for axis in ("x_span_m", "y_span_m", "z_span_m")
            }
            intrinsics_raw = payload["intrinsics"]
            if not isinstance(intrinsics_raw, Mapping) or set(intrinsics_raw) != {"model", "fx", "fy", "cx", "cy"}:
                raise CalibrationBundleError("intrinsics must carry model, fx, fy, cx and cy")
            if intrinsics_raw["model"] != "pinhole":
                raise CalibrationBundleError("only the pinhole intrinsics model is supported")
            intrinsics: dict[str, object] = {
                "model": "pinhole",
                "fx": _require_positive_number(intrinsics_raw["fx"], "intrinsics.fx"),
                "fy": _require_positive_number(intrinsics_raw["fy"], "intrinsics.fy"),
                "cx": _require_finite_number(intrinsics_raw["cx"], "intrinsics.cx"),
                "cy": _require_finite_number(intrinsics_raw["cy"], "intrinsics.cy"),
            }
            residual_px = _require_non_negative_number(payload["reprojection_residual_px"], "reprojection_residual_px")
            residual_m = _require_non_negative_number(payload["transform_residual_m"], "transform_residual_m")
            instrument_id = payload["instrument_id"]
            if instrument_id is not None:
                instrument_id = _require_text(instrument_id, "instrument_id")
                if capture_class != "physical":
                    raise CalibrationPromotionError("a simulated calibration may not name an instrument")
            return cls(
                camera_id=camera_id,
                revision=revision,
                procedure=procedure,
                capture_class=capture_class,
                raw_capture_ref=raw_capture_ref,
                raw_capture_sha256=raw_capture_sha256,
                record_sha256=record_sha256,
                captured_at=captured_at,
                expires_at=expires_at,
                sample_count=sample_count,
                extrinsic_sample_count=extrinsic_sample_count,
                view_count=view_count,
                pose_coverage_m=MappingProxyType(pose_coverage),
                intrinsics=MappingProxyType(intrinsics),
                reprojection_residual_px=residual_px,
                transform_residual_m=residual_m,
                content_digest=content_digest,
                instrument_id=instrument_id,
            )
        except (CalibrationBundleError, CalibrationPromotionError):
            raise
        except CalibrationError as exc:
            raise CalibrationBundleError(str(exc)) from exc


def _require_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_PATTERN.fullmatch(value) is None:
        raise CalibrationBundleError(f"{label} must be a lowercase SHA-256 hex digest")
    return value


def _require_finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise CalibrationError(f"{label} must be a finite number")
    return float(value)


def _require_non_negative_number(value: object, label: str) -> float:
    number = _require_finite_number(value, label)
    if number < 0:
        raise CalibrationError(f"{label} must be non-negative")
    return number


@dataclass(frozen=True)
class ApprovedCalibration:
    """One produced and verified calibration bundle."""

    record: CalibrationRecord
    evidence: CalibrationEvidence
    record_bytes: bytes
    raw_capture_bytes: bytes
    raw_capture: Mapping[str, object]

    def __post_init__(self) -> None:
        if self.record.camera_id != self.evidence.camera_id or self.record.revision != self.evidence.revision:
            raise CalibrationBundleError("record and evidence name different camera or revision")
        if _sha256(self.record_bytes) != self.evidence.record_sha256:
            raise CalibrationBundleError("record bytes do not match the evidence record_sha256")
        if _sha256(self.raw_capture_bytes) != self.evidence.raw_capture_sha256:
            raise CalibrationBundleError("raw capture bytes do not match the evidence raw_capture_sha256")

    @property
    def key(self) -> tuple[str, str]:
        return (self.record.camera_id, self.record.revision)

    @property
    def expires_at(self) -> datetime:
        return _parse_utc(self.evidence.expires_at, "expires_at")

    @property
    def is_physical(self) -> bool:
        return self.evidence.capture_class == "physical"

    def promote_to_physical(self) -> ApprovedCalibration:
        """Refuse to relabel a simulated capture; a physical record needs a physical capture."""
        if not self.is_physical:
            raise CalibrationPromotionError(
                "a simulated calibration cannot be promoted to physical; "
                "recapture with a physical target and instrument"
            )
        return self


class CalibrationRegister:
    """In-memory index of approved bundles used to configure ingestion."""

    def __init__(self) -> None:
        self._bundles: dict[tuple[str, str], ApprovedCalibration] = {}

    def register(self, bundle: ApprovedCalibration) -> None:
        if not isinstance(bundle, ApprovedCalibration):
            raise CalibrationBundleError("register accepts ApprovedCalibration values only")
        existing = self._bundles.get(bundle.key)
        if existing is not None:
            if existing.record_bytes == bundle.record_bytes and existing.raw_capture_bytes == bundle.raw_capture_bytes:
                return
            raise CalibrationRevisionCollision(
                f"calibration revision {bundle.key!r} already exists with different bytes"
            )
        self._bundles[bundle.key] = bundle

    @classmethod
    def load(cls, directories: Iterable[Path | str]) -> CalibrationRegister:
        register = cls()
        for directory in directories:
            register.register(load_bundle(Path(directory)))
        return register

    @property
    def bundles(self) -> tuple[ApprovedCalibration, ...]:
        return tuple(self._bundles[key] for key in sorted(self._bundles))

    @property
    def calibrations(self) -> tuple[CalibrationRecord, ...]:
        return tuple(bundle.record for bundle in self.bundles)

    @property
    def expiries(self) -> dict[tuple[str, str], datetime]:
        return {bundle.key: bundle.expires_at for bundle in self.bundles}

    def adapter_kwargs(self) -> dict[str, object]:
        """Keyword arguments for :class:`ObservationIngestionAdapter`."""
        return {"calibrations": list(self.calibrations), "calibration_expiries": dict(self.expiries)}


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------


def _record_payload(record: CalibrationRecord) -> dict[str, object]:
    return {
        "camera_id": record.camera_id,
        "revision": record.revision,
        "source_frame": record.source_frame,
        "target_frame": record.target_frame,
        "clock_id": record.clock_id.value,
        "translation_m": list(record.translation_m),
        "rotation_xyzw": list(record.rotation_xyzw),
        "pose_units": record.pose_units,
    }


def _record_from_payload(payload: object) -> tuple[CalibrationRecord, bytes]:
    if not isinstance(payload, Mapping):
        raise CalibrationBundleError("calibration record must be a JSON object")
    expected = {
        "camera_id",
        "revision",
        "source_frame",
        "target_frame",
        "clock_id",
        "translation_m",
        "rotation_xyzw",
        "pose_units",
    }
    if set(payload) != expected:
        raise CalibrationBundleError("calibration record fields differ from the CalibrationRecord shape")
    try:
        clock_id = ClockId(payload["clock_id"])
        record = CalibrationRecord(
            camera_id=payload["camera_id"],  # type: ignore[arg-type]
            revision=payload["revision"],  # type: ignore[arg-type]
            source_frame=payload["source_frame"],  # type: ignore[arg-type]
            target_frame=payload["target_frame"],  # type: ignore[arg-type]
            clock_id=clock_id,
            translation_m=tuple(payload["translation_m"]),  # type: ignore[arg-type]
            rotation_xyzw=tuple(payload["rotation_xyzw"]),  # type: ignore[arg-type]
            pose_units=payload["pose_units"],  # type: ignore[arg-type]
        )
    except (TypeError, ValueError) as exc:
        raise CalibrationBundleError(f"calibration record is invalid: {exc}") from exc
    return record, _canonical_json(_record_payload(record))


def _revision_id(camera_id: str, procedure_name: str, raw_capture_sha256: str) -> str:
    identity = f"{camera_id}|{procedure_name}|{raw_capture_sha256}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return f"cal-{_slug(camera_id)}-{_slug(procedure_name)}-{digest}"


def _derive_revision(camera_id: str, procedure: CalibrationProcedure, raw_capture_sha256: str) -> str:
    return _revision_id(camera_id, procedure.procedure, raw_capture_sha256)


def _default_capture_ref(capture_path: Path) -> str:
    resolved = capture_path.resolve()
    try:
        return resolved.relative_to(_REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return capture_path.name


def produce_calibration(
    *,
    capture_path: Path | str,
    procedure_path: Path | str,
    output_dir: Path | str,
    raw_capture_ref: str | None = None,
) -> ApprovedCalibration:
    """Fit one capture set and write a reproducible, content-addressed bundle."""
    capture_file = Path(capture_path)
    procedure, _procedure_bytes = load_procedure(procedure_path)
    raw_capture_bytes = _read_bounded(capture_file, MAX_CAPTURE_BYTES, "calibration capture")
    capture_payload = _decode_json_bytes(raw_capture_bytes, "calibration capture")
    capture = _parse_capture(capture_payload, procedure)
    raw_capture_sha256 = _sha256(raw_capture_bytes)

    intrinsics, residual_px = _fit_intrinsics(capture.samples)
    transform, residual_m = _fit_rigid_transform(capture.extrinsic_samples)
    if residual_px > procedure.acceptance_residual_px or residual_m > procedure.acceptance_residual_m:
        raise CalibrationResidualExceeded(
            f"calibration residual exceeds the procedure: reprojection {residual_px:.6f} px "
            f"(limit {procedure.acceptance_residual_px} px), transform {residual_m:.6f} m "
            f"(limit {procedure.acceptance_residual_m} m)",
            reprojection_residual_px=residual_px,
            transform_residual_m=residual_m,
        )

    revision = _derive_revision(capture.camera_id, procedure, raw_capture_sha256)
    record = CalibrationRecord(
        camera_id=capture.camera_id,
        revision=revision,
        source_frame=procedure.source_frame,
        target_frame=procedure.target_frame,
        clock_id=procedure.clock_id,
        translation_m=transform.translation_m,
        rotation_xyzw=transform.rotation_xyzw,
    )
    record_bytes = _canonical_json(_record_payload(record))
    record_sha256 = _sha256(record_bytes)
    content_digest = _sha256(record_bytes + b"\n" + raw_capture_bytes)
    expires_at = _format_utc(capture.captured_at + timedelta(days=procedure.expiry_days))
    coverage = capture.pose_coverage_m
    instrument = capture.instrument
    evidence = CalibrationEvidence(
        camera_id=capture.camera_id,
        revision=revision,
        procedure=procedure.procedure,
        capture_class=capture.capture_class,
        raw_capture_ref=raw_capture_ref if raw_capture_ref is not None else _default_capture_ref(capture_file),
        raw_capture_sha256=raw_capture_sha256,
        record_sha256=record_sha256,
        captured_at=_format_utc(capture.captured_at),
        expires_at=expires_at,
        sample_count=len(capture.samples),
        extrinsic_sample_count=len(capture.extrinsic_samples),
        view_count=capture.view_count,
        pose_coverage_m=MappingProxyType(
            {axis: _rounded(coverage[axis], 6) for axis in ("x_span_m", "y_span_m", "z_span_m")}
        ),
        intrinsics=MappingProxyType(intrinsics.as_dict()),
        reprojection_residual_px=_rounded(residual_px),
        transform_residual_m=_rounded(residual_m),
        content_digest=content_digest,
        instrument_id=str(instrument["instrument_id"]) if instrument is not None else None,
    )
    evidence_bytes = _canonical_json(evidence.as_dict())
    if len(evidence_bytes) > MAX_EVIDENCE_BYTES:
        raise CalibrationBundleError("calibration evidence exceeds the bounded evidence size")
    if len(record_bytes) > MAX_RECORD_BYTES:
        raise CalibrationBundleError("calibration record exceeds the bounded record size")

    target_dir = Path(output_dir)
    existing_files = [target_dir / name for name in (_RECORD_FILENAME, _EVIDENCE_FILENAME, _RAW_CAPTURE_FILENAME)]
    present = [path for path in existing_files if path.exists()]
    if present:
        if len(present) != len(existing_files):
            raise CalibrationRevisionCollision(
                f"output directory {target_dir} holds a partial calibration bundle; refusing to overwrite it"
            )
        existing_record_bytes = _read_bounded(target_dir / _RECORD_FILENAME, MAX_RECORD_BYTES, "existing record")
        existing_evidence_payload = _decode_json_bytes(
            _read_bounded(target_dir / _EVIDENCE_FILENAME, MAX_EVIDENCE_BYTES, "existing evidence"),
            "existing evidence",
        )
        existing_raw_capture = _read_bounded(
            target_dir / _RAW_CAPTURE_FILENAME, MAX_CAPTURE_BYTES, "existing raw capture"
        )
        existing_evidence = CalibrationEvidence.from_dict(existing_evidence_payload)
        if (
            existing_record_bytes == record_bytes
            and existing_raw_capture == raw_capture_bytes
            and existing_evidence.revision == revision
        ):
            return load_bundle(target_dir)
        raise CalibrationRevisionCollision(
            f"calibration revision {revision!r} already exists at {target_dir} with different bytes"
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / _RECORD_FILENAME).write_bytes(record_bytes)
    (target_dir / _EVIDENCE_FILENAME).write_bytes(evidence_bytes)
    (target_dir / _RAW_CAPTURE_FILENAME).write_bytes(raw_capture_bytes)
    return load_bundle(target_dir)


def load_bundle(directory: Path | str) -> ApprovedCalibration:
    """Load one bundle and verify every digest, provenance and promotion rule."""
    bundle_dir = Path(directory)
    record_bytes = _read_bounded(bundle_dir / _RECORD_FILENAME, MAX_RECORD_BYTES, "calibration record")
    evidence_bytes = _read_bounded(bundle_dir / _EVIDENCE_FILENAME, MAX_EVIDENCE_BYTES, "calibration evidence")
    raw_capture_bytes = _read_bounded(bundle_dir / _RAW_CAPTURE_FILENAME, MAX_CAPTURE_BYTES, "raw capture")

    record_payload = _decode_json_bytes(record_bytes, "calibration record")
    record, canonical_record_bytes = _record_from_payload(record_payload)
    if canonical_record_bytes != record_bytes:
        raise CalibrationBundleError("calibration record bytes are not canonical")
    evidence_payload = _decode_json_bytes(evidence_bytes, "calibration evidence")
    evidence = CalibrationEvidence.from_dict(evidence_payload)

    if _sha256(raw_capture_bytes) != evidence.raw_capture_sha256:
        raise CalibrationBundleError("raw capture bytes do not match evidence.raw_capture_sha256")
    if _sha256(record_bytes) != evidence.record_sha256:
        raise CalibrationBundleError("record bytes do not match evidence.record_sha256")
    if _sha256(record_bytes + b"\n" + raw_capture_bytes) != evidence.content_digest:
        raise CalibrationBundleError("record and capture bytes do not match evidence.content_digest")

    capture_payload = _decode_json_bytes(raw_capture_bytes, "raw capture")
    capture = _parse_capture(capture_payload, procedure=None)
    if capture.camera_id != evidence.camera_id or capture.procedure != evidence.procedure:
        raise CalibrationBundleError("raw capture names a different camera or procedure than the evidence")
    if capture.capture_class != evidence.capture_class:
        raise CalibrationPromotionError(
            f"evidence claims capture_class={evidence.capture_class!r} but the raw capture says "
            f"{capture.capture_class!r}"
        )
    if capture.capture_class == "simulated" and evidence.instrument_id is not None:
        raise CalibrationPromotionError("a simulated calibration may not name an instrument")
    if capture.capture_class == "physical" and evidence.instrument_id is None:
        raise CalibrationBundleError("a physical calibration must name its instrument")
    if record.camera_id != evidence.camera_id or record.revision != evidence.revision:
        raise CalibrationBundleError("record and evidence name different camera or revision")
    expected_revision = _revision_id(evidence.camera_id, evidence.procedure, evidence.raw_capture_sha256)
    if evidence.revision != expected_revision:
        raise CalibrationBundleError(
            f"revision {evidence.revision!r} does not follow the documented (camera, procedure, capture) "
            f"derivation {expected_revision!r}"
        )
    captured_at = _parse_utc(evidence.captured_at, "captured_at")
    expires_at = _parse_utc(evidence.expires_at, "expires_at")
    if capture.captured_at != captured_at:
        raise CalibrationBundleError("raw capture and evidence disagree on captured_at")
    if expires_at <= captured_at:
        raise CalibrationBundleError("calibration expiry must be after its capture time")

    # Re-derive the measurement from the recorded capture so an edited evidence
    # document cannot claim a better residual or a different transform than the
    # one the capture bytes actually produce.
    intrinsics, residual_px = _fit_intrinsics(capture.samples)
    transform, residual_m = _fit_rigid_transform(capture.extrinsic_samples)
    if (
        evidence.sample_count != len(capture.samples)
        or evidence.extrinsic_sample_count != len(capture.extrinsic_samples)
        or evidence.view_count != capture.view_count
    ):
        raise CalibrationBundleError("evidence sample or view counts disagree with the raw capture")
    coverage = capture.pose_coverage_m
    for axis in ("x_span_m", "y_span_m", "z_span_m"):
        if abs(evidence.pose_coverage_m[axis] - _rounded(coverage[axis], 6)) > 1e-6:
            raise CalibrationBundleError(f"evidence pose coverage {axis} disagrees with the raw capture")
    if any(
        abs(float(evidence.intrinsics[key]) - float(value)) > 1e-9
        for key, value in intrinsics.as_dict().items()
        if key != "model"
    ):
        raise CalibrationBundleError("evidence intrinsics disagree with the raw capture fit")
    if abs(evidence.reprojection_residual_px - _rounded(residual_px)) > 1e-9:
        raise CalibrationBundleError("evidence reprojection residual disagrees with the raw capture fit")
    if abs(evidence.transform_residual_m - _rounded(residual_m)) > 1e-9:
        raise CalibrationBundleError("evidence transform residual disagrees with the raw capture fit")
    if any(abs(record.translation_m[index] - transform.translation_m[index]) > 1e-9 for index in range(3)) or any(
        abs(record.rotation_xyzw[index] - transform.rotation_xyzw[index]) > 1e-9 for index in range(4)
    ):
        raise CalibrationBundleError("record transform disagrees with the raw capture fit")

    return ApprovedCalibration(
        record=record,
        evidence=evidence,
        record_bytes=record_bytes,
        raw_capture_bytes=raw_capture_bytes,
        raw_capture=MappingProxyType(dict(capture_payload)),
    )


__all__ = [
    "CAPTURE_CLASSES",
    "CAPTURE_SCHEMA_VERSION",
    "EVIDENCE_SCHEMA_VERSION",
    "MAX_CAPTURE_BYTES",
    "PROCEDURE_SCHEMA_VERSION",
    "ApprovedCalibration",
    "CalibrationBundleError",
    "CalibrationCaptureError",
    "CalibrationError",
    "CalibrationEvidence",
    "CalibrationProcedure",
    "CalibrationProcedureError",
    "CalibrationPromotionError",
    "CalibrationRegister",
    "CalibrationResidualExceeded",
    "CalibrationRevisionCollision",
    "PinholeIntrinsics",
    "RigidTransform",
    "load_bundle",
    "load_procedure",
    "produce_calibration",
]
