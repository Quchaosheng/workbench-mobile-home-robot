"""Issue #567 end to end: an appliance report as a second evidence source.

The appliance adapter builds one Observation; the real ingestion boundary turns
it into a World Model event under a fixed-mount calibration; the real
``ObservationFreshnessPolicy``/``age_world_state`` ages it under bounds owned by
the appliance source rather than the camera's.

Blocked acceptance criteria (recorded as an xfail, not simulated):

* cross-source conflict reporting: the World Model reducer currently stores one
  value per attribute key and the verifier has no two-source comparison, so a
  disagreeing camera and appliance cannot produce a reported conflict without a
  ``services/world_model`` change that #567's allowed paths forbid;
* a confirmed verification that required both sources cannot be constructed for
  the same reason.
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
from workbench_perception.appliance import (
    ApplianceEntity,
    ApplianceObservationAdapter,
    ApplianceReportRefusal,
    ApplianceReportRejected,
)
from workbench_world_model import (
    FreshnessThresholds,
    ObservationAgingBoundary,
    ObservationFreshnessPolicy,
    reduce_events,
)

RUN_ID = "run-appliance"
CAMERA_SOURCE = "camera-01"
APPLIANCE_SOURCE = "appliance://dishwasher-01"
ENTITY_ID = "dishwasher-01"
BASE = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
CAMERA_POSE = {
    "frame_id": "workbench",
    "position": {"x": 1.2, "y": -0.3, "z": 0.85},
    "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
}


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def policy() -> ObservationFreshnessPolicy:
    return ObservationFreshnessPolicy(
        rules={
            (CAMERA_SOURCE, "dishwasher"): FreshnessThresholds(stale_after_s=5.0, lost_after_s=10.0),
            (APPLIANCE_SOURCE, "dishwasher"): FreshnessThresholds(stale_after_s=120.0, lost_after_s=600.0),
        }
    )


class Ingestion:
    """Two real ingestion adapters: one camera calibration, one fixed-mount appliance."""

    def __init__(self) -> None:
        self._now = BASE
        self.camera_events = []
        self.appliance_events = []
        self.camera_adapter = ObservationIngestionAdapter(
            [
                CalibrationRecord(
                    camera_id=CAMERA_SOURCE,
                    revision="cal-camera-v1",
                    source_frame="workbench",
                    target_frame="workbench",
                    clock_id=ClockId.WALL,
                )
            ],
            now=lambda _clock_id: self._now,
            sink=self.camera_events.append,
            minimum_confidence=0.7,
            maximum_age=timedelta(seconds=2),
        )
        self.appliance_adapter = ObservationIngestionAdapter(
            [
                CalibrationRecord(
                    camera_id=APPLIANCE_SOURCE,
                    revision="cal-appliance-fixed-v1",
                    source_frame="workbench",
                    target_frame="workbench",
                    clock_id=ClockId.WALL,
                )
            ],
            now=lambda _clock_id: self._now,
            sink=self.appliance_events.append,
            minimum_confidence=0.7,
            maximum_age=timedelta(seconds=2),
        )

    def set_now(self, at: float) -> None:
        self._now = BASE + timedelta(seconds=at)

    def camera_observation(
        self,
        *,
        observation_id: str,
        at: float,
        attributes: dict[str, str],
        sequence_no: int,
    ):
        self.set_now(at)
        record = {
            "observation_id": observation_id,
            "run_id": RUN_ID,
            "entity_id": ENTITY_ID,
            "entity_type": "dishwasher",
            "pose": CAMERA_POSE,
            "confidence": 0.95,
            "detector": "mock",
            "observed_at": ts(at),
            "clock_id": "wall",
            "source": CAMERA_SOURCE,
            "evidence_refs": [f"frame://{CAMERA_SOURCE}/{observation_id}"],
            "attributes": attributes,
            "attributes_mode": "complete",
            "attributes_schema_version": "observed-attributes-v1",
        }
        return self.camera_adapter.ingest(
            record,
            camera_id=CAMERA_SOURCE,
            calibration_revision="cal-camera-v1",
            pose_units="m",
            sequence_no=sequence_no,
        )

    def appliance_report(self, *, report_id: str, at: float, attributes: dict[str, str], sequence_no: int):
        self.set_now(at)
        adapter = ApplianceObservationAdapter(
            source=APPLIANCE_SOURCE,
            known_entities=(ApplianceEntity(entity_id=ENTITY_ID, entity_type="dishwasher", pose=CAMERA_POSE),),
        )
        observation = adapter.make_observation(
            json.dumps(
                {
                    "report_id": report_id,
                    "run_id": RUN_ID,
                    "entity_id": ENTITY_ID,
                    "reported_at": ts(at),
                    "attributes": attributes,
                }
            )
        )
        return self.appliance_adapter.ingest(
            observation,
            camera_id=APPLIANCE_SOURCE,
            calibration_revision="cal-appliance-fixed-v1",
            pose_units="m",
            sequence_no=sequence_no,
        )


def aged(events, *, at: float):
    return reduce_events(
        RUN_ID,
        events,
        freshness_policy=policy(),
        aging_boundary=ObservationAgingBoundary(as_of=ts(at), clock_id="wall"),
    )


def test_appliance_report_is_a_second_source_and_ages_on_its_own_bounds() -> None:
    ingestion = Ingestion()
    camera_event = ingestion.camera_observation(
        observation_id="obs-camera-0", at=0.0, attributes={"presence": "present"}, sequence_no=0
    )
    appliance_event = ingestion.appliance_report(
        report_id="rpt-0", at=1.0, attributes={"door_state": "open", "rack_state": "open"}, sequence_no=1
    )

    assert len(ingestion.camera_events) == 1
    assert len(ingestion.appliance_events) == 1
    assert appliance_event.payload["source"] == APPLIANCE_SOURCE
    assert appliance_event.payload["raw_observation"]["attributes"] == {"door_state": "open", "rack_state": "open"}
    assert appliance_event.payload["attribute_metadata"]["door_state"]["source"] == APPLIANCE_SOURCE
    assert appliance_event.payload["attribute_metadata"]["door_state"]["belief"] == "observed"
    assert appliance_event.evidence_refs == [f"{APPLIANCE_SOURCE}/reports/rpt-0"]

    events = [camera_event, appliance_event]

    fresh = aged(events, at=4.0)
    assert fresh.entity_attributes[ENTITY_ID] == {
        "presence": "present",
        "door_state": "open",
        "rack_state": "open",
    }
    assert fresh.entity_attribute_metadata[ENTITY_ID]["presence"]["source"] == CAMERA_SOURCE
    assert fresh.entity_attribute_metadata[ENTITY_ID]["door_state"]["source"] == APPLIANCE_SOURCE
    assert fresh.entity_attribute_metadata[ENTITY_ID]["presence"]["belief"] == "observed"
    assert fresh.entity_attribute_metadata[ENTITY_ID]["door_state"]["belief"] == "observed"

    camera_stale = aged(events, at=8.0)
    assert camera_stale.entity_attribute_metadata[ENTITY_ID]["presence"]["belief"] == "stale"
    assert camera_stale.entity_attribute_metadata[ENTITY_ID]["door_state"]["belief"] == "observed"

    camera_lost = aged(events, at=11.0)
    assert camera_lost.entity_attribute_metadata[ENTITY_ID]["presence"]["belief"] == "lost"
    assert camera_lost.entity_attribute_metadata[ENTITY_ID]["door_state"]["belief"] == "observed", (
        "the appliance is still fresh ten seconds after its report; camera bounds do not apply to it"
    )

    appliance_stale = aged(events, at=125.0)
    assert appliance_stale.entity_attribute_metadata[ENTITY_ID]["presence"]["belief"] == "lost"
    assert appliance_stale.entity_attribute_metadata[ENTITY_ID]["door_state"]["belief"] == "stale"
    assert appliance_stale.entity_attribute_metadata[ENTITY_ID]["rack_state"]["belief"] == "stale"

    appliance_lost = aged(events, at=605.0)
    assert appliance_lost.entity_attribute_metadata[ENTITY_ID]["door_state"]["belief"] == "lost"
    assert appliance_lost.entity_attribute_metadata[ENTITY_ID]["rack_state"]["belief"] == "lost"


def test_appliance_report_for_an_entity_the_world_model_does_not_hold_is_refused() -> None:
    ingestion = Ingestion()
    camera_event = ingestion.camera_observation(
        observation_id="obs-camera-0", at=0.0, attributes={"presence": "present"}, sequence_no=0
    )
    state = reduce_events(RUN_ID, [camera_event])
    known = ApplianceEntity(
        entity_id=ENTITY_ID,
        entity_type=state.entity_types[ENTITY_ID],
        pose=state.entity_poses[ENTITY_ID],
    )
    adapter = ApplianceObservationAdapter(source=APPLIANCE_SOURCE, known_entities=(known,))

    with pytest.raises(ApplianceReportRejected) as raised:
        adapter.make_observation(
            json.dumps(
                {
                    "report_id": "rpt-unknown",
                    "run_id": RUN_ID,
                    "entity_id": "dishwasher-99",
                    "reported_at": ts(1.0),
                    "attributes": {"door_state": "open"},
                }
            )
        )

    assert raised.value.reason is ApplianceReportRefusal.UNKNOWN_ENTITY
    assert ingestion.appliance_events == []
    assert set(state.entity_types) == {ENTITY_ID}


@pytest.mark.xfail(
    strict=True,
    reason="#567 conflict reporting requires a services/world_model change outside the issue's allowed paths",
)
def test_appliance_and_camera_disagreement_is_reported_as_a_conflict_not_silently_resolved() -> None:
    """Acceptance criterion 2 of #567: neither source silently wins.

    The current reducer keeps one value per attribute key (the newest partial
    update replaces it), and the verifier has no two-source comparison for
    appliance door/rack state. This test records what the issue requires and
    stays xfailed until the World Model owns that policy.
    """
    ingestion = Ingestion()
    camera_event = ingestion.camera_observation(
        observation_id="obs-camera-0", at=0.0, attributes={"door_state": "closed"}, sequence_no=0
    )
    appliance_event = ingestion.appliance_report(
        report_id="rpt-conflict", at=1.0, attributes={"door_state": "open"}, sequence_no=1
    )

    state = aged([camera_event, appliance_event], at=2.0)

    # Current behaviour: the appliance's later partial update wins silently.
    assert state.entity_attributes[ENTITY_ID]["door_state"] == "open"
    assert state.entity_attribute_metadata[ENTITY_ID]["door_state"]["source"] == APPLIANCE_SOURCE

    # What #567 requires: both source claims remain visible and verification
    # reports a conflict rather than picking one.
    assert getattr(state, "entity_attribute_hypotheses", {}).get(ENTITY_ID, {}).get("door_state") == {
        CAMERA_SOURCE: "closed",
        APPLIANCE_SOURCE: "open",
    }
