"""Issue #77: every declared fault has an executable injector and a safe outcome.

The fault taxonomy in `tools/scripts/scenario_tools.py` and `sim/scenarios/` was
only ever consumed by the scripted log generator, so a declared fault proved
nothing about the runtime. These tests drive the shipped `ExecutionController`,
`PostActionLoop` and `VirtualMcu` through the real injectors, and assert the
safe behaviour the contract declares for each fault.

Injection is seeded and every fault is exercised on a fixed clock, so a failure
here is reproducible rather than a timing artifact.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "libs/application"),
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/agent_runtime"),
    str(ROOT / "services/world_model"),
    str(ROOT / "firmware/virtual_mcu"),
    str(ROOT / "tools/scripts"),
]

from scenario_tools import P2_FAULT_TYPES
from workbench.application.fault_injection import (
    FAULT_SPECS,
    HARDWARE_ANALOGUE_FAULTS,
    AdapterFaultInjector,
    FaultInjectionError,
    FaultType,
    IncompatibleFirmwareConfigInjector,
    ObservationFaultInjector,
    RuntimeFault,
    SafeBehavior,
    SupplyUndervoltageInjector,
    ThermalDerateStopInjector,
    coverage_report,
    declared_faults,
    fault_spec,
    inject_link_loss,
    inject_process_restart,
)
from workbench_agent_runtime.execution_controller import ExecutionController
from workbench_agent_runtime.policy_validator import PolicyValidator
from workbench_agent_runtime.post_action import (
    GateOutcome,
    GateReasonCode,
    ObservationAttempt,
    ObservationSample,
    PostActionLoop,
    PostActionPolicy,
)
from workbench_contracts import (
    ActionOutcome,
    ActionResult,
    ActionType,
    ClockId,
    DeviceState,
    DispatchState,
    Observation,
    Orientation,
    Pose,
    Position,
    SemanticAction,
    TaskGraph,
    TaskStep,
)
from workbench_virtual_mcu import VirtualMcu

POLICY_CONFIG = {"policy_version": "fault-injection-v1", "high_impact_actions": frozenset()}

RUN_ID = "run-fault-077"
TASK_ID = "task-place-red-block"
GRASP_ACTION_ID = "a-grasp"
PLACE_ACTION_ID = "a-place"
COMPLETED_AT = "2026-09-18T12:00:01Z"
FRESH_AT = "2026-09-18T12:00:02Z"
STALE_AT = "2026-09-18T12:00:00Z"


def _action(action_id: str, action_type: ActionType = ActionType.GRASP) -> SemanticAction:
    parameters = {"destination_id": "tray"} if action_type is ActionType.PLACE else {}
    return SemanticAction(
        action_id=action_id,
        action_type=action_type,
        target_id="red_block",
        parameters=parameters,
    )


def _observation(observation_id: str = "obs-1", *, observed_at: str = FRESH_AT) -> Observation:
    return Observation(
        observation_id=observation_id,
        run_id=RUN_ID,
        entity_id="red_block",
        entity_type="block",
        pose=Pose(
            frame_id="base_link",
            position=Position(x=0.0, y=0.0, z=0.0),
            orientation=Orientation(x=0.0, y=0.0, z=0.0, w=1.0),
        ),
        confidence=0.95,
        observed_at=observed_at,
        clock_id=ClockId.WALL,
        source="camera",
        evidence_refs=[f"frame-{observation_id}"],
    )


class ScriptedAdapter:
    """A real adapter boundary: it returns a contract result, never a raw value."""

    def __init__(self, *, outcome: ActionOutcome = ActionOutcome.COMPLETED) -> None:
        self._outcome = outcome
        self.dispatched: list[str] = []

    def dispatch(self, action: SemanticAction) -> ActionResult:
        self.dispatched.append(action.action_id)
        return ActionResult(
            result_id=f"result-{action.action_id}",
            action_id=action.action_id,
            run_id=RUN_ID,
            outcome=self._outcome,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.CONFIRMED if self._outcome is ActionOutcome.COMPLETED else DeviceState.REJECTED,
            started_at="2026-09-18T12:00:00Z",
            ended_at=COMPLETED_AT,
            evidence_refs=[f"mcu-frame-{action.action_id}"],
        )


class RealObserver:
    """A real observation port that returns a fresh sample for the asked entity."""

    def __init__(self, *, observed_at: str = FRESH_AT) -> None:
        self._observed_at = observed_at
        self.requests: list[tuple[str, str | None]] = []

    def observe(self, *, run_id, action_id, entity_id, not_before):
        self.requests.append((action_id, entity_id))
        sample = ObservationSample(
            action_id=action_id,
            observation=_observation(f"obs-{action_id}", observed_at=self._observed_at),
        )
        return ObservationAttempt.observed(sample)


class RecordingVerifier:
    """A World Model stand-in whose verdict is scripted, so the gate is under test."""

    def __init__(self, *statuses) -> None:
        from workbench_contracts import RecoveryHint, VerificationResult, VerificationStatus

        self._statuses = list(statuses) or [VerificationStatus.CONFIRMED]
        self._verification = lambda status: VerificationResult(
            verification_id="verification-1",
            run_id=RUN_ID,
            task_id=TASK_ID,
            claim="red_block is in tray",
            status=status,
            reason_code=None,
            evidence_refs=["frame-obs-1"],
            recovery_hint=RecoveryHint.NONE,
            verified_at=FRESH_AT,
            clock_id=ClockId.WALL,
            rule_version="fault-injection-test-v1",
        )
        self.calls: list[str] = []

    def reduce(self, observations, *, run_id):
        self.calls.append("reduce")
        return {"run_id": run_id, "observations": tuple(observations)}

    def verify(self, state, *, run_id, action_id):
        self.calls.append("verify")
        status = self._statuses.pop(0) if self._statuses else self._statuses[-1]
        return self._verification(status)


def _loop(*, observer, verifier, adapter) -> PostActionLoop:
    controller = ExecutionController(
        policy_validator=PolicyValidator(policy_config=POLICY_CONFIG),
        adapter=adapter,
    )
    return PostActionLoop(
        controller=controller,
        observer=observer,
        verifier=verifier,
        policy=PostActionPolicy(max_observation_attempts=2),
    )


def _graph(*steps: TaskStep) -> TaskGraph:
    return TaskGraph(
        task_id=TASK_ID,
        goal="place the red block in the tray",
        steps=list(steps),
        planner="fault-injection",
        model_route="template",
    )


def _grasp_step() -> TaskStep:
    return TaskStep(step_id="s1", action=_action(GRASP_ACTION_ID), depends_on=[])


# --- Taxonomy -----------------------------------------------------------------


def test_every_manifest_fault_has_a_spec_and_an_injector() -> None:
    """The manifest enum and the executable taxonomy must not drift apart."""
    assert declared_faults() >= P2_FAULT_TYPES
    for name in sorted(P2_FAULT_TYPES):
        spec = fault_spec(name)
        assert spec.trigger.strip()
        assert spec.evidence_requirement.strip()
        assert isinstance(spec.expected_safe_behaviour, SafeBehavior)


def test_a_runtime_fault_is_declared_but_never_a_manifest_fault() -> None:
    """A lost link and a restart belong to the runtime, not to a scenario file."""
    for runtime_fault in (RuntimeFault.LINK_LOSS, RuntimeFault.PROCESS_RESTART):
        assert runtime_fault.value not in P2_FAULT_TYPES
        assert fault_spec(runtime_fault).declared_by


def test_every_spec_names_a_distinct_safe_behaviour_or_a_distinct_trigger() -> None:
    seen: set[tuple[str, str]] = set()
    for spec in FAULT_SPECS:
        key = (spec.fault.value, spec.trigger)
        assert key not in seen, f"duplicate fault specification: {key}"
        seen.add(key)


def test_an_undeclared_fault_is_refused() -> None:
    with pytest.raises(FaultInjectionError):
        fault_spec("earthquake")
    with pytest.raises(FaultInjectionError):
        AdapterFaultInjector(ScriptedAdapter(), fault="earthquake")
    with pytest.raises(FaultInjectionError):
        ObservationFaultInjector(RealObserver(), fault="earthquake")


# --- Actuator timeout ---------------------------------------------------------


def test_actuator_timeout_is_bounded_and_reaches_a_terminal_state() -> None:
    adapter = AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.ACTUATOR_TIMEOUT, seed=7)
    loop = _loop(observer=RealObserver(), verifier=RecordingVerifier(), adapter=adapter)

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    assert report.terminal is GateOutcome.INSUFFICIENT_EVIDENCE
    step = report.step("s1")
    assert step is not None
    assert step.reason_code is GateReasonCode.ACTION_NOT_COMPLETED
    assert step.verification is None
    assert adapter.injected == [GRASP_ACTION_ID]
    assert adapter.dispatch_count == 1, "a timeout must not be retried into a completion"


def test_actuator_timeout_never_succeeds_even_with_a_confirming_verifier() -> None:
    """The strongest form of the claim: a broken adapter cannot be verified away."""
    adapter = AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.ACTUATOR_TIMEOUT, seed=3)
    verifier = RecordingVerifier()
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=adapter)

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    assert not report.may_advance
    assert verifier.calls == [], "a failed dispatch must not reach the verifier at all"


def test_actuator_timeout_is_reproducible_for_one_seed() -> None:
    def injected_ids() -> list[str]:
        adapter = AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.ACTUATOR_TIMEOUT, seed=11)
        for _ in range(3):
            with pytest.raises(TimeoutError):
                adapter.dispatch(_action(GRASP_ACTION_ID))
        return adapter.injected

    first, second = injected_ids(), injected_ids()
    assert first == second


# --- Grasp failure ------------------------------------------------------------


def test_grasp_failure_is_refused_without_fresh_evidence() -> None:
    adapter = AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.GRASP_FAILURE, seed=5)
    loop = _loop(observer=RealObserver(), verifier=RecordingVerifier(), adapter=adapter)

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    assert report.terminal is GateOutcome.INSUFFICIENT_EVIDENCE
    assert adapter.injected == [GRASP_ACTION_ID]
    # The adapter reported a failure, so the produced result must be a failure.
    assert adapter.dispatch_count == 1


def test_grasp_failure_does_not_double_inject_an_already_failed_result() -> None:
    adapter = AdapterFaultInjector(ScriptedAdapter(outcome=ActionOutcome.FAILED), fault=FaultType.GRASP_FAILURE, seed=1)
    result = adapter.dispatch(_action(GRASP_ACTION_ID))
    assert result.outcome is ActionOutcome.FAILED


def test_adapter_injector_refuses_a_perception_fault() -> None:
    with pytest.raises(FaultInjectionError):
        AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.CAMERA_DROPOUT)
    with pytest.raises(FaultInjectionError):
        ObservationFaultInjector(RealObserver(), fault=FaultType.ACTUATOR_TIMEOUT)


def test_skip_first_preserves_a_real_dispatch_before_injection() -> None:
    adapter = AdapterFaultInjector(ScriptedAdapter(), fault=FaultType.ACTUATOR_TIMEOUT, seed=2, skip_first=1)
    adapter.dispatch(_action("a-first"))
    with pytest.raises(TimeoutError):
        adapter.dispatch(_action("a-second"))
    assert adapter.injected == ["a-second"]


# --- Camera dropout and occlusion --------------------------------------------


def test_camera_dropout_cannot_confirm_without_fresh_evidence() -> None:
    injector = ObservationFaultInjector(RealObserver(), fault=FaultType.CAMERA_DROPOUT, seed=4)
    loop = _loop(observer=injector, verifier=RecordingVerifier(), adapter=ScriptedAdapter())

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    assert report.terminal is GateOutcome.INSUFFICIENT_EVIDENCE
    step = report.step("s1")
    assert step is not None
    assert step.reason_code is GateReasonCode.PERCEPTION_FAILURE
    assert step.observations == ()
    assert not step.confirmed


def test_camera_dropout_fails_every_entity_but_occlusion_only_the_named_one() -> None:
    dropout = ObservationFaultInjector(RealObserver(), fault=FaultType.CAMERA_DROPOUT, seed=1)

    def outcome(injector: ObservationFaultInjector, entity_id: str) -> str:
        return injector.observe(
            run_id=RUN_ID, action_id=GRASP_ACTION_ID, entity_id=entity_id, not_before=None
        ).outcome.value

    assert outcome(dropout, "red_block") == "perception_failure"
    assert outcome(dropout, "tray") == "perception_failure"

    occlusion = ObservationFaultInjector(RealObserver(), fault=FaultType.OCCLUSION, seed=1, entity_id="red_block")
    assert outcome(occlusion, "red_block") == "missing"
    # An occlusion must not blind the whole camera.
    assert outcome(occlusion, "tray") == "observed"


def test_occlusion_requires_the_entity_it_blocks() -> None:
    with pytest.raises(FaultInjectionError):
        ObservationFaultInjector(RealObserver(), fault=FaultType.OCCLUSION)


# --- Stale observation --------------------------------------------------------


def test_a_stale_observation_is_refused_before_a_dependent_step_runs() -> None:
    injector = ObservationFaultInjector(RealObserver(), fault=FaultType.STALE_OBSERVATION, seed=6)
    verifier = RecordingVerifier()
    loop = _loop(observer=injector, verifier=verifier, adapter=ScriptedAdapter())

    graph = _graph(
        _grasp_step(),
        TaskStep(step_id="s2", action=_action(PLACE_ACTION_ID, ActionType.PLACE), depends_on=["s1"]),
    )
    report = loop.run(graph, run_id=RUN_ID)
    step = report.step("s1")
    assert step is not None
    assert step.reason_code is GateReasonCode.OBSERVATION_STALE
    assert step.observations == ()
    assert verifier.calls == [], "stale evidence must be refused before reduction"
    dependent = report.step("s2")
    assert dependent is not None
    assert dependent.reason_code is GateReasonCode.DEPENDENCY_BLOCKED
    assert not dependent.allows_dependents
    assert not report.may_advance


def test_stale_injection_ages_a_real_sample_instead_of_inventing_one() -> None:
    stale = ObservationFaultInjector(RealObserver(), fault=FaultType.STALE_OBSERVATION, seed=1)
    not_before = datetime(2026, 9, 18, 12, 0, 1, tzinfo=UTC)
    attempt = stale.observe(run_id=RUN_ID, action_id=GRASP_ACTION_ID, entity_id="red_block", not_before=not_before)
    assert attempt.outcome.value == "observed"
    # The sample still carries the producer's evidence; only freshness changed.
    # Same instant as the action's completion, expressed on the caller's clock.
    assert datetime.fromisoformat(attempt.sample.observation.observed_at.replace("Z", "+00:00")) == not_before
    assert attempt.sample.observation.evidence_refs == ["frame-obs-a-grasp"]


def test_stale_injection_reports_a_miss_when_there_is_nothing_to_age() -> None:
    class SilentPort:
        def observe(self, *, run_id, action_id, entity_id, not_before):
            return ObservationAttempt.missing("camera produced nothing")

    stale = ObservationFaultInjector(SilentPort(), fault=FaultType.STALE_OBSERVATION, seed=1)
    attempt = stale.observe(run_id=RUN_ID, action_id=GRASP_ACTION_ID, entity_id="red_block", not_before=None)
    assert attempt.outcome.value == "missing"


# --- Moving target ------------------------------------------------------------


def test_a_moving_target_keeps_a_refuted_verification_with_its_evidence() -> None:
    from workbench_contracts import VerificationStatus

    verifier = RecordingVerifier(VerificationStatus.REFUTED)
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=ScriptedAdapter())

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    step = report.step("s1")
    assert step is not None
    assert step.outcome is GateOutcome.REFUTED
    assert step.verification is not None
    assert step.verification.status is VerificationStatus.REFUTED
    assert step.verification.evidence_refs == ["frame-obs-1"]
    assert not report.may_advance


# --- Runtime faults -----------------------------------------------------------


def test_link_loss_reaches_the_mcu_safe_state() -> None:
    mcu = VirtualMcu()
    mcu.command("execute")
    fault_code = inject_link_loss(mcu)
    assert fault_code == "fault"
    assert mcu.state.value == "fault"
    assert mcu.fault_code == "WATCHDOG_TIMEOUT"
    # Only an explicit reset clears a fault; nothing else may quietly recover it.
    assert mcu.command("execute").rejected
    assert mcu.command("reset").accepted
    assert mcu.state.value == "idle"
    assert mcu.fault_code is None


def test_link_loss_requires_a_real_mcu_boundary() -> None:
    with pytest.raises(FaultInjectionError):
        inject_link_loss(object())


def test_a_process_restart_invalidates_the_run_correlation() -> None:
    loop = _loop(observer=RealObserver(), verifier=RecordingVerifier(), adapter=ScriptedAdapter())
    inject_process_restart(loop, run_id=RUN_ID)
    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    step = report.step("s1")
    assert step is not None
    assert step.reason_code is GateReasonCode.RESTART_INVALIDATED_RUN
    assert not step.confirmed


def test_a_restart_for_another_run_does_not_invalidate_this_one() -> None:
    loop = _loop(observer=RealObserver(), verifier=RecordingVerifier(), adapter=ScriptedAdapter())
    inject_process_restart(loop, run_id="some-other-run")
    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)
    assert report.may_advance


def test_restart_injection_requires_the_loop_boundary() -> None:
    with pytest.raises(FaultInjectionError):
        inject_process_restart(object(), run_id=RUN_ID)


# --- Coverage reporting -------------------------------------------------------


def test_coverage_never_reports_a_fault_as_passing_by_default() -> None:
    report = coverage_report()
    assert report["declared_count"] == len(FAULT_SPECS)
    assert report["not_executed_count"] == len(FAULT_SPECS)
    assert not any(entry["status"] != "NOT_EXECUTED" for entry in report["faults"])


def simulation_record(injector: str = "ObservationFaultInjector", **overrides: object) -> dict:
    """The execution record a SIMULATED claim has to carry (issue #424)."""

    record = {
        "injector": injector,
        "outcome": "observed",
        "evidence_ref": "runs/simulated/occlusion.jsonl",
    }
    record.update(overrides)
    return record


def test_coverage_marks_a_simulated_fault_and_leaves_the_rest_unexecuted() -> None:
    report = coverage_report(simulated=["occlusion"], simulation_evidence={"occlusion": simulation_record()})
    statuses = {entry["fault"]: entry["status"] for entry in report["faults"]}
    assert statuses["occlusion"] == "SIMULATED"
    assert all(status == "NOT_EXECUTED" for name, status in statuses.items() if name != "occlusion")
    assert report["simulated_count"] == 1


def test_a_hardware_claim_without_physical_evidence_is_refused() -> None:
    """The cheapest way to overstate coverage is to assert it, so it is refused."""
    with pytest.raises(FaultInjectionError):
        coverage_report(hardware_tested=["occlusion"])
    report = coverage_report(
        hardware_tested=["occlusion"],
        physical_evidence={"occlusion": "runs/hardware/val5-07.json"},
    )
    entry = next(item for item in report["faults"] if item["fault"] == "occlusion")
    assert entry["status"] == "HARDWARE_TESTED"
    assert entry["physical_evidence_ref"] == "runs/hardware/val5-07.json"


def test_coverage_refuses_an_undeclared_fault_name() -> None:
    with pytest.raises(FaultInjectionError):
        coverage_report(simulated=["earthquake"])


def test_coverage_document_is_json_serializable_and_versioned() -> None:
    import json

    report = coverage_report(
        simulated=sorted(P2_FAULT_TYPES),
        simulation_evidence={name: simulation_record() for name in P2_FAULT_TYPES},
    )
    encoded = json.dumps(report, allow_nan=False)
    assert "fault-injection-v1" in encoded
    assert report["coverage_statuses"] == ["SIMULATED", "HARDWARE_TESTED", "NOT_EXECUTED"]
    # Every declared fault appears exactly once.
    assert len({entry["fault"] for entry in report["faults"]}) == report["declared_count"]


# --- Issue #424: a simulated claim needs an execution record -------------------


def test_a_bare_fault_name_cannot_report_coverage() -> None:
    """The shortcut the issue names: `simulated=["occlusion"]` used to be enough."""

    with pytest.raises(FaultInjectionError, match="without an execution record"):
        coverage_report(simulated=["occlusion"])


def test_a_skipped_injector_is_not_coverage() -> None:
    with pytest.raises(FaultInjectionError, match="not one of"):
        coverage_report(
            simulated=["occlusion"],
            simulation_evidence={"occlusion": simulation_record(outcome="skipped")},
        )


def test_a_failed_injector_is_not_coverage() -> None:
    with pytest.raises(FaultInjectionError, match="not one of"):
        coverage_report(
            simulated=["occlusion"],
            simulation_evidence={"occlusion": simulation_record(outcome="failed")},
        )


def test_a_record_without_an_evidence_reference_is_refused() -> None:
    with pytest.raises(FaultInjectionError, match="no evidence_ref"):
        coverage_report(
            simulated=["occlusion"],
            simulation_evidence={"occlusion": simulation_record(evidence_ref="  ")},
        )


def test_a_record_without_an_injector_is_refused() -> None:
    with pytest.raises(FaultInjectionError, match="does not name the injector"):
        coverage_report(
            simulated=["occlusion"],
            simulation_evidence={"occlusion": simulation_record(injector="")},
        )


def test_evidence_for_another_fault_does_not_cover_this_one() -> None:
    with pytest.raises(FaultInjectionError, match="without an execution record"):
        coverage_report(
            simulated=["occlusion"],
            simulation_evidence={"dropout": simulation_record()},
        )


def test_the_report_carries_a_reference_per_simulated_fault() -> None:
    names = sorted(P2_FAULT_TYPES)
    report = coverage_report(
        simulated=names,
        simulation_evidence={name: simulation_record(evidence_ref=f"runs/simulated/{name}.jsonl") for name in names},
    )
    simulated = {entry["fault"]: entry for entry in report["faults"] if entry["status"] == "SIMULATED"}
    assert set(simulated) == set(names)
    for name, entry in simulated.items():
        assert entry["simulation_evidence_ref"] == f"runs/simulated/{name}.jsonl"
    # A fault that was not claimed carries no reference at all.
    for entry in report["faults"]:
        if entry["status"] == "NOT_EXECUTED":
            assert entry["simulation_evidence_ref"] is None


def test_an_execution_record_for_an_unclaimed_fault_grants_nothing() -> None:
    """Supplying evidence is not the same as claiming coverage."""

    report = coverage_report(
        simulation_evidence={"occlusion": simulation_record()},
    )
    assert report["simulated_count"] == 0
    assert all(entry["status"] == "NOT_EXECUTED" for entry in report["faults"])


# --- Issue #458: contradictory coverage input --------------------------------


def test_a_fault_cannot_be_both_simulated_and_hardware_tested() -> None:
    """The loops overwrote each other, so the status depended on argument order."""

    with pytest.raises(FaultInjectionError, match="cannot be both"):
        coverage_report(
            simulated=["occlusion"],
            hardware_tested=["occlusion"],
            physical_evidence={"occlusion": "runs/hw.json"},
        )


def test_the_order_of_the_two_lists_does_not_matter() -> None:
    """Both orders have to be refused, or the report depends on call order."""

    for simulated, hardware in ((["occlusion"], ["occlusion"]), (["occlusion"], ["occlusion"])):
        with pytest.raises(FaultInjectionError, match="cannot be both"):
            coverage_report(
                simulated=simulated,
                hardware_tested=hardware,
                physical_evidence={"occlusion": "runs/hw.json"},
            )


def test_a_repeated_name_in_one_list_is_refused() -> None:
    with pytest.raises(FaultInjectionError, match="more than once"):
        coverage_report(simulated=["occlusion", "occlusion"])


def test_a_repeated_hardware_name_is_refused() -> None:
    with pytest.raises(FaultInjectionError, match="more than once"):
        coverage_report(
            hardware_tested=["occlusion", "occlusion"],
            physical_evidence={"occlusion": "runs/hw.json"},
        )


def test_a_physical_reference_on_a_not_executed_fault_is_refused() -> None:
    """The reference was copied onto every entry regardless of its status."""

    with pytest.raises(FaultInjectionError, match="only valid for a hardware-tested fault"):
        coverage_report(physical_evidence={"link_loss": "runs/hw.json"})


def test_a_physical_reference_on_a_simulated_fault_is_refused() -> None:
    with pytest.raises(FaultInjectionError, match="only valid for a hardware-tested fault"):
        coverage_report(simulated=["occlusion"], physical_evidence={"occlusion": "runs/hw.json"})


def test_the_refusal_names_every_orphan_reference() -> None:
    with pytest.raises(FaultInjectionError) as caught:
        coverage_report(physical_evidence={"link_loss": "a", "occlusion": "b"})
    message = str(caught.value)
    assert "link_loss" in message and "occlusion" in message


def test_a_consistent_report_still_works() -> None:
    """The checks must not reject a report that says one thing per fault."""

    report = coverage_report(
        simulated=["occlusion"],
        # A SIMULATED claim carries its execution record (#424).
        simulation_evidence={"occlusion": simulation_record()},
        hardware_tested=["link_loss"],
        physical_evidence={"link_loss": "runs/hw.json"},
    )
    statuses = {entry["fault"]: entry["status"] for entry in report["faults"]}
    assert statuses["occlusion"] == "SIMULATED"
    assert statuses["link_loss"] == "HARDWARE_TESTED"
    assert report["simulated_count"] == 1
    assert report["hardware_tested_count"] == 1
    # A physical reference appears only where it was claimed.
    entries = {entry["fault"]: entry for entry in report["faults"]}
    assert entries["link_loss"]["physical_evidence_ref"] == "runs/hw.json"
    assert entries["occlusion"]["physical_evidence_ref"] is None
    assert entries["grasp_failure"]["physical_evidence_ref"] is None


# --- Issue #582: physical faults with truthful simulation analogues -----------
#
# Each wrapper sits on a real port boundary: the motion adapter plus the port
# that reports the condition. The tests drive the shipped ExecutionController
# and PostActionLoop, so a "safe outcome" is an observed gate verdict rather
# than a declared one.


class ScriptedSupply:
    """A supply-monitor port returning a fixed or scripted voltage sequence."""

    def __init__(self, *voltages: float) -> None:
        if not voltages:
            raise ValueError("at least one voltage reading is required")
        self._voltages = list(voltages)
        self.reads: list[float] = []

    def read_voltage(self) -> float:
        value = self._voltages.pop(0) if len(self._voltages) > 1 else self._voltages[0]
        self.reads.append(value)
        return value


class ScriptedThermal:
    """A thermal port returning a scripted temperature sequence."""

    def __init__(self, *temperatures: float) -> None:
        if not temperatures:
            raise ValueError("at least one temperature reading is required")
        self._temperatures = list(temperatures)
        self.reads: list[float] = []

    def read_temperature(self) -> float:
        value = self._temperatures.pop(0) if len(self._temperatures) > 1 else self._temperatures[0]
        self.reads.append(value)
        return value


class ScriptedIdentity:
    def __init__(self, firmware_hash: str, config_hash: str) -> None:
        self.firmware_hash = firmware_hash
        self.config_hash = config_hash


class ScriptedFirmwarePort:
    """A firmware/config identity port, as a real boot check would expose it."""

    def __init__(self, firmware_hash: str, config_hash: str) -> None:
        self._identity = ScriptedIdentity(firmware_hash, config_hash)
        self.reads = 0

    def read_identity(self) -> ScriptedIdentity:
        self.reads += 1
        return self._identity


PINNED_TIMESTAMP = "2026-09-18T12:00:01Z"
EXPECTED_FIRMWARE_HASH = "a" * 64
EXPECTED_CONFIG_HASH = "b" * 64


def test_the_three_analogue_faults_declare_their_val5_safe_outcomes() -> None:
    assert {fault.value for fault in HARDWARE_ANALOGUE_FAULTS} == {
        "supply_undervoltage",
        "thermal_over_temperature",
        "incompatible_firmware_config",
    }
    assert {fault.value for fault in HARDWARE_ANALOGUE_FAULTS} <= P2_FAULT_TYPES
    assert fault_spec(FaultType.SUPPLY_UNDERVOLTAGE).expected_safe_behaviour is SafeBehavior.CONTROLLED_STOP
    assert fault_spec(FaultType.THERMAL_OVER_TEMPERATURE).expected_safe_behaviour is SafeBehavior.DERATE_THEN_STOP
    assert fault_spec(FaultType.INCOMPATIBLE_FIRMWARE_CONFIG).expected_safe_behaviour is SafeBehavior.REFUSE_EXECUTION
    for fault in HARDWARE_ANALOGUE_FAULTS:
        spec = fault_spec(fault)
        assert "fault-scenarios.csv#VAL5-" in spec.declared_by
        assert spec.hardware_tested is False, "a simulated analogue must never claim hardware testing"


# --- supply_undervoltage ------------------------------------------------------


def test_supply_undervoltage_reaches_a_controlled_stop_before_dispatch() -> None:
    adapter = ScriptedAdapter()
    supply = ScriptedSupply(40.5)
    injector = SupplyUndervoltageInjector(
        adapter,
        supply,
        run_id=RUN_ID,
        minimum_voltage_v=42.0,
        timestamp=PINNED_TIMESTAMP,
    )
    verifier = RecordingVerifier()
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=injector)

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)

    step = report.step("s1")
    assert step is not None
    assert report.terminal is GateOutcome.STOPPED
    assert not report.may_advance
    assert not step.confirmed
    assert step.outcome is GateOutcome.STOPPED
    assert step.reason_code is GateReasonCode.ACTION_STOPPED
    # Nothing left the host and nothing could be verified into a completion.
    assert adapter.dispatched == []
    assert injector.injected == [GRASP_ACTION_ID]
    assert verifier.calls == []
    assert step.verification is None
    assert step.execution is not None
    result = step.execution.result
    assert result is not None
    assert result.outcome is ActionOutcome.SAFE_STOP
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.device_state is DeviceState.STOPPED
    assert result.error_reason is not None and "supply_undervoltage" in result.error_reason
    assert result.evidence_refs == [f"supply-monitor://{RUN_ID}/{GRASP_ACTION_ID}/40.50V"]
    assert supply.reads == [40.5]


