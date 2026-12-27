"""Issue #596: pin today's operator-action behaviour against ADR-0013.

The ADR describes what the runtime does when ``ask_confirm`` is reached and no
human answer can arrive. These tests pin that description so it cannot drift
silently, and assert the decision record stays honest about the three distinct
requests (confirmation, cancellation, safety-latch release).

Fakes only: no operator console, LLM, ROS or hardware is involved.
"""

from __future__ import annotations

import json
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
    PostActionLoop,
)
from workbench_agent_runtime.recovery import (
    RECOVERY_POLICY_ILLEGAL_TRANSITION,
    RecoveryAction,
    RecoveryLedger,
    RecoveryPolicy,
    RecoveryPolicyError,
    RecoveryState,
)
from workbench_agent_runtime.robot_use_agent import (
    EnvironmentObservation,
    RobotUseAgent,
    RuaOutcome,
    RuaReasonCode,
)
from workbench_agent_runtime.tool_registry import ToolRegistry
from workbench_contracts import (
    ActionOutcome,
    ActionResult,
    ActionType,
    ClockId,
    DeviceState,
    DispatchState,
    ReasonCode,
    RecoveryHint,
    SemanticAction,
    TaskGraph,
    TaskStep,
    VerificationResult,
    VerificationStatus,
)

ADR = ROOT / "docs/decisions/ADR-0013-operator-actions.md"
SCOPE_NOTE = ROOT / "docs/architecture/operator-console-scope.md"
OPENAPI = ROOT / "services/backend/workbench_backend/api-openapi-v1.json"

GOAL = "Put the red block from the table into the tray."
TARGET = "red_block"
DESTINATION = "tray"
COMPLETED_AT = "2026-12-27T08:00:01Z"


def _result(action: SemanticAction, *, outcome: ActionOutcome = ActionOutcome.COMPLETED) -> ActionResult:
    return ActionResult(
        result_id=f"result-{action.action_id}",
        action_id=action.action_id,
        run_id="run-adr-596",
        outcome=outcome,
        dispatch_state=DispatchState.SENT,
        device_state=DeviceState.CONFIRMED if outcome is ActionOutcome.COMPLETED else DeviceState.REJECTED,
        started_at="2026-12-27T08:00:00Z",
        ended_at=COMPLETED_AT,
        evidence_refs=[f"evidence-{action.action_id}"],
    )


class TabletopWorld:
    """Deterministic fake executor and observer for the RUA confirmation path."""

    def __init__(self) -> None:
        self.location = "table"
        self.actions: list[SemanticAction] = []

    def observe(self, target_id: str) -> EnvironmentObservation:
        return EnvironmentObservation(TARGET, self.location, 0.99)

    def dispatch(self, action: SemanticAction) -> ActionResult:
        self.actions.append(action)
        if action.action_type is ActionType.GRASP and self.location == "table":
            self.location = "gripper"
        elif (
            action.action_type is ActionType.PLACE
            and self.location == "gripper"
            and action.parameters.get("destination_id") == DESTINATION
        ):
            self.location = DESTINATION
        return _result(action)


class TabletopProvider:
    name = "scripted"
    model = "adr-596-test-v1"

    def propose_tool(self, context: dict) -> dict:
        observation = context["observation"]
        if observation["location"] == "table":
            return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
        if observation["location"] == "gripper":
            return {"action_type": "place", "target_id": TARGET, "parameters": {"destination_id": DESTINATION}}
        return {"action_type": "observe", "target_id": TARGET, "parameters": {"attributes": ["presence"]}}


def _rua(world: TabletopWorld, *, confirm=None) -> RobotUseAgent:
    return RobotUseAgent(
        provider=TabletopProvider(),
        observer=world,
        adapter=world,
        registry=ToolRegistry(),
        policy_validator=PolicyValidator(
            ToolRegistry(),
            policy_config={"policy_version": "adr-596-v1", "high_impact_actions": frozenset({ActionType.PLACE})},
        ),
        confirm=confirm,
    )


def test_unanswered_policy_confirmation_denies_and_dispatches_no_place() -> None:
    cases = {
        "absent": None,
        "false": lambda action: False,
        "one": lambda action: 1,
        "string": lambda action: "yes",
    }

    def raising(action: SemanticAction) -> bool:
        raise RuntimeError("operator console offline")

    cases["raises"] = raising

    for label, confirm in cases.items():
        world = TabletopWorld()
        report = _rua(world, confirm=confirm).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        assert report.outcome is RuaOutcome.CONFIRMATION_REQUIRED, label
        assert report.reason_code is RuaReasonCode.CONFIRMATION_REQUIRED, label
        assert report.completed is False, label
        # Grasp was dispatched; place was denied before dispatch.
        assert [action.action_type for action in world.actions] == [ActionType.GRASP], label
    # A raise is reported as a broken port, not silently treated as a refusal.
    world = TabletopWorld()
    broken = _rua(world, confirm=raising).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
    assert "confirmation port failed: RuntimeError" in broken.detail
    # Only an explicit boolean True permits the exact high-impact action.
    allowed_world = TabletopWorld()
    allowed = _rua(allowed_world, confirm=lambda action: True).run(
        goal=GOAL, target_id=TARGET, destination_id=DESTINATION
    )
    assert allowed.outcome is RuaOutcome.VERIFIED_COMPLETE
    assert [action.action_type for action in allowed_world.actions] == [ActionType.GRASP, ActionType.PLACE]


