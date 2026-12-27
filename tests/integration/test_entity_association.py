"""Issue #597 end to end: association decisions feed the real reducer.

The matcher proposes ``entity_id`` values. The real ingestion adapter turns
each accepted detection into an ``Observation`` event, and the real reducer is
the only thing that creates ``WorldState``. ``location`` is caller knowledge,
as in ``tests/integration/test_post_action_observe_verify.py``: the Observation
contract carries a pose, not a location label, so the test maps a pose to the
location the detector implies before reducing.

Scenarios:

* an object carried from the table to the shelf over a continuous trajectory is
  one entity; two concurrent readings of where it ended up are two location
  hypotheses on that one entity, not two entities;
* a second identical object appearing elsewhere is a second entity;
* an ambiguous pair is refused visibly and never reaches the World State.
"""

from __future__ import annotations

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

from workbench_contracts import ClockId
from workbench_perception import CalibrationRecord, ObservationIngestionAdapter
from workbench_perception.association import (
    AssociationRefused,
    AssociationResult,
    BoundedEntityMatcher,
    Detection,
)
from workbench_world_model import (
    FreshnessThresholds,
    ObservationFreshnessPolicy,
    reduce_events,
)

BASE = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
RUN_ID = "run-association"
CAMERA_ID = "camera"
CALIBRATION_REVISION = "cal-assoc-v1"


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def detection(
    detection_id: str,
    *,
    position: tuple[float, float, float],
    at: float,
    entity_type: str = "mug",
) -> Detection:
    return Detection(
        detection_id=detection_id,
        entity_type=entity_type,
        position_m=position,
        observed_at=ts(at),
        confidence=0.95,
        evidence_refs=(f"frame://{CAMERA_ID}/{detection_id}",),
    )


