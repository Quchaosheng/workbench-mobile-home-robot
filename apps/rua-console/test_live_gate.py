#!/usr/bin/env python3
"""Live-gate checks: det SkillRuntime decides dispatch, not post-hoc replay.

Run with the Workbench venv from repo root:
    .venv/bin/python apps/rua-console/test_live_gate.py
Uses the real det_rt_skill_runner binary (env DET_SKILL_RUNNER or sibling repo
build/) and deterministic ScriptedProvider/ConsoleWorld only — no real robot.
"""

from __future__ import annotations

import itertools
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
import serve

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
        check(
            f"{scenario}: live mode labelled",
            r["execution_mode"] == "live" and rt["mode"] == "live" and rt["synthetic_timestamps"] is False,
        )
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
        check(
            f"{scenario}: RobotTrace report ok",
            r["robotrace"]["returncode"] == 0 and r["robotrace"]["stats"]["runs"] == 1,
        )
        phases = [e["phase"] for e in wb["trace"]["events"]]
        if scenario in ("table", "hidden"):
            check(
                f"{scenario}: live trace carries real dispatch phase",
                phases.count("dispatch") == len(wb["steps"]),
                phases,
            )
            for step_index in range(1, len(wb["steps"]) + 1):
                step_phases = [e["phase"] for e in wb["trace"]["events"] if e["step_id"] == f"decision-{step_index}"]
                check(
                    f"{scenario}: decision-{step_index} phase order",
                    step_phases == ["plan", "validate", "dispatch", "execute"],
                    step_phases,
                )
            events = wb["trace"]["events"]
            check(
                f"{scenario}: trace spans monotonic and non-overlapping",
                all(events[i]["end_ns"] <= events[i + 1]["ts_ns"] for i in range(len(events) - 1)),
                [(a["phase"], b["phase"]) for a, b in itertools.pairwise(events) if a["end_ns"] > b["ts_ns"]],
            )
            check(
                f"{scenario}: RobotTrace consumed dispatch spans",
                r["robotrace"]["returncode"] == 0 and r["robotrace"]["stats"]["events"] == len(events),
            )
        else:
            check(f"{scenario}: no actions, no dispatch span", "dispatch" not in phases, phases)
        if scenario == "table":
            kinds = [e["kind"] for e in rt["events"]]
            check(
                "table: real runtime events",
                kinds == ["Accepted", "Started", "Completed", "Accepted", "Started", "Completed"],
                kinds,
            )
            check(
                "table: command lines recorded",
                len(rt["command_lines"]) == 6 and rt["command_lines"][0].startswith("SUBMIT 1 2 "),
                rt["command_lines"],
            )
            check("table: events ordered by monotonic seq", [e["seq"] for e in rt["events"]] == list(range(1, 7)))
            check(
                "table: dispatch_spans record real monotonic segments",
                len(rt["dispatch_spans"]) == 2
                and all(
                    s["submit_ns"]
                    <= s["runtime_started_ns"]
                    <= s["adapter_started_ns"]
                    <= s["adapter_finished_ns"]
                    <= s["report_ns"]
                    for s in rt["dispatch_spans"]
                ),
                rt["dispatch_spans"],
            )
            check(
                "table: per-action request identity",
                all(
                    s["action_id"] == wb["steps"][i]["action_id"]
                    and s["request_id"] == wb["steps"][i]["skill_request_id"]
                    for i, s in enumerate(rt["dispatch_spans"])
                ),
                rt["dispatch_spans"],
            )
            dispatch_events = [e for e in wb["trace"]["events"] if e["phase"] == "dispatch"]
            check(
                "table: trace action_id joins Workbench action and det request",
                all(
                    e["action_id"] == wb["steps"][i]["action_id"] == rt["dispatch_spans"][i]["action_id"]
                    and rt["dispatch_spans"][i]["request_id"] == wb["steps"][i]["skill_request_id"]
                    and e["ts_ns"] == rt["dispatch_spans"][i]["runtime_started_ns"]
                    and e["end_ns"] == rt["dispatch_spans"][i]["adapter_started_ns"]
                    for i, e in enumerate(dispatch_events)
                ),
                dispatch_events,
            )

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
        policy_validator=PolicyValidator(
            registry, policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}
        ),
    )
    try:
        report = agent.run(
            goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="run-inner-fail"
        )
    finally:
        gate.close()
    check(
        "inner failure: Workbench no_progress", report.outcome.value == "no_progress" and not report.steps[0].succeeded
    )
    results = gate.responses[-1]["results"]
    check(
        "inner failure: det runtime reports Failed",
        [(x["state"], x["result_code"]) for x in results] == [("Failed", 1)],
        results,
    )
    check(
        "inner failure: gate identity recorded for action",
        len(gate.identities) == 1
        and gate.identities[0]["action_id"] == "rua:red_block->tray:run-inner-fail:decision-1",
        gate.identities,
    )

    # 3) A runner that refuses SUBMIT means the action never reaches the inner adapter.
    fd, fake = tempfile.mkstemp(suffix=".sh")
    os.close(fd)
    Path(fake).write_text(
        "#!/bin/sh\n"
        "while read -r line; do\n"
        '  echo \'{"ok":true,"status":"QueueFull","queued":8,"inflight":null,"new_events":[],"results":[]}\'\n'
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
            policy_validator=PolicyValidator(
                ToolRegistry(), policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}
            ),
        )
        report2 = agent2.run(
            goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="run-refused"
        )
        gate2.close()
        check("refused submit: inner adapter never called", world2.actions == [], world2.actions)
        check(
            "refused submit: not verified complete",
            report2.outcome.value != "verified_complete" and report2.completed is False,
            report2.outcome,
        )
        check(
            "refused submit: only SUBMIT was sent",
            len(gate2.commands) == 1 and gate2.commands[0].startswith("SUBMIT 1 2 "),
            gate2.commands,
        )
    finally:
        os.remove(fake)

    # 4) Deadline + cancellation confirmation: slow inner adapter with async_dispatch.
    import time

    class SlowWorld(serve.ConsoleWorld):
        def __init__(self, run_id: str, location: str | None, delay: float) -> None:
            super().__init__(run_id, location)
            self.delay = delay

        def dispatch(self, action):
            time.sleep(self.delay)
            return super().dispatch(action)

    def slow_run(delay: float, timeout_ns: int, confirm_s: float):
        world_s = SlowWorld("run-slow", "table", delay)
        gate_s = SkillRuntimeGate(
            world_s,
            str(serve.DET_RUNNER),
            skill_ids=serve.SKILL_IDS,
            timeout_ns=timeout_ns,
            async_dispatch=True,
            cancel_confirm_s=confirm_s,
        )
        reg = ToolRegistry()
        agent_s = RobotUseAgent(
            provider=serve.ScriptedProvider("tabletop"),
            observer=world_s,
            adapter=gate_s,
            registry=reg,
            policy_validator=PolicyValidator(
                reg, policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()}
            ),
        )
        t0 = time.monotonic()
        report = agent_s.run(
            goal=serve.GOAL, target_id=serve.TARGET, destination_id=serve.DESTINATION, run_id="run-slow"
        )
        elapsed = time.monotonic() - t0
        results = gate_s.responses[-1]["results"]
        events = [e["kind"] for e in gate_s.events()]
        commands = list(gate_s.commands)
        gate_s.close()
        return report, elapsed, results, events, commands

    # Deadline + cancel request, inner action ends during grace with a completion:
    # CANCEL -> CancelDelivered -> REPORT COMPLETED -> Completed (late), Workbench succeeded.
    report, elapsed, results, events, commands = slow_run(0.16, 100_000_000, 0.3)
    check("late completion: bounded wall time", elapsed < 0.6, elapsed)
    check("late completion: CANCEL sent", any(c.startswith("CANCEL 1 ") for c in commands), commands)
    check(
        "late completion: exact runtime event sequence",
        events[:5] == ["Accepted", "Started", "CancelRequested", "CancelDelivered", "Completed"],
        events,
    )
    check(
        "late completion: runtime Completed result_code 0, cancel_cause kept as Deadline",
        [(r["state"], r["cancel_cause"], r["result_code"]) for r in results][:1] == [("Completed", "Deadline", 0)],
        results,
    )
    check(
        "late completion: Workbench first step succeeded, never cancelled",
        report.steps[0].execution_state == "succeeded" and report.steps[0].succeeded is True,
        [(st.execution_state, st.detail) for st in report.steps],
    )
    check(
        "late completion: REPORT COMPLETED sent, never REPORT CANCELED",
        any(c.split()[1:4] == ["1", "COMPLETED", "0"] for c in commands if c.startswith("REPORT "))
        and not any(c.split()[1:3] == ["1", "CANCELED"] for c in commands if c.startswith("REPORT ")),
        commands,
    )

    # Unconfirmed stop: no terminal report, runtime stays CancelRequested, Workbench records timed_out.
    report, elapsed, results, events, commands = slow_run(0.4, 120_000_000, 0.05)
    check("timeout unconfirmed: bounded wall time", elapsed < 0.7, elapsed)
    check("timeout unconfirmed: no terminal REPORT sent", not any(c.startswith("REPORT ") for c in commands), commands)
    check(
        "timeout unconfirmed: runtime fail-closed (no result)",
        results == [] and events[:4] == ["Accepted", "Started", "CancelRequested", "CancelDelivered"],
        (results, events),
    )
    check(
        "timeout unconfirmed: Workbench records timed_out",
        any(st.execution_state == "timed_out" and st.detail == "action_timed_out" for st in report.steps),
        [(st.execution_state, st.detail) for st in report.steps],
    )

    # The timed-out worker keeps running; Workbench and runtime both stay unconfirmed.
    check(
        "timeout unconfirmed: no completed steps, report not complete",
        not any(st.succeeded for st in report.steps) and not report.completed,
        ([(st.execution_state, st.detail) for st in report.steps], report.outcome.value),
    )

    # 5) Cross-repository chain: one Workbench run -> det runner events -> RoboTrace Perfetto,
    #    joined by the shared run_id / action_id / request_id without relying on order alone.
    import json as _json

    r = serve.run_live("table")
    wb, rt, rbt = r["workbench"], r["runtime"], r["robotrace"]
    run_id = r["run_id"]
    steps = wb["steps"]
    check(
        "xrepo: same run_id in Workbench, trace and Perfetto",
        run_id in rbt["trace_text"]
        and all(e["run_id"] == run_id for e in wb["trace"]["events"])
        and rbt["stats"]["runs"] == 1,
    )
    check(
        "xrepo: one det request per Workbench step, ids unique",
        len(rt["dispatch_spans"]) == len(steps) == 2 and len({s["request_id"] for s in rt["dispatch_spans"]}) == 2,
        rt["dispatch_spans"],
    )
    by_action = {s["action_id"]: s for s in rt["dispatch_spans"]}
    check(
        "xrepo: every Workbench action has a det span and a runtime result",
        all(
            st["action_id"] in by_action and st["skill_request_id"] == by_action[st["action_id"]]["request_id"]
            for st in steps
        ),
        steps,
    )
    results = {x["request_id"]: x for x in rt["results"]}
    check(
        "xrepo: det results join back to Workbench steps and agree",
        all(st["succeeded"] == (results[st["skill_request_id"]]["state"] == "Completed") for st in steps),
        (steps, rt["results"]),
    )
    perfetto = rbt["trace"]
    slices = [e for e in perfetto["traceEvents"] if e.get("ph") == "X"]
    check(
        "xrepo: Perfetto slices carry the same action_id/step_id/run_id",
        all(
            e["args"]["run_id"] == run_id
            and (
                (e["args"]["step_id"].startswith("decision-") and e["args"]["action_id"] in by_action)
                or (e["args"]["step_id"].startswith("observe-") and e["args"]["action_id"] == "none")
            )
            for e in slices
        ),
        slices[:2],
    )
    check(
        "xrepo: every started det action has a Perfetto dispatch slice",
        len([e for e in slices if e["args"]["phase"] == "dispatch"]) == len(rt["dispatch_spans"]) == 2,
    )
    check(
        "xrepo: dispatch slices use gate timestamps exactly (ns args)",
        all(
            int(e["args"]["start_ns"]) == by_action[e["args"]["action_id"]]["runtime_started_ns"]
            and int(e["args"]["end_ns"]) == by_action[e["args"]["action_id"]]["adapter_started_ns"]
            for e in slices
            if e["args"]["phase"] == "dispatch"
        ),
    )
    artifacts = r["artifacts"]
    check(
        "xrepo: artifacts are self-consistent NDJSON/JSON",
        _json.loads(_json.dumps(artifacts["workbench_report"]["text"])) == artifacts["workbench_report"]["text"]
        and len(artifacts["agent_trace"]["text"].strip().splitlines()) == len(wb["trace"]["events"])
        and len(artifacts["det_runtime"]["text"].strip().splitlines()) == len(rt["responses"])
        and _json.loads(artifacts["perfetto"]["text"])["traceEvents"] == perfetto["traceEvents"],
    )
    check(
        "xrepo: robotrace report counts match trace",
        rbt["report"].count("run ") >= 0 and rbt["stats"]["steps"] == 5 and rbt["returncode"] == 0,
        rbt["stats"],
    )

    print(f"live gate: {checks} checks PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
