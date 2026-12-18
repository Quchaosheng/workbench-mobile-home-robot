"""Live ActionAdapter that gates each dispatch through det-embodied-rt's SkillRuntime.

Unlike the console's post-execution *replay*, this adapter is wrapped around a
real environment adapter and its ``dispatch()`` is called by ExecutionController
*before* any action reaches that environment.  Every action becomes a real
RUA ``SkillRequest`` in a long-lived ``det_rt_skill_runner`` subprocess (one per
adapter instance, closed in ``close()``):

    SUBMIT -> must be Accepted
    TICK   -> the runtime's single in-flight slot must hold this request
    inner.dispatch(action) -> real execution
    REPORT -> Completed / Failed / Canceled with the observed outcome

If the runtime refuses the request (Duplicate / Expired / QueueFull) or does not
start it, the action is NOT dispatched and a fail-closed ActionResult is returned.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any

from workbench_contracts import ActionOutcome, ActionResult, DeviceState, DispatchState

DEFAULT_SKILL_IDS: dict[str, int] = {
    "observe": 1,
    "grasp": 2,
    "place": 3,
    "ask_confirm": 4,
    "express": 5,
    "navigate": 6,
    "open": 7,
    "close": 8,
    "stop": 9,
}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SkillRuntimeGate:
    """ActionAdapter wrapper: det SkillRuntime decides whether/when an action may start."""

    def __init__(
        self,
        inner: Any,
        runner_path: str,
        *,
        skill_ids: dict[str, int] | None = None,
        timeout_ns: int = 5_000_000_000,
        async_dispatch: bool = False,
        cancel_confirm_s: float = 0.5,
    ) -> None:
        if not callable(getattr(inner, "dispatch", None)):
            raise TypeError("inner adapter must implement dispatch(action)")
        self._inner = inner
        self._skill_ids = dict(DEFAULT_SKILL_IDS if skill_ids is None else skill_ids)
        self._timeout_ns = int(timeout_ns)
        self._cancel_confirm_s = float(cancel_confirm_s)
        self._async = {"enabled": True} if async_dispatch else None
        self._seq = 0
        self.identities: list[dict[str, object]] = []
        self.responses: list[dict[str, Any]] = []
        self.commands: list[str] = []
        self.spans: list[dict[str, object]] = []
        self.dispatch_spans = self.spans  # alias read by RobotUseAgent for trace spans
        self.proc = subprocess.Popen(
            [str(runner_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def _command(self, line: str) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.commands.append(line)
        try:
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            raw = self.proc.stdout.readline()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(f"det skill runner unavailable: {exc}") from exc
        if not raw.strip():
            raise RuntimeError("det skill runner exited without a response")
        response = json.loads(raw)
        if not response.get("ok"):
            raise RuntimeError(f"det skill runner command failed: {response.get('error', response)}")
        self.responses.append(response)
        return response

    def _rejected(self, action: Any, started_at: str, detail: str) -> ActionResult:
        return ActionResult(
            result_id=f"gate-rejected-{action.action_id}",
            action_id=action.action_id,
            run_id=getattr(self._inner, "run_id", "unknown"),
            outcome=ActionOutcome.FAILED,
            dispatch_state=DispatchState.NOT_SENT,
            device_state=DeviceState.REJECTED,
            started_at=started_at,
            ended_at=_iso_now(),
            evidence_refs=[f"det-skill-gate:{detail}"],
        )

    def dispatch(self, action: Any) -> ActionResult:
        started_at = _iso_now()
        gateway_start_ns = time.monotonic_ns()
        now_ns = gateway_start_ns
        deadline_ns = now_ns + self._timeout_ns
        request_id = self._seq + 1
        skill_id = self._skill_ids.get(action.action_type.value, 0)
        submitted = self._command(f"SUBMIT {request_id} {skill_id} {deadline_ns} RUA {now_ns}")
        if submitted.get("status") != "Accepted":
            return self._rejected(action, started_at, f"submit:{submitted.get('status')}")
        self._seq = request_id
        ticked = self._command(f"TICK {now_ns}")
        inflight = ticked.get("inflight") or {}
        if inflight.get("request_id") != request_id:
            return self._rejected(action, started_at, f"not-started:{inflight.get('state')}")
        started_ns = next(
            (int(ev["at_ns"]) for ev in ticked.get("new_events", []) if ev.get("kind") == "Started"),
            now_ns,
        )
        self.identities.append(
            {
                "request_id": request_id,
                "action_id": action.action_id,
                "run_id": getattr(self._inner, "run_id", None),
                "skill_id": skill_id,
            }
        )
        inner_start_ns = time.monotonic_ns()
        run_in_thread = self._async is not None
        box: dict[str, object] = {}
        worker: threading.Thread | None = None
        if run_in_thread:
            def _work() -> None:
                try:
                    box["result"] = self._inner.dispatch(action)
                except BaseException as exc:  # noqa: BLE001 - hand back to the gate thread
                    box["error"] = exc
            worker = threading.Thread(target=_work, daemon=True)
            worker.start()
            worker.join(max((deadline_ns - time.monotonic_ns()) / 1e9, 0.0))
            completed_in_time = not worker.is_alive()
        else:
            try:
                box["result"] = self._inner.dispatch(action)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            completed_in_time = True
        inner_end_ns = time.monotonic_ns()
        if not completed_in_time:
            return self._after_timeout(action, request_id, started_at, inner_end_ns, worker)
        if "error" in box:
            self._command(f"REPORT {request_id} FAILED 2 {time.monotonic_ns()}")
            raise box["error"]  # type: ignore[misc]
        result = box.get("result")
        if not isinstance(result, ActionResult):
            self._command(f"REPORT {request_id} FAILED 3 {time.monotonic_ns()}")
            return result
        outcome = result.outcome.value if hasattr(result.outcome, "value") else str(result.outcome)
        if outcome == "completed":
            report = f"REPORT {request_id} COMPLETED 0"
        elif outcome == "canceled":
            report = f"REPORT {request_id} CANCELED 1"
        else:
            report = f"REPORT {request_id} FAILED 1"
        self._command(f"{report} {time.monotonic_ns()}")
        report_ns = time.monotonic_ns()
        self.spans.append(
            {
                "request_id": request_id,
                "action_id": action.action_id,
                "run_id": getattr(self._inner, "run_id", None),
                "submit_ns": gateway_start_ns,
                "runtime_started_ns": started_ns,
                "adapter_started_ns": inner_start_ns,
                "adapter_finished_ns": inner_end_ns,
                "report_ns": report_ns,
                "gate_wait_ns": inner_start_ns - started_ns,
                "adapter_ns": inner_end_ns - inner_start_ns,
                "report_ns_after_adapter": report_ns - inner_end_ns,
            }
        )
        refs = [*result.evidence_refs, f"det-skill:{request_id}:{outcome}"]
        return result.model_copy(update={"evidence_refs": refs})

    def _after_timeout(self, action: Any, request_id: int, started_at: str, now_ns: int, worker: threading.Thread) -> ActionResult:
        """Runtime deadline hit while the inner adapter is still running: cancel + bounded confirmation."""
        canceled = self._command(f"CANCEL {request_id} {time.monotonic_ns()}")
        worker.join(self._cancel_confirm_s)
        if not worker.is_alive():
            outcome = "canceled"
            state_text = "canceled"
            action_outcome = ActionOutcome.CANCELED
            device_state = DeviceState.STOPPED
            self._command(f"REPORT {request_id} CANCELED 1 {time.monotonic_ns()}")
        else:
            # No confirmation of stop: send no terminal report (runtime stays
            # CancelRequested, fail-closed); Workbench records a timeout.
            outcome = "timeout"
            state_text = "unconfirmed"
            action_outcome = ActionOutcome.TIMEOUT
            device_state = DeviceState.UNCONFIRMED
        return ActionResult(
            result_id=f"gate-timeout-{request_id}",
            action_id=action.action_id,
            run_id=getattr(self._inner, "run_id", "unknown"),
            outcome=action_outcome,
            dispatch_state=DispatchState.SENT,
            device_state=device_state,
            started_at=started_at,
            ended_at=_iso_now(),
            evidence_refs=[f"det-skill:{request_id}:{state_text}", f"cancel_status:{canceled.get('status')}"],
        )

    def events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        seen: set[object] = set()
        for response in self.responses:
            for event in response.get("new_events", []):
                if event.get("seq") not in seen:
                    seen.add(event.get("seq"))
                    events.append(event)
        return events

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