class AskConfirmAdapter:
    def __init__(self) -> None:
        self.actions: list[SemanticAction] = []

    def dispatch(self, action: SemanticAction) -> ActionResult:
        self.actions.append(action)
        return _result(action)


class UnusedObserver:
    def observe(self, *, run_id, action_id, entity_id, not_before):
        raise AssertionError("ask_confirm is perception-free; the observer must not be called")


class UnusedVerifier:
    def reduce(self, observations, *, run_id):
        raise AssertionError("ask_confirm is not state-changing; reduce must not be called")

    def verify(self, state, *, run_id, action_id):
        raise AssertionError("ask_confirm is not state-changing; verify must not be called")


def test_semantic_ask_confirm_is_dispatched_and_advances_without_a_human_answer() -> None:
    """Today's open gap: the action is accepted and dispatched, no answer is read,
    and the gate marks it NOT_APPLICABLE rather than blocking on a human."""
    action = SemanticAction(
        action_id="ask-confirm-1",
        action_type=ActionType.ASK_CONFIRM,
        parameters={"question": "Place the red block in the tray?", "timeout_s": 120},
    )
    assert ToolRegistry().validate(action).is_valid
    adapter = AskConfirmAdapter()
    loop = PostActionLoop(
        controller=ExecutionController(
            policy_validator=PolicyValidator(
                policy_config={"policy_version": "adr-596-v1", "high_impact_actions": frozenset()}
            ),
            adapter=adapter,
        ),
        observer=UnusedObserver(),
        verifier=UnusedVerifier(),
    )
    graph = TaskGraph(
        task_id="task-adr-596",
        goal="ask before placing",
        steps=[TaskStep(step_id="s1", action=action, depends_on=[])],
        planner="test",
        model_route="template",
    )

    report = loop.run(graph, run_id="run-adr-596")

    assert [item.action_id for item in adapter.actions] == ["ask-confirm-1"]
    step = report.steps[0]
    assert step.outcome is GateOutcome.NOT_APPLICABLE
    assert step.reason_code is GateReasonCode.NOT_A_STATE_CHANGING_ACTION
    assert step.attempts == 0
    assert step.verification is None
    # No answer field exists and no human answer was awaited; the run advances.
    assert report.may_advance is True
    assert "answer" not in action.parameters


def _recovery_verification(hint: RecoveryHint) -> VerificationResult:
    return VerificationResult(
        verification_id="verify-adr-596",
        run_id="run-adr-596",
        task_id="task-adr-596",
        claim="red block in tray",
        status=VerificationStatus.REFUTED,
        reason_code=ReasonCode.EVIDENCE_MISSING,
        evidence_refs=["frame-1"],
        recovery_hint=hint,
        verified_at="2026-12-27T08:00:02Z",
        clock_id=ClockId.WALL,
        rule_version="adr-596-v1",
    )


def test_recovery_ask_confirm_awaits_confirmation_with_no_answer_input() -> None:
    policy = RecoveryPolicy.parse(
        {"allowed": ["re_observe", "retry_action", "ask_confirm", "abort"], "max_attempts": 3}
    )
    ledger = RecoveryLedger(policy=policy, recovery_id="recovery-adr-596", task_id="task-adr-596")

    decision = ledger.record_verification(_recovery_verification(RecoveryHint.ASK_CONFIRM))

    assert decision is not None
    assert decision.action is RecoveryAction.ASK_CONFIRM
    assert decision.state is RecoveryState.AWAITING_CONFIRMATION
    assert decision.terminal is False
    assert ledger.state is RecoveryState.AWAITING_CONFIRMATION
    # No public method accepts a human answer; awaiting confirmation is the end of
    # what the ledger can do until another observation/decision arrives.
    public_members = {name for name in dir(ledger) if not name.startswith("_")}
    assert not any("answer" in name or "confirm" in name for name in public_members)
    with pytest.raises(RecoveryPolicyError) as caught:
        ledger.record_verification(_recovery_verification(RecoveryHint.ASK_CONFIRM))
    assert caught.value.code == RECOVERY_POLICY_ILLEGAL_TRANSITION


def test_the_read_only_api_exposes_no_operator_write_method() -> None:
    spec = json.loads(OPENAPI.read_text(encoding="utf-8"))
    methods = {
        method.upper()
        for path in spec.get("paths", {}).values()
        for method in path
        if method.lower() in {"get", "post", "put", "patch", "delete"}
    }
    assert methods == {"GET"}


def test_adr_records_the_three_actions_separately_and_states_what_it_does_not_add() -> None:
    text = ADR.read_text(encoding="utf-8").casefold()
    assert "status: **proposed**" in text
    assert "no operator action surface is in this release" in text
    for phrase in ("ask_confirm", "cancel a running task", "release a safety latch"):
        assert phrase in text, phrase
    assert "separate" in text
    assert "control boundary separate from `/api/v1` reads" in text
    assert "identity per action" in text
    assert "existing event vocabulary" in text
    assert "fail-closed when the console is unreachable" in text
    assert "no endpoint, no json schema change" in text
    assert "no ui" in text
    assert "tests/unit/test_operator_actions_adr.py" in text
    # The three recorded runtime behaviours are named with their stable codes.
    assert "confirmation_required" in text
    assert "not_a_state_changing_action" in text
    assert "awaiting_confirmation" in text
    assert "never a console/software action" in text
    assert "does not exist" not in text or "operator console exists" in text
    # The scope note points at this decision record rather than duplicating it.
    scope = SCOPE_NOTE.read_text(encoding="utf-8")
    assert "ADR-0013-operator-actions.md" in scope
