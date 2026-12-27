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

Timeout semantics (the default; ``async_dispatch=False`` is only for legacy
synchronous adapters): the inner adapter runs in a worker thread bounded by
``timeout_ns``.  When the deadline hits first, the gate sends CANCEL and waits
at most ``cancel_confirm_s``.  A worker thread having *ended* is not evidence
of cancellation: the gate reads the ActionResult the inner adapter actually
produced and reports that truth to the runtime (a late COMPLETED stays
Completed and is flagged ``late`` on the span and evidence).  A worker still
running after the grace period is left without a terminal report (runtime
stays CancelRequested, Workbench records timed_out); the gate then blocks
further dispatches until that worker ends and the real result is reported.

If the runtime refuses the request (Duplicate / Expired / QueueFull) or does not
start it, the action is NOT dispatched and a fail-closed ActionResult is returned.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, datetime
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
    return datetime.now(UTC).isoformat()


class SkillRuntimeGate:
    """ActionAdapter wrapper: det SkillRuntime decides whether/when an action may start."""

    def __init__(
        self,
        inner: Any,
        runner_path: str,
        *,
        skill_ids: dict[str, int] | None = None,
        timeout_ns: int = 5_000_000_000,
        async_dispatch: bool = True,
        cancel_confirm_s: float = 0.5,
    ) -> None:
        if not callable(getattr(inner, "dispatch", None)):
            raise TypeError("inner adapter must implement dispatch(action)")
        self._inner = inner
        self._skill_ids = dict(DEFAULT_SKILL_IDS if skill_ids is None else skill_ids)
        self._timeout_ns = int(timeout_ns)
        self._cancel_confirm_s = float(cancel_confirm_s)
        self._async = {"enabled": True} if async_dispatch else None
        self._blocked = False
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
        if self._blocked:
            return self._rejected(action, started_at, "blocked:unconfirmed-timeout")
        gateway_start_ns = time.monotonic_ns()
        deadline_ns = gateway_start_ns + self._timeout_ns
        request_id = self._seq + 1
        skill_id = self._skill_ids.get(action.action_type.value, 0)
        submitted = self._command(f"SUBMIT {request_id} {skill_id} {deadline_ns} RUA {gateway_start_ns}")
        if submitted.get("status") != "Accepted":
            return self._rejected(action, started_at, f"submit:{submitted.get('status')}")
        self._seq = request_id
        ticked = self._command(f"TICK {gateway_start_ns}")
        inflight = ticked.get("inflight") or {}
        if inflight.get("request_id") != request_id:
            return self._rejected(action, started_at, f"not-started:{inflight.get('state')}")
        started_ns = next(
            (int(ev["at_ns"]) for ev in ticked.get("new_events", []) if ev.get("kind") == "Started"),
            gateway_start_ns,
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
        box: dict[str, object] = {}
        if self._async is not None:

            def _work() -> None:
                try:
                    box["result"] = self._inner.dispatch(action)
                except Exception as exc:  # noqa: BLE001 - hand back to the gate thread
                    box["error"] = exc
                finally:
                    box["finished_ns"] = time.monotonic_ns()

            worker = threading.Thread(target=_work, daemon=True)
            worker.start()
            worker.join(max((deadline_ns - time.monotonic_ns()) / 1e9, 0.0))
            if worker.is_alive():
                return self._after_timeout(
                    action,
                    request_id,
                    started_at,
                    gateway_start_ns,
                    started_ns,
                    inner_start_ns,
                    worker,
                    box,
                    deadline_ns,
                )
        else:
            try:
                box["result"] = self._inner.dispatch(action)
            except Exception as exc:  # noqa: BLE001 - re-raised after REPORT FAILED
                box["error"] = exc
        inner_end_ns = int(box.get("finished_ns", time.monotonic_ns()))
        return self._settle(
            action, request_id, gateway_start_ns, started_ns, inner_start_ns, inner_end_ns, box, deadline_ns
        )

    def _settle(
        self,
        action: Any,
        request_id: int,
        gateway_start_ns: int,
        started_ns: int,
        inner_start_ns: int,
        inner_end_ns: int,
        box: dict[str, object],
        deadline_ns: int,
    ) -> ActionResult:
        """The inner action ended on its own: report and return what it actually did.

        Used by the normal path and after a CANCEL whose grace wait saw the worker
        finish.  A late COMPLETED stays Completed (never CANCELED), flagged ``late``
        on the span and in the evidence refs.
        """
        if "error" in box:
            self._command(f"REPORT {request_id} FAILED 2 {time.monotonic_ns()}")
            result: Any = None
            outcome = "failed:adapter_exception"
        elif not isinstance(box.get("result"), ActionResult):
            self._command(f"REPORT {request_id} FAILED 3 {time.monotonic_ns()}")
            result = box.get("result")
            outcome = "failed:invalid_result"
        else:
            result = box["result"]
            outcome = result.outcome.value if hasattr(result.outcome, "value") else str(result.outcome)
            if outcome == "completed":
                report = f"REPORT {request_id} COMPLETED 0"
            elif outcome == "canceled":
                report = f"REPORT {request_id} CANCELED 1"
            else:
                report = f"REPORT {request_id} FAILED 1"
            self._command(f"{report} {time.monotonic_ns()}")
        report_ns = time.monotonic_ns()
        late = inner_end_ns >= deadline_ns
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
                "late": late,
            }
        )
        if "error" in box:
            raise box["error"]  # type: ignore[misc]
        if not isinstance(result, ActionResult):
            return result
        ref = f"det-skill:{request_id}:{outcome}" + (":late" if late else "")
        return result.model_copy(update={"evidence_refs": [*result.evidence_refs, ref]})

    def _after_timeout(
        self,
        action: Any,
        request_id: int,
        started_at: str,
        gateway_start_ns: int,
        started_ns: int,
        inner_start_ns: int,
        worker: threading.Thread,
        box: dict[str, object],
        deadline_ns: int,
    ) -> ActionResult:
        """Runtime deadline hit while the inner adapter is still running: cancel + bounded confirmation."""
        canceled = self._command(f"CANCEL {request_id} {time.monotonic_ns()}")
        worker.join(self._cancel_confirm_s)
        if not worker.is_alive():
            # The action ended during the grace period. Report what it actually
            # did; a completed/failed action must not be labelled cancelled.
            return self._settle(
                action,
                request_id,
                gateway_start_ns,
                started_ns,
                inner_start_ns,
                int(box.get("finished_ns", time.monotonic_ns())),
                box,
                deadline_ns,
            )
        # No confirmation of stop: send no terminal report (runtime stays
        # CancelRequested, fail-closed); Workbench records a timeout.  The
        # worker may still physically finish, so refuse any further dispatch
        # until it ends and its real result has been reported to the runtime.
        self._blocked = True
        threading.Thread(
            target=self._watch_timed_out_worker,
            args=(
                action,
                request_id,
                gateway_start_ns,
                started_ns,
                inner_start_ns,
                worker,
                box,
                deadline_ns,
            ),
            daemon=True,
        ).start()
        return ActionResult(
            result_id=f"gate-timeout-{request_id}",
            action_id=action.action_id,
            run_id=getattr(self._inner, "run_id", "unknown"),
            outcome=ActionOutcome.TIMEOUT,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.UNCONFIRMED,
            started_at=started_at,
            ended_at=_iso_now(),
            evidence_refs=[f"det-skill:{request_id}:unconfirmed", f"cancel_status:{canceled.get('status')}"],
        )

    def _watch_timed_out_worker(
        self,
        action: Any,
        request_id: int,
        gateway_start_ns: int,
        started_ns: int,
        inner_start_ns: int,
        worker: threading.Thread,
        box: dict[str, object],
        deadline_ns: int,
    ) -> None:
        worker.join()
        try:
            self._settle(
                action,
                request_id,
                gateway_start_ns,
                started_ns,
                inner_start_ns,
                int(box.get("finished_ns", time.monotonic_ns())),
                box,
                deadline_ns,
            )
        except Exception:  # noqa: BLE001 - keep blocked if reporting fails
            return
        self._blocked = False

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
