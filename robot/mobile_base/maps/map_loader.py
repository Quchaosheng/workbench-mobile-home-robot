"""Bounded loader for the committed occupancy map (#547).

The map artifact itself was committed by #542. What was still missing here is a
loader that a consumer can trust at its boundary:

* the sidecar and image are read under explicit byte ceilings; an oversized file
  is refused instead of allocated and parsed;
* the sidecar ``sha256`` must match the PGM bytes, so a rewritten image fails
  rather than silently changing the map;
* the revision must match the one a run cites; a different or unknown revision
  is refused rather than merged;
* staleness is reported against a caller-supplied instant
  (``fresh`` / ``stale`` / ``unknown``), never against process wall time, so the
  verdict is replayable;
* the loader makes no claim about dynamic obstacles or safe paths, and grants no
  obstacle-avoidance guarantee.

Not in this slice (and why): citing the map revision in a run artifact requires
the run-provenance producer under ``tools/scripts/`` and ``libs/kernel/``, and
refusing a pose whose map revision is unknown requires the verifier under
``services/world_model/``. Both are outside #547's allowed paths and remain
blockers recorded in the report.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Literal

MAX_MAP_PGM_BYTES = 4 * 1024 * 1024
MAX_MAP_SIDECAR_BYTES = 64 * 1024
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_UTC_WALL_TIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")
_REQUIRED_KEYS = frozenset(
    {"image", "resolution", "origin", "negate", "occupied_thresh", "free_thresh", "revision", "sha256"}
)
_OPTIONAL_KEYS = frozenset({"generated_at", "stale_after_s"})


class MapRefusal(StrEnum):
    """Named reasons a map fails the loader boundary."""

    OVERSIZED_MAP = "oversized_map"
    OVERSIZED_SIDECAR = "oversized_sidecar"
    MALFORMED_SIDECAR = "malformed_sidecar"
    MALFORMED_IMAGE = "malformed_image"
    DIGEST_MISMATCH = "digest_mismatch"
    REVISION_UNKNOWN = "revision_unknown"
    REVISION_MISMATCH = "revision_mismatch"


class MapLoadError(ValueError):
    """The map artifact cannot be loaded as evidence."""

    def __init__(self, reason: MapRefusal, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class OccupancyMap:
    """One validated static occupancy map and its provenance."""

    revision: str
    sidecar_path: Path
    image_path: Path
    resolution_m: float
    origin: tuple[float, float, float]
    width: int
    height: int
    cells: bytes
    sha256: str
    occupied_thresh: float
    free_thresh: float
    negate: bool
    generated_at: datetime | None
    stale_after_s: float | None

    @property
    def size_bytes(self) -> int:
        return len(self.cells)

    def freshness(self, *, as_of: datetime | str | None) -> Literal["fresh", "stale", "unknown"]:
        """Report staleness against an explicit instant; never reads process time."""
        if as_of is None or self.generated_at is None or self.stale_after_s is None:
            return "unknown"
        moment = _parse_utc(as_of, "as_of")
        age_s = (moment - self.generated_at).total_seconds()
        if age_s < 0:
            return "unknown"
        return "fresh" if age_s < self.stale_after_s else "stale"

    def as_dict(self, *, as_of: datetime | str | None = None) -> dict[str, object]:
        return {
            "revision": self.revision,
            "image": str(self.image_path.name),
            "resolution_m": self.resolution_m,
            "origin": list(self.origin),
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "freshness": self.freshness(as_of=as_of),
            "claims_dynamic_obstacles": False,
        }


def load_occupancy_map(
    sidecar_path: Path | str,
    *,
    required_revision: str | None = None,
    max_pgm_bytes: int = MAX_MAP_PGM_BYTES,
    max_sidecar_bytes: int = MAX_MAP_SIDECAR_BYTES,
) -> OccupancyMap:
    """Load and verify one map; refuse a wrong revision rather than merging it."""
    if isinstance(max_pgm_bytes, bool) or not isinstance(max_pgm_bytes, int) or max_pgm_bytes < 1:
        raise ValueError("max_pgm_bytes must be a positive integer")
    if isinstance(max_sidecar_bytes, bool) or not isinstance(max_sidecar_bytes, int) or max_sidecar_bytes < 1:
        raise ValueError("max_sidecar_bytes must be a positive integer")
    sidecar = Path(sidecar_path)
    sidecar_bytes = _read_bounded(sidecar, max_sidecar_bytes, "map sidecar", MapRefusal.OVERSIZED_SIDECAR)
    try:
        sidecar_text = sidecar_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"sidecar is not valid UTF-8: {exc}") from exc
    fields = _parse_sidecar(sidecar_text)

    image_name = fields["image"]
    if not isinstance(image_name, str) or not image_name.strip():
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "image must be a non-empty file name")
    relative_image = PurePosixPath(image_name)
    if relative_image.is_absolute() or len(relative_image.parts) != 1 or image_name in {".", ".."}:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "image must be a plain file name beside the sidecar")
    image_path = sidecar.parent / image_name

    revision = yaml_scalar_text(fields, "revision")
    if not revision:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "revision must be a non-empty string")
    if required_revision is not None:
        if not isinstance(required_revision, str) or not required_revision.strip():
            raise ValueError("required_revision must be a non-empty string or None")
        if required_revision != revision:
            raise MapLoadError(
                MapRefusal.REVISION_MISMATCH,
                f"run cites map revision {required_revision!r} but the artifact is {revision!r}",
            )
    expected_digest = yaml_scalar_text(fields, "sha256")
    if not expected_digest or _SHA256_PATTERN.fullmatch(expected_digest) is None:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "sha256 must be a lowercase SHA-256 hex digest")

    image_bytes = _read_bounded(image_path, max_pgm_bytes, "map image", MapRefusal.OVERSIZED_MAP)
    actual_digest = hashlib.sha256(image_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise MapLoadError(
            MapRefusal.DIGEST_MISMATCH,
            f"map image sha256 {actual_digest} does not match the sidecar digest {expected_digest}",
        )
    width, height, cells = _parse_pgm(image_bytes)

    resolution = _finite_field(fields, "resolution")
    if resolution <= 0:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "resolution must be greater than zero")
    origin = _origin_field(fields)
    occupied_thresh = _finite_field(fields, "occupied_thresh")
    free_thresh = _finite_field(fields, "free_thresh")
    if not 0.0 <= free_thresh <= 1.0 or not 0.0 <= occupied_thresh <= 1.0:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "occupied_thresh and free_thresh must be between 0 and 1")
    if free_thresh >= occupied_thresh:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "free_thresh must be below occupied_thresh")
    negate_raw = fields.get("negate", "0")
    if negate_raw not in {"0", "1"}:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "negate must be 0 or 1")
    generated_at = _optional_utc_field(fields, "generated_at")
    stale_after_s = _optional_positive_field(fields, "stale_after_s")
    if (generated_at is None) != (stale_after_s is None):
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "generated_at and stale_after_s must be provided together")
    return OccupancyMap(
        revision=revision,
        sidecar_path=sidecar,
        image_path=image_path,
        resolution_m=resolution,
        origin=origin,
        width=width,
        height=height,
        cells=cells,
        sha256=actual_digest,
        occupied_thresh=occupied_thresh,
        free_thresh=free_thresh,
        negate=negate_raw == "1",
        generated_at=generated_at,
        stale_after_s=stale_after_s,
    )


def load_committed_household_map(*, required_revision: str | None = None) -> OccupancyMap:
    """Load the committed household map under ``robot/mobile_base/maps``."""
    maps = Path(__file__).resolve().parent
    return load_occupancy_map(
        maps / "workbench_household_v0.2.yaml",
        required_revision=required_revision,
    )


def yaml_scalar_text(fields: dict[str, str], key: str) -> str:
    raw = fields.get(key)
    if raw is None:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"sidecar is missing {key}")
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    return value


def _read_bounded(path: Path, limit: int, label: str, oversized: MapRefusal) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise MapLoadError(
            MapRefusal.MALFORMED_SIDECAR if label == "map sidecar" else MapRefusal.MALFORMED_IMAGE,
            f"cannot read {label} {path}: {exc}",
        ) from exc
    if size > limit:
        raise MapLoadError(oversized, f"{label} {path} is {size} bytes, over the {limit}-byte limit")
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise MapLoadError(
            MapRefusal.MALFORMED_SIDECAR if label == "map sidecar" else MapRefusal.MALFORMED_IMAGE,
            f"cannot read {label} {path}: {exc}",
        ) from exc
    if len(payload) > limit:
        raise MapLoadError(oversized, f"{label} {path} grew to {len(payload)} bytes, over the {limit}-byte limit")
    return payload


def _parse_sidecar(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"sidecar line {line_number} is not 'key: value'")
        key, _separator, value = stripped.partition(":")
        key = key.strip()
        if not key or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"sidecar line {line_number} has an invalid key")
        if key in fields:
            raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"duplicate sidecar key {key!r}")
        fields[key] = value.strip()
    unknown = set(fields) - _REQUIRED_KEYS - _OPTIONAL_KEYS
    missing = _REQUIRED_KEYS - set(fields)
    if missing or unknown:
        raise MapLoadError(
            MapRefusal.MALFORMED_SIDECAR,
            f"sidecar fields differ: missing={sorted(missing)} unexpected={sorted(unknown)}",
        )
    return fields


def _finite_field(fields: dict[str, str], key: str) -> float:
    raw = fields.get(key)
    if raw is None:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"sidecar is missing {key}")
    try:
        value = float(raw)
    except ValueError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{key} must be a number") from exc
    if not math.isfinite(value):
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{key} must be finite")
    return value


def _origin_field(fields: dict[str, str]) -> tuple[float, float, float]:
    raw = fields.get("origin")
    if raw is None:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "sidecar is missing origin")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "origin must be a JSON-style [x, y, yaw] list") from exc
    if (
        not isinstance(value, list)
        or len(value) != 3
        or any(
            isinstance(item, bool) or not isinstance(item, int | float) or not math.isfinite(float(item))
            for item in value
        )
    ):
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, "origin must be a list of three finite numbers")
    return float(value[0]), float(value[1]), float(value[2])


def _optional_utc_field(fields: dict[str, str], key: str) -> datetime | None:
    raw = fields.get(key)
    if raw is None:
        return None
    return _parse_utc(yaml_scalar_text(fields, key), key)


def _optional_positive_field(fields: dict[str, str], key: str) -> float | None:
    raw = fields.get(key)
    if raw is None:
        return None
    value = _finite_field(fields, key)
    if value <= 0:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{key} must be greater than zero")
    return value


def _parse_utc(value: object, label: str) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{label} must be timezone-aware")
        return value.astimezone(UTC)
    if type(value) is not str or _UTC_WALL_TIME_PATTERN.fullmatch(value) is None:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{label} must be an RFC3339 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{label} must be an RFC3339 UTC timestamp") from exc
    if parsed.utcoffset() != timedelta(0):
        raise MapLoadError(MapRefusal.MALFORMED_SIDECAR, f"{label} must use UTC")
    return parsed


def _parse_pgm(payload: bytes) -> tuple[int, int, bytes]:
    """Parse a binary P5 PGM with maxval 255 and assert the declared dimensions."""
    if not payload.startswith(b"P5\n"):
        raise MapLoadError(MapRefusal.MALFORMED_IMAGE, "map image must be a binary P5 PGM")
    try:
        header_end = payload.index(b"\n255\n", 2)
    except ValueError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_IMAGE, "PGM header must declare maxval 255") from exc
    header_lines = payload[3:header_end].split(b"\n")
    if len(header_lines) != 1:
        raise MapLoadError(MapRefusal.MALFORMED_IMAGE, "PGM header must be 'P5', dimensions, then maxval 255")
    try:
        width_text, height_text = header_lines[0].split()
        width, height = int(width_text), int(height_text)
    except ValueError as exc:
        raise MapLoadError(MapRefusal.MALFORMED_IMAGE, "PGM width and height must be integers") from exc
    if width <= 0 or height <= 0:
        raise MapLoadError(MapRefusal.MALFORMED_IMAGE, "PGM width and height must be positive")
    cells = payload[header_end + len(b"\n255\n") :]
    if len(cells) != width * height:
        raise MapLoadError(
            MapRefusal.MALFORMED_IMAGE,
            f"PGM payload is {len(cells)} bytes but {width}x{height} needs {width * height}",
        )
    return width, height, cells


__all__ = [
    "MAX_MAP_PGM_BYTES",
    "MAX_MAP_SIDECAR_BYTES",
    "MapLoadError",
    "MapRefusal",
    "OccupancyMap",
    "load_committed_household_map",
    "load_occupancy_map",
]