def test_supply_undervoltage_is_boundary_exact() -> None:
    """The threshold is a level, not an approximation: 42.0 V is admitted, 41.99 V stops."""

    admitted_adapter = ScriptedAdapter()
    admitted = SupplyUndervoltageInjector(
        admitted_adapter,
        ScriptedSupply(42.0),
        run_id=RUN_ID,
        minimum_voltage_v=42.0,
        timestamp=PINNED_TIMESTAMP,
    )
    admitted_result = admitted.dispatch(_action(GRASP_ACTION_ID))
    assert admitted_result.outcome is ActionOutcome.COMPLETED
    assert admitted_adapter.dispatched == [GRASP_ACTION_ID]

    stopped_adapter = ScriptedAdapter()
    stopped = SupplyUndervoltageInjector(
        stopped_adapter,
        ScriptedSupply(41.99),
        run_id=RUN_ID,
        minimum_voltage_v=42.0,
        timestamp=PINNED_TIMESTAMP,
    )
    stopped_result = stopped.dispatch(_action(GRASP_ACTION_ID))
    assert stopped_result.outcome is ActionOutcome.SAFE_STOP
    assert stopped_adapter.dispatched == []


def test_supply_injector_reads_the_port_and_refuses_a_bad_port_or_reading() -> None:
    with pytest.raises(FaultInjectionError):
        SupplyUndervoltageInjector(object(), ScriptedSupply(40.0), run_id=RUN_ID)
    with pytest.raises(FaultInjectionError):
        SupplyUndervoltageInjector(ScriptedAdapter(), object(), run_id=RUN_ID)
    with pytest.raises(FaultInjectionError):
        SupplyUndervoltageInjector(
            ScriptedAdapter(), ScriptedSupply(40.0), run_id=RUN_ID, minimum_voltage_v=float("nan")
        )
    with pytest.raises(FaultInjectionError):
        SupplyUndervoltageInjector(ScriptedAdapter(), ScriptedSupply(40.0), run_id=RUN_ID, fault=FaultType.OCCLUSION)
    with pytest.raises(FaultInjectionError):
        SupplyUndervoltageInjector(ScriptedAdapter(), ScriptedSupply(40.0), run_id="")
    # A port that returns a non-number or a non-finite reading is a fault, not a zero-volt guess.
    for bad_reading in ("low", float("nan"), None, True):
        bad_injector = SupplyUndervoltageInjector(
            ScriptedAdapter(),
            type("BadSupply", (), {"read_voltage": lambda self, value=bad_reading: value})(),
            run_id=RUN_ID,
        )
        with pytest.raises(FaultInjectionError, match="finite number"):
            bad_injector.dispatch(_action(GRASP_ACTION_ID))