class AssociationHarness:
    def __init__(self) -> None:
        self.policy = ObservationFreshnessPolicy(
            rules={
                ("camera", "mug"): FreshnessThresholds(stale_after_s=5.0, lost_after_s=20.0),
            }
        )
        self.matcher = BoundedEntityMatcher(
            run_id=RUN_ID,
            aging_policy=self.policy,
            source=CAMERA_ID,
            match_radius_m=0.25,
            separation_m=0.06,
        )
        self.delivered = []
        self._now = BASE
        self.adapter = ObservationIngestionAdapter(
            [
                CalibrationRecord(
                    camera_id=CAMERA_ID,
                    revision=CALIBRATION_REVISION,
                    source_frame="workbench",
                    target_frame="workbench",
                    clock_id=ClockId.WALL,
                )
            ],
            now=lambda _clock_id: self._now,
            sink=None,
            minimum_confidence=0.7,
            maximum_age=timedelta(seconds=2),
            maximum_future_skew=timedelta(milliseconds=50),
        )
        self.sequence_no = 0
        self.decisions: list[AssociationResult] = []

    def frame(self, detections: list[Detection], *, locations: dict[str, str]) -> AssociationResult:
        """Associate one batch, ingest every accepted detection and attach caller locations."""
        result = self.matcher.associate(detections)
        self.decisions.append(result)
        assignments = result.assignments()
        for detector_result in detections:
            entity_id = assignments.get(detector_result.detection_id)
            if entity_id is None:
                continue
            location = locations.get(detector_result.detection_id)
            assert location is not None, f"missing caller location for {detector_result.detection_id}"
            self._now = datetime.fromisoformat(detector_result.observed_at.replace("Z", "+00:00"))
            record = {
                "observation_id": f"obs-{detector_result.detection_id}",
                "run_id": RUN_ID,
                "entity_id": entity_id,
                "entity_type": detector_result.entity_type,
                "pose": {
                    "frame_id": "workbench",
                    "position": {
                        "x": detector_result.position_m[0],
                        "y": detector_result.position_m[1],
                        "z": detector_result.position_m[2],
                    },
                    "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                },
                "confidence": detector_result.confidence,
                "detector": "mock",
                "observed_at": detector_result.observed_at,
                "clock_id": "wall",
                "source": CAMERA_ID,
                "evidence_refs": list(detector_result.evidence_refs),
            }
            event = self.adapter.ingest(
                record,
                camera_id=CAMERA_ID,
                calibration_revision=CALIBRATION_REVISION,
                pose_units="m",
                sequence_no=self.sequence_no,
            )
            self.sequence_no += 1
            payload = dict(event.payload)
            payload["location"] = location
            self.delivered.append(event.model_copy(update={"payload": payload}))
        return result

    def state(self):
        return reduce_events(RUN_ID, self.delivered)


class TestAssociationIntegration:
    def test_association_carried_object_is_one_entity_with_two_hypotheses(self) -> None:
        harness = AssociationHarness()
        trajectory = [
            ("d0", (0.50, 0.0, 0.90), 0.0, "on:table"),
            ("d1", (0.62, 0.0, 0.94), 1.0, "in:hand"),
            ("d2", (0.74, 0.0, 0.98), 2.0, "in:hand"),
            ("d3", (0.86, 0.0, 1.00), 3.0, "in:hand"),
        ]
        for detection_id, position, at, location in trajectory:
            result = harness.frame(
                [detection(detection_id, position=position, at=at)],
                locations={detection_id: location},
            )
            assert result.refusals() == ()
        # At the instant of placement the camera still reports the old spot too:
        # same object, two concurrent location claims.
        placement = harness.frame(
            [
                detection("d4", position=(0.98, 0.0, 1.00), at=4.0),
                detection("d5", position=(0.88, 0.0, 1.00), at=4.0),
            ],
            locations={"d4": "on:shelf", "d5": "on:table"},
        )
        assert placement.refusals() == ()

        entity_ids = {decision.entity_id for result in harness.decisions for decision in result.decisions}
        assert len(entity_ids) == 1
        entity_id = next(iter(entity_ids))

        state = harness.state()
        assert len(state.entity_types) == 1
        assert list(state.entity_types) == [entity_id]
        assert state.entity_types[entity_id] == "mug"
        assert state.entity_locations[entity_id] == "on:table"
        assert state.entity_location_hypotheses[entity_id] == ["on:table", "on:shelf"]
        assert len(state.entity_location_hypotheses[entity_id]) == 2
        assert state.entity_confidence[entity_id] == 0.95

        outcomes = [decision.outcome for result in harness.decisions for decision in result.decisions]
        assert outcomes == ["new", "matched", "matched", "matched", "matched", "matched"]
        decisions = [decision.as_dict() for result in harness.decisions for decision in result.decisions]
        assert [decision["detection_id"] for decision in decisions] == ["d0", "d1", "d2", "d3", "d4", "d5"]
        assert all(decision["entity_id"] == entity_id for decision in decisions)
        assert decisions[0]["reason"] == "new_no_existing_track"
        assert all(decision["reason"] == "matched_spatial_and_class" for decision in decisions[1:])
        # The match reason carries the measured distance, so a reviewer can see
        # why two detections became the same entity.
        assert decisions[4]["detail"]["distance_m"] == pytest.approx(0.12)
        assert json.loads(json.dumps([result.as_dict() for result in harness.decisions]))[0]["run_id"] == RUN_ID

    def test_association_second_identical_object_is_a_second_entity(self) -> None:
        harness = AssociationHarness()
        first = harness.frame(
            [detection("a0", position=(0.50, 0.0, 0.90), at=0.0)],
            locations={"a0": "on:table"},
        )
        assert first.refusals() == ()
        entity_a = first.assignments()["a0"]

        second = harness.frame(
            [
                detection("a1", position=(0.55, 0.0, 0.90), at=1.0),
                detection("b0", position=(2.00, 0.0, 0.90), at=1.0),
            ],
            locations={"a1": "on:table", "b0": "on:table"},
        )
        assert second.refusals() == ()
        decisions = {decision.detection_id: decision for decision in second.decisions}
        assert decisions["a1"].outcome == "matched"
        assert decisions["a1"].entity_id == entity_a
        assert decisions["b0"].outcome == "new"
        entity_b = decisions["b0"].entity_id
        assert entity_b != entity_a

        state = harness.state()
        assert len(state.entity_types) == 2
        assert set(state.entity_types) == {entity_a, entity_b}
        assert {state.entity_types[entity_id] for entity_id in (entity_a, entity_b)} == {"mug"}
        assert state.entity_location_hypotheses[entity_a] == ["on:table"]
        assert state.entity_location_hypotheses[entity_b] == ["on:table"]

    def test_association_ambiguous_pair_is_refused_and_never_reaches_world_state(self) -> None:
        harness = AssociationHarness()
        result = harness.frame(
            [
                detection("left", position=(1.00, 0.0, 0.90), at=0.0),
                detection("right", position=(1.02, 0.0, 0.90), at=0.0),
            ],
            locations={"left": "on:table", "right": "on:table"},
        )

        assert {decision.detection_id for decision in result.refusals()} == {"left", "right"}
        assert all(decision.reason == "ambiguous_pair" for decision in result.refusals())
        with pytest.raises(AssociationRefused):
            result.require_complete()
        assert harness.delivered == []
        state = harness.state()
        assert state.entity_types == {}
        assert state.applied_event_ids == []
