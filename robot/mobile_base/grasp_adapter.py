"""Bounded grasp adapter for the household MVP parcel retrieval (Issue #575).

The motion module (``robot/control/workbench_motion``) admits only a trajectory
that passed an immutable preflight gate and never lets a caller skip it. This
module gives the agent runtime's ``grasp`` semantic action the same shape at the
integration boundary:

* a **preflight port** evaluates the grasp and returns a frozen verdict carrying
  an evidence reference and, only when accepted, a plan;
* a **dispatcher port** is where a MoveIt/motion execution would plug in;
* a rejected preflight produces a failed ``ActionResult`` with the preflight's
  evidence reference and ``dispatch_state=not_sent`` — the dispatcher is never
  called;
* a timeout or dispatch failure becomes a typed ``ActionResult``, never a raised
  exception through the execution controller and never a completion.

The repository has neither a mobile-arm MoveIt configuration nor MoveIt/ROS 2
installed on this host, so no real MoveIt dispatch is wired here. The adapter is
the bounded contract that a real dispatcher plugs into, and the refusal path is
exercised deterministically in ``tests/unit/test_parcel_retrieval_adapters.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from workbench_contracts import ActionResult, SemanticAction


class GraspAdapterError(ValueError):
    """A grasp preflight verdict or adapter input breaks the bounded contract."""


@dataclass(frozen=True)
class GraspPreflightVerdict:
    """Immutable decision from the motion preflight boundary.

    An accepted verdict must carry a plan; a rejected verdict must carry a
    reason. Both carry an evidence reference, so neither an acceptance nor a
    refusal can be recorded without naming why.
    """

    accepted: bool
    evidence_ref: str
    reason: str = ""
    plan: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.accepted) is not bool:
            raise GraspAdapterError("accepted must be boolean")
        if not isinstance(self.evidence_ref, str) or not self.evidence_ref.strip():
            raise GraspAdapterError("a preflight verdict must carry a non-empty evidence_ref")
        if not isinstance(self.plan, Mapping):
            raise GraspAdapterError("plan must be a mapping")
        if self.accepted:
            if self.reason:
                raise GraspAdapterError("an accepted preflight verdict must not carry a rejection reason")
            if not self.plan:
                raise GraspAdapterError("an accepted preflight verdict must carry the plan it admits")
        else:
            if not isinstance(self.reason, str) or not self.reason.strip():
                raise GraspAdapterError("a rejected preflight verdict must name a reason")
            if self.plan:
                raise GraspAdapterError("a rejected preflight verdict must not carry an executable plan")


class GraspPreflight(Protocol):
    """Evaluate one grasp action; refuse or return an admitted plan."""

    def evaluate(self, action: SemanticAction) -> GraspPreflightVerdict: ...


class GraspDispatcher(Protocol):
    """Dispatch one preflight-accepted grasp plan through a real transport."""

    def execute(self, plan: Mapping[str, Any], action: SemanticAction) -> ActionResult: ...


def _timestamp(clock: Callable[[], str] | None) -> str:
    if clock is not None:
        moment = clock()
        if not isinstance(moment, str) or not moment.strip():
            raise GraspAdapterError("clock must return a non-empty RFC3339 timestamp")
        return moment
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class MoveItGraspAdapter:
    """Send a ``grasp`` action through preflight and then, only if accepted, dispatch.

    Implements the runtime's ``ActionAdapter`` shape (``dispatch(action) ->
    ActionResult``), so it can be handed to ``ExecutionController`` directly. A
    refusal or preflight error never calls the dispatcher, and a dispatch failure
    is reported as a failed/timed-out result rather than a confirmation.
    """

    def __init__(
        self,
        *,
        preflight: GraspPreflight,
        dispatcher: GraspDispatcher,
        run_id: str,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if not hasattr(preflight, "evaluate"):
            raise GraspAdapterError("preflight must implement evaluate")
        if not hasattr(dispatcher, "execute"):
            raise GraspAdapterError("dispatcher must implement execute")
        if not isinstance(run_id, str) or not run_id.strip():
            raise GraspAdapterError("run_id must be a non-empty string")
        if clock is not None and not callable(clock):
            raise GraspAdapterError("clock must be callable")
        self.preflight = preflight
        self.dispatcher = dispatcher
        self.run_id = run_id
        self._clock = clock
        self.dispatched_plans: list[Mapping[str, Any]] = []
        self.refusals: list[str] = []

    def dispatch(self, action: SemanticAction) -> ActionResult:
        from workbench_contracts import (
            ActionOutcome,
            ActionResult,
            ActionType,
            DeviceState,
            DispatchState,
            SemanticAction,
        )

        at = _timestamp(self._clock)
        action_id = getattr(action, "action_id", "<unknown-action>")
        if not isinstance(action_id, str) or not action_id:
            action_id = "<unknown-action>"
        request_ref = f"moveit-grasp://{self.run_id}/{action_id}"
        if not isinstance(action, SemanticAction) or action.action_type is not ActionType.GRASP:
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason="not_a_grasp_action: MoveItGraspAdapter only dispatches grasp actions",
                evidence_refs=[f"{request_ref}/invalid-action"],
            )
        target_id = action.target_id
        if not isinstance(target_id, str) or not target_id.strip():
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason="invalid_grasp_action: a grasp action requires a target_id",
                evidence_refs=[f"{request_ref}/invalid-action"],
            )

        try:
            verdict = self.preflight.evaluate(action)
        except Exception as exc:  # noqa: BLE001 - a preflight fault is a refusal, not a dispatch
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason=f"grasp_preflight_error: {type(exc).__name__}: {exc}",
                evidence_refs=[f"{request_ref}/preflight-error"],
            )
        if not isinstance(verdict, GraspPreflightVerdict):
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason="grasp_preflight_error: preflight did not return a GraspPreflightVerdict",
                evidence_refs=[f"{request_ref}/preflight-error"],
            )
        if not verdict.accepted:
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason=f"grasp_preflight_rejected: {verdict.reason}",
                evidence_refs=[verdict.evidence_ref],
            )

        self.dispatched_plans.append(dict(verdict.plan))
        try:
            produced = self.dispatcher.execute(verdict.plan, action)
        except TimeoutError as exc:
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.TIMEOUT,
                dispatch_state=DispatchState.SENT,
                device_state=DeviceState.UNCONFIRMED,
                error_reason=f"grasp_dispatch_timeout: {exc or 'MoveIt grasp timed out'}",
                evidence_refs=[verdict.evidence_ref, request_ref],
            )
        except Exception as exc:  # noqa: BLE001 - a transport failure becomes a typed failed result
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.SEND_FAILED,
                device_state=DeviceState.REJECTED,
                error_reason=f"grasp_dispatch_failed: {type(exc).__name__}: {exc}",
                evidence_refs=[verdict.evidence_ref, request_ref],
            )
        if not isinstance(produced, ActionResult) or produced.action_id != action_id:
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.SEND_FAILED,
                device_state=DeviceState.REJECTED,
                error_reason="grasp_dispatch_failed: dispatcher did not return a matching ActionResult",
                evidence_refs=[verdict.evidence_ref, request_ref],
            )
        # Preserve the dispatcher's contract result and make the preflight evidence
        # visible on it, so a reviewer can see which plan was admitted.
        refs = list(produced.evidence_refs)
        if verdict.evidence_ref not in refs:
            refs.insert(0, verdict.evidence_ref)
        if request_ref not in refs:
            refs.append(request_ref)
        return produced.model_copy(update={"evidence_refs": refs})

    def _result(
        self,
        *,
        action_id: str,
        at: str,
        outcome: object,
        dispatch_state: object,
        device_state: object,
        error_reason: str | None,
        evidence_refs: list[str],
    ) -> ActionResult:
        from workbench_contracts import ActionResult

        return ActionResult(
            result_id=f"result-{self.run_id}-{action_id}-grasp",
            action_id=action_id,
            run_id=self.run_id,
            outcome=outcome,
            dispatch_state=dispatch_state,
            device_state=device_state,
            error_code=None if error_reason is None else 1,
            error_reason=error_reason,
            started_at=at,
            ended_at=at,
            evidence_refs=evidence_refs,
        )


__all__ = [
    "GraspAdapterError",
    "GraspDispatcher",
    "GraspPreflight",
    "GraspPreflightVerdict",
    "MoveItGraspAdapter",
]
