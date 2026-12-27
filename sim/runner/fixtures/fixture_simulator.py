#!/usr/bin/env python3
"""TEST DOUBLE for ``sim/runner/gazebo_runner.py`` tests (Issue #543).

This is **not** Gazebo and must never be cited as simulation evidence. It exists
only so the adapter's process supervision, timeout, stale-log hygiene and
event-log validation can be exercised deterministically on a host without a
simulator. Every event it writes is marked ``"runner": "stand-in-fixture"``.

Modes:

* ``ok``         -- write a minimal contract-valid event log and exit 0;
* ``crash``      -- exit 3 after writing a partial file;
* ``sleep``      -- sleep past the manifest timeout before writing (for timeout tests);
* ``empty``      -- exit 0 without writing an event log;
* ``garbage``    -- write unparseable text and exit 0;
* ``wrong-seed`` -- write a valid-shaped log stamped with the wrong seed and exit 0.

When ``FIXTURE_ENV_DUMP`` names a path, the variables the adapter passed are
written there as JSON so a test can assert what the driver received.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

ADAPTER_ENV_KEYS = (
    "WORKBENCH_GZ_MANIFEST",
    "WORKBENCH_GZ_OUTPUT",
    "WORKBENCH_GZ_RUN_DIR",
    "WORKBENCH_GZ_WORLD",
    "WORKBENCH_GZ_WORLD_VERSION",
    "WORKBENCH_GZ_SCENE_HASH",
    "WORKBENCH_GZ_SEED",
    "WORKBENCH_GZ_MANIFEST_SEED",
    "WORKBENCH_GZ_FAULT_TYPE",
    "WORKBENCH_GZ_TIMEOUT_S",
    "WORKBENCH_GZ_VERSION",
    "WORKBENCH_GZ_SCENARIO_ID",
    "WORKBENCH_GZ_COMMIT",
)


def _events(seed: int, commit: str, scenario_id: str, version: str) -> list[dict[str, Any]]:
    run_id = f"{version}--{scenario_id}"
    evaluation = {
        "commit": commit,
        "scenario_id": scenario_id,
        "seed": seed,
        "runner": "stand-in-fixture",
        "fixture": True,
        "note": "test double only; not Gazebo or hardware evidence",
    }
    evidence = ["fixture://frame-001"]

    def stamp(offset_s: int) -> str:
        return f"2026-01-01T00:00:{offset_s:02d}Z"

    def event(index: int, event_type: str, payload: dict[str, Any], refs: list[str] | None = None) -> dict[str, Any]:
        return {
            "event_id": f"{run_id}-evt-{index:03d}",
            "run_id": run_id,
            "sequence_no": index,
            "event_type": event_type,
            "occurred_at": stamp(index),
            "payload": payload,
            "evidence_refs": list(refs or []),
            "evaluation": evaluation,
        }

    return [
        event(0, "action_request", {"action_id": "act-001", "action_type": "observe", "target_id": "red_block"}),
        event(
            1,
            "observation",
            {"observation_id": "obs-001", "entity_id": "red_block", "confidence": 0.97},
            evidence,
        ),
        event(
            2,
            "action_result",
            {
                "result_id": "result-act-001",
                "action_id": "act-001",
                "run_id": run_id,
                "outcome": "completed",
                "dispatch_state": "sent",
                "device_state": "confirmed",
                "evidence_refs": list(evidence),
            },
            evidence,
        ),
        event(
            3,
            "verification",
            {
                "verification_id": "verify-001",
                "task_id": "task-place-red-block",
                "claim": "stand-in fixture completed",
                "status": "confirmed",
                "reason_code": "goal_satisfied",
                "recovery_hint": "none",
                "required_conditions": ["fixture_completed"],
                "evaluated_conditions": ["fixture_completed"],
                "satisfied_conditions": ["fixture_completed"],
                "evidence_refs": list(evidence),
            },
            evidence,
        ),
        event(4, "task_terminal", {"task_id": "task-place-red-block", "status": "confirmed"}, evidence),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stand-in simulator test double (not Gazebo).")
    parser.add_argument("--mode", choices=("ok", "crash", "sleep", "empty", "garbage", "wrong-seed"), default="ok")
    parser.add_argument("--sleep-s", type=float, default=10.0)
    args = parser.parse_args(argv)

    dump_path = os.environ.get("FIXTURE_ENV_DUMP", "").strip()
    if dump_path:
        dump = {key: os.environ.get(key) for key in ADAPTER_ENV_KEYS}
        Path(dump_path).write_text(json.dumps(dump, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    output = Path(os.environ["WORKBENCH_GZ_OUTPUT"])
    scenario_id = os.environ["WORKBENCH_GZ_SCENARIO_ID"]
    version = os.environ["WORKBENCH_GZ_VERSION"]
    commit = os.environ["WORKBENCH_GZ_COMMIT"]
    seed = int(os.environ["WORKBENCH_GZ_SEED"])

    if args.mode == "crash":
        output.write_text('{"partial": true}\n', encoding="utf-8")
        return 3
    if args.mode == "sleep":
        time.sleep(args.sleep_s)
        args.mode = "ok"
    if args.mode == "empty":
        return 0
    if args.mode == "garbage":
        output.write_text("this is not jsonl\n", encoding="utf-8")
        return 0
    if args.mode == "wrong-seed":
        seed += 1

    events = _events(seed, commit, scenario_id, version)
    output.write_text("".join(json.dumps(event, sort_keys=True) + "\n" for event in events), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
