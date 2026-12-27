"""Issue #598 end to end: camera timing through ingestion into the World Model.

The bridge stamps observations, the real ingestion adapter accepts them under a
calibration whose clock matches the bridge's monotonic clock, and the real
reducer builds state. Refused frames never reach the adapter's sink.

Every run is ``SIMULATED``: no D435 is attached and no hardware jitter is
claimed here.
"""

from __future__ import annotations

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

from workbench_contracts import ClockId
from workbench_perception import CalibrationRecord, ObservationIngestionAdapter, ObservationRejected
from workbench_perception.timestamping import (
    CameraFrame,
    CameraFrameRejected,
    CameraTimestampBridge,
    CameraTimestampRefusal,
    SimulatedCameraClock,
    wall_time_ns,
)
from workbench_world_model import reduce_events

T0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
START_MONOTONIC_NS = 1_000_000_000
MS = 1_000_000


def wall_ms(offset_ms: int) -> datetime:
    return T0 + timedelta(milliseconds=offset_ms)


def fields(index: int) -> dict[str, object]:
    return {
        "observation_id": f"obs-{index:06d}",
        "run_id": "run-camera-timing",
        "entity_id": "red_block",
        "entity_type": "block",
        "pose": {
            "frame_id": "camera_optical",
            "position": {"x": 0.2, "y": 0.1, "z": 0.5},
            "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
        "confidence": 0.95,
        "detector": "apriltag",
    }


class CameraTimingHarness:
    def __init__(self) -> None:
        self.clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        self.bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=self.clock.monotonic_ns,
            wall_now=self.clock.wall_now,
            reorder_window=timedelta(milliseconds=20),
            freshness_bound=timedelta(milliseconds=250),
            capture_class="SIMULATED",
        )
        self.delivered = []
        self.adapter = ObservationIngestionAdapter(
            [
                CalibrationRecord(
                    camera_id=self.bridge.source,
                    revision="cal-timing-v1",
                    source_frame="camera_optical",
                    target_frame="workbench",
                    clock_id=ClockId.MONOTONIC,
                    translation_m=(1.0, 2.0, 3.0),
                )
            ],
            now=lambda _clock_id: self.bridge.now_utc(),
            sink=self.delivered.append,
            minimum_confidence=0.7,
            maximum_age=timedelta(milliseconds=200),
            maximum_future_skew=timedelta(milliseconds=50),
        )
        self.sequence_no = 0

    def arrive(self, monotonic_offset_ms: int, wall_offset_ms: int) -> None:
        self.clock.set(
            monotonic_ns=START_MONOTONIC_NS + monotonic_offset_ms * MS,
            wall=wall_ms(wall_offset_ms),
        )

    def submit(self, index: int, driver_offset_ms: int):
        emitted = self.bridge.submit(
            CameraFrame(
                sequence_no=index,
                driver_timestamp_ns=wall_time_ns(wall_ms(driver_offset_ms)),
                observation_fields=fields(index),
                evidence_ref=f"frame://camera-01/{index:06d}",
            )
        )
        self._ingest(emitted)
        return emitted

    def flush(self) -> None:
        self._ingest(self.bridge.flush())

    def _ingest(self, emitted) -> None:
        for stamped in emitted:
            self.adapter.ingest(
                stamped.as_observation(),
                camera_id=self.bridge.source,
                calibration_revision="cal-timing-v1",
                pose_units="m",
                sequence_no=self.sequence_no,
            )
            self.sequence_no += 1


class TestCameraTiming:
    def test_camera_timing_reorders_within_window_and_every_frame_reaches_the_world_model(self) -> None:
        harness = CameraTimingHarness()
        harness.arrive(10, 10)
        harness.submit(0, 0)
        harness.arrive(40, 40)
        harness.submit(1, 30)
        harness.arrive(70, 70)
        harness.submit(2, 20)
        harness.flush()

        assert [event.event_id for event in harness.delivered] == [
            "observation:obs-000000",
            "observation:obs-000002",
            "observation:obs-000001",
        ]
        state = reduce_events("run-camera-timing", harness.delivered)
        assert state.applied_event_ids == [
            "observation:obs-000000",
            "observation:obs-000002",
            "observation:obs-000001",
        ]
        assert state.entity_types["red_block"] == "block"
        assert state.entity_confidence["red_block"] == 0.95

        by_id = {event.event_id: event for event in harness.delivered}
        reordered = by_id["observation:obs-000002"]
        assert reordered.payload["raw_observation"]["observed_at"] == "2026-12-01T00:00:00.070000Z"
        assert "driver_timestamp_ns=" in reordered.evidence_refs[0]
        assert "driver_timestamp_ns=" in by_id["observation:obs-000000"].evidence_refs[0]
        assert by_id["observation:obs-000000"].payload["raw_observation"]["source"] == harness.bridge.source
        assert by_id["observation:obs-000000"].payload["clock_id"] == "monotonic"
        assert by_id["observation:obs-000000"].payload["calibration_revision"] == "cal-timing-v1"

        stats = harness.bridge.statistics()
        assert stats.frames_admitted == 3
        assert stats.frames_reordered == 1
        assert stats.frames_refused == 0
        assert stats.capture_class == "SIMULATED"

    def test_camera_timing_refuses_excessive_backwards_step_before_ingest(self) -> None:
        harness = CameraTimingHarness()
        harness.arrive(110, 110)
        harness.submit(0, 100)
        harness.arrive(120, 120)

        with pytest.raises(CameraFrameRejected) as raised:
            harness.submit(1, 40)

        assert isinstance(raised.value, ObservationRejected)
        assert raised.value.reason is CameraTimestampRefusal.DRIVER_TIMESTAMP_REGRESSION
        assert harness.delivered == []
        stats = harness.bridge.statistics()
        assert stats.frames_refused == 1
        assert stats.refusal_reasons == (("driver_timestamp_regression", 1),)

    def test_camera_timing_refuses_late_frame_before_ingest(self) -> None:
        harness = CameraTimingHarness()
        harness.arrive(10, 10)

        with pytest.raises(CameraFrameRejected) as raised:
            harness.submit(0, -1000)

        assert raised.value.reason is CameraTimestampRefusal.FRAME_ARRIVES_LATE
        assert harness.delivered == []
        assert harness.bridge.statistics().frames_admitted == 0
        assert harness.bridge.statistics().refusal_reasons == (("frame_arrives_late", 1),)
