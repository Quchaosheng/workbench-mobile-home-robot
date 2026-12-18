#!/usr/bin/env python3
"""Live-gate checks: det SkillRuntime decides dispatch, not post-hoc replay.

Run with the Workbench venv from repo root:
    .venv/bin/python apps/rua-console/test_live_gate.py
Uses the real det_rt_skill_runner binary (env DET_SKILL_RUNNER or sibling repo
build/) and deterministic ScriptedProvider/ConsoleWorld only — no real robot.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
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
import serve  # noqa: E402

checks = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global checks
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    checks += 1
    print(f"[PASS] {name}")


def main() -> int:
    if serve.WORKBENCH_IMPORT_ERROR is not None:
        print(f"[FAIL] Workbench imports unavailable: {serve.WORKBENCH_IMPORT_ERROR}")
        return 1
    if not (serve.DET_RUNNER.is_file() and os.access(serve.DET_RUNNER, os.X_OK)):
        print(f"[SKIP] det runner missing: {serve.DET_RUNNER}")
        return 0

    # 1) Every scenario: live mode gates before inner dispatch and matches Workbench verdicts.
    expected = {
        "table": ("verified_complete", [("Completed", 0), ("Completed", 0)]),
        "tray": ("verified_complete", []),
        "hidden": ("no_progress", [("Completed", 0)]),
        "wrong_action": ("rejected", []),
        "claim": ("rejected", []),
    }
    for scenario, (outcome, results) in expected.items():
        r = serve.run_live(scenario)
        rt = r["runtime"]
        wb = r["workbench"]
        check(f"{scenario}: live outcome", wb["outcome"] == outcome, wb["outcome"])
        check(f"{scenario}: live mode labelled", r["execution_mode"] == "live" and rt["mode"] == "live" and rt["synthetic_timestamps"] is False)
        check(
            f"{scenario}: runtime terminal results match Workbench",
            [(x["state"], x["result_code"]) for x in rt["results"]] == results,
            rt["results"],
        )
        check(
            f"{scenario}: one request_id per dispatched Workbench action",
            [s.get("skill_request_id") for s in wb["steps"]] == list(range(1, len(wb["steps"]) + 1)),
            wb["steps"],
        )
        check(f"{scenario}: RobotTrace report ok", r["robotrace"]["returncode"] == 0 and r["robotrace"]["stats"]["runs"] == 1)
        if scenario == "table":
            kinds = [e["kind"] for e in rt["events"]]
            check("table: real runtime events", kinds == ["Accepted", "Started", "Completed", "Accepted", "Started", "Completed"], kinds)
            check("table: command lines recorded", len(rt["command_lines"]) == 6 and rt["command_lines"][0].startswith("SUBMIT 1 2 "), rt["command_lines"])
            check("table: events ordered by monotonic seq", [e["seq"] for e in rt["events"]] == list(range(1, 7)))

    # 2) Inner dispatch failure must reach the runtime as Failed (not Completed).
    world = serve.ConsoleWorld("run-inner-fail", "table", fail_once=("grasp",))
    provider = serve.ScriptedProvider("tabletop")
    from workbench_agent_runtime import RobotUseAgent
    from workbench_agent_runtime.policy_validator import PolicyValidator
    from workbench_agent_runtime.skill_runtime_gate import SkillRuntimeGate
    from workbench_agent_runtime.tool_registry import ToolRegistry

    gate = SkillRuntimeGate(world, str(serve.DET_RUNNER), skill_ids=serve.SKILL_IDS)
    registry = ToolRegistry()
    agent = RobotUseAgent(
        provider=provider,
        observer=world,
        adapter=gate,
        registry=registry,
        policy_validator=PolicyValidator(registry, policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}),
    )
    try:
        report = agent.run(goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="run-inner-fail")
    finally:
        gate.close()
    check("inner failure: Workbench no_progress", report.outcome.value == "no_progress" and not report.steps[0].succeeded)
    results = gate.responses[-1]["results"]
    check(
        "inner failure: det runtime reports Failed",
        [(x["state"], x["result_code"]) for x in results] == [("Failed", 1)],
        results,
    )
    check(
        "inner failure: gate identity recorded for action",
        len(gate.identities) == 1 and gate.identities[0]["action_id"] == "rua:red_block->tray:run-inner-fail:decision-1",
        gate.identities,
    )

    # 3) A runner that refuses SUBMIT means the action never reaches the inner adapter.
    fd, fake = tempfile.mkstemp(suffix=".sh")
    os.close(fd)
    Path(fake).write_text(
        "#!/bin/sh\n"
        "while read -r line; do\n"
        "  echo '{\"ok\":true,\"status\":\"QueueFull\",\"queued\":8,\"inflight\":null,\"new_events\":[],\"results\":[]}'\n"
        "done\n",
        encoding="utf-8",
    )
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
    try:
        world2 = serve.ConsoleWorld("run-refused", "table")
        gate2 = SkillRuntimeGate(world2, fake, skill_ids=serve.SKILL_IDS)
        agent2 = RobotUseAgent(
            provider=serve.ScriptedProvider("tabletop"),
            observer=world2,
            adapter=gate2,
            registry=ToolRegistry(),
            policy_validator=PolicyValidator(ToolRegistry(), policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}),
        )
        report2 = agent2.run(goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="run-refused")
        gate2.close()
        check("refused submit: inner adapter never called", world2.actions == [], world2.actions)
        check("refused submit: not verified complete", report2.outcome.value != "verified_complete" and report2.completed is False, report2.outcome)
        check("refused submit: only SUBMIT was sent", len(gate2.commands) == 1 and gate2.commands[0].startswith("SUBMIT 1 2 "), gate2.commands)
    finally:
        os.remove(fake)

    print(f"live gate: {checks} checks PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
