"""Issue #598: camera timestamp discipline for a real source.

The bridge stamps observations from monotonic arrival time, keeps the driver's
own timestamp as evidence, reorders inside a bounded window, refuses excessive
regressions and late frames with named reasons, and reports one statistics shape
for both the hardware and simulated paths.

What these tests do not do: they do not attach a D435 or claim a measured
hardware jitter. Every run here drives the bridge through an injected clock and
is labelled ``SIMULATED`` until hardware exists.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts"), str(ROOT / "services/perception")]

from workbench_contracts import ClockId
from workbench_perception import ObservationRejected
from workbench_perception.timestamping import (
    TIMESTAMP_BASIS,
    CameraFrame,
    CameraFrameRejected,
    CameraTimestampBridge,
    CameraTimestampRefusal,
    SimulatedCameraClock,
    SimulatedCameraSource,
    SimulatedFrameSpec,
    TimestampStatistics,
    simulated_frame_specs,
    wall_time_ns,
)

T0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
START_MONOTONIC_NS = 1_000_000_000
MS = 1_000_000


def wall_ms(offset_ms: int) -> datetime:
    return T0 + timedelta(milliseconds=offset_ms)


def observation_fields(index: int = 0, *, entity_id: str = "red_block") -> dict[str, object]:
    return {
        "observation_id": f"obs-{index:06d}",
        "run_id": "run-timestamp",
        "entity_id": entity_id,
        "entity_type": "block",
        "pose": {
            "frame_id": "camera_optical",
            "position": {"x": 0.2, "y": 0.1, "z": 0.5},
            "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
        },
        "confidence": 0.95,
        "detector": "apriltag",
    }


def frame(sequence_no: int, driver_offset_ms: int, *, evidence_ref: str | None = None) -> CameraFrame:
    return CameraFrame(
        sequence_no=sequence_no,
        driver_timestamp_ns=wall_time_ns(wall_ms(driver_offset_ms)),
        observation_fields=observation_fields(sequence_no),
        evidence_ref=evidence_ref,
    )


class BridgeFixture:
    """One bridge with eager clocks and a configurable reorder window."""

    def __init__(
        self,
        *,
        reorder_window: timedelta = timedelta(milliseconds=20),
        freshness_bound: timedelta = timedelta(milliseconds=250),
        capture_class: str = "SIMULATED",
    ) -> None:
        self.clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        self.bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=self.clock.monotonic_ns,
            wall_now=self.clock.wall_now,
            reorder_window=reorder_window,
            freshness_bound=freshness_bound,
            capture_class=capture_class,  # type: ignore[arg-type]
        )

    def arrive(self, at_monotonic_offset_ms: int, at_wall_offset_ms: int) -> None:
        self.clock.set(
            monotonic_ns=START_MONOTONIC_NS + at_monotonic_offset_ms * MS,
            wall=wall_ms(at_wall_offset_ms),
        )


class TimestampStampingTests(unittest.TestCase):
    def test_observation_is_stamped_from_arrival_timestamp_not_driver_time(self) -> None:
        fixture = BridgeFixture()
        fixture.arrive(10, 10)

        emitted = fixture.bridge.submit(frame(0, 0))

        self.assertEqual(len(emitted), 0, "the tail waits for flush or a watermark advance")
        emitted = fixture.bridge.flush()
        self.assertEqual(len(emitted), 1)
        stamped = emitted[0]
        self.assertEqual(stamped.clock_id, ClockId.MONOTONIC)
        self.assertEqual(stamped.source, "camera-01@monotonic-arrival")
        self.assertEqual(TIMESTAMP_BASIS, "monotonic-arrival")
        # Arrival was T0 + 10 ms; the driver timestamp was T0 + 0 ms.
        self.assertEqual(stamped.observed_at, "2026-12-01T00:00:00.010000Z")
        self.assertNotEqual(stamped.observed_at, "2026-12-01T00:00:00Z")
        self.assertEqual(len(stamped.evidence_refs), 1)
        self.assertIn(f"driver_timestamp_ns={wall_time_ns(T0)}", stamped.evidence_refs[0])
        self.assertIn("driver_clock=wall", stamped.evidence_refs[0])

        record = stamped.as_observation()
        self.assertEqual(record["observed_at"], stamped.observed_at)
        self.assertEqual(record["source"], stamped.source)
        self.assertEqual(record["clock_id"], "monotonic")
        self.assertEqual(record["evidence_refs"], list(stamped.evidence_refs))

    def test_wall_clock_step_after_anchor_does_not_move_observed_at(self) -> None:
        """An NTP step must not change a staleness verdict."""
        fixture = BridgeFixture()
        fixture.arrive(10, 10)
        fixture.bridge.submit(frame(0, 0))
        first = fixture.bridge.flush()
        self.assertEqual(len(first), 1)

        fixture.arrive(20, 20 + 2 * 60 * 60 * 1000)  # wall jumps two hours ahead
        # The driver timestamp is host wall time, so it steps with the host.
        second = fixture.bridge.submit(frame(1, 10 + 2 * 60 * 60 * 1000))
        second.extend(fixture.bridge.flush())

        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].observed_at, "2026-12-01T00:00:00.020000Z")
        self.assertEqual(fixture.bridge.now_utc(), wall_ms(20))

    def test_frames_reordered_inside_window_are_reordered_not_dropped(self) -> None:
        fixture = BridgeFixture(reorder_window=timedelta(milliseconds=20))
        # A arrives first, then B, then C which was captured between them.
        fixture.arrive(10, 10)
        emitted_a = fixture.bridge.submit(frame(0, 0))
        fixture.arrive(40, 40)
        emitted_b = fixture.bridge.submit(frame(1, 30))
        fixture.arrive(70, 70)
        emitted_c = fixture.bridge.submit(frame(2, 20))
        tail = fixture.bridge.flush()

        self.assertEqual(emitted_a, [], "the first frame is held until a watermark advances")
        self.assertEqual([stamp.sequence_no for stamp in emitted_b], [0])
        self.assertEqual(emitted_c, [])
        admitted = [*emitted_a, *emitted_b, *emitted_c, *tail]
        self.assertEqual([stamp.sequence_no for stamp in admitted], [0, 2, 1])
        by_sequence = {stamp.sequence_no: stamp for stamp in admitted}
        self.assertFalse(by_sequence[0].reordered)
        self.assertFalse(by_sequence[1].reordered)
        self.assertTrue(by_sequence[2].reordered)
        driver_timestamps = [stamp.driver_timestamp_ns for stamp in admitted]
        self.assertEqual(driver_timestamps, sorted(driver_timestamps))
        self.assertEqual(
            [stamp.observed_at for stamp in admitted],
            [
                "2026-12-01T00:00:00.010000Z",
                "2026-12-01T00:00:00.070000Z",
                "2026-12-01T00:00:00.040000Z",
            ],
        )
        stats = fixture.bridge.statistics()
        self.assertEqual(stats.frames_received, 3)
        self.assertEqual(stats.frames_admitted, 3)
        self.assertEqual(stats.frames_reordered, 1)
        self.assertEqual(stats.frames_refused, 0)
        self.assertEqual(stats.frames_pending, 0)
        self.assertEqual(stats.max_backwards_step_ns, 10 * MS)

    def test_driver_timestamp_regression_beyond_window_is_refused(self) -> None:
        fixture = BridgeFixture(reorder_window=timedelta(milliseconds=20))
        fixture.arrive(110, 110)
        fixture.bridge.submit(frame(0, 100))
        fixture.arrive(120, 120)

        with self.assertRaises(CameraFrameRejected) as raised:
            fixture.bridge.submit(frame(1, 40))

        self.assertIsInstance(raised.exception, ObservationRejected)
        self.assertEqual(raised.exception.reason, CameraTimestampRefusal.DRIVER_TIMESTAMP_REGRESSION)
        self.assertIn("driver_timestamp_regression", str(raised.exception))
        stats = fixture.bridge.statistics()
        self.assertEqual(stats.frames_received, 2)
        self.assertEqual(stats.frames_refused, 1)
        self.assertEqual(stats.refusal_reasons, (("driver_timestamp_regression", 1),))
        self.assertEqual(stats.max_backwards_step_ns, 60 * MS)
        # The refused frame never joined the pending buffer.
        admitted = fixture.bridge.flush()
        self.assertEqual([stamp.sequence_no for stamp in admitted], [0])

    def test_late_frame_is_refused_before_it_can_be_emitted(self) -> None:
        fixture = BridgeFixture(freshness_bound=timedelta(milliseconds=250))
        fixture.arrive(10, 10)

        with self.assertRaises(CameraFrameRejected) as raised:
            fixture.bridge.submit(frame(0, -1000))

        self.assertEqual(raised.exception.reason, CameraTimestampRefusal.FRAME_ARRIVES_LATE)
        self.assertIn("frame_arrives_late", str(raised.exception))
        self.assertEqual(fixture.bridge.flush(), [])
        stats = fixture.bridge.statistics()
        self.assertEqual(stats.frames_admitted, 0)
        self.assertEqual(stats.frames_refused, 1)
        self.assertEqual(stats.refusal_reasons, (("frame_arrives_late", 1),))
        self.assertEqual(stats.frames_pending, 0)

    def test_malformed_frames_and_configuration_fail_closed(self) -> None:
        fixture = BridgeFixture()
        fixture.arrive(10, 10)
        malformed = (
            frame(0, 0, evidence_ref="frame://camera-01/0?x=1"),
            CameraFrame(sequence_no=0, driver_timestamp_ns=wall_time_ns(T0), observation_fields={}),
            CameraFrame(
                sequence_no=0,
                driver_timestamp_ns=wall_time_ns(T0),
                observation_fields={**observation_fields(0), "observed_at": "2026-12-01T00:00:00Z"},
            ),
        )
        for candidate in malformed:
            with self.subTest(candidate=candidate), self.assertRaises(CameraFrameRejected) as raised:
                fixture.bridge.submit(candidate)
            self.assertEqual(raised.exception.reason, CameraTimestampRefusal.MALFORMED_FRAME)
        self.assertEqual(fixture.bridge.statistics().frames_refused, len(malformed))

        with self.assertRaises(ValueError):
            CameraTimestampBridge(
                camera_id="camera-01",
                monotonic_ns=fixture.clock.monotonic_ns,
                wall_now=fixture.clock.wall_now,
                reorder_window=timedelta(milliseconds=-1),
            )
        with self.assertRaises(ValueError):
            CameraTimestampBridge(
                camera_id="camera-01",
                monotonic_ns=fixture.clock.monotonic_ns,
                wall_now=fixture.clock.wall_now,
                freshness_bound=timedelta(0),
            )
        with self.assertRaises(ValueError):
            CameraTimestampBridge(
                camera_id="",
                monotonic_ns=fixture.clock.monotonic_ns,
                wall_now=fixture.clock.wall_now,
            )
        with self.assertRaises(ValueError):
            CameraTimestampBridge(
                camera_id="camera-01",
                monotonic_ns=fixture.clock.monotonic_ns,
                wall_now=fixture.clock.wall_now,
                capture_class="REAL",  # type: ignore[arg-type]
            )

    def test_header_only_clocks_return_non_utc_wall_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            CameraTimestampBridge(
                camera_id="camera-01",
                monotonic_ns=lambda: 0,
                wall_now=lambda: datetime(2026, 12, 1, 0, 0, 0),
            )


class TimestampStatisticsTests(unittest.TestCase):
    def test_jitter_and_drop_statistics_are_measured_and_round_trip(self) -> None:
        clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=clock.monotonic_ns,
            wall_now=clock.wall_now,
            reorder_window=timedelta(0),
            freshness_bound=timedelta(milliseconds=250),
        )
        specs = simulated_frame_specs(
            count=6,
            run_id="run-timestamp",
            camera_id="camera-01",
            start_wall=T0,
            period_ns=50 * MS,
            capture_lag_ns=10 * MS,
        )
        run = SimulatedCameraSource(bridge, clock).run(specs)

        self.assertEqual(run.refusals, ())
        self.assertEqual(len(run.admitted), 6)
        stats = run.statistics
        self.assertEqual(stats.capture_class, "SIMULATED")
        self.assertEqual(stats.frames_received, 6)
        self.assertEqual(stats.frames_admitted, 6)
        self.assertEqual(stats.jitter_sample_count, 5)
        self.assertIsNotNone(stats.jitter_ns)
        assert stats.jitter_ns is not None
        self.assertGreater(stats.jitter_ns, 0)
        decoded = json.loads(stats.to_json())
        self.assertEqual(decoded["refusal_reasons"], {})
        self.assertEqual(TimestampStatistics.from_json(stats.to_json()), stats)

    def test_hardware_and_simulated_paths_share_one_statistics_shape(self) -> None:
        simulated_clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        simulated_bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=simulated_clock.monotonic_ns,
            wall_now=simulated_clock.wall_now,
            reorder_window=timedelta(0),
        )
        simulated_specs = simulated_frame_specs(count=4, run_id="run-timestamp", camera_id="camera-01", start_wall=T0)
        simulated_run = SimulatedCameraSource(simulated_bridge, simulated_clock).run(simulated_specs)

        hardware_clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        hardware_bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=hardware_clock.monotonic_ns,
            wall_now=hardware_clock.wall_now,
            reorder_window=timedelta(0),
            capture_class="HARDWARE",
        )
        for index in range(4):
            hardware_clock.set(
                monotonic_ns=START_MONOTONIC_NS + (index * 50 + 10) * MS,
                wall=wall_ms(index * 50 + 10),
            )
            hardware_bridge.submit(frame(index, index * 50))
        hardware_bridge.flush()
        hardware_stats = hardware_bridge.statistics()

        simulated_decoded = TimestampStatistics.from_json(simulated_run.statistics.to_json())
        hardware_decoded = TimestampStatistics.from_json(hardware_stats.to_json())
        self.assertEqual(set(simulated_decoded.as_dict()), set(hardware_decoded.as_dict()))
        self.assertEqual(simulated_decoded.capture_class, "SIMULATED")
        self.assertEqual(hardware_decoded.capture_class, "HARDWARE")
        self.assertEqual(simulated_decoded.frames_admitted, 4)
        self.assertEqual(hardware_decoded.frames_admitted, 4)

    def test_statistics_parser_refuses_malformed_or_extended_documents(self) -> None:
        base = TimestampStatistics(
            capture_class="SIMULATED",
            frames_received=1,
            frames_admitted=1,
            frames_refused=0,
            frames_reordered=0,
            frames_pending=0,
            max_backwards_step_ns=0,
            jitter_ns=None,
            jitter_sample_count=0,
            refusal_reasons=(),
        ).as_dict()
        invalid = (
            {**base, "schema_version": "camera-timestamp-stats-v2"},
            {**base, "capture_class": "UNKNOWN"},
            {**base, "frames_received": -1},
            {**base, "frames_received": True},
            {**base, "jitter_ns": -3},
            {**base, "refusal_reasons": {"late": -1}},
            {**base, "unexpected": 1},
            ["not", "an", "object"],
        )
        for document in invalid:
            with self.subTest(document=document), self.assertRaises(ValueError):
                TimestampStatistics.from_dict(document)
        with self.assertRaises(ValueError):
            TimestampStatistics.from_json('{"schema_version": "camera-timestamp-stats-v1", "schema_version": "x"}')
        with self.assertRaises(ValueError):
            TimestampStatistics.from_json("not json")


class SimulatedSourceTests(unittest.TestCase):
    def test_simulated_source_reorders_and_refuses_a_backwards_sequence(self) -> None:
        clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=clock.monotonic_ns,
            wall_now=clock.wall_now,
            reorder_window=timedelta(milliseconds=15),
            freshness_bound=timedelta(milliseconds=250),
        )
        driver = [wall_ms(0), wall_ms(30), wall_ms(20), wall_ms(0)]
        arrivals = [(10, 10), (40, 40), (70, 70), (80, 80)]
        specs = [
            SimulatedFrameSpec(
                sequence_no=index,
                driver_timestamp_ns=wall_time_ns(driver[index]),
                arrival_monotonic_ns=START_MONOTONIC_NS + arrivals[index][0] * MS,
                arrival_wall=wall_ms(arrivals[index][1]),
                observation_fields=observation_fields(index),
            )
            for index in range(len(driver))
        ]
        run = SimulatedCameraSource(bridge, clock).run(specs)

        self.assertEqual([stamp.sequence_no for stamp in run.admitted], [0, 2, 1])
        self.assertEqual([reason for _, reason in run.refusals], ["driver_timestamp_regression"])
        self.assertEqual(run.statistics.frames_refused, 1)
        self.assertEqual(run.statistics.frames_reordered, 1)
        self.assertEqual(run.statistics.frames_admitted, 3)

    def test_simulated_source_reports_a_late_frame(self) -> None:
        clock = SimulatedCameraClock(start_wall=T0, start_monotonic_ns=START_MONOTONIC_NS)
        bridge = CameraTimestampBridge(
            camera_id="camera-01",
            monotonic_ns=clock.monotonic_ns,
            wall_now=clock.wall_now,
            reorder_window=timedelta(0),
            freshness_bound=timedelta(milliseconds=100),
        )
        specs = [
            SimulatedFrameSpec(
                sequence_no=0,
                driver_timestamp_ns=wall_time_ns(wall_ms(0)),
                arrival_monotonic_ns=START_MONOTONIC_NS + 10 * MS,
                arrival_wall=wall_ms(10),
                observation_fields=observation_fields(0),
            ),
            SimulatedFrameSpec(
                sequence_no=1,
                driver_timestamp_ns=wall_time_ns(wall_ms(0)),
                arrival_monotonic_ns=START_MONOTONIC_NS + 500 * MS,
                arrival_wall=wall_ms(500),
                observation_fields=observation_fields(1),
            ),
        ]
        run = SimulatedCameraSource(bridge, clock).run(specs)

        self.assertEqual([stamp.sequence_no for stamp in run.admitted], [0])
        self.assertEqual(run.refusals, ((1, "frame_arrives_late"),))
        self.assertEqual(run.statistics.refusal_reasons, (("frame_arrives_late", 1),))


if __name__ == "__main__":
    unittest.main()
