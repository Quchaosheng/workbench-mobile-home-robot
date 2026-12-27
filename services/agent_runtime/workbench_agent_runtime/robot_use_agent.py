"""Minimal Robot-Use Agent loop over the existing typed-tool runtime.

The model only *proposes* one tool call per decision from the current
observation and bounded history.  Its output is untrusted: this module parses
it into a ``SemanticAction`` with a trusted action id, then gates it through
``ToolRegistry``, ``PolicyValidator`` and ``ExecutionController`` before any
dispatch.  Completion is never taken from the model: every iteration re-observes
independently and only ``verify_at_destination`` may return ``confirmed``.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import ValidationError
from workbench_contracts import (
    ActionType,
    SemanticAction,
    TaskGraph,
    TaskStep,
    VerificationStatus,
)

from .execution_controller import (
    ActionAdapter,
    ExecutionController,
    ExecutionReasonCode,
    ExecutionState,
)
from .policy_validator import PolicyOutcome, PolicyReport, PolicyValidator
from .tool_registry import ToolRegistry

if TYPE_CHECKING:
    from .local_model import ToolProposalProvider

RUA_LOOP_VERSION = "robot-use-agent-v1"
DEFAULT_ALLOWED_TOOLS: frozenset[ActionType] = frozenset({ActionType.OBSERVE, ActionType.GRASP, ActionType.PLACE})
MAX_DECISIONS = 8
MAX_TOOL_CALLS = 6
MIN_CONFIDENCE = 0.8

_PROPOSAL_KEYS = frozenset({"action_type", "target_id", "parameters"})
_CLAIM_KEYS = frozenset(
    {
        "done",
        "completed",
        "complete",
        "success",
        "successful",
        "succeeded",
        "verified",
        "verification",
        "status",
        "outcome",
        "result",
        "claim",
        "summary",
        "final",
        "final_answer",
        "task_complete",
    }
)
# The model may fill only these parameters.  The remaining PLACE metadata
# (policy_version, manifest/id guards, routing fields, destination counts) is
# owned by trusted planners and must not be forged by a proposal.
_MODEL_PARAMETERS: Mapping[ActionType, frozenset[str]] = {
    ActionType.OBSERVE: frozenset({"required_confidence", "attributes"}),
    ActionType.GRASP: frozenset(),
    ActionType.PLACE: frozenset({"destination_id"}),
}


class RuaOutcome(StrEnum):
    """How one Robot-Use Agent run ended."""

    VERIFIED_COMPLETE = "verified_complete"
    CONFIRMATION_REQUIRED = "confirmation_required"
    REJECTED = "rejected"
    NO_PROGRESS = "no_progress"
    BUDGET_EXHAUSTED = "budget_exhausted"


class RuaReasonCode(StrEnum):
    """Stable fail-closed reasons; never a model-authored completion claim."""

    GOAL_VERIFIED = "goal_verified"
    PROPOSAL_MALFORMED = "proposal_malformed"
    UNKNOWN_TOOL = "unknown_tool"
    PROPOSAL_FIELDS_FORBIDDEN = "proposal_fields_forbidden"
    MODEL_COMPLETION_CLAIM_REJECTED = "model_completion_claim_rejected"
    TOOL_NOT_ALLOWED = "tool_not_allowed"
    REGISTRY_DENIED = "tool_registry_denied"
    PARAMETERS_NOT_ALLOWED = "parameters_not_allowed"
    DESTINATION_NOT_ALLOWED = "destination_not_allowed"
    PRECONDITION_FAILED = "precondition_failed"
    POLICY_DENIED = "policy_denied"
    CONFIRMATION_REQUIRED = "confirmation_required"
    EXECUTION_REFUSED = "execution_refused"
    OBSERVATION_INVALID = "observation_invalid"
    ENVIRONMENT_MISMATCH = "environment_mismatch"
    PROVIDER_ERROR = "provider_error"
    REPEATED_INEFFECTIVE_ACTION = "repeated_ineffective_action"
    TOOL_CALL_BUDGET_EXHAUSTED = "tool_call_budget_exhausted"
    DECISION_BUDGET_EXHAUSTED = "decision_budget_exhausted"


@dataclass(frozen=True)
class EnvironmentObservation:
    """Trusted observer output: where the goal target is, or None if unseen."""

    target_id: str
    location: str | None
    confidence: float

    def as_dict(self) -> dict[str, object]:
        return {
            "target_id": self.target_id,
            "location": self.location,
            "visible": self.location is not None,
            "confidence": self.confidence,
        }


@runtime_checkable
class EnvironmentObserver(Protocol):
    def observe(self, target_id: str) -> EnvironmentObservation:
        """Return a fresh independent observation; never an executor claim."""


class ProposalRejected(ValueError):
    """An untrusted proposal that must not reach execution."""

    def __init__(self, reason_code: RuaReasonCode, detail: str) -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class ToolStepRecord:
    """One executed tool call with its independent post-action observation."""

    decision: int
    action: SemanticAction
    execution_state: str
    succeeded: bool
    detail: str
    observation_after: EnvironmentObservation | None

    def as_context(self) -> dict[str, object]:
        return {
            "decision": self.decision,
            "action": {
                "action_type": self.action.action_type.value,
                "target_id": self.action.target_id,
                "parameters": dict(self.action.parameters),
            },
            "executed": True,
            "succeeded": self.succeeded,
            "execution_state": self.execution_state,
            "detail": self.detail,
            "observation_after": None if self.observation_after is None else self.observation_after.as_dict(),
        }


@dataclass(frozen=True)
class RuaReport:
    """Immutable run evidence. Only ``VERIFIED_COMPLETE`` is a completion."""

    version: str
    task_id: str
    outcome: RuaOutcome
    reason_code: RuaReasonCode
    detail: str
    decisions: int
    tool_calls: int
    steps: tuple[ToolStepRecord, ...]
    observation: EnvironmentObservation | None
    verification_status: VerificationStatus

    @property
    def completed(self) -> bool:
        return self.outcome is RuaOutcome.VERIFIED_COMPLETE and self.verification_status is VerificationStatus.CONFIRMED


def verify_at_destination(
    observation: EnvironmentObservation,
    *,
    target_id: str,
    destination_id: str,
    min_confidence: float = MIN_CONFIDENCE,
) -> VerificationStatus:
    """Independent three-valued verdict; only matching visible evidence confirms."""
    if not isinstance(observation, EnvironmentObservation) or observation.target_id != target_id:
        return VerificationStatus.INSUFFICIENT_EVIDENCE
    if observation.location is None or observation.confidence < min_confidence:
        return VerificationStatus.INSUFFICIENT_EVIDENCE
    if observation.location == destination_id:
        return VerificationStatus.CONFIRMED
    return VerificationStatus.REFUTED


def parse_tool_proposal(raw: object, *, action_id: str) -> SemanticAction:
    """Parse untrusted model output into one typed action or fail closed."""
    if not isinstance(raw, Mapping):
        raise ProposalRejected(RuaReasonCode.PROPOSAL_MALFORMED, "proposal must be a JSON object")
    keys = set(raw)
    claims = sorted(str(key) for key in keys if isinstance(key, str) and key.strip().lower() in _CLAIM_KEYS)
    if claims:
        raise ProposalRejected(
            RuaReasonCode.MODEL_COMPLETION_CLAIM_REJECTED,
            f"proposal carries model-authored completion fields: {claims}",
        )
    extra = sorted(str(key) for key in keys - _PROPOSAL_KEYS)
    if extra:
        raise ProposalRejected(RuaReasonCode.PROPOSAL_FIELDS_FORBIDDEN, f"unknown proposal fields: {extra}")
    raw_type = raw.get("action_type")
    if not isinstance(raw_type, str):
        raise ProposalRejected(RuaReasonCode.UNKNOWN_TOOL, "proposal must name one string action_type")
    try:
        action_type = ActionType(raw_type)
    except ValueError as exc:
        raise ProposalRejected(RuaReasonCode.UNKNOWN_TOOL, f"unknown action_type {raw_type!r}") from exc
    target_id = raw.get("target_id")
    if target_id is not None and (not isinstance(target_id, str) or not target_id.strip()):
        raise ProposalRejected(RuaReasonCode.PROPOSAL_MALFORMED, "target_id must be null or a non-blank string")
    raw_parameters = raw.get("parameters", {})
    if not isinstance(raw_parameters, Mapping) or any(not isinstance(key, str) for key in raw_parameters):
        raise ProposalRejected(RuaReasonCode.PROPOSAL_MALFORMED, "parameters must be an object with string keys")
    try:
        return SemanticAction(
            action_id=action_id,
            action_type=action_type,
            target_id=target_id,
            parameters=dict(raw_parameters),
        )
    except ValidationError as exc:
        raise ProposalRejected(
            RuaReasonCode.PROPOSAL_MALFORMED, "proposal violates the SemanticAction contract"
        ) from exc


class RobotUseAgent:
    """Observe, ask for one tool proposal, gate, execute, verify; repeat bounded."""

    def __init__(
        self,
        *,
        provider: ToolProposalProvider,
        observer: EnvironmentObserver,
        adapter: ActionAdapter,
        registry: ToolRegistry,
        policy_validator: PolicyValidator,
        confirm: Callable[[SemanticAction], object] | None = None,
        allowed_tools: frozenset[ActionType] = DEFAULT_ALLOWED_TOOLS,
        max_decisions: int = MAX_DECISIONS,
        max_tool_calls: int = MAX_TOOL_CALLS,
        min_confidence: float = MIN_CONFIDENCE,
        trace_sink: Callable[[Mapping[str, object]], None] | None = None,
    ) -> None:
        if not callable(getattr(provider, "propose_tool", None)):
            raise TypeError("provider must implement propose_tool(context)")
        if not isinstance(observer, EnvironmentObserver):
            raise TypeError("observer must implement observe(target_id)")
        if not isinstance(adapter, ActionAdapter):
            raise TypeError("adapter must implement ActionAdapter")
        if not isinstance(registry, ToolRegistry):
            raise TypeError("registry must be a ToolRegistry")
        if not isinstance(policy_validator, PolicyValidator):
            raise TypeError("policy_validator must be a PolicyValidator")
        if confirm is not None and not callable(confirm):
            raise TypeError("confirm must be callable or None")
        if trace_sink is not None and not callable(trace_sink):
            raise TypeError("trace_sink must be callable or None")
        if not isinstance(allowed_tools, frozenset) or not allowed_tools or not allowed_tools <= DEFAULT_ALLOWED_TOOLS:
            raise ValueError("allowed_tools must be a non-empty frozenset within observe/grasp/place")
        if not allowed_tools <= frozenset(registry.list_all()):
            raise ValueError("allowed_tools must be registered in the injected ToolRegistry")
        for name, value in (("max_decisions", max_decisions), ("max_tool_calls", max_tool_calls)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if (
            isinstance(min_confidence, bool)
            or not isinstance(min_confidence, (int, float))
            or not isfinite(min_confidence)
            or not 0 <= min_confidence <= 1
        ):
            raise ValueError("min_confidence must be a finite number in [0, 1]")
        self._provider = provider
        self._observer = observer
        self._registry = registry
        self._policy_validator = policy_validator
        self._confirm = confirm
        self._allowed_tools = allowed_tools
        self._max_decisions = max_decisions
        self._max_tool_calls = max_tool_calls
        self._min_confidence = float(min_confidence)
        self._trace_sink = trace_sink
        self._controller = ExecutionController(policy_validator=policy_validator, adapter=adapter)
        # Optional deferred trace hook on a runtime gate adapter: the gate knows
        # when the runtime accepted the request and when it reported the result.
        self._adapter = adapter
        self._dispatch_spans = getattr(adapter, "dispatch_spans", None)

    def _resolve_run_id(self, run_id: str | None) -> str:
        """Every independent run owns an identity, even without a trace sink.

        action_id is derived from it so reusing one agent instance across runs
        never collides with the controller's in-run duplicate suppression.
        """
        if run_id is None:
            return f"rua-{uuid.uuid4().hex}"
        if not isinstance(run_id, str) or not run_id.strip() or any(ord(char) < 0x20 for char in run_id):
            raise ValueError("run_id must be a non-blank string without control characters")
        return run_id

    @contextmanager
    def _trace_phase(
        self,
        run_id: str | None,
        step_id: str,
        action_id: str,
        observation_id: str,
        phase: str,
    ) -> Iterator[None]:
        """Record real monotonic phase boundaries only; no timing is invented."""
        if run_id is None:
            yield
            return
        started_ns = time.monotonic_ns()
        try:
            yield
        finally:
            sink = self._trace_sink
            if sink is not None:
                sink(
                    {
                        "run_id": run_id,
                        "step_id": step_id,
                        "action_id": action_id,
                        "observation_id": observation_id,
                        "phase": phase,
                        "ts_ns": started_ns,
                        "end_ns": time.monotonic_ns(),
                        "pid": os.getpid(),
                    }
                )

    def run(
        self,
        *,
        goal: str,
        target_id: str,
        destination_id: str,
        run_id: str | None = None,
    ) -> RuaReport:
        if not all(isinstance(value, str) and value.strip() for value in (goal, target_id, destination_id)):
            raise ValueError("goal, target_id and destination_id must be non-blank strings")
        target_id = target_id.strip()
        destination_id = destination_id.strip()
        if target_id == destination_id:
            raise ValueError("target_id and destination_id must differ")
        resolved_run_id = self._resolve_run_id(run_id)
        trace_run_id = resolved_run_id if self._trace_sink is not None else None
        task_id = f"rua:{target_id}->{destination_id}"
        steps: list[ToolStepRecord] = []
        decisions = 0
        tool_calls = 0
        last_ineffective: str | None = None
        status = VerificationStatus.INSUFFICIENT_EVIDENCE

        observation_number = 1
        current_step_id = "observe-1"
        current_trace_action = "none"
        current_observation_id = "observation-1"
        with self._trace_phase(trace_run_id, current_step_id, current_trace_action, current_observation_id, "observe"):
            observation, failure = self._observe(target_id)
        if failure is not None:
            return self._report(
                task_id,
                RuaOutcome.REJECTED,
                failure[0],
                failure[1],
                decisions,
                tool_calls,
                steps,
                None,
                status,
            )

        while True:
            with self._trace_phase(
                trace_run_id, current_step_id, current_trace_action, current_observation_id, "verify"
            ):
                status = verify_at_destination(
                    observation,
                    target_id=target_id,
                    destination_id=destination_id,
                    min_confidence=self._min_confidence,
                )
            if status is VerificationStatus.CONFIRMED:
                return self._report(
                    task_id,
                    RuaOutcome.VERIFIED_COMPLETE,
                    RuaReasonCode.GOAL_VERIFIED,
                    f"independent observation confirms '{target_id}' at '{destination_id}'",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            if decisions >= self._max_decisions:
                return self._report(
                    task_id,
                    RuaOutcome.BUDGET_EXHAUSTED,
                    RuaReasonCode.DECISION_BUDGET_EXHAUSTED,
                    f"decision budget of {self._max_decisions} exhausted",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            if tool_calls >= self._max_tool_calls:
                return self._report(
                    task_id,
                    RuaOutcome.BUDGET_EXHAUSTED,
                    RuaReasonCode.TOOL_CALL_BUDGET_EXHAUSTED,
                    f"tool-call budget of {self._max_tool_calls} exhausted",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            legal_tools = _legal_tools_for_observation(
                self._allowed_tools, observation, destination_id, self._min_confidence
            )
            if not legal_tools:
                return self._rejected(
                    task_id,
                    RuaReasonCode.PRECONDITION_FAILED,
                    "no allowed tool is legal for the current observation",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            context = {
                "loop_version": RUA_LOOP_VERSION,
                "goal": goal,
                "target_id": target_id,
                "destination_id": destination_id,
                "observation": observation.as_dict(),
                "history": [step.as_context() for step in steps],
                # Trusted preconditions narrow the model's choices for this
                # decision.  The static allowed_tools list is still enforced
                # again below and inside PolicyValidator.
                "allowed_tools": sorted(action.value for action in legal_tools),
                "budgets": {
                    "decisions_remaining": self._max_decisions - decisions,
                    "tool_calls_remaining": self._max_tool_calls - tool_calls,
                },
            }
            decisions += 1
            action_id = f"{task_id}:{resolved_run_id}:decision-{decisions}"
            # Trace events share the same action_id as the typed SemanticAction so
            # Workbench action, Agent trace and det SkillRequest can be joined by id.
            trace_action_id = action_id
            decision_step_id = f"decision-{decisions}"

            try:
                with self._trace_phase(trace_run_id, decision_step_id, trace_action_id, current_observation_id, "plan"):
                    raw = self._provider.propose_tool(context)
            except Exception as error:  # noqa: BLE001 - a broken provider must fail closed
                return self._rejected(
                    task_id,
                    RuaReasonCode.PROVIDER_ERROR,
                    f"provider failed: {type(error).__name__}",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )

            # Validation can fail closed at several gates.  All of them belong
            # to the same "validate" phase and none may dispatch the executor.
            with self._trace_phase(trace_run_id, decision_step_id, trace_action_id, current_observation_id, "validate"):
                try:
                    action = parse_tool_proposal(raw, action_id=action_id)
                except ProposalRejected as error:
                    return self._rejected(
                        task_id,
                        error.reason_code,
                        error.detail,
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )
                if action.action_type not in self._allowed_tools:
                    return self._rejected(
                        task_id,
                        RuaReasonCode.TOOL_NOT_ALLOWED,
                        f"'{action.action_type.value}' is not in allowed_tools "
                        f"{sorted(tool.value for tool in self._allowed_tools)}",
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )
                validation = self._registry.validate(action)
                if not validation.is_valid:
                    detail = "; ".join(f"{error.field}: {error.message}" for error in validation.errors)
                    return self._rejected(
                        task_id,
                        RuaReasonCode.REGISTRY_DENIED,
                        detail,
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )
                forbidden_params = sorted(set(action.parameters) - _MODEL_PARAMETERS[action.action_type])
                if forbidden_params:
                    return self._rejected(
                        task_id,
                        RuaReasonCode.PARAMETERS_NOT_ALLOWED,
                        f"model may not set parameters {forbidden_params} for '{action.action_type.value}'",
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )
                precondition = _precondition_failure(
                    action, observation, target_id, destination_id, self._min_confidence
                )
                if precondition is not None:
                    return self._rejected(
                        task_id,
                        precondition[0],
                        precondition[1],
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )
                signature = _action_signature(action)
                if signature == last_ineffective:
                    return self._report(
                        task_id,
                        RuaOutcome.NO_PROGRESS,
                        RuaReasonCode.REPEATED_INEFFECTIVE_ACTION,
                        f"model repeated '{action.action_type.value}' after it left the observation unchanged",
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )

                graph = TaskGraph(
                    task_id=task_id,
                    goal=goal,
                    steps=[TaskStep(step_id=f"decision-{decisions}", action=action)],
                    planner=RUA_LOOP_VERSION,
                    model_route="tool_proposal",
                )
                outcome, policy_detail = _policy_outcome(self._policy_validator.check(graph))
                confirmed: frozenset[str] = frozenset()
                if outcome is PolicyOutcome.CONFIRMATION_REQUIRED:
                    granted = False
                    if self._confirm is not None:
                        try:
                            granted = self._confirm(action) is True
                        except Exception as error:  # noqa: BLE001 - a broken confirmation port denies
                            policy_detail = f"confirmation port failed: {type(error).__name__}"
                    if not granted:
                        return self._report(
                            task_id,
                            RuaOutcome.CONFIRMATION_REQUIRED,
                            RuaReasonCode.CONFIRMATION_REQUIRED,
                            f"{policy_detail}; exact-action confirmation was not granted",
                            decisions,
                            tool_calls,
                            steps,
                            observation,
                            status,
                        )
                    confirmed = frozenset({action.action_id})
                    outcome, policy_detail = _policy_outcome(
                        self._policy_validator.check(graph, confirmed_action_ids=confirmed)
                    )
                if outcome is not PolicyOutcome.ALLOW:
                    return self._rejected(
                        task_id,
                        RuaReasonCode.POLICY_DENIED,
                        policy_detail,
                        decisions,
                        tool_calls,
                        steps,
                        observation,
                        status,
                    )

            tool_calls += 1
            execution = self._execute_with_dispatch_trace(
                graph, confirmed, trace_run_id, decision_step_id, trace_action_id, current_observation_id
            )
            if execution.terminal_state is ExecutionState.FAILED and execution.reason_code in {
                ExecutionReasonCode.POLICY_REJECTED,
                ExecutionReasonCode.DUPLICATE_ACTION,
                ExecutionReasonCode.INVALID_GRAPH,
                ExecutionReasonCode.INVALID_INPUT,
            }:
                tool_calls -= 1  # refused before the adapter was reached
                reason = (
                    RuaReasonCode.POLICY_DENIED
                    if execution.reason_code is ExecutionReasonCode.POLICY_REJECTED
                    else RuaReasonCode.EXECUTION_REFUSED
                )
                return self._rejected(
                    task_id,
                    reason,
                    f"execution controller refused dispatch: {execution.reason_code.value}",
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            succeeded = execution.terminal_state is ExecutionState.SUCCEEDED
            observation_number += 1
            post_step_id = f"observe-{observation_number}"
            post_observation_id = f"observation-{observation_number}"
            with self._trace_phase(trace_run_id, post_step_id, "none", post_observation_id, "observe"):
                after, failure = self._observe(target_id)
            steps.append(
                ToolStepRecord(
                    decision=decisions,
                    action=action,
                    execution_state=execution.terminal_state.value,
                    succeeded=succeeded,
                    detail=execution.reason_code.value,
                    observation_after=after,
                )
            )
            if failure is not None:
                return self._report(
                    task_id,
                    RuaOutcome.REJECTED,
                    failure[0],
                    failure[1],
                    decisions,
                    tool_calls,
                    steps,
                    observation,
                    status,
                )
            unchanged = _fingerprint(after, self._min_confidence) == _fingerprint(observation, self._min_confidence)
            last_ineffective = signature if unchanged else None
            observation = after
            current_step_id = post_step_id
            current_trace_action = "none"
            current_observation_id = post_observation_id

    def _observe(self, target_id: str) -> tuple[EnvironmentObservation | None, tuple[RuaReasonCode, str] | None]:
        try:
            observation = self._observer.observe(target_id)
        except Exception as error:  # noqa: BLE001 - a broken observer must fail closed
            return None, (RuaReasonCode.OBSERVATION_INVALID, f"observer failed: {type(error).__name__}")
        if not isinstance(observation, EnvironmentObservation):
            return None, (RuaReasonCode.OBSERVATION_INVALID, "observer must return EnvironmentObservation")
        if not isinstance(observation.target_id, str) or not observation.target_id.strip():
            return None, (RuaReasonCode.OBSERVATION_INVALID, "observation target_id must be a non-blank string")
        if observation.target_id != target_id:
            return None, (
                RuaReasonCode.ENVIRONMENT_MISMATCH,
                f"observer reported '{observation.target_id}', expected '{target_id}'",
            )
        if observation.location is not None and (
            not isinstance(observation.location, str) or not observation.location.strip()
        ):
            return None, (RuaReasonCode.OBSERVATION_INVALID, "observation location must be null or a non-blank string")
        confidence = observation.confidence
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not isfinite(confidence)
            or not 0 <= confidence <= 1
        ):
            return None, (RuaReasonCode.OBSERVATION_INVALID, "observation confidence must be a finite number in [0, 1]")
        return observation, None

    @staticmethod
    def _rejected(
        task_id: str,
        reason_code: RuaReasonCode,
        detail: str,
        decisions: int,
        tool_calls: int,
        steps: list[ToolStepRecord],
        observation: EnvironmentObservation | None,
        status: VerificationStatus,
    ) -> RuaReport:
        return RobotUseAgent._report(
            task_id,
            RuaOutcome.REJECTED,
            reason_code,
            detail,
            decisions,
            tool_calls,
            steps,
            observation,
            status,
        )

    @staticmethod
    def _report(
        task_id: str,
        outcome: RuaOutcome,
        reason_code: RuaReasonCode,
        detail: str,
        decisions: int,
        tool_calls: int,
        steps: list[ToolStepRecord],
        observation: EnvironmentObservation | None,
        status: VerificationStatus,
    ) -> RuaReport:
        return RuaReport(
            version=RUA_LOOP_VERSION,
            task_id=task_id,
            outcome=outcome,
            reason_code=reason_code,
            detail=detail,
            decisions=decisions,
            tool_calls=tool_calls,
            steps=tuple(steps),
            observation=observation,
            verification_status=status,
        )

    def _emit_phase(
        self,
        run_id: str | None,
        step_id: str,
        action_id: str,
        observation_id: str,
        phase: str,
        ts_ns: int,
        end_ns: int,
    ) -> None:
        if run_id is None or self._trace_sink is None:
            return
        try:
            self._trace_sink(
                {
                    "run_id": run_id,
                    "step_id": step_id,
                    "action_id": action_id,
                    "observation_id": observation_id,
                    "phase": phase,
                    "ts_ns": ts_ns,
                    "end_ns": end_ns,
                    "pid": os.getpid(),
                }
            )
        except Exception:  # noqa: BLE001 - optional tracing must not change execution
            pass

    def _execute_with_dispatch_trace(
        self,
        graph: TaskGraph,
        confirmed: frozenset[str],
        run_id: str | None,
        step_id: str,
        action_id: str,
        observation_id: str,
    ) -> Any:
        """Run the controller and emit real phase spans.

        Without a gate: one "execute" span covering the whole controller call
        (same as before).  With a SkillRuntimeGate that actually started the
        action: "dispatch" = [runtime Started, inner adapter called] and
        "execute" = [inner adapter called, inner adapter returned], both taken
        from the gate's real monotonic timestamps.  An action refused by the
        gate never started, so only the fallback "execute" span is recorded.
        """
        spans = self._dispatch_spans
        before = len(spans) if isinstance(spans, list) else 0
        exec_start_ns = time.monotonic_ns()
        execution = self._controller.execute(graph, confirmed_action_ids=confirmed)
        exec_end_ns = time.monotonic_ns()
        if run_id is None or self._trace_sink is None:
            return execution
        if isinstance(spans, list) and len(spans) > before:
            candidates = [span for span in spans[before:] if span.get("action_id") == action_id]
            if not candidates:
                self._emit_phase(run_id, step_id, action_id, observation_id, "execute", exec_start_ns, exec_end_ns)
                return execution
            span = candidates[-1]
            started_ns = int(span["runtime_started_ns"])
            adapter_started_ns = int(span["adapter_started_ns"])
            adapter_finished_ns = int(span["adapter_finished_ns"])
            if exec_start_ns <= started_ns <= adapter_started_ns <= adapter_finished_ns <= exec_end_ns:
                self._emit_phase(run_id, step_id, action_id, observation_id, "dispatch", started_ns, adapter_started_ns)
                self._emit_phase(
                    run_id, step_id, action_id, observation_id, "execute", adapter_started_ns, adapter_finished_ns
                )
                return execution
        self._emit_phase(run_id, step_id, action_id, observation_id, "execute", exec_start_ns, exec_end_ns)
        return execution


def _precondition_failure(
    action: SemanticAction,
    observation: EnvironmentObservation,
    target_id: str,
    destination_id: str,
    min_confidence: float,
) -> tuple[RuaReasonCode, str] | None:
    if action.action_type is ActionType.OBSERVE:
        if action.target_id not in (None, target_id):
            return RuaReasonCode.PRECONDITION_FAILED, f"observation must target '{target_id}' or be unfocused"
        return None
    if observation.location is None or observation.confidence < min_confidence:
        return (
            RuaReasonCode.PRECONDITION_FAILED,
            f"target '{target_id}' is not observed with confidence >= {min_confidence}",
        )
    if action.target_id != target_id:
        return (
            RuaReasonCode.PRECONDITION_FAILED,
            f"proposed target_id {action.target_id!r} does not match goal target '{target_id}'",
        )
    if observation.location == destination_id:
        return RuaReasonCode.PRECONDITION_FAILED, f"target '{target_id}' is already at '{destination_id}'"
    if action.action_type is ActionType.GRASP and observation.location == "gripper":
        return RuaReasonCode.PRECONDITION_FAILED, f"target '{target_id}' is already held; propose place instead"
    if action.action_type is ActionType.PLACE:
        if observation.location != "gripper":
            return (
                RuaReasonCode.PRECONDITION_FAILED,
                f"target '{target_id}' is not held (location {observation.location!r}); grasp before placing",
            )
        destination = action.parameters.get("destination_id")
        if destination != destination_id:
            return (
                RuaReasonCode.DESTINATION_NOT_ALLOWED,
                f"proposed destination {destination!r} is outside goal destination '{destination_id}'",
            )
    return None


def _legal_tools_for_observation(
    allowed_tools: frozenset[ActionType],
    observation: EnvironmentObservation,
    destination_id: str,
    min_confidence: float,
) -> frozenset[ActionType]:
    """Return tools whose physical preconditions can hold in this observation."""
    visible = observation.location is not None and observation.confidence >= min_confidence
    if not visible or observation.location == destination_id:
        return allowed_tools & frozenset({ActionType.OBSERVE})
    if observation.location == "gripper":
        return allowed_tools & frozenset({ActionType.OBSERVE, ActionType.PLACE})
    return allowed_tools & frozenset({ActionType.OBSERVE, ActionType.GRASP})


def _action_signature(action: SemanticAction) -> str:
    return json.dumps(
        {
            "action_type": action.action_type.value,
            "target_id": action.target_id,
            "parameters": action.parameters,
        },
        sort_keys=True,
        allow_nan=False,
        default=str,
    )


def _fingerprint(observation: EnvironmentObservation, min_confidence: float) -> tuple[object, ...]:
    return (
        observation.target_id,
        observation.location,
        observation.confidence >= min_confidence,
    )


def _policy_outcome(report: PolicyReport) -> tuple[PolicyOutcome | None, str]:
    if len(report.decisions) != 1:
        return None, "policy report must contain exactly one decision"
    decision = report.decisions[0]
    findings = "; ".join(f"{finding.field}: {finding.message}" for finding in decision.findings)
    detail = decision.reason_code.value if not findings else f"{decision.reason_code.value}: {findings}"
    return decision.outcome, detail