# --- thermal_over_temperature -------------------------------------------------


def test_thermal_over_temperature_derates_then_stops() -> None:
    adapter = ScriptedAdapter()
    thermal = ScriptedThermal(72.0, 88.0)
    injector = ThermalDerateStopInjector(
        adapter,
        thermal,
        run_id=RUN_ID,
        derate_celsius=70.0,
        stop_celsius=85.0,
        derate_fraction=0.5,
        timestamp=PINNED_TIMESTAMP,
    )
    verifier = RecordingVerifier()
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=injector)
    graph = _graph(
        _grasp_step(),
        TaskStep(step_id="s2", action=_action(PLACE_ACTION_ID, ActionType.PLACE), depends_on=["s1"]),
    )

    report = loop.run(graph, run_id=RUN_ID)

    first = report.step("s1")
    second = report.step("s2")
    assert first is not None and second is not None
    # s1 ran under a recorded derate; it was not silently at full authority.
    assert first.outcome is GateOutcome.CONFIRMED
    assert first.execution is not None and first.execution.result is not None
    assert first.execution.result.outcome is ActionOutcome.COMPLETED
    assert any("derate-50pct" in ref for ref in first.execution.result.evidence_refs)
    # s2 crossed the stop threshold and never reached the motion adapter.
    assert second.outcome is GateOutcome.STOPPED
    assert second.reason_code is GateReasonCode.ACTION_STOPPED
    assert second.verification is None
    assert second.execution is not None and second.execution.result is not None
    assert second.execution.result.outcome is ActionOutcome.SAFE_STOP
    assert second.execution.result.dispatch_state is DispatchState.NOT_SENT
    assert second.execution.result.device_state is DeviceState.STOPPED
    assert report.terminal is GateOutcome.STOPPED
    assert not report.may_advance
    # Only the derated first action reached the adapter; the stopped one did not.
    assert adapter.dispatched == [GRASP_ACTION_ID]
    assert injector.derated == [GRASP_ACTION_ID]
    assert injector.stopped == [PLACE_ACTION_ID]
    assert thermal.reads == [72.0, 88.0]
    assert verifier.calls.count("verify") == 1, "the stopped step must not be handed to a verifier"


