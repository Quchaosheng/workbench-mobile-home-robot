#!/usr/bin/env python3
"""Deterministic fault-injection matrix across the live SkillRuntimeGate chain.

Uses the real det_rt_skill_runner binary and fake worlds/providers only (no robot,
no LLM).  Each row injects one fault and checks the observable outcome on BOTH
sides (Workbench report + det runtime state):

| fault                         | Workbench            | det runtime                       |
|-------------------------------|----------------------|-----------------------------------|
| inner grasp fails once        | grasp step failed    | result Failed code 1              |
| slow inner finishes in grace  | steps succeeded      | result Completed, cancel_cause Deadline (late) |
| slow inner still running     | step timed_out       | no terminal result (CancelRequested) |
| inner returns canceled        | step cancelled       | Expired/Deadline code 1           |
| inner raises in grace         | step failed (adapter_exception) | Failed code 2          |
| runner rejects SUBMIT         | not verified         | inner adapter never called        |
| provider invalid tool         | rejected, 0 steps    | 0 requests                        |
| model claims completion       | rejected, 0 steps    | 0 requests                        |

Run: .venv/bin/python apps/rua-console/test_fault_matrix.py
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO = APP_DIR.parent.parent
sys.path[:0] = [str(APP_DIR)]
import serve

checks = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global checks
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    checks += 1
    print(f"[PASS] {name}")


def run_fault(
    scenario: str,
    *,
    delay: float = 0.0,
    timeout_ns: int | None = None,
    confirm_s: float = 0.05,
    runner: str | None = None,
    mode: str = "grab",
    fail_once: tuple[str, ...] = (),
):
    from workbench_agent_runtime import RobotUseAgent
    from workbench_agent_runtime.policy_validator import PolicyValidator
    from workbench_agent_runtime.skill_runtime_gate import SkillRuntimeGate
    from workbench_agent_runtime.tool_registry import ToolRegistry

    class World(serve.ConsoleWorld):
        def dispatch(self, action):
            if delay:
                time.sleep(delay)
            if mode == "raise":
                raise RuntimeError("simulated executor fault")
            if mode == "canceled":
                from workbench_contracts import ActionOutcome, ActionResult, DeviceState, DispatchState

                self.actions.append(action.action_type.value)
                stamp = serve._iso_now()
                return ActionResult(
                    result_id=f"result-{action.action_id}",
                    action_id=action.action_id,
                    run_id=self.run_id,
                    outcome=ActionOutcome.CANCELED,
                    dispatch_state=DispatchState.SENT,
                    device_state=DeviceState.STOPPED,
                    started_at=stamp,
                    ended_at=stamp,
                    evidence_refs=["fault-world:cooperative-cancel"],
                )
            return super().dispatch(action)

    world = World("fault-run", serve.SCENARIOS[scenario]["initial_location"], fail_once=fail_once)
    gate = (
        SkillRuntimeGate(
            world,
            str(serve.DET_RUNNER),
            skill_ids=serve.SKILL_IDS,
            timeout_ns=timeout_ns,
            async_dispatch=timeout_ns is not None,
            cancel_confirm_s=confirm_s,
        )
        if runner is None
        else SkillRuntimeGate(world, runner, skill_ids=serve.SKILL_IDS)
    )
    reg = ToolRegistry()
    agent = RobotUseAgent(
        provider=serve.ScriptedProvider(serve.SCENARIOS[scenario]["provider"]),
        observer=world,
        adapter=gate,
        registry=reg,
        policy_validator=PolicyValidator(
            reg, policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}
        ),
    )
    try:
        report = agent.run(
            goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="fault-run"
        )
    finally:
        gate.close()
    results = gate.responses[-1]["results"] if gate.responses else []
    return report, world, gate, results


def main() -> int:
    if serve.WORKBENCH_IMPORT_ERROR is not None:
        print(f"[FAIL] Workbench imports unavailable: {serve.WORKBENCH_IMPORT_ERROR}")
        return 1
    if not (serve.DET_RUNNER.is_file() and os.access(serve.DET_RUNNER, os.X_OK)):
        print(f"[SKIP] det runner missing: {serve.DET_RUNNER}")
        return 0

    # 1) inner action failure propagates as Failed(1), not Completed.
    from workbench_agent_runtime import RobotUseAgent
    from workbench_agent_runtime.policy_validator import PolicyValidator
    from workbench_agent_runtime.skill_runtime_gate import SkillRuntimeGate
    from workbench_agent_runtime.tool_registry import ToolRegistry

    world = serve.ConsoleWorld("fail-run", "table", fail_once=("grasp",))
    gate = SkillRuntimeGate(world, str(serve.DET_RUNNER), skill_ids=serve.SKILL_IDS)
    reg = ToolRegistry()
    agent = RobotUseAgent(
        provider=serve.ScriptedProvider("tabletop"),
        observer=world,
        adapter=gate,
        registry=reg,
        policy_validator=PolicyValidator(
            reg, policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}
        ),
    )
    try:
        report = agent.run(goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="fail-run")
    finally:
        gate.close()
    results = gate.responses[-1]["results"]
    check(
        "inner failure: Workbench not complete",
        not report.completed and any(st.execution_state == "failed" for st in report.steps),
        report.outcome,
    )
    check(
        "inner failure: det reports Failed(1)",
        [(r["state"], r["result_code"]) for r in results] == [("Failed", 1)],
        results,
    )

    # 2) timeout without confirmation: no terminal report, runtime CancelRequested, Workbench timed_out.
    report, world, gate, results = run_fault("table", delay=0.35, timeout_ns=120_000_000, confirm_s=0.05)
    kinds = [e["kind"] for e in gate.events()]
    check(
        "timeout unconfirmed: Workbench timed_out",
        any(st.execution_state == "timed_out" for st in report.steps),
        [(st.execution_state, st.detail) for st in report.steps],
    )
    check(
        "timeout unconfirmed: runtime was asked to cancel",
        "CancelRequested" in kinds and "CancelDelivered" in kinds,
        (results, kinds),
    )
    check(
        "timeout unconfirmed: never reports a false CANCELED/Expired result",
        all(r["state"] not in ("Canceled", "Expired") for r in results)
        and not any(c.startswith("REPORT 1 CANCELED") for c in gate.commands),
        (results, gate.commands),
    )
    # The action keeps running after the gate returned. While it runs, the gate
    # must refuse further dispatches. If the gate is still open when the worker
    # ends, the late COMPLETED result may be reported truthfully; if the run has
    # already closed the gate, no REPORT is sent.
    time.sleep(0.35)
    check(
        "timeout unconfirmed: no concurrent second dispatch",
        world.actions == ["grasp"] and sum(c.startswith("SUBMIT ") for c in gate.commands) == 1,
        (world.actions, gate.commands),
    )
    check(
        "timeout unconfirmed: late finish is never reported as CANCELED/Expired",
        all(c.startswith("REPORT 1 COMPLETED 0 ") for c in gate.commands if c.startswith("REPORT "))
        and all(
            r["state"] not in ("Canceled", "Expired") for r in (gate.responses[-1]["results"] if gate.responses else [])
        ),
        (gate.commands, gate.responses[-1]["results"] if gate.responses else []),
    )
    check(
        "timeout unconfirmed: Workbench stays unconfirmed after late finish",
        not report.completed,
        report.outcome.value,
    )

    # 3) deadline hits, CANCEL is sent, and the inner action ends during the grace
    #    wait. The gate must report what the adapter actually did: a completion
    #    stays Completed (flagged late), never CANCELED / Expired.
    report, world, gate, results = run_fault("table", delay=0.15, timeout_ns=100_000_000, confirm_s=0.4)
    kinds = [e["kind"] for e in gate.events()]
    deadlines = {int(c.split()[1]): int(c.split()[3]) for c in gate.commands if c.startswith("SUBMIT ")}
    check(
        "late completion: runtime Completed, not Expired",
        [(r["request_id"], r["state"], r["result_code"]) for r in results]
        == [(1, "Completed", 0), (2, "Completed", 0)],
        results,
    )
    check(
        "late completion: cancel requested before completion won, finished after deadline",
        kinds[:5] == ["Accepted", "Started", "CancelRequested", "CancelDelivered", "Completed"]
        and all(r["cancel_cause"] == "Deadline" and r["finished_ns"] >= deadlines[r["request_id"]] for r in results),
        (kinds, results, deadlines),
    )
    check(
        "late completion: REPORT COMPLETED sent, never REPORT CANCELED",
        [c.split()[1:3] for c in gate.commands if c.startswith("REPORT ")] == [["1", "COMPLETED"], ["2", "COMPLETED"]],
        gate.commands,
    )
    check(
        "late completion: Workbench steps succeeded and world agrees",
        world.location == serve.DESTINATION
        and world.actions == ["grasp", "place"]
        and report.outcome.value == "verified_complete"
        and all(st.execution_state == "succeeded" for st in report.steps),
        (world.location, world.actions, report.outcome.value, [(st.execution_state, st.detail) for st in report.steps]),
    )
    check(
        "late completion: spans flagged late with real adapter finish time",
        len(gate.spans) == 2
        and all(s["late"] is True and s["adapter_finished_ns"] >= deadlines[int(s["request_id"])] for s in gate.spans),
        gate.spans,
    )

    # 3b) late failure during grace: actual ActionResult FAILED -> REPORT FAILED, runtime Failed.
    report, world, gate, results = run_fault(
        "table", delay=0.15, timeout_ns=100_000_000, confirm_s=0.4, fail_once=("grasp",)
    )
    check(
        "late failure: runtime Failed code 1, Workbench failed",
        [(r["state"], r["result_code"]) for r in results][:1] == [("Failed", 1)]
        and all(st.execution_state == "failed" for st in report.steps)
        and not report.completed,
        (results, [(st.execution_state, st.detail) for st in report.steps]),
    )
    check(
        "late failure: spans flagged late",
        gate.spans != [] and all(s["late"] is True for s in gate.spans),
        gate.spans,
    )

    # 3c) inner adapter exception during grace: REPORT FAILED code 2, Workbench adapter_exception.
    report, world, gate, results = run_fault("table", delay=0.15, timeout_ns=100_000_000, confirm_s=0.4, mode="raise")
    check(
        "late exception: runtime Failed code 2, Workbench failed with adapter_exception",
        [(r["state"], r["result_code"]) for r in results][:1] == [("Failed", 2)]
        and any(st.execution_state == "failed" and st.detail == "adapter_exception" for st in report.steps)
        and not report.completed,
        (results, [(st.execution_state, st.detail) for st in report.steps]),
    )
    check(
        "late exception: REPORT FAILED code 2 sent",
        any(c.startswith("REPORT ") and c.split()[1:4] == ["1", "FAILED", "2"] for c in gate.commands),
        gate.commands,
    )

    # 3d) the inner adapter itself confirms it stopped (returns CANCELED during grace):
    #     only then is REPORT CANCELED sent -> runtime Expired(Deadline), Workbench cancelled.
    report, world, gate, results = run_fault(
        "table", delay=0.15, timeout_ns=100_000_000, confirm_s=0.4, mode="canceled"
    )
    check(
        "confirmed cancel: runtime Expired/Deadline code 1",
        [(r["state"], r["cancel_cause"], r["result_code"]) for r in results][:1] == [("Expired", "Deadline", 1)],
        results,
    )
    check(
        "confirmed cancel: Workbench cancelled with action_cancelled",
        any(st.execution_state == "cancelled" and st.detail == "action_cancelled" for st in report.steps)
        and not report.completed,
        [(st.execution_state, st.detail) for st in report.steps],
    )
    check(
        "confirmed cancel: REPORT CANCELED code 1 sent and span late",
        any(c.startswith("REPORT ") and c.split()[1:4] == ["1", "CANCELED", "1"] for c in gate.commands)
        and gate.spans != []
        and all(s["late"] is True for s in gate.spans),
        (gate.commands, gate.spans),
    )

    # 4) runner refuses SUBMIT: inner adapter never called, Workbench not complete.
    fd, fake = tempfile.mkstemp(suffix=".sh")
    os.close(fd)
    reply = '{"ok":true,"status":"QueueFull","queued":8,"inflight":null,"new_events":[],"results":[]}'
    Path(fake).write_text(
        "#!/bin/sh\nwhile read -r l; do echo '" + reply + "'; done\n",
        encoding="utf-8",
    )
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
    try:
        report, world, gate, results = run_fault("table", runner=fake)
        check("submit refused: inner adapter never called", world.actions == [], world.actions)
        check(
            "submit refused: no terminal result, not complete",
            results == [] and not report.completed,
            (results, report.outcome),
        )
    finally:
        os.remove(fake)

    # 5) Workbench-side gates still stop invalid proposals before the runtime sees anything.
    for scenario in ("wrong_action", "claim"):
        r = serve.run_live(scenario)
        check(
            f"{scenario}: rejected before det runtime",
            r["workbench"]["outcome"] == "rejected" and r["runtime"]["responses"] == [] and r["runtime"]["starts"] == 0,
            (r["workbench"]["outcome"], r["runtime"]["responses"]),
        )

    print(f"fault matrix: {checks} checks PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
