#!/usr/bin/env python3
"""Concurrency stress for SkillRuntimeGate.

Covers the three shared-state hazards that only appear with a live timeout:
  * a pending timeout watcher settles while the caller thread keeps calling
    dispatch()/events() and then close();
  * close() is called while a watcher still waits on a late worker;
  * several caller threads dispatch concurrently against one gate.

Run from the repo root (real det_rt_skill_runner from the sibling repo):
    python3 apps/rua-console/test_gate_concurrency.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO = APP_DIR.parent.parent
sys.path[:0] = [
    str(APP_DIR),
    str(REPO / "libs/contracts"),
    str(REPO / "libs/application"),
    str(REPO / "libs/kernel"),
    str(REPO / "libs/hardware"),
    str(REPO / "libs/task_utils"),
    str(REPO / "services/agent_runtime"),
    str(REPO / "services/world_model"),
    str(REPO / "services/perception"),
    str(REPO / "services/backend"),
    str(REPO / "firmware/virtual_mcu"),
]
import serve
from workbench_contracts import SemanticAction

checks = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global checks
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    checks += 1
    print(f"[PASS] {name}")


def iso_now() -> str:
    return datetime.now(UTC).isoformat()


def action(action_id: str) -> SemanticAction:
    return SemanticAction(action_id=action_id, action_type=serve.ActionType.GRASP, target_id="red_block", parameters={})


class SlowWorld:
    """Inner adapter that blocks until released (or its delay expires)."""

    def __init__(self, delay_s: float) -> None:
        self.run_id = "gate-concurrency"
        self.delay_s = delay_s
        self.started = threading.Event()
        self.actions: list[str] = []
        self._guard = threading.Lock()

    def dispatch(self, act: SemanticAction) -> serve.ActionResult:
        with self._guard:
            self.actions.append(act.action_id)
        self.started.set()
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        stamp = iso_now()
        return serve.ActionResult(
            result_id=f"result-{act.action_id}",
            action_id=act.action_id,
            run_id=self.run_id,
            outcome=serve.ActionOutcome.COMPLETED,
            dispatch_state=serve.DispatchState.SENT,
            device_state=serve.DeviceState.CONFIRMED,
            started_at=stamp,
            ended_at=stamp,
            evidence_refs=["gate-concurrency"],
        )


def new_gate(world: SlowWorld, **kwargs: object) -> serve.SkillRuntimeGate:
    return serve.SkillRuntimeGate(world, str(serve.DET_RUNNER), skill_ids=serve.SKILL_IDS, **kwargs)


def wait_for_event(gate: serve.SkillRuntimeGate, kind: str, request_id: int, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for event in gate.events():
            if event.get("kind") == kind and event.get("request_id") == request_id:
                return True
        time.sleep(0.01)
    return False


def test_watcher_settles_while_caller_polls_and_dispatches() -> None:
    world = SlowWorld(0.35)
    gate = new_gate(world, timeout_ns=30_000_000, cancel_confirm_s=0.01)
    try:
        timed_out = gate.dispatch(action("a-timeout"))
        check("timeout result is unconfirmed", timed_out.device_state is serve.DeviceState.UNCONFIRMED, timed_out)
        check(
            "timeout result carries cancel_status",
            any(r.startswith("cancel_status:") for r in timed_out.evidence_refs),
        )

        # Watcher is still waiting on the 0.35 s worker: hammer events() from
        # another thread while the main thread dispatches and reads events.
        errors: list[BaseException] = []

        def poller() -> None:
            try:
                for _ in range(200):
                    gate.events()
                    time.sleep(0.001)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        poller_thread = threading.Thread(target=poller, name="gate-concurrency-poller", daemon=True)
        poller_thread.start()
        blocked = gate.dispatch(action("a-blocked"))
        check("dispatch while blocked is rejected", blocked.dispatch_state is serve.DispatchState.NOT_SENT, blocked)
        check("blocked rejection names the reason", "blocked" in " ".join(blocked.evidence_refs))
        while poller_thread.is_alive():
            gate.events()
        poller_thread.join(2.0)
        check("concurrent events() raised nothing", not errors, errors)

        check("late worker settles back into the runtime", wait_for_event(gate, "Completed", 1))
        # The Completed event is recorded just before the watcher clears
        # _blocked under the same lock; wait for the flag before dispatching.
        deadline = time.monotonic() + 2.0
        while gate._blocked and time.monotonic() < deadline:
            time.sleep(0.005)
        check("watcher clears the blocked gate", not gate._blocked)
        world.delay_s = 0.0  # the follow-up action should finish inside the deadline
        follow = gate.dispatch(action("a-after"))
        check("dispatch works again after watcher settle", follow.outcome is serve.ActionOutcome.COMPLETED, follow)
    finally:
        gate.close()


def test_close_while_watcher_pending() -> None:
    world = SlowWorld(0.8)
    gate = new_gate(world, timeout_ns=20_000_000, cancel_confirm_s=0.01)
    timed_out = gate.dispatch(action("b-timeout"))
    check("second timeout result", timed_out.outcome is serve.ActionOutcome.TIMEOUT, timed_out)
    started = time.monotonic()
    gate.close()  # must not hang on the 0.8 s worker or raise from the watcher
    elapsed = time.monotonic() - started
    check("close() is bounded while watcher pending", elapsed < 3.0, elapsed)
    gate.close()  # idempotent
    check("close() is idempotent", True)


def test_concurrent_dispatch_threads() -> None:
    world = SlowWorld(0.02)
    gate = new_gate(world, timeout_ns=5_000_000_000, cancel_confirm_s=0.05)
    try:
        results: list[serve.ActionResult] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def worker(index: int) -> None:
            try:
                for n in range(5):
                    result = gate.dispatch(action(f"c-{index}-{n}"))
                    with guard:
                        results.append(result)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(
                target=worker,
                args=(i,),
                name=f"gate-concurrency-caller-{i}",
                daemon=True,
            )
            for i in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15.0)
        check("caller threads finished", all(not t.is_alive() for t in threads))
        check("caller threads raised nothing", not errors, errors)
        check("every call produced a result", len(results) == 20, len(results))
        completed = [r for r in results if r.outcome is serve.ActionOutcome.COMPLETED]
        rejected = [r for r in results if r.dispatch_state is serve.DispatchState.NOT_SENT]
        check(
            "each result is completed or a clean rejection",
            len(completed) + len(rejected) == 20,
            (len(completed), len(rejected)),
        )
        check(
            "runtime identities match dispatched completions",
            len(completed) == len(gate.identities),
            (len(completed), len(gate.identities)),
        )
        request_ids = [int(e["request_id"]) for e in gate.identities]
        check("request ids are unique", len(request_ids) == len(set(request_ids)), request_ids)
    finally:
        gate.close()


def test_bounded_recording() -> None:
    world = SlowWorld(0.0)
    gate = new_gate(world, timeout_ns=5_000_000_000, cancel_confirm_s=0.05, max_recorded_events=6)
    try:
        for n in range(12):
            result = gate.dispatch(action(f"d-{n}"))
            check(f"bounded run {n} completed", result.outcome is serve.ActionOutcome.COMPLETED, result)
        check("commands stay bounded", len(gate.commands) <= 6, len(gate.commands))
        check("responses stay bounded", len(gate.responses) <= 6, len(gate.responses))
        check("spans stay bounded", len(gate.spans) <= 6, len(gate.spans))
        check("identities stay bounded", len(gate.identities) == 6, len(gate.identities))
        check("newest identity kept", int(gate.identities[-1]["request_id"]) == 12, gate.identities)
        check("dispatch_spans alias is the same bound list", gate.dispatch_spans is gate.spans)
    finally:
        gate.close()


def main() -> int:
    if serve.WORKBENCH_IMPORT_ERROR is not None:
        print(f"[FAIL] Workbench imports unavailable: {serve.WORKBENCH_IMPORT_ERROR}")
        return 1
    if not (serve.DET_RUNNER.is_file() and os.access(serve.DET_RUNNER, os.X_OK)):
        print(f"[SKIP] det runner missing: {serve.DET_RUNNER}")
        return 0
    test_watcher_settles_while_caller_polls_and_dispatches()
    test_close_while_watcher_pending()
    test_concurrent_dispatch_threads()
    test_bounded_recording()
    print(f"gate concurrency: {checks} checks PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
