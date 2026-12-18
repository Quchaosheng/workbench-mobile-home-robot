#!/usr/bin/env python3
"""Deterministic fault-injection matrix across the live SkillRuntimeGate chain.

Uses the real det_rt_skill_runner binary and fake worlds/providers only (no robot,
no LLM).  Each row injects one fault and checks the observable outcome on BOTH
sides (Workbench report + det runtime state):

| fault                         | Workbench            | det runtime                       |
|-------------------------------|----------------------|-----------------------------------|
| inner grasp fails once        | grasp step failed    | result Failed code 1              |
| slow inner (timeout, no ack)  | step timed_out       | no terminal result (CancelRequested) |
| slow inner (timeout, acked)   | step cancelled       | Expired/Deadline code 1           |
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
):
    from workbench_agent_runtime import RobotUseAgent
    from workbench_agent_runtime.policy_validator import PolicyValidator
    from workbench_agent_runtime.skill_runtime_gate import SkillRuntimeGate
    from workbench_agent_runtime.tool_registry import ToolRegistry

    class World(serve.ConsoleWorld):
        def dispatch(self, action):
            if delay:
                time.sleep(delay)
            return super().dispatch(action)

    world = World("fault-run", serve.SCENARIOS[scenario]["initial_location"])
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
        "timeout unconfirmed: runtime CancelRequested, no result",
        results == [] and "CancelRequested" in kinds and "CancelDelivered" in kinds,
        (results, kinds),
    )
    check("timeout unconfirmed: no REPORT sent", not any(c.startswith("REPORT ") for c in gate.commands), gate.commands)

    # 3) timeout with confirmation within grace period: Expired(Deadline) + Workbench cancelled.
    report, world, gate, results = run_fault("table", delay=0.15, timeout_ns=100_000_000, confirm_s=0.4)
    kinds = [e["kind"] for e in gate.events()]
    check(
        "timeout confirmed: runtime Expired/Deadline",
        all((r["state"], r["cancel_cause"], r["result_code"]) == ("Expired", "Deadline", 1) for r in results)
        and results != [],
        results,
    )
    check(
        "timeout confirmed: Workbench cancelled",
        any(st.execution_state == "cancelled" for st in report.steps)
        and kinds[:5] == ["Accepted", "Started", "CancelRequested", "CancelDelivered", "Expired"],
        (kinds, [(st.execution_state, st.detail) for st in report.steps]),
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
