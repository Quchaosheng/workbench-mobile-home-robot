"""Issue #549: bounded enumerated viewpoint changes after insufficient evidence.

Fakes only: no neck controller, detection adapter, ROS or hardware exists in this
repository yet. These tests prove the retry policy, its bounds and its evidence
record against an injected motion port, not physical motion or camera evidence.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/agent_runtime"),
]

from workbench_agent_runtime.execution_controller import ExecutionController
from workbench_agent_runtime.policy_validator import PolicyValidator
from workbench_agent_runtime.post_action import (
    GateOutcome,
    GateReasonCode,
    ObservationAttempt,
    ObservationSample,
    PostActionError,
    PostActionLoop,
    PostActionPolicy,
)
from workbench_agent_runtime.viewpoint_retry import (
    BASE_CHANGES,
    CANDIDATES_BY_REASON,
    ENUMERATED_VIEWPOINT_CHANGES,
    MAX_VIEWPOINT_CHANGES_PER_RUN,
    MAX_VIEWPOINT_CHANGES_PER_STEP,
    NECK_CHANGES,
    PoseDelta,
    ViewpointAttemptRecord,
    ViewpointChange,
    ViewpointError,
    ViewpointMoveResult,
    ViewpointPose,
    candidates_for_reason,
    is_recoverable_reason,
    reason_text,
    select_viewpoint_change,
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
    ReasonCode,
    RecoveryHint,
    SemanticAction,
    TaskGraph,
    TaskStep,
    VerificationResult,
    VerificationStatus,
)

POLICY_CONFIG = {"policy_version": "viewpoint-retry-test-v1", "high_impact_actions": frozenset()}
COMPLETED_AT = "2026-09-17T12:00:01Z"
FRESH_AT = "2026-09-17T12:00:02Z"

MOVE_DELTAS: dict[ViewpointChange, ViewpointPose] = {
    ViewpointChange.NECK_PAN_LEFT: ViewpointPose(neck_pan_deg=-15.0),
    ViewpointChange.NECK_PAN_RIGHT: ViewpointPose(neck_pan_deg=15.0),
    ViewpointChange.NECK_TILT_UP: ViewpointPose(neck_tilt_deg=10.0),
    ViewpointChange.NECK_TILT_DOWN: ViewpointPose(neck_tilt_deg=-10.0),
    ViewpointChange.BASE_ADVANCE_SMALL: ViewpointPose(base_x_m=0.05),
    ViewpointChange.BASE_RETREAT_SMALL: ViewpointPose(base_x_m=-0.05),
}


def _apply(pose: ViewpointPose, delta: ViewpointPose) -> ViewpointPose:
    return ViewpointPose(
        neck_pan_deg=pose.neck_pan_deg + delta.neck_pan_deg,
        neck_tilt_deg=pose.neck_tilt_deg + delta.neck_tilt_deg,
        base_x_m=pose.base_x_m + delta.base_x_m,
    )


def _observation(observation_id: str) -> Observation:
    return Observation(
        observation_id=observation_id,
        run_id="run-1",
        entity_id="red_block",
        entity_type="block",
        pose=Pose(
            frame_id="base_link",
            position=Position(x=0.1, y=0.2, z=0.3),
            orientation=Orientation(x=0.0, y=0.0, z=0.0, w=1.0),
        ),
        confidence=0.95,
        observed_at=FRESH_AT,
        clock_id=ClockId.WALL,
        source="camera",
        evidence_refs=[f"frame-{observation_id}"],
    )


def _verification(
    status: VerificationStatus,
    reason_code: ReasonCode | None = None,
) -> VerificationResult:
    if status is VerificationStatus.CONFIRMED:
        reason_code = ReasonCode.GOAL_SATISFIED
    return VerificationResult(
        verification_id="verification-a-grasp",
        run_id="run-1",
        task_id="task-1",
        claim="a-grasp changed the world",
        status=status,
        reason_code=reason_code,
        completeness=1.0 if status is VerificationStatus.CONFIRMED else None,
        evidence_refs=["frame-1"],
        recovery_hint=RecoveryHint.NONE if status is VerificationStatus.CONFIRMED else RecoveryHint.RE_OBSERVE,
        verified_at=FRESH_AT,
        clock_id=ClockId.WALL,
        rule_version="viewpoint-test-v1",
    )


class ScriptedAdapter:
    def dispatch(self, semantic_action: SemanticAction) -> ActionResult:
        return ActionResult(
            result_id=f"result-{semantic_action.action_id}",
            action_id=semantic_action.action_id,
            run_id="run-1",
            outcome=ActionOutcome.COMPLETED,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.CONFIRMED,
            started_at="2026-09-17T12:00:00Z",
            ended_at=COMPLETED_AT,
        )


class ScriptedObserver:
    def __init__(self, *observation_ids: str) -> None:
        self._ids = list(observation_ids)
        self.requests: list[str] = []

    def observe(self, *, run_id, action_id, entity_id, not_before):
        self.requests.append(action_id)
        if not self._ids:
            return ObservationAttempt.missing("observer script exhausted")
        return ObservationAttempt.observed(ObservationSample(action_id, _observation(self._ids.pop(0))))


class ScriptedVerifier:
    def __init__(self, *results: VerificationResult) -> None:
        self._results = list(results)
        self.calls: list[str] = []

    def reduce(self, observations, *, run_id):
        self.calls.append("reduce")
        return {"count": len(tuple(observations))}

    def verify(self, state, *, run_id, action_id):
        self.calls.append("verify")
        if not self._results:
            return _verification(VerificationStatus.INSUFFICIENT_EVIDENCE)
        return self._results.pop(0)


class FakeViewpointController:
    """Deterministic motion-port fake: applies a fixed delta and reports measured pose."""

    def __init__(
        self,
        *,
        initial: ViewpointPose | None = None,
        permitted: frozenset[ViewpointChange] | None = None,
        holding: bool = False,
        refuse: set[ViewpointChange] | None = None,
        raises: bool = False,
    ) -> None:
        self.pose = initial or ViewpointPose()
        self.permitted = permitted if permitted is not None else frozenset(ViewpointChange)
        self.holding = holding
        self.refuse = refuse or set()
        self.raises = raises
        self.move_calls: list[ViewpointChange] = []

    def current_pose(self) -> ViewpointPose:
        return self.pose

    def permitted_changes(self) -> frozenset[ViewpointChange]:
        allowed = set(self.permitted)
        if self.holding:
            allowed -= BASE_CHANGES
        return frozenset(allowed)

    def move(self, change: ViewpointChange) -> ViewpointMoveResult:
        self.move_calls.append(change)
        if self.raises:
            raise RuntimeError("neck controller offline")
        if change in self.refuse:
            return ViewpointMoveResult.refused("base interlock held")
        self.pose = _apply(self.pose, MOVE_DELTAS[change])
        return ViewpointMoveResult.moved_to(self.pose, f"moved {change.value}")


def _graph(action_id: str = "a-grasp") -> TaskGraph:
    return TaskGraph(
        task_id="task-1",
        goal="grasp the red block",
        steps=[
            TaskStep(
                step_id="s1",
                action=SemanticAction(action_id=action_id, action_type=ActionType.GRASP, target_id="red_block"),
                depends_on=[],
            )
        ],
        planner="test",
        model_route="template",
    )


def make_loop(
    *,
    observer: ScriptedObserver,
    verifier: ScriptedVerifier,
    controller: FakeViewpointController | None = None,
    policy: PostActionPolicy | None = None,
) -> PostActionLoop:
    return PostActionLoop(
        controller=ExecutionController(
            policy_validator=PolicyValidator(policy_config=POLICY_CONFIG),
            adapter=ScriptedAdapter(),
        ),
        observer=observer,
        verifier=verifier,
        policy=policy,
        viewpoint_controller=controller,
    )


# --------------------------------------------------------------------------- #
# Enumeration, reason mapping and bounds
# --------------------------------------------------------------------------- #


def test_the_set_is_enumerated_and_small() -> None:
    assert set(ENUMERATED_VIEWPOINT_CHANGES) == set(ViewpointChange)
    assert len(ENUMERATED_VIEWPOINT_CHANGES) == 6
    assert NECK_CHANGES | BASE_CHANGES == set(ViewpointChange)
    assert not NECK_CHANGES & BASE_CHANGES
    for changes in CANDIDATES_BY_REASON.values():
        assert changes
        assert set(changes) <= set(ViewpointChange)


def test_reason_mapping_covers_the_recoverable_verifier_reasons_and_none_else() -> None:
    for reason in (
        "target_not_observed",
        "confidence_below_threshold",
        "conflicting_observations",
        "evidence_conflicting",
        "insufficient_evidence",
    ):
        assert is_recoverable_reason(reason)
        assert candidates_for_reason(reason)
    # Moving the camera cannot make a stale or missing sample arrive, and a
    # refuted claim is not re-observed at all.
    for reason in ("stale_observation", "evidence_missing", "goal_not_satisfied", "free_form_pose"):
        assert not is_recoverable_reason(reason)
        assert candidates_for_reason(reason) == ()
    assert reason_text(ReasonCode.TARGET_NOT_OBSERVED) == "target_not_observed"
    with pytest.raises(ViewpointError):
        reason_text(" ")


def test_a_free_form_pose_or_unpermitted_change_cannot_be_selected() -> None:
    # The input is a reason, never a pose: an arbitrary string maps to nothing.
    assert select_viewpoint_change('{"neck_pan_deg": 90}', permitted=frozenset(ViewpointChange)) is None
    with pytest.raises(ViewpointError):
        select_viewpoint_change(
            "target_not_observed",
            permitted=frozenset({"neck_pan_deg_90"}),  # type: ignore[arg-type]
        )
    permitted = frozenset({ViewpointChange.NECK_PAN_RIGHT})
    assert select_viewpoint_change("target_not_observed", permitted=permitted) is ViewpointChange.NECK_PAN_RIGHT
    assert (
        select_viewpoint_change(
            "target_not_observed",
            permitted=permitted,
            tried=frozenset({ViewpointChange.NECK_PAN_RIGHT}),
        )
        is None
    )


def test_pose_and_move_result_values_are_validated() -> None:
    with pytest.raises(ViewpointError):
        ViewpointPose(neck_pan_deg=math.nan)
    with pytest.raises(ViewpointError):
        ViewpointPose(base_x_m=True)  # type: ignore[arg-type]
    assert ViewpointPose(neck_pan_deg=10).delta_from(ViewpointPose(neck_pan_deg=4)).as_dict() == {
        "neck_pan_deg": 6.0,
        "neck_tilt_deg": 0.0,
        "base_x_m": 0.0,
    }
    with pytest.raises(ViewpointError):
        ViewpointMoveResult(moved=True)
    with pytest.raises(ViewpointError):
        ViewpointMoveResult(moved=False, after_pose=ViewpointPose())
    with pytest.raises(ViewpointError):
        ViewpointAttemptRecord(
            version="v",
            attempt_index=1,
            reason_code="target_not_observed",
            change=ViewpointChange.NECK_PAN_LEFT,
            before_pose=ViewpointPose(),
            after_pose=None,
            measured_delta=None,
            before_observation_id=None,
            after_observation_id=None,
            moved=True,
        )


def test_policy_bounds_are_bounded() -> None:
    policy = PostActionPolicy()
    assert policy.max_viewpoint_changes_per_step == 1
    assert policy.max_viewpoint_changes_per_run == 2
    assert PostActionPolicy(max_viewpoint_changes_per_step=0).max_viewpoint_changes_per_step == 0
    for bad in (-1, MAX_VIEWPOINT_CHANGES_PER_STEP + 1, True, 1.5, "1"):
        with pytest.raises(PostActionError):
            PostActionPolicy(max_viewpoint_changes_per_step=bad)  # type: ignore[arg-type]
    for bad in (-1, MAX_VIEWPOINT_CHANGES_PER_RUN + 1, True, 1.5, "1"):
        with pytest.raises(PostActionError):
            PostActionPolicy(max_viewpoint_changes_per_run=bad)  # type: ignore[arg-type]


def test_an_invalid_viewpoint_controller_is_rejected() -> None:
    with pytest.raises(PostActionError):
        PostActionLoop(
            controller=ExecutionController(
                policy_validator=PolicyValidator(policy_config=POLICY_CONFIG),
                adapter=ScriptedAdapter(),
            ),
            observer=ScriptedObserver(),
            verifier=ScriptedVerifier(),
            viewpoint_controller=object(),  # type: ignore[arg-type]
        )


# --------------------------------------------------------------------------- #
# Retry behaviour
# --------------------------------------------------------------------------- #


def test_changed_viewpoint_confirms_on_the_second_attempt_and_records_the_delta() -> None:
    observer = ScriptedObserver("obs-far", "obs-near")
    verifier = ScriptedVerifier(
        _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED),
        _verification(VerificationStatus.CONFIRMED),
    )
    controller = FakeViewpointController(initial=ViewpointPose(neck_pan_deg=5.0))
    report = make_loop(observer=observer, verifier=verifier, controller=controller).run(_graph(), run_id="run-1")

    assert report.may_advance is True
    step = report.steps[0]
    assert step.outcome is GateOutcome.CONFIRMED
    assert step.reason_code is GateReasonCode.POST_ACTION_CONFIRMED
    assert step.attempts == 2
    assert [item.observation_id for item in step.observations] == ["obs-far", "obs-near"]
    assert controller.move_calls == [ViewpointChange.NECK_PAN_LEFT]
    assert len(step.viewpoint_changes) == 1
    record = step.viewpoint_changes[0]
    assert record.change is ViewpointChange.NECK_PAN_LEFT
    assert record.reason_code == "target_not_observed"
    assert record.attempt_index == 1
    assert record.before_pose == ViewpointPose(neck_pan_deg=5.0)
    assert record.after_pose == ViewpointPose(neck_pan_deg=-10.0)
    assert record.measured_delta == PoseDelta(neck_pan_deg=-15.0, neck_tilt_deg=0.0, base_x_m=0.0)
    assert record.before_observation_id == "obs-far"
    assert record.after_observation_id == "obs-near"
    assert record.moved is True
    assert step.viewpoint_changes_attempted == 1


def test_a_moved_viewpoint_that_still_yields_no_evidence_keeps_the_same_outcome_and_both_attempts() -> None:
    observer = ScriptedObserver("obs-1", "obs-2")
    verifier = ScriptedVerifier(
        _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED),
        _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED),
    )
    controller = FakeViewpointController()
    report = make_loop(
        observer=observer,
        verifier=verifier,
        controller=controller,
        policy=PostActionPolicy(max_observation_attempts=2),
    ).run(_graph(), run_id="run-1")

    step = report.steps[0]
    assert report.may_advance is False
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert step.reason_code is GateReasonCode.VERIFICATION_INSUFFICIENT
    assert step.details == ("verification returned target_not_observed",)
    assert step.attempts == 2
    assert len(step.observations) == 2
    assert len(step.viewpoint_changes) == 1
    assert step.viewpoint_changes[0].after_observation_id == "obs-2"
    assert controller.move_calls == [ViewpointChange.NECK_PAN_LEFT]


def test_per_step_bound_exhaustion_returns_observation_budget_exhausted() -> None:
    observer = ScriptedObserver("obs-1", "obs-2", "obs-3")
    verifier = ScriptedVerifier(
        *[_verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED) for _ in range(3)]
    )
    controller = FakeViewpointController()
    report = make_loop(
        observer=observer,
        verifier=verifier,
        controller=controller,
        policy=PostActionPolicy(
            max_observation_attempts=5,
            max_viewpoint_changes_per_step=1,
            max_viewpoint_changes_per_run=4,
        ),
    ).run(_graph(), run_id="run-1")

    step = report.steps[0]
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert step.reason_code is GateReasonCode.VERIFICATION_INSUFFICIENT
    # The retry stopped when the viewpoint change budget ran out instead of
    # repeating the same view for the remaining attempts.
    assert step.attempts == 2
    assert len(step.viewpoint_changes) == 1
    assert step.details == ("observation budget exhausted",)
    assert len(observer.requests) == 2


def test_per_run_bound_is_separate_and_resets_for_the_next_run() -> None:
    observer = ScriptedObserver("obs-1", "obs-2", "obs-3", "obs-4", "obs-5")
    verifier = ScriptedVerifier(
        *[_verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED) for _ in range(5)]
    )
    controller = FakeViewpointController()
    loop = make_loop(
        observer=observer,
        verifier=verifier,
        controller=controller,
        policy=PostActionPolicy(
            max_observation_attempts=4,
            max_viewpoint_changes_per_step=3,
            max_viewpoint_changes_per_run=1,
        ),
    )
    first = loop.run(_graph("a-grasp-1"), run_id="run-1")
    second = loop.run(_graph("a-grasp-2"), run_id="run-1")

    for report in (first, second):
        step = report.steps[0]
        assert step.attempts == 2
        assert step.details == ("observation budget exhausted",)
        assert len(step.viewpoint_changes) == 1
    # One move per run: the second run's per-run budget started fresh.
    assert controller.move_calls == [ViewpointChange.NECK_PAN_LEFT, ViewpointChange.NECK_PAN_LEFT]


def test_no_recoverable_gap_does_not_attempt_a_move() -> None:
    observer = ScriptedObserver("obs-1", "obs-2")
    verifier = ScriptedVerifier(
        _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.STALE_OBSERVATION),
        _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.STALE_OBSERVATION),
    )
    controller = FakeViewpointController()
    report = make_loop(
        observer=observer,
        verifier=verifier,
        controller=controller,
        policy=PostActionPolicy(max_observation_attempts=2),
    ).run(_graph(), run_id="run-1")

    step = report.steps[0]
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert step.reason_code is GateReasonCode.VERIFICATION_INSUFFICIENT
    assert step.details == ("verification returned stale_observation",)
    assert controller.move_calls == []
    assert step.viewpoint_changes == ()
    assert step.attempts == 2


def test_base_move_is_not_selected_while_a_grasp_is_held() -> None:
    def run(*, holding: bool) -> tuple[ViewpointChange, ...]:
        observer = ScriptedObserver("obs-1", "obs-2")
        verifier = ScriptedVerifier(
            _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.CONFIDENCE_BELOW_THRESHOLD),
            _verification(VerificationStatus.CONFIRMED),
        )
        controller = FakeViewpointController(holding=holding)
        report = make_loop(observer=observer, verifier=verifier, controller=controller).run(_graph(), run_id="run-1")
        assert report.may_advance is True
        return tuple(controller.move_calls)

    # With a grasp held Motion permits neck changes only; the base candidate is vetoed.
    assert run(holding=True) == (ViewpointChange.NECK_TILT_DOWN,)
    # Released: the nearer base change is the preferred candidate for low confidence.
    assert run(holding=False) == (ViewpointChange.BASE_ADVANCE_SMALL,)


def test_no_permitted_enumerated_change_stops_without_commanding_the_robot() -> None:
    observer = ScriptedObserver("obs-1", "obs-2")
    verifier = ScriptedVerifier(_verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED))
    controller = FakeViewpointController(permitted=frozenset({ViewpointChange.NECK_TILT_UP}))
    report = make_loop(
        observer=observer,
        verifier=verifier,
        controller=controller,
        policy=PostActionPolicy(max_observation_attempts=4),
    ).run(_graph(), run_id="run-1")

    step = report.steps[0]
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert step.details == ("observation budget exhausted",)
    assert controller.move_calls == []
    assert step.viewpoint_changes == ()
    assert step.attempts == 1


def test_a_refused_or_failing_move_is_recorded_as_not_moved_and_stops() -> None:
    for controller, expected_detail in (
        (FakeViewpointController(refuse={ViewpointChange.NECK_PAN_LEFT}), "base interlock held"),
        (FakeViewpointController(raises=True), "viewpoint move raised RuntimeError"),
    ):
        observer = ScriptedObserver("obs-1", "obs-2")
        verifier = ScriptedVerifier(
            _verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED)
        )
        report = make_loop(observer=observer, verifier=verifier, controller=controller).run(_graph(), run_id="run-1")

        step = report.steps[0]
        assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
        assert step.reason_code is GateReasonCode.VERIFICATION_INSUFFICIENT
        assert step.details == (expected_detail,)
        assert step.attempts == 1
        assert len(step.viewpoint_changes) == 1
        record = step.viewpoint_changes[0]
        assert record.moved is False
        assert record.after_pose is None
        assert record.measured_delta is None
        assert record.after_observation_id is None
        assert record.detail == expected_detail


def test_an_invalid_permission_result_fails_closed_without_moving() -> None:
    class BadPermissions(FakeViewpointController):
        def permitted_changes(self):
            return ["neck_pan_left"]  # type: ignore[return-value]

    controller = BadPermissions()
    observer = ScriptedObserver("obs-1")
    verifier = ScriptedVerifier(_verification(VerificationStatus.INSUFFICIENT_EVIDENCE, ReasonCode.TARGET_NOT_OBSERVED))
    report = make_loop(observer=observer, verifier=verifier, controller=controller).run(_graph(), run_id="run-1")

    step = report.steps[0]
    assert step.outcome is GateOutcome.INSUFFICIENT_EVIDENCE
    assert "instead of a frozenset of changes" in step.details[0]
    assert controller.move_calls == []
