"""Issue #554 end to end: a produced calibration revision is used by one run.

The bundle is loaded through the real register, passed to the real ingestion
adapter as calibration records plus expiries, and the resulting observation is
reduced by the real World Model. The run artifact cites the revision and the
digests of the record and capture it was calibrated from.

The capture is ``simulated``; no physical calibration is claimed.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/perception"),
    str(ROOT / "services/world_model"),
]

from workbench_perception import ObservationIngestionAdapter, ObservationRejected
from workbench_perception.calibration import CalibrationRegister, load_bundle
from workbench_world_model import canonical_world_state_bytes, create_world_state_snapshot, reduce_events

BUNDLE = ROOT / "hardware/calibration/produced/simulated_camera_01_v1"
RUN_ID = "run-calibration"
FRESH_NOW = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)


def observation_record(*, observed_at: str = "2026-12-20T00:00:00Z") -> dict[str, object]:
    return {
        "observation_id": "obs-cal-001",
        "run_id": RUN_ID,
        "entity_id": "red_block",
        "entity_type": "block",
        "pose": {
            "frame_id": "camera_optical",
            "position": {"x": 0.2, "y": 0.1, "z": 0.5},
            "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
        "confidence": 0.95,
        "detector": "apriltag",
        "observed_at": observed_at,
        "clock_id": "wall",
        "source": "camera-01",
        "evidence_refs": ["frame://camera-01/cal-001"],
    }


def rotate(quaternion_xyzw: tuple[float, float, float, float], vector: tuple[float, float, float]) -> tuple[float, ...]:
    x, y, z, w = quaternion_xyzw
    rotation = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]
    return tuple(sum(rotation[row][column] * vector[column] for column in range(3)) for row in range(3))


def test_calibration_revision_is_used_end_to_end_and_the_run_artifact_cites_it(tmp_path: Path) -> None:
    bundle = load_bundle(BUNDLE)
    register = CalibrationRegister.load([BUNDLE])
    delivered = []
    adapter = ObservationIngestionAdapter(
        now=lambda _clock_id: FRESH_NOW,
        sink=delivered.append,
        minimum_confidence=0.7,
        maximum_age=timedelta(seconds=2),
        **register.adapter_kwargs(),  # type: ignore[arg-type]
    )

    event = adapter.ingest(
        observation_record(),
        camera_id=bundle.record.camera_id,
        calibration_revision=bundle.record.revision,
        pose_units="m",
        sequence_no=0,
    )

    assert event.payload["calibration_revision"] == bundle.record.revision
    assert event.payload["pose"]["frame_id"] == "workbench"
    rotated = rotate(bundle.record.rotation_xyzw, (0.2, 0.1, 0.5))
    expected = tuple(rotated[index] + bundle.record.translation_m[index] for index in range(3))
    assert event.payload["pose"]["position"]["x"] == pytest.approx(expected[0])
    assert event.payload["pose"]["position"]["y"] == pytest.approx(expected[1])
    assert event.payload["pose"]["position"]["z"] == pytest.approx(expected[2])

    state = reduce_events(RUN_ID, delivered)
    snapshot = create_world_state_snapshot(RUN_ID, delivered)
    artifact = {
        "run_id": RUN_ID,
        "calibration": {
            "revision": bundle.record.revision,
            "camera_id": bundle.evidence.camera_id,
            "capture_class": bundle.evidence.capture_class,
            "record_sha256": bundle.evidence.record_sha256,
            "raw_capture_sha256": bundle.evidence.raw_capture_sha256,
            "content_digest": bundle.evidence.content_digest,
            "raw_capture_ref": bundle.evidence.raw_capture_ref,
            "reprojection_residual_px": bundle.evidence.reprojection_residual_px,
            "transform_residual_m": bundle.evidence.transform_residual_m,
            "expires_at": bundle.evidence.expires_at,
        },
        "events": list(state.applied_event_ids),
        "world_state": {
            "state_hash": hashlib.sha256(canonical_world_state_bytes(snapshot)).hexdigest(),
            "entities": sorted(state.entity_types),
            "entity_poses": state.entity_poses,
        },
    }
    artifact_path = tmp_path / "run-artifact.json"
    artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    reloaded = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert reloaded["calibration"]["revision"] == bundle.record.revision
    assert reloaded["calibration"]["record_sha256"] == hashlib.sha256(bundle.record_bytes).hexdigest()
    assert reloaded["calibration"]["raw_capture_sha256"] == bundle.evidence.raw_capture_sha256
    assert reloaded["calibration"]["capture_class"] == "simulated"
    assert reloaded["events"] == ["observation:obs-cal-001"]
    assert reloaded["world_state"]["entities"] == ["red_block"]
    assert reloaded["world_state"]["entity_poses"]["red_block"]["frame_id"] == "workbench"


def test_calibration_expired_revision_never_reaches_the_world_model_sink() -> None:
    register = CalibrationRegister.load([BUNDLE])
    delivered = []
    expired_now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
    adapter = ObservationIngestionAdapter(
        now=lambda _clock_id: expired_now,
        sink=delivered.append,
        maximum_age=timedelta(seconds=2),
        **register.adapter_kwargs(),  # type: ignore[arg-type]
    )

    with pytest.raises(ObservationRejected, match="expired"):
        adapter.ingest(
            observation_record(observed_at="2027-01-01T00:00:00Z"),
            camera_id="camera-01",
            calibration_revision=register.bundles[0].record.revision,
            pose_units="m",
            sequence_no=0,
        )

    assert delivered == []