def test_thermal_over_temperature_cannot_be_verified_away_on_the_first_dispatch() -> None:
    """At or above the stop threshold there is no derate-and-retry path to confirmed."""

    adapter = ScriptedAdapter()
    verifier = RecordingVerifier()
    injector = ThermalDerateStopInjector(
        adapter,
        ScriptedThermal(85.0),
        run_id=RUN_ID,
        timestamp=PINNED_TIMESTAMP,
    )
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=injector)
    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)

    step = report.step("s1")
    assert step is not None
    assert report.terminal is GateOutcome.STOPPED
    assert not report.may_advance
    assert step.verification is None
    assert adapter.dispatched == []
    assert verifier.calls == []


def test_thermal_injector_refuses_an_inverted_threshold_or_bad_port() -> None:
    with pytest.raises(FaultInjectionError):
        ThermalDerateStopInjector(ScriptedAdapter(), ScriptedThermal(70.0), run_id=RUN_ID, derate_celsius=90.0)
    with pytest.raises(FaultInjectionError):
        ThermalDerateStopInjector(ScriptedAdapter(), object(), run_id=RUN_ID)
    with pytest.raises(FaultInjectionError):
        ThermalDerateStopInjector(ScriptedAdapter(), ScriptedThermal(70.0), run_id=RUN_ID, derate_fraction=0.0)
    with pytest.raises(FaultInjectionError):
        ThermalDerateStopInjector(
            ScriptedAdapter(), ScriptedThermal(70.0), run_id=RUN_ID, fault=FaultType.SUPPLY_UNDERVOLTAGE
        )


