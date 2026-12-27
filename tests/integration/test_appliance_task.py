"""Issue #583 (partial): appliance gate first, pluggable port and bag-in-drum verifier.

What this file proves deterministically, without Gazebo or a detector bridge:

* an appliance that is cycling is refused **before any approach**, with the
  named ``appliance_cycle_running`` reason, even when vision reports the door open;
* a vision-only open report is not confirmation: the appliance port must confirm
  the door open, and a conflict is refused;
* a door observed closed after the agent requested ``open`` ends the step
  ``refuted`` with both observations retained;
* ``verify_bag_in_drum`` refuses to confirm on a place ActionResult or world-state
  location alone — a fresh drum-interior observation that follows the place is
  required — and refutes a contradicting interior observation;
* the appliance state is a pluggable port: the simulated appliance and a
  telemetry-backed implementation drive the same gate and verifier.

The registry manifest, scenario corpus entry, conformance probes and an end-to-end
run are NOT present here: the committed worlds contain no washer/rack geometry and
the registry/conformance plumbing for a new identity is out of this partial slice.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts"), str(ROOT / "services/world_model")]

from workbench_contracts import ReasonCode, VerificationStatus
from workbench_world_model import (
    ApplianceRefusal,
    ApplianceState,
    DoorObservation,
    DrumInteriorObservation,
    SimulatedAppliance,
    VerificationContext,
    WorldState,
    check_approach,
    evaluate_open_request,
    verify_bag_in_drum,
)
from workbench_world_model.appliance import ApplianceGateError

RUN_ID = "run-washer-583"
VERIFIED_AT = "2026-06-01T12:00:00Z"


def context(*, verified_at: str = VERIFIED_AT) -> VerificationContext:
    return VerificationContext(state_hash="b" * 64, verified_at=verified_at, clock_id="wall")


def bag_state(
    *,
    location: str | None = "in:washer_drum",
    evidence: tuple[str, ...] = ("frame://place/bag-inside",),
    hypotheses: list[str] | None = None,
) -> WorldState:
    return WorldState(
        run_id=RUN_ID,
        entity_locations={} if location is None else {"bag_1": location},
        entity_location_hypotheses={"bag_1": hypotheses or ([] if location is None else [location])},
        entity_evidence_refs={"bag_1": list(evidence)} if evidence else {},
    )


def door_observation(
    observation_id: str,
    door_state: str,
    observed_at: str,
    *,
    source: str = "vision",
    evidence: str | None = None,
) -> DoorObservation:
    return DoorObservation(
        observation_id=observation_id,
        door_state=door_state,
        observed_at=observed_at,
        source=source,
        evidence_refs=(evidence or f"frame://{observation_id}",),
    )


def interior(
    *,
    observed_at: str = "2026-06-01T11:00:05Z",
    follows_action_id: str = "act-place-bag",
    contains_bag: bool = True,
    evidence: tuple[str, ...] = ("frame://drum-interior/fresh",),
) -> DrumInteriorObservation:
    return DrumInteriorObservation(
        observation_id="obs-drum-interior-1",
        observed_at=observed_at,
        follows_action_id=follows_action_id,
        contains_bag=contains_bag,
        source="drum_camera",
        evidence_refs=evidence,
    )


# --- the gate: running cycle, door confirmation -------------------------------


def test_a_running_cycle_is_refused_before_any_approach_with_a_named_reason() -> None:
    appliance = SimulatedAppliance(cycle_state="running", door_state="open")

    decision = check_approach(appliance, vision_door_state="open")

    assert decision.admitted is False
    assert decision.refusal is ApplianceRefusal.CYCLE_RUNNING
    assert decision.reason.startswith("appliance_cycle_running")
    assert "running cycle" in decision.reason
    assert decision.evidence_refs == appliance.read_state().evidence_refs
    assert decision.state is not None and decision.state.cycle_state == "running"
    assert decision.as_dict()["admitted"] is False
    assert decision.as_dict()["refusal"] == "appliance_cycle_running"


def test_a_vision_only_open_report_is_not_confirmation() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="closed")

    decision = check_approach(appliance, vision_door_state="open")

    assert decision.admitted is False
    assert decision.refusal is ApplianceRefusal.DOOR_NOT_OPEN
    assert "vision-only open report is not confirmation" in decision.reason


def test_a_door_confirmed_open_by_the_port_admits_the_approach() -> None:
    appliance = SimulatedAppliance(cycle_state="idle")
    appliance.set_state(door_state="open")

    decision = check_approach(appliance, vision_door_state="open")

    assert decision.admitted is True
    assert decision.refusal is None
    assert "door open confirmed by the appliance port" in decision.reason
    assert decision.evidence_refs


def test_port_and_vision_disagreeing_on_the_open_door_is_refused() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="open")

    decision = check_approach(appliance, vision_door_state="closed")

    assert decision.admitted is False
    assert decision.refusal is ApplianceRefusal.DOOR_CONFLICT
    assert "re-observe before approaching" in decision.reason


def test_an_unreadable_port_is_refused_rather_than_admitted() -> None:
    class BrokenPort:
        def read_state(self) -> ApplianceState:
            raise RuntimeError("washer controller offline")

    decision = check_approach(BrokenPort(), vision_door_state="open")

    assert decision.admitted is False
    assert decision.refusal is ApplianceRefusal.STATE_UNREADABLE
    assert "washer controller offline" in decision.reason
    assert decision.state is None


def test_gate_reads_a_pluggable_port_without_knowing_its_implementation() -> None:
    """A telemetry-backed port and the simulated port drive the same gate."""

    class TelemetryWasher:
        """A real-integration-shaped implementation: read a telemetry dict."""

        def __init__(self, telemetry: dict[str, str]) -> None:
            self._telemetry = telemetry

        def read_state(self) -> ApplianceState:
            return ApplianceState(
                appliance_id="washer_1",
                door_state=self._telemetry["door"],
                cycle_state=self._telemetry["cycle"],
                observed_at="2026-06-01T11:00:00Z",
                evidence_refs=("washer-telemetry://washer_1/sample-1",),
            )

    telemetry = TelemetryWasher({"door": "open", "cycle": "idle"})
    decision = check_approach(telemetry, vision_door_state="open")
    assert decision.admitted is True
    assert decision.evidence_refs == ("washer-telemetry://washer_1/sample-1",)

    running = TelemetryWasher({"door": "open", "cycle": "running"})
    refused = check_approach(running, vision_door_state="open")
    assert refused.refusal is ApplianceRefusal.CYCLE_RUNNING


@pytest.mark.parametrize(
    "updates",
    [
        {"door_state": "ajar"},
        {"cycle_state": "spinning"},
        {"appliance_id": ""},
        {"evidence_refs": ()},
        {"observed_at": "not-a-time"},
        {"observed_at": "2026-06-01T11:00:00"},
    ],
)
def test_an_appliance_state_outside_the_vocabulary_is_refused(updates: dict[str, object]) -> None:
    payload: dict[str, object] = {
        "appliance_id": "washer_1",
        "door_state": "closed",
        "cycle_state": "idle",
        "observed_at": "2026-06-01T11:00:00Z",
        "evidence_refs": ("appliance://washer_1/state",),
    }
    payload.update(updates)
    with pytest.raises(ApplianceGateError):
        ApplianceState(**payload)  # type: ignore[arg-type]


# --- the open request: closed after open is refuted with both retained --------


def test_a_door_observed_closed_after_open_is_refuted_and_retains_both_observations() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="closed")
    before = door_observation("obs-before-open", "closed", "2026-06-01T11:00:00Z")
    after = door_observation("obs-after-open", "closed", "2026-06-01T11:00:04Z")

    outcome = evaluate_open_request(
        appliance,
        before=before,
        after=after,
        requested_at="2026-06-01T11:00:02Z",
    )

    assert outcome.status == "refuted"
    assert outcome.reason.startswith("door_still_closed_after_open")
    assert [observation.observation_id for observation in outcome.observations] == [
        "obs-before-open",
        "obs-after-open",
    ]
    assert [observation.door_state for observation in outcome.observations] == ["closed", "closed"]
    assert outcome.evidence_refs == ("frame://obs-before-open", "frame://obs-after-open")
    rendered = outcome.as_dict()
    assert rendered["status"] == "refuted"
    assert len(rendered["observations"]) == 2
    # The gate did not change the appliance: the door is still closed and idle.
    assert appliance.read_state().door_state == "closed"


def test_a_door_observed_open_and_confirmed_by_the_port_is_confirmed() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="closed")
    before = door_observation("obs-before-open", "closed", "2026-06-01T11:00:00Z")
    after = door_observation("obs-after-open", "open", "2026-06-01T11:00:04Z")
    appliance.set_state(door_state="open")

    outcome = evaluate_open_request(
        appliance,
        before=before,
        after=after,
        requested_at="2026-06-01T11:00:02Z",
    )

    assert outcome.status == "confirmed"
    assert "appliance port confirms it" in outcome.reason
    assert len(outcome.observations) == 2
    port_ref = appliance.read_state().evidence_refs[0]
    assert port_ref in outcome.evidence_refs


def test_vision_open_contradicted_by_the_port_is_refuted_and_both_observations_retained() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="closed")
    before = door_observation("obs-before-open", "closed", "2026-06-01T11:00:00Z")
    after = door_observation("obs-after-open", "open", "2026-06-01T11:00:04Z")

    outcome = evaluate_open_request(appliance, before=before, after=after, requested_at="2026-06-01T11:00:02Z")

    assert outcome.status == "refuted"
    assert outcome.reason.startswith("door_open_unconfirmed_by_appliance")
    assert len(outcome.observations) == 2


def test_a_running_cycle_refuses_the_open_request_and_retains_the_observations() -> None:
    appliance = SimulatedAppliance(cycle_state="running", door_state="closed")
    before = door_observation("obs-before-open", "closed", "2026-06-01T11:00:00Z")
    after = door_observation("obs-after-open", "closed", "2026-06-01T11:00:04Z")

    outcome = evaluate_open_request(appliance, before=before, after=after, requested_at="2026-06-01T11:00:02Z")

    assert outcome.status == "refused"
    assert outcome.reason.startswith("appliance_cycle_running")
    assert len(outcome.observations) == 2
    assert appliance.read_state().door_state == "closed"


def test_an_undetermined_post_open_observation_is_insufficient_evidence() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="unknown")
    before = door_observation("obs-before-open", "closed", "2026-06-01T11:00:00Z")
    after = door_observation("obs-after-open", "unknown", "2026-06-01T11:00:04Z")

    outcome = evaluate_open_request(appliance, before=before, after=after, requested_at="2026-06-01T11:00:02Z")

    assert outcome.status == "insufficient_evidence"
    assert len(outcome.observations) == 2


def test_observations_must_bracket_the_open_request() -> None:
    appliance = SimulatedAppliance(cycle_state="idle", door_state="closed")
    with pytest.raises(ApplianceGateError):
        evaluate_open_request(
            appliance,
            before=door_observation("late-before", "closed", "2026-06-01T11:00:03Z"),
            after=door_observation("after", "open", "2026-06-01T11:00:05Z"),
            requested_at="2026-06-01T11:00:02Z",
        )
    with pytest.raises(ApplianceGateError):
        evaluate_open_request(
            appliance,
            before=door_observation("before", "closed", "2026-06-01T11:00:00Z"),
            after=door_observation("early-after", "open", "2026-06-01T11:00:01Z"),
            requested_at="2026-06-01T11:00:02Z",
        )


# --- verify_bag_in_drum: a place result alone is never enough -----------------


def test_a_place_result_or_location_alone_never_confirms_the_drum_claim() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        place_action_id="act-place-bag",
    )

    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.EVIDENCE_MISSING
    assert "a place ActionResult alone is never enough" in result.claim
    assert result.rule_version == "bag-in-drum-v1"
    assert not result.completed


def test_a_fresh_drum_interior_observation_after_the_place_confirms() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        place_action_id="act-place-bag",
        interior_observation=interior(),
    )

    assert result.status is VerificationStatus.CONFIRMED
    assert result.reason_code is ReasonCode.GOAL_SATISFIED
    assert "fresh drum-interior observation after the place" in result.claim
    assert "frame://place/bag-inside" in result.evidence_refs
    assert "frame://drum-interior/fresh" in result.evidence_refs
    assert result.completed


def test_an_interior_observation_that_does_not_follow_the_place_is_stale() -> None:
    for observed_at in ("2026-06-01T10:59:59Z", "2026-06-01T11:00:00Z"):
        result = verify_bag_in_drum(
            bag_state(),
            "task-load-bag-washer",
            "bag_1",
            "washer_drum",
            context=context(),
            place_completed_at="2026-06-01T11:00:00Z",
            interior_observation=interior(observed_at=observed_at),
        )
        assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
        assert result.reason_code is ReasonCode.STALE_OBSERVATION
        assert "does not follow the place" in result.claim


def test_an_interior_observation_for_a_different_action_is_refused() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        place_action_id="act-place-bag",
        interior_observation=interior(follows_action_id="act-grasp-bag"),
    )

    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.EVIDENCE_MISSING
    assert "not the place action" in result.claim


def test_an_interior_observation_after_the_verification_instant_is_stale() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(verified_at="2026-06-01T11:00:03Z"),
        place_completed_at="2026-06-01T11:00:00Z",
        interior_observation=interior(observed_at="2026-06-01T11:00:05Z"),
    )

    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.STALE_OBSERVATION
    assert "later than the verification instant" in result.claim


def test_an_interior_observation_without_the_bag_refutes_the_claim() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        place_action_id="act-place-bag",
        interior_observation=interior(contains_bag=False),
    )

    assert result.status is VerificationStatus.REFUTED
    assert result.reason_code is ReasonCode.GOAL_NOT_SATISFIED
    assert "reports no bag" in result.claim
    assert not result.completed


def test_a_missing_place_instant_refuses_to_judge_freshness() -> None:
    result = verify_bag_in_drum(
        bag_state(),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        interior_observation=interior(),
    )

    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.EVIDENCE_MISSING
    assert "place completion instant was not supplied" in result.claim


def test_a_bag_elsewhere_or_never_observed_cannot_confirm() -> None:
    elsewhere = verify_bag_in_drum(
        bag_state(location="in:tray"),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        interior_observation=interior(),
    )
    assert elsewhere.status is VerificationStatus.REFUTED
    assert elsewhere.reason_code is ReasonCode.GOAL_NOT_SATISFIED
    assert "found at in:tray" in elsewhere.claim

    never = verify_bag_in_drum(
        bag_state(location=None, hypotheses=[]),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        interior_observation=interior(),
    )
    assert never.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert never.reason_code is ReasonCode.TARGET_NOT_OBSERVED


def test_conflicting_location_hypotheses_cannot_confirm() -> None:
    result = verify_bag_in_drum(
        bag_state(hypotheses=["in:washer_drum", "on:floor"]),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        interior_observation=interior(),
    )
    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.EVIDENCE_CONFLICTING


def test_an_observation_without_evidence_refs_cannot_confirm() -> None:
    result = verify_bag_in_drum(
        bag_state(evidence=()),
        "task-load-bag-washer",
        "bag_1",
        "washer_drum",
        context=context(),
        place_completed_at="2026-06-01T11:00:00Z",
        interior_observation=interior(),
    )
    assert result.status is VerificationStatus.INSUFFICIENT_EVIDENCE
    assert result.reason_code is ReasonCode.EVIDENCE_MISSING


def test_the_verifier_refuses_a_non_observation_argument() -> None:
    with pytest.raises(TypeError, match="DrumInteriorObservation"):
        verify_bag_in_drum(
            bag_state(),
            "task-load-bag-washer",
            "bag_1",
            "washer_drum",
            context=context(),
            place_completed_at="2026-06-01T11:00:00Z",
            interior_observation={"contains_bag": True},  # type: ignore[arg-type]
        )
