#!/usr/bin/env python3
"""RUA / CUA Console backend: runs the three local repositories together.

Endpoints:
  GET  /api/health        component / binary readiness
  GET  /api/evidence      archived local experiment evidence
  POST /api/run           Workbench RUA loop + det SkillRuntime + RoboTraceOpt CLI
  POST /api/runtime/run   real det C++ SkillRuntime CUA/RUA queue case

The HTTP server itself only uses the standard library. Workbench's Python
packages need pydantic (see the repository's `.venv`); the C++ runner and
RoboTrace CLI are invoked as real subprocesses, never reimplemented in JS.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from run_mode import (
    CONSOLE_MODES,
    ProductionModeBlocked,
    ensure_mode_allowed,
    mode_payload,
    resolve_mode,
)

APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parent.parent
WORKSPACE = REPO_ROOT.parent
ACTIVE_PYTHON = sys.executable

# Make the Workbench packages importable without installing the monorepo.
for rel in (
    "libs/contracts",
    "libs/application",
    "libs/kernel",
    "libs/hardware",
    "libs/task_utils",
    "services/agent_runtime",
    "services/world_model",
    "services/perception",
    "services/backend",
    "firmware/virtual_mcu",
):
    path = str(REPO_ROOT / rel)
    if path not in sys.path:
        sys.path.insert(0, path)

WORKBENCH_IMPORT_ERROR: str | None = None
try:
    from workbench_agent_runtime import (
        AgentTraceRecorder,
        EnvironmentObservation,
        RobotUseAgent,
    )
    from workbench_agent_runtime.policy_validator import PolicyValidator
    from workbench_agent_runtime.skill_runtime_gate import SkillRuntimeGate
    from workbench_agent_runtime.tool_registry import ToolRegistry
    from workbench_contracts import (
        ActionOutcome,
        ActionResult,
        ActionType,
        DeviceState,
        DispatchState,
    )
except Exception as exc:  # noqa: BLE001  # pragma: no cover - dependency error path
    WORKBENCH_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

GOAL = "Put the red block from the table into the tray."
TARGET = "red_block"
DESTINATION = "tray"
SKILL_IDS = {
    "observe": 1,
    "grasp": 2,
    "place": 3,
    "ask_confirm": 4,
    "express": 5,
    "navigate": 6,
    "open": 7,
    "close": 8,
    "stop": 9,
    "cua_update_order": 101,
}
SKILL_NAMES = {value: key for key, value in SKILL_IDS.items()}

SCENARIOS: dict[str, dict[str, Any]] = {
    "table": {
        "label": "目标在桌面",
        "action": "从桌面抓取并放入托盘",
        "initial_location": "table",
        "provider": "tabletop",
    },
    "tray": {
        "label": "目标已在托盘",
        "action": "无需执行动作，独立观测直接确认",
        "initial_location": "tray",
        "provider": "tabletop",
    },
    "hidden": {
        "label": "目标不可见",
        "action": "允许一次试探性 observe，重复无效则停止",
        "initial_location": None,
        "provider": "tabletop",
    },
    "wrong_action": {
        "label": "故障注入：未夹持先放置",
        "action": "模型在目标还在桌面时提议 place",
        "initial_location": "table",
        "provider": "wrong_action",
    },
    "claim": {
        "label": "故障注入：模型自称完成",
        "action": "模型在提议夹带 done 字段",
        "initial_location": "table",
        "provider": "claim",
    },
}

ROBOTRACE_CLI = Path(os.environ.get("ROBOTRACE_CLI", str(WORKSPACE / "RoboTraceOpt-v3" / "build" / "rtopt_cli")))
DET_RUNNER = Path(
    os.environ.get("DET_SKILL_RUNNER", str(WORKSPACE / "det-embodied-rt" / "build" / "det_rt_skill_runner"))
)


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _component_state() -> dict[str, dict[str, Any]]:
    det_ok = DET_RUNNER.is_file() and os.access(DET_RUNNER, os.X_OK)
    trace_ok = ROBOTRACE_CLI.is_file() and os.access(ROBOTRACE_CLI, os.X_OK)
    return {
        "workbench": {
            "ok": WORKBENCH_IMPORT_ERROR is None,
            "label": "Workbench · RobotUseAgent",
            "detail": WORKBENCH_IMPORT_ERROR or "RobotUseAgent / ToolRegistry / PolicyValidator / AgentTraceRecorder",
        },
        "det": {
            "ok": det_ok,
            "label": "det-embodied-rt · SkillRuntime",
            "detail": str(DET_RUNNER) if det_ok else f"missing executable: {DET_RUNNER}",
        },
        "robotrace": {
            "ok": trace_ok,
            "label": "RoboTraceOpt · rtopt_cli",
            "detail": str(ROBOTRACE_CLI) if trace_ok else f"missing executable: {ROBOTRACE_CLI}",
        },
    }


def health_payload() -> dict[str, Any]:
    components = _component_state()
    console_mode = mode_payload(resolve_mode())
    return {
        "ok": all(item["ok"] for item in components.values()) and console_mode["blocked"] is False,
        "python": sys.version.split()[0],
        "components": components,
        "console_mode": console_mode,
        "timestamp": _iso_now(),
    }


class ScriptedProvider:
    name = "scripted-console"
    model = "deterministic-tabletop-v1"

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.last_call: dict[str, object] = {}
        self.calls = 0

    def propose_tool(self, context: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        observation = context["observation"]
        if self.mode == "claim":
            return {
                "action_type": "grasp",
                "target_id": TARGET,
                "parameters": {},
                "done": True,
            }
        if self.mode == "wrong_action":
            return {
                "action_type": "place",
                "target_id": TARGET,
                "parameters": {"destination_id": DESTINATION},
            }
        location = observation.get("location")
        if not observation.get("visible"):
            return {
                "action_type": "observe",
                "target_id": TARGET,
                "parameters": {"attributes": ["presence"]},
            }
        if location == "gripper":
            return {
                "action_type": "place",
                "target_id": TARGET,
                "parameters": {"destination_id": DESTINATION},
            }
        if location == "table":
            return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
        return {
            "action_type": "observe",
            "target_id": TARGET,
            "parameters": {"attributes": ["presence"]},
        }


class ConsoleWorld:
    """Deterministic tabletop executor + independent observer for the console."""

    def __init__(self, run_id: str, initial_location: str | None, fail_once: tuple[str, ...] = ()) -> None:
        self.run_id = run_id
        self.location = initial_location
        self.actions: list[str] = []
        self.observations = 0
        self.fail_once = set(fail_once)

    def observe(self, target_id: str) -> EnvironmentObservation:
        self.observations += 1
        visible = self.location is not None
        confidence = 0.99 if visible else 0.31
        return EnvironmentObservation(target_id, self.location, confidence)

    def dispatch(self, action: Any) -> Any:
        self.actions.append(action.action_type.value)
        succeeded = True
        if action.action_type.value in self.fail_once:
            self.fail_once.discard(action.action_type.value)
            succeeded = False
        elif action.action_type is ActionType.GRASP:
            if self.location == "table":
                self.location = "gripper"
            else:
                succeeded = False
        elif action.action_type is ActionType.PLACE:
            if self.location == "gripper" and action.parameters.get("destination_id") == DESTINATION:
                self.location = DESTINATION
            else:
                succeeded = False
        elif action.action_type is ActionType.OBSERVE:
            pass
        else:
            succeeded = False

        timestamp = _iso_now()
        return ActionResult(
            result_id=f"result-{action.action_id}",
            action_id=action.action_id,
            run_id=self.run_id,
            outcome=ActionOutcome.COMPLETED if succeeded else ActionOutcome.FAILED,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.CONFIRMED if succeeded else DeviceState.REJECTED,
            started_at=timestamp,
            ended_at=timestamp,
            entity_id=action.target_id,
            resulting_location=self.location,
            evidence_refs=[f"console-world:observation:{self.observations}"],
        )


def _serialize_observation(obs: Any) -> dict[str, Any] | None:
    return None if obs is None else obs.as_dict()


def _serialize_workbench_report(
    report: Any,
    world: ConsoleWorld,
    provider: ScriptedProvider,
    live_requests: dict[str, Any] | None = None,
) -> dict[str, Any]:
    steps = []
    for step in report.steps:
        steps.append(
            {
                "decision": step.decision,
                "action_id": step.action.action_id,
                "action_type": step.action.action_type.value,
                "target_id": step.action.target_id,
                "parameters": dict(step.action.parameters),
                "execution_state": step.execution_state,
                "succeeded": step.succeeded,
                "detail": step.detail,
                "observation_after": _serialize_observation(step.observation_after),
                **(
                    {"skill_request_id": (live_requests or {}).get("by_action", {}).get(step.action.action_id)}
                    if live_requests is not None
                    else {}
                ),
            }
        )
    return {
        "outcome": report.outcome.value,
        "reason": report.reason_code.value,
        "detail": report.detail,
        "completed": report.completed,
        "decisions": report.decisions,
        "tool_calls": report.tool_calls,
        "verification_status": report.verification_status.value,
        "observation": _serialize_observation(report.observation),
        "steps": steps,
        "executor_actions": list(world.actions),
        "provider_model": f"scripted-console/{provider.model}",
        "provider_calls": provider.calls,
        "independent_observations": world.observations,
    }


def _command_lines_for_steps(steps: list[dict[str, Any]]) -> list[str]:
    """Replay Workbench-dispatched actions as RUA SkillRequests in the real C++ runtime.

    This is a post-execution REPLAY with synthetic monotonic timestamps, not live
    dispatch: the C++ runtime neither gates nor times the Workbench action.  Each
    step's observed outcome is preserved (success -> COMPLETED, otherwise FAILED /
    CANCELED) so the two components never contradict each other on the same action.
    """
    commands: list[str] = []
    now_ns = 1_000_000
    for index, step in enumerate(steps, start=1):
        skill_id = SKILL_IDS.get(step["action_type"], 0)
        deadline = now_ns + 5_000_000_000
        if step["succeeded"]:
            report = "COMPLETED 0"
        elif step["execution_state"] == "cancelled":
            report = "CANCELED 1"
        else:
            report = "FAILED 1"
        commands.append(f"SUBMIT {index} {skill_id} {deadline} RUA {now_ns}")
        commands.append(f"TICK {now_ns}")
        commands.append(f"REPORT {index} {report} {now_ns + 500_000}")
        now_ns += 1_000_000
    return commands


CUA_RUA_COMMANDS = [
    "SUBMIT 1 101 600 CUA 0",
    "SUBMIT 1 101 600 CUA 0",
    "TICK 0",
    "REPORT 1 COMPLETED 0 100",
    "SUBMIT 2 102 2000 RUA 100",
    "TICK 100",
    "SUBMIT 3 103 2000 RUA 100",
    "TICK 110",
    "CANCEL 2 150",
    "TICK 160",
    "REPORT 2 CANCELED 0 180",
    "TICK 180",
    "REPORT 3 COMPLETED 0 200",
]


def run_skill_runtime(commands: list[str]) -> dict[str, Any]:
    if WORKBENCH_IMPORT_ERROR is not None:
        raise RuntimeError(f"Workbench Python dependencies unavailable: {WORKBENCH_IMPORT_ERROR}")
    det_ok = DET_RUNNER.is_file() and os.access(DET_RUNNER, os.X_OK)
    if not det_ok:
        raise RuntimeError(f"det skill runner missing: {DET_RUNNER} (run ./build.sh in det-embodied-rt)")
    if not commands:
        return {
            "ok": True,
            "responses": [],
            "events": [],
            "results": [],
            "stdout": "",
            "returncode": 0,
            "argv": [str(DET_RUNNER)],
            "starts": 0,
            "cancel_requests": 0,
        }
    payload = "\n".join(commands) + "\n"
    completed = subprocess.run(
        [str(DET_RUNNER)],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"det skill runner exited {completed.returncode}: {completed.stderr.strip()}")
    responses: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    seen_events: set[int] = set()
    for line_no, line in enumerate(completed.stdout.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            response = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"det runner returned invalid JSON on line {line_no}: {line[:160]}") from exc
        if not response.get("ok"):
            raise RuntimeError(f"det runner command failed: {response.get('error', response)}")
        responses.append(response)
        for event in response.get("new_events", []):
            seq = event.get("seq")
            if seq not in seen_events:
                seen_events.add(seq)
                events.append(event)
    results = responses[-1].get("results", []) if responses else []
    return {
        "ok": True,
        "responses": responses,
        "events": events,
        "results": results,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "returncode": completed.returncode,
        "argv": [str(DET_RUNNER)],
        "starts": responses[-1].get("starts", 0) if responses else 0,
        "cancel_requests": responses[-1].get("cancel_requests", 0) if responses else 0,
    }


def run_robotrace(trace_path: Path, perfetto_path: Path) -> dict[str, Any]:
    if not (ROBOTRACE_CLI.is_file() and os.access(ROBOTRACE_CLI, os.X_OK)):
        raise RuntimeError(f"RoboTraceOpt CLI missing: {ROBOTRACE_CLI} (run ./build.sh in RoboTraceOpt-v3)")
    argv = [str(ROBOTRACE_CLI), "--agent-events", str(trace_path), "--trace", str(perfetto_path)]
    completed = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    if completed.returncode != 0:
        raise RuntimeError(
            f"RoboTraceOpt CLI exited {completed.returncode}: {completed.stderr.strip() or completed.stdout.strip()}"
        )
    report = completed.stdout
    stats: dict[str, int | None] = {"events": None, "runs": None, "steps": None}
    match = re.search(r"events\s*:\s*(\d+)\s+runs:\s*(\d+)\s+steps:\s*(\d+)", report)
    if match:
        stats = {"events": int(match.group(1)), "runs": int(match.group(2)), "steps": int(match.group(3))}
    trace_text = perfetto_path.read_text(encoding="utf-8")
    trace_json = json.loads(trace_text)
    return {
        "ok": True,
        "returncode": completed.returncode,
        "stderr": completed.stderr,
        "report": report,
        "stats": stats,
        "trace": trace_json,
        "trace_text": trace_text,
        "argv": argv,
    }


def _norm_argv(argv: list[str]) -> list[str]:
    """Display paths relative to the workspace root when possible."""
    out = []
    for arg in argv:
        try:
            out.append(str(Path(arg).resolve().relative_to(WORKSPACE)))
        except (ValueError, OSError):
            out.append(arg)
    return out


def _run_workbench(
    scenario_id: str, *, live_runtime: bool = False
) -> tuple[dict[str, Any], Any, ScriptedProvider, dict[str, Any], dict[str, Any] | None]:
    if WORKBENCH_IMPORT_ERROR is not None:
        raise RuntimeError(
            "Workbench Python dependencies are unavailable. Start the console with the repo venv: "
            f".venv/bin/python apps/rua-console/serve.py --port 4173 ({WORKBENCH_IMPORT_ERROR})"
        )
    scenario = SCENARIOS[scenario_id]
    run_id = f"console-{scenario_id}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
    provider = ScriptedProvider(scenario["provider"])
    world = ConsoleWorld(run_id, scenario["initial_location"])
    registry = ToolRegistry()
    policy = PolicyValidator(
        registry,
        policy_config={"policy_version": "rua-console-v1", "high_impact_actions": frozenset()},
    )
    trace = AgentTraceRecorder()
    gate: SkillRuntimeGate | None = None
    if live_runtime:
        if not (DET_RUNNER.is_file() and os.access(DET_RUNNER, os.X_OK)):
            raise RuntimeError(f"det skill runner missing: {DET_RUNNER} (run ./build.sh in det-embodied-rt)")
        gate = SkillRuntimeGate(world, str(DET_RUNNER), skill_ids=SKILL_IDS, async_dispatch=True)
    agent = RobotUseAgent(
        provider=provider,
        observer=world,
        adapter=gate if gate is not None else world,
        registry=registry,
        policy_validator=policy,
        trace_sink=trace,
    )
    try:
        report = agent.run(
            goal=GOAL,
            target_id=TARGET,
            destination_id=DESTINATION,
            run_id=run_id,
        )
    finally:
        if gate is not None:
            gate.close()
    live: dict[str, Any] | None = None
    if gate is not None:
        live = {
            "by_action": {item["action_id"]: item["request_id"] for item in gate.identities},
            "commands": gate.commands,
            "dispatch_spans": gate.spans,
            "events": gate.events(),
            "results": (gate.responses[-1].get("results", []) if gate.responses else []),
            "responses": gate.responses,
            "starts": gate.responses[-1].get("starts", 0) if gate.responses else 0,
            "cancel_requests": gate.responses[-1].get("cancel_requests", 0) if gate.responses else 0,
        }
    wb = _serialize_workbench_report(report, world, provider, live)
    wb["run_id"] = run_id
    wb["goal"] = GOAL
    wb["scenario"] = {"id": scenario_id, **scenario}
    return wb, trace, provider, scenario, live


def run_live(scenario_id: str) -> dict[str, Any]:
    """Live mode: the persistent det runner gates each Workbench action before dispatch."""
    if scenario_id not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario_id}")
    started = _iso_now()
    t0 = time.perf_counter()
    wb, trace, _provider, _scenario, live = _run_workbench(scenario_id, live_runtime=True)
    if live is None:
        raise RuntimeError("live runtime produced no request records")
    events = live["events"]
    stdout = "\n".join(json.dumps(item, ensure_ascii=False) for item in live["responses"]) + "\n"
    runtime = {
        "ok": True,
        "mode": "live",
        "synthetic_timestamps": False,
        "note": (
            "persistent det_rt_skill_runner gated every Workbench action before dispatch; "
            "timestamps from time.monotonic_ns"
        ),
        "responses": live["responses"],
        "command_lines": live["commands"],
        "dispatch_spans": live["dispatch_spans"],
        "events": events,
        "results": live["results"],
        "stdout": stdout,
        "stderr": "",
        "returncode": 0,
        "argv": [str(DET_RUNNER)],
        "starts": live["starts"],
        "cancel_requests": live["cancel_requests"],
    }
    with tempfile.TemporaryDirectory(prefix="rua-console-live-") as tmp:
        temp = Path(tmp)
        trace_path = temp / "agent-trace.ndjson"
        trace.write_ndjson(trace_path)
        trace_text = trace_path.read_text(encoding="utf-8")
        perfetto_path = temp / "perfetto.json"
        robotrace = run_robotrace(trace_path, perfetto_path)
    wb["trace"] = {"events": trace.events, "ndjson": trace_text}
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    artifacts = {
        "workbench_report": {
            "filename": f"{wb['run_id']}-workbench.json",
            "mime": "application/json",
            "text": json.dumps(wb, ensure_ascii=False, indent=2) + "\n",
        },
        "agent_trace": {
            "filename": f"{wb['run_id']}-agent-trace.ndjson",
            "mime": "application/x-ndjson",
            "text": trace_text,
        },
        "det_runtime": {
            "filename": f"{wb['run_id']}-det-runtime.jsonl",
            "mime": "application/x-ndjson",
            "text": stdout,
        },
        "robotrace_report": {
            "filename": f"{wb['run_id']}-robotrace-report.txt",
            "mime": "text/plain",
            "text": robotrace["report"],
        },
        "perfetto": {
            "filename": f"{wb['run_id']}-perfetto.json",
            "mime": "application/json",
            "text": robotrace["trace_text"],
        },
    }
    commands = [
        {
            "component": "det-embodied-rt",
            "binary": _norm_argv([str(DET_RUNNER)])[0],
            "argv": _norm_argv(runtime["argv"]),
            "stdin_lines": len(live["responses"]),
            "returncode": 0,
        },
        {
            "component": "RoboTraceOpt",
            "binary": _norm_argv([str(ROBOTRACE_CLI)])[0],
            "argv": [
                _norm_argv([str(ROBOTRACE_CLI)])[0],
                "--agent-events",
                artifacts["agent_trace"]["filename"],
                "--trace",
                artifacts["perfetto"]["filename"],
            ],
            "returncode": robotrace["returncode"],
        },
    ]
    return {
        "ok": True,
        "console_mode": mode_payload(resolve_mode()),
        "run_id": wb["run_id"],
        "scenario": wb["scenario"],
        "started_at": started,
        "duration_ms": duration_ms,
        "workbench": wb,
        "runtime": runtime,
        "execution_mode": "live",
        "robotrace": robotrace,
        "commands": commands,
        "artifacts": artifacts,
    }


def run_integrated(scenario_id: str) -> dict[str, Any]:
    if scenario_id not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario_id}")
    started = _iso_now()
    t0 = time.perf_counter()
    wb, trace, _provider, _scenario, _live = _run_workbench(scenario_id)

    runtime_commands = _command_lines_for_steps(wb["steps"])
    runtime = run_skill_runtime(runtime_commands)
    runtime["mode"] = "replay"
    runtime["synthetic_timestamps"] = True
    runtime["note"] = "post-execution replay of Workbench steps; det runtime does not gate or time the real action"
    wb["runtime_replay"] = {"mode": "replay", "synthetic_timestamps": True, "workbench_steps": len(wb["steps"])}

    with tempfile.TemporaryDirectory(prefix="rua-console-") as tmp:
        temp = Path(tmp)
        trace_path = temp / "agent-trace.ndjson"
        trace.write_ndjson(trace_path)
        trace_text = trace_path.read_text(encoding="utf-8")
        perfetto_path = temp / "perfetto.json"
        robotrace = run_robotrace(trace_path, perfetto_path)

    wb["trace"] = {"events": trace.events, "ndjson": trace_text}
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    artifacts = {
        "workbench_report": {
            "filename": f"{wb['run_id']}-workbench.json",
            "mime": "application/json",
            "text": json.dumps(wb, ensure_ascii=False, indent=2) + "\n",
        },
        "agent_trace": {
            "filename": f"{wb['run_id']}-agent-trace.ndjson",
            "mime": "application/x-ndjson",
            "text": trace_text,
        },
        "det_runtime": {
            "filename": f"{wb['run_id']}-det-runtime.jsonl",
            "mime": "application/x-ndjson",
            "text": runtime["stdout"],
        },
        "robotrace_report": {
            "filename": f"{wb['run_id']}-robotrace-report.txt",
            "mime": "text/plain",
            "text": robotrace["report"],
        },
        "perfetto": {
            "filename": f"{wb['run_id']}-perfetto.json",
            "mime": "application/json",
            "text": robotrace["trace_text"],
        },
    }
    commands = [
        {
            "component": "det-embodied-rt",
            "binary": _norm_argv([str(DET_RUNNER)])[0],
            "argv": _norm_argv(runtime["argv"]),
            "stdin_lines": len(runtime_commands),
            "returncode": runtime["returncode"],
        },
        {
            "component": "RoboTraceOpt",
            "binary": _norm_argv([str(ROBOTRACE_CLI)])[0],
            "argv": [
                _norm_argv([str(ROBOTRACE_CLI)])[0],
                "--agent-events",
                artifacts["agent_trace"]["filename"],
                "--trace",
                artifacts["perfetto"]["filename"],
            ],
            "returncode": robotrace["returncode"],
        },
    ]
    return {
        "ok": True,
        "console_mode": mode_payload(resolve_mode()),
        "run_id": wb["run_id"],
        "scenario": wb["scenario"],
        "started_at": started,
        "duration_ms": duration_ms,
        "workbench": wb,
        "runtime": runtime,
        "execution_mode": "replay",
        "robotrace": robotrace,
        "commands": commands,
        "artifacts": artifacts,
    }


def run_runtime_case(scenario_id: str = "cua-rua") -> dict[str, Any]:
    if scenario_id != "cua-rua":
        raise ValueError(f"unknown runtime scenario: {scenario_id}")
    started = _iso_now()
    t0 = time.perf_counter()
    runtime = run_skill_runtime(CUA_RUA_COMMANDS)
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    results = {item["request_id"]: item for item in runtime["results"]}
    summary = {
        "cua_request": results.get(1, {}).get("state"),
        "rua_canceled": results.get(2, {}).get("state"),
        "rua_next": results.get(3, {}).get("state"),
    }
    artifacts = {
        "det_runtime": {
            "filename": "cua-rua-runtime.jsonl",
            "mime": "application/x-ndjson",
            "text": runtime["stdout"],
        }
    }
    return {
        "ok": True,
        "console_mode": mode_payload(resolve_mode()),
        "scenario": scenario_id,
        "started_at": started,
        "duration_ms": duration_ms,
        "commands": [
            {
                "component": "det-embodied-rt",
                "argv": _norm_argv(runtime["argv"]),
                "returncode": runtime["returncode"],
            }
        ],
        "command_lines": CUA_RUA_COMMANDS,
        "events": runtime["events"],
        "results": runtime["results"],
        "responses": runtime["responses"],
        "summary": summary,
        "artifacts": artifacts,
    }


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

NOT_FOUND_HTML = (
    '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>404</title>'
    "<body style=\"font-family:-apple-system,'PingFang SC',sans-serif;background:#f3f2ed;color:#171c19;padding:40px\">"
    '<p style="font-family:ui-monospace,monospace">404 NOT FOUND</p>'
    '<p><a href="/" style="color:#1f5c45">返回 RUA / CUA Console</a></p></body></html>'
)


def resolve_static(url_path: str) -> Path | None:
    raw = unquote(urlsplit(url_path).path)
    if "\x00" in raw or "\\" in raw:
        return None
    parts = [part for part in PurePosixPath(raw).parts if part not in ("/", "")]
    if any(part in (".", "..") or part.startswith(".") for part in parts):
        return None
    candidates: list[tuple[Path, tuple[str, ...]]] = [(APP_DIR, tuple(parts))]
    rel = "/".join(parts)
    if rel == "" or rel == "apps/rua-console" or rel.startswith("apps/rua-console/"):
        candidates.append((REPO_ROOT, tuple(parts)))
    elif parts and parts[0] == "docs":
        candidates.append((REPO_ROOT, tuple(parts)))
    for root, rel_parts in candidates:
        root_resolved = root.resolve()
        target = root_resolved.joinpath(*rel_parts) if rel_parts else root_resolved
        try:
            resolved = target.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if resolved.is_dir():
            resolved = resolved / "index.html"
            if not resolved.is_file():
                continue
            try:
                resolved.relative_to(root_resolved)
            except ValueError:
                continue
        if resolved.is_file():
            return resolved
    return None


class ConsoleHandler(BaseHTTPRequestHandler):
    server_version = "RuaConsole/2.0"
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body: bytes, content_type: str, *, send_body: bool = True) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 1_048_576:
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("request body must be JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        try:
            requested_mode = resolve_mode(data.get("mode") if isinstance(data.get("mode"), str) else None)
            ensure_mode_allowed(requested_mode)
        except ProductionModeBlocked as exc:
            raise PermissionError(str(exc)) from exc
        return data

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            self._send_json(200, health_payload())
            return
        if path == "/api/evidence":
            evidence_path = APP_DIR / "data" / "evidence.json"
            try:
                payload = json.loads(evidence_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self._send_json(500, {"ok": False, "error": f"evidence unavailable: {exc}"})
                return
            self._send_json(200, payload)
            return
        self._serve_static(path, send_body=True)

    def do_HEAD(self) -> None:
        self._serve_static(urlsplit(self.path).path, send_body=False)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        origin = self.headers.get("Origin")
        if origin is not None:
            parsed_origin = urlsplit(origin)
            if (
                parsed_origin.scheme not in ("http", "https")
                or parsed_origin.netloc.lower() != (self.headers.get("Host") or "").lower()
            ):
                self._send_json(403, {"ok": False, "error": "cross-origin request rejected"})
                return
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            self._send_json(403, {"ok": False, "error": "cross-origin request rejected"})
            return
        try:
            body = self._read_json()
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except PermissionError as exc:
            self._send_json(403, {"ok": False, "code": "PRODUCTION_MODE_BLOCKED", "error": str(exc)})
            return
        try:
            if path == "/api/run":
                scenario = body.get("scenario", "table")
                if not isinstance(scenario, str):
                    raise ValueError("scenario must be a string")
                if body.get("mode", "replay") == "live":
                    payload = run_live(scenario)
                else:
                    payload = run_integrated(scenario)
                self._send_json(200, payload)
                return
            if path == "/api/runtime/run":
                scenario = body.get("scenario", "cua-rua")
                if not isinstance(scenario, str):
                    raise ValueError("scenario must be a string")
                payload = run_runtime_case(scenario)
                self._send_json(200, payload)
                return
            self._send_json(404, {"ok": False, "error": "not found"})
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - surface a structured error to the UI
            self._send_json(503, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def _serve_static(self, path: str, *, send_body: bool) -> None:
        file_path = resolve_static(path)
        if file_path is None:
            body = NOT_FOUND_HTML.encode("utf-8")
            self._send(404, body, "text/html; charset=utf-8", send_body=send_body)
            return
        suffix = file_path.suffix.lower()
        content_type = MIME.get(suffix) or mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") and "charset" not in content_type:
            content_type += "; charset=utf-8"
        try:
            data = file_path.read_bytes()
        except OSError:
            body = NOT_FOUND_HTML.encode("utf-8")
            self._send(404, body, "text/html; charset=utf-8", send_body=send_body)
            return
        self._send(200, data, content_type, send_body=send_body)

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[rua-console] {self.address_string()} {fmt % args}\n")


def make_server(host: str = "127.0.0.1", port: int = 4173) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), ConsoleHandler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RUA / CUA Console: Workbench + det-embodied-rt + RoboTraceOpt")
    parser.add_argument("--port", type=int, default=4173, help="listen port (default 4173; 0 lets OS choose)")
    parser.add_argument("--host", default="127.0.0.1", help="listen host (default loopback only)")
    parser.add_argument(
        "--mode",
        choices=CONSOLE_MODES,
        default=resolve_mode(),
        help="execution mode (default: dev-sim; production is blocked until readiness gates pass)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be in 0..65535")
    try:
        ensure_mode_allowed(args.mode)
    except ProductionModeBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 3
    try:
        server = make_server(args.host, args.port)
    except OSError as exc:
        print(f"cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    host, port = server.server_address[:2]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    health = health_payload()
    print("RUA / CUA Console — Workbench + det-embodied-rt + RoboTraceOpt", flush=True)
    print(f"  http://{display_host}:{port}/", flush=True)
    print(f"  mode: {args.mode} (production_ready={health['console_mode']['production_ready']})", flush=True)
    print(f"  python: {ACTIVE_PYTHON}", flush=True)
    for name, item in health["components"].items():
        print(f"  [{'ok' if item['ok'] else 'MISSING'}] {name}: {item['detail']}", flush=True)
    if not health["ok"]:
        print("  hint: start with the Workbench venv and build det/RoboTrace first.", flush=True)
    print("  Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