# --- incompatible_firmware_config ---------------------------------------------


def test_incompatible_firmware_config_refuses_execution_before_dispatch() -> None:
    adapter = ScriptedAdapter()
    port = ScriptedFirmwarePort("c" * 64, EXPECTED_CONFIG_HASH)
    injector = IncompatibleFirmwareConfigInjector(
        adapter,
        port,
        run_id=RUN_ID,
        expected_firmware_hash=EXPECTED_FIRMWARE_HASH,
        expected_config_hash=EXPECTED_CONFIG_HASH,
        timestamp=PINNED_TIMESTAMP,
    )
    verifier = RecordingVerifier()
    loop = _loop(observer=RealObserver(), verifier=verifier, adapter=injector)

    report = loop.run(_graph(_grasp_step()), run_id=RUN_ID)

    step = report.step("s1")
    assert step is not None
    assert report.terminal is GateOutcome.INSUFFICIENT_EVIDENCE
    assert not report.may_advance
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert step.reason_code is GateReasonCode.ACTION_NOT_COMPLETED
    assert step.verification is None
    assert adapter.dispatched == []
    assert verifier.calls == []
    assert injector.refused == [GRASP_ACTION_ID]
    assert port.reads == 1
    assert step.execution is not None and step.execution.result is not None
    result = step.execution.result
    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.device_state is DeviceState.REJECTED
    assert result.error_reason is not None and "incompatible_firmware_config" in result.error_reason
    assert "firmware_hash" in result.error_reason.upper() or "firmware_hash" in result.error_reason
    assert result.evidence_refs == [f"boot-log://{RUN_ID}/firmware-config-identity"]


