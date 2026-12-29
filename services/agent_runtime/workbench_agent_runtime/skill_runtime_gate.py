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

Threading: the gate's pipes and recorded state are shared by the caller thread
and a background watcher that settles a timed-out worker.  A single re-entrant
lock makes every ``_command`` write+read exchange atomic and protects the
recorded lists; it is never held while waiting on a worker (join/grace).
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from datetime import UTC, datetime
from typing import Any

from workbench_contracts import ActionOutcome, ActionResult, DeviceState, DispatchState

logger = logging.getLogger(__name__)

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
        max_recorded_events: int | None = None,
    ) -> None:
        if not callable(getattr(inner, "dispatch", None)):
            raise TypeError("inner adapter must implement dispatch(action)")
        if max_recorded_events is not None and int(max_recorded_events) <= 0:
            raise ValueError("max_recorded_events must be a positive int or None")
        self._inner = inner
        self._skill_ids = dict(DEFAULT_SKILL_IDS if skill_ids is None else skill_ids)
        self._timeout_ns = int(timeout_ns)
        self._cancel_confirm_s = float(cancel_confirm_s)
        self._async = {"enabled": True} if async_dispatch else None
        self._max_recorded_events = None if max_recorded_events is None else int(max_recorded_events)
        self._lock = threading.RLock()
        self._closed = False
        self._blocked = False
        self._seq = 0
        self.identities: list[dict[str, object]] = []
        self.responses: list[dict[str, Any]] = []
        self.commands: list[str] = []
        self.spans: list[dict[str, object]] = []
        self.dispatch_spans = self.spans  # alias read by RobotUseAgent for trace spans
        self._watchers: list[threading.Thread] = []
        self.proc = subprocess.Popen(
            [str(runner_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def _record(self, log: list[Any], item: Any) -> None:
        """Append one record under the gate lock, trimming oldest entries if bounded.

        The public attributes stay plain lists: RobotUseAgent checks
        ``isinstance(adapter.dispatch_spans, list)`` and slices it, so bounded
        recording trims in place instead of switching to ``collections.deque``.
        """
        with self._lock:
            log.append(item)
            if self._max_recorded_events is not None and len(log) > self._max_recorded_events:
                del log[: len(log) - self._max_recorded_events]

    def _command(self, line: str) -> dict[str, Any]:
        """Send one line and read its response as one atomic exchange.

        The RLock is held across write+flush+readline so the dispatch caller and
        a timeout watcher can never interleave their request/response pairs on
        the shared pipes.  The lock is only held for one runner round trip;
        callers must never wait on a worker thread while holding it.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("det skill gate is closed")
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self._record(self.commands, line)
            try:
                self.proc.stdin.write(line + "\n")
                self.proc.stdin.flush()
                raw = self.proc.stdout.readline()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise RuntimeError(f"det skill runner unavailable: {exc}") from exc
            if not raw.strip():
                raise RuntimeError("det skill runner exited without a response")
            response = json.loads(raw)
            if not response.get("ok"):
                raise RuntimeError(f"det skill runner command failed: {response.get('error', response)}")
            self._record(self.responses, response)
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
        # Hold the lock for request_id allocation, the SUBMIT/TICK handshake and
        # identity recording only.  The worker join and cancel grace below run
        # without the lock so the watcher can settle concurrently.
        with self._lock:
            if self._closed:
                return self._rejected(action, started_at, "closed")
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
            self._record(
                self.identities,
                {
                    "request_id": request_id,
                    "action_id": action.action_id,
                    "run_id": getattr(self._inner, "run_id", None),
                    "skill_id": skill_id,
                },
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

            worker = threading.Thread(target=_work, name=f"skill-runtime-gate-worker-{request_id}", daemon=True)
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
        *,
        raise_error: bool = True,
    ) -> ActionResult:
        """The inner action ended on its own: report and return what it actually did.

        Used by the normal path and after a CANCEL whose grace wait saw the worker
        finish.  A late COMPLETED stays Completed (never CANCELED), flagged ``late``
        on the span and in the evidence refs.
        """
        with self._lock:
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
            self._record(
                self.spans,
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
                },
            )
        if "error" in box and raise_error:
            raise box["error"]  # type: ignore[misc]
        if not isinstance(result, ActionResult):
            return result
        ref = f"det-skill:{request_id}:{outcome}" + (":late" if late else "")
        return result.model_copy(update={"evidence_refs": [*result.evidence_refs, ref]})

    def _timeout_result(
        self,
        action: Any,
        request_id: int,
        started_at: str,
        cancel_status: str,
        cancel_attempts: int = 1,
    ) -> ActionResult:
        evidence_refs = [f"det-skill:{request_id}:unconfirmed", f"cancel_status:{cancel_status}"]
        if cancel_attempts > 1:
            evidence_refs.append(f"cancel_attempts:{cancel_attempts}")
        return ActionResult(
            result_id=f"gate-timeout-{request_id}",
            action_id=action.action_id,
            run_id=getattr(self._inner, "run_id", "unknown"),
            outcome=ActionOutcome.TIMEOUT,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.UNCONFIRMED,
            started_at=started_at,
            ended_at=_iso_now(),
            evidence_refs=evidence_refs,
        )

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
        # Block further dispatches from the moment the deadline is handled until
        # the late worker has ended and its real result is reported (or the gate
        # is closed).  The flag is cleared only by the settle paths below.
        with self._lock:
            if self._closed:
                return self._timeout_result(action, request_id, started_at, "closed", 0)
            self._blocked = True

        # The det protocol's cancel() is idempotent: a second CANCEL returns
        # AlreadyRequested and retries delivery only if it was not delivered
        # yet.  Retry once on a transport/protocol failure and record it in the
        # evidence refs; never invent a second cancel after a successful reply.
        canceled: dict[str, Any] | None = None
        cancel_attempts = 0
        for attempt in (1, 2):
            cancel_attempts = attempt
            try:
                canceled = self._command(f"CANCEL {request_id} {time.monotonic_ns()}")
                break
            except Exception as exc:  # noqa: BLE001 - retried once, then reported as unavailable
                logger.warning("SkillRuntimeGate CANCEL request %s attempt %d failed: %s", request_id, attempt, exc)
        if canceled is not None:
            cancel_status = str(canceled.get("status"))
        else:
            with self._lock:
                closed_now = self._closed
            cancel_status = "closed" if closed_now else "unavailable"
            logger.error(
                "SkillRuntimeGate CANCEL request %s failed after %d attempts (%s)",
                request_id,
                cancel_attempts,
                cancel_status,
            )

        worker.join(self._cancel_confirm_s)
        if not worker.is_alive():
            # The action ended during the grace period. Report what it actually
            # did; a completed/failed action must not be labelled cancelled.
            with self._lock:
                if self._closed:
                    return self._timeout_result(action, request_id, started_at, "closed", cancel_attempts)
                settled = self._settle(
                    action,
                    request_id,
                    gateway_start_ns,
                    started_ns,
                    inner_start_ns,
                    int(box.get("finished_ns", time.monotonic_ns())),
                    box,
                    deadline_ns,
                    raise_error=False,
                )
                self._blocked = False
            if "error" in box:
                raise box["error"]  # type: ignore[misc]
            return settled
        # No confirmation of stop: send no terminal report (runtime stays
        # CancelRequested, fail-closed); Workbench records a timeout.  The
        # worker may still physically finish, so refuse any further dispatch
        # until it ends and its real result has been reported to the runtime.
        with self._lock:
            if self._closed:
                return self._timeout_result(action, request_id, started_at, cancel_status, cancel_attempts)
            watcher = threading.Thread(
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
                name=f"skill-runtime-gate-watcher-{request_id}",
                daemon=True,
            )
            self._watchers.append(watcher)
            watcher.start()
        return self._timeout_result(action, request_id, started_at, cancel_status, cancel_attempts)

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
            with self._lock:
                if self._closed:
                    return  # never write to a closed pipe
                # The late result is reported truthfully; an adapter exception
                # has no caller to receive it here, so do not let it keep the
                # gate blocked after the REPORT and span were recorded.
                self._settle(
                    action,
                    request_id,
                    gateway_start_ns,
                    started_ns,
                    inner_start_ns,
                    int(box.get("finished_ns", time.monotonic_ns())),
                    box,
                    deadline_ns,
                    raise_error=False,
                )
                self._blocked = False
        except Exception:  # noqa: BLE001 - keep blocked if reporting fails
            logger.warning("SkillRuntimeGate late report for request %s failed", request_id, exc_info=True)
            return

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            events: list[dict[str, Any]] = []
            seen: set[object] = set()
            for response in self.responses:
                for event in response.get("new_events", []):
                    if event.get("seq") not in seen:
                        seen.add(event.get("seq"))
                        events.append(event)
            return events

    def close(self) -> None:
        """Graceful, idempotent shutdown; recorded lists are kept for inspection."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass
            watchers = list(self._watchers)
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        # A watcher may still be waiting on a worker that outlives close(); it
        # checks _closed under the lock and exits without writing.  Join is
        # bounded so close() never hangs on such a worker.
        deadline = time.monotonic() + 1.0
        for watcher in watchers:
            if watcher is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            watcher.join(remaining)

    def __enter__(self) -> SkillRuntimeGate:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