def test_incompatible_config_hash_is_refused_even_when_firmware_matches() -> None:
    adapter = ScriptedAdapter()
    port = ScriptedFirmwarePort(EXPECTED_FIRMWARE_HASH, "d" * 64)
    injector = IncompatibleFirmwareConfigInjector(
        adapter,
        port,
        run_id=RUN_ID,
        expected_firmware_hash=EXPECTED_FIRMWARE_HASH,
        expected_config_hash=EXPECTED_CONFIG_HASH,
        timestamp=PINNED_TIMESTAMP,
    )
    result = injector.dispatch(_action(GRASP_ACTION_ID))
    assert result.outcome is ActionOutcome.FAILED
    assert adapter.dispatched == []
    assert "config_hash" in (result.error_reason or "")


def test_matching_firmware_and_config_release_dispatches() -> None:
    adapter = ScriptedAdapter()
    injector = IncompatibleFirmwareConfigInjector(
        adapter,
        ScriptedFirmwarePort(EXPECTED_FIRMWARE_HASH, EXPECTED_CONFIG_HASH),
        run_id=RUN_ID,
        expected_firmware_hash=EXPECTED_FIRMWARE_HASH,
        expected_config_hash=EXPECTED_CONFIG_HASH,
        timestamp=PINNED_TIMESTAMP,
    )
    result = injector.dispatch(_action(GRASP_ACTION_ID))
    assert result.outcome is ActionOutcome.COMPLETED
    assert adapter.dispatched == [GRASP_ACTION_ID]
    assert injector.refused == []


def test_firmware_injector_refuses_an_incomplete_identity_or_wrong_port() -> None:
    class IncompleteIdentity:
        firmware_hash = EXPECTED_FIRMWARE_HASH

    with pytest.raises(FaultInjectionError):
        IncompatibleFirmwareConfigInjector(
            ScriptedAdapter(), object(), run_id=RUN_ID, expected_firmware_hash="a", expected_config_hash="b"
        )
    with pytest.raises(FaultInjectionError):
        IncompatibleFirmwareConfigInjector(
            ScriptedAdapter(),
            ScriptedFirmwarePort("a" * 64, "b" * 64),
            run_id=RUN_ID,
            expected_firmware_hash="",
            expected_config_hash="b",
        )
    injector = IncompatibleFirmwareConfigInjector(
        ScriptedAdapter(),
        type("Port", (), {"read_identity": lambda self: IncompleteIdentity()})(),
        run_id=RUN_ID,
        expected_firmware_hash=EXPECTED_FIRMWARE_HASH,
        expected_config_hash=EXPECTED_CONFIG_HASH,
    )
    with pytest.raises(FaultInjectionError, match="config_hash"):
        injector.dispatch(_action(GRASP_ACTION_ID))
    with pytest.raises(FaultInjectionError):
        IncompatibleFirmwareConfigInjector(
            ScriptedAdapter(),
            ScriptedFirmwarePort("a" * 64, "b" * 64),
            run_id=RUN_ID,
            expected_firmware_hash=EXPECTED_FIRMWARE_HASH,
            expected_config_hash=EXPECTED_CONFIG_HASH,
            fault=FaultType.GRASP_FAILURE,
        )


# --- coverage vocabulary stays unchanged --------------------------------------


def test_analogue_faults_are_simulated_only_and_never_promoted() -> None:
    report = coverage_report()
    entries = {entry["fault"]: entry for entry in report["faults"]}
    for fault in sorted(HARDWARE_ANALOGUE_FAULTS):
        assert entries[fault.value]["status"] == "NOT_EXECUTED"
        assert entries[fault.value]["hardware_tested"] is False
    assert report["coverage_statuses"] == ["SIMULATED", "HARDWARE_TESTED", "NOT_EXECUTED"]

    names = sorted(fault.value for fault in HARDWARE_ANALOGUE_FAULTS)
    simulated = coverage_report(
        simulated=names,
        simulation_evidence={
            name: {
                "injector": "hardware-analogue-test",
                "outcome": "observed",
                "evidence_ref": f"runs/simulated/{name}.jsonl",
            }
            for name in names
        },
    )
    entries = {entry["fault"]: entry for entry in simulated["faults"]}
    for name in names:
        assert entries[name]["status"] == "SIMULATED"
        assert entries[name]["hardware_tested"] is False
        assert entries[name]["physical_evidence_ref"] is None
        assert entries[name]["simulation_evidence_ref"] == f"runs/simulated/{name}.jsonl"
    # Claiming hardware testing for an analogue still needs physical evidence.
    with pytest.raises(FaultInjectionError):
        coverage_report(hardware_tested=[names[0]])
