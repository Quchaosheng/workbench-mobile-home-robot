#!/usr/bin/env python3
"""Verify the live RUA / CUA Console against the three local repositories.

Run with the Workbench venv:
    .venv/bin/python apps/rua-console/verify.py

It starts the real HTTP server on an ephemeral port, exercises every scenario
through the API (real Workbench Python + real det C++ runner + real RoboTrace
CLI), checks raw artifacts and static routes, then shuts down.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
import serve

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}{(' — ' + detail) if detail else ''}")


def request(base: str, path: str, *, method: str = "GET", payload: object | None = None) -> tuple[int, bytes]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def raw_post(base: str, path: str, data: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def get_json(base: str, path: str) -> tuple[int, dict]:
    status, body = request(base, path)
    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, {"_raw": body.decode("utf-8", errors="replace")}


def post_json(base: str, path: str, payload: dict) -> tuple[int, dict]:
    status, body = request(base, path, method="POST", payload=payload)
    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, {"_raw": body.decode("utf-8", errors="replace")}


def find_node() -> str | None:
    candidates = [
        os.environ.get("NODE"),
        shutil.which("node"),
        str(Path.home() / ".dsh/dsh-runtimes/dsh-primary-runtime/dependencies/node/bin/node"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


EXPECTED = {
    "table": {
        "outcome": "verified_complete",
        "reason": "goal_verified",
        "actions": ["grasp", "place"],
        "decisions": 2,
        "tool_calls": 2,
        "runtime": ["Completed", "Completed"],
        "events": 12,
        "steps": 5,
    },
    "tray": {
        "outcome": "verified_complete",
        "reason": "goal_verified",
        "actions": [],
        "decisions": 0,
        "tool_calls": 0,
        "runtime": [],
        "events": 2,
        "steps": 1,
    },
    "hidden": {
        "outcome": "no_progress",
        "reason": "repeated_ineffective_action",
        "actions": ["observe"],
        "decisions": 2,
        "tool_calls": 1,
        "runtime": ["Completed"],
        "events": 9,
        "steps": 4,
    },
    "wrong_action": {
        "outcome": "rejected",
        "reason": "precondition_failed",
        "actions": [],
        "decisions": 1,
        "tool_calls": 0,
        "runtime": [],
        "events": 4,
        "steps": 2,
    },
    "claim": {
        "outcome": "rejected",
        "reason": "model_completion_claim_rejected",
        "actions": [],
        "decisions": 1,
        "tool_calls": 0,
        "runtime": [],
        "events": 4,
        "steps": 2,
    },
}


def main() -> int:
    if serve.WORKBENCH_IMPORT_ERROR is not None:
        print(f"[FAIL] Workbench Python dependencies: {serve.WORKBENCH_IMPORT_ERROR}")
        print("      run with .venv/bin/python apps/rua-console/verify.py")
        return 1
    server = serve.make_server("127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        status, health = get_json(base, "/api/health")
        check("GET /api/health -> ok", status == 200 and health.get("ok") is True, str(health)[:300])
        if health.get("ok") is not True:
            for name, item in health.get("components", {}).items():
                check(f"component {name} ready", bool(item.get("ok")), str(item.get("detail")))
            return 1

        for path, needle in (
            ("/", "<html"),
            ("/app.js", "fetch"),
            ("/styles.css", "{"),
            ("/data/evidence.json", "rua-console-evidence"),
            ("/docs/experiments/rua-ollama-smoke-2026-12-17.md", "#"),
        ):
            code, body = request(base, path)
            check(
                f"GET {path} -> 200", code == 200 and needle in body.decode("utf-8", errors="replace"), f"status={code}"
            )

        for path in ("/nope.js", "/.git/config", "/docs/%2e%2e/README.md", "/..%2fREADME.md"):
            code, _ = request(base, path)
            check(f"GET {path} rejected -> 404", code == 404, f"status={code}")

        code, evidence = get_json(base, "/api/evidence")
        check(
            "GET /api/evidence -> archived cards",
            code == 200 and isinstance(evidence.get("cards"), list) and len(evidence["cards"]) >= 8,
        )

        for scenario, expected in EXPECTED.items():
            code, payload = post_json(base, "/api/run", {"scenario": scenario})
            check(f"POST /api/run {scenario} -> 200 ok", code == 200 and payload.get("ok") is True, str(payload)[:300])
            if payload.get("ok") is not True:
                continue
            wb = payload["workbench"]
            actions = [step["action_type"] for step in wb["steps"]]
            check(
                f"{scenario}: Workbench outcome/reason",
                wb["outcome"] == expected["outcome"] and wb["reason"] == expected["reason"],
                f"{wb['outcome']}/{wb['reason']}",
            )
            check(
                f"{scenario}: actions and counts",
                actions == expected["actions"]
                and wb["decisions"] == expected["decisions"]
                and wb["tool_calls"] == expected["tool_calls"],
                f"actions={actions} decisions={wb['decisions']} calls={wb['tool_calls']}",
            )
            if scenario == "wrong_action":
                check(
                    "wrong_action: rejected before dispatch (0 steps / 0 actions)",
                    wb["steps"] == [] and wb["executor_actions"] == [],
                )
            if scenario == "claim":
                check(
                    "claim: rejected before dispatch (0 steps / 0 actions)",
                    wb["steps"] == [] and wb["executor_actions"] == [],
                )
            check(
                f"{scenario}: Workbench phase trace has events",
                len(wb["trace"]["events"]) > 0 and "agent-trace" in payload["artifacts"]["agent_trace"]["filename"],
            )
            rt = payload["runtime"]
            states = [item["state"] for item in rt["results"]]
            check(
                f"{scenario}: det C++ runtime results",
                rt["ok"] is True and states == expected["runtime"],
                f"states={states}",
            )
            tr = payload["robotrace"]
            check(
                f"{scenario}: RoboTrace CLI parsed trace",
                tr["ok"] is True
                and tr["returncode"] == 0
                and tr["stats"]["events"] == expected["events"]
                and tr["stats"]["steps"] == expected["steps"]
                and tr["stats"]["runs"] == 1
                and isinstance(tr["trace"].get("traceEvents"), list),
                f"stats={tr.get('stats')}",
            )
            check(
                f"{scenario}: run_id shared by Workbench and profile",
                wb["run_id"] == payload["run_id"] and wb["run_id"] in payload["artifacts"]["agent_trace"]["filename"],
            )
            for artifact in ("workbench_report", "agent_trace", "det_runtime", "robotrace_report", "perfetto"):
                check(
                    f"{scenario}: artifact {artifact}",
                    isinstance(payload["artifacts"].get(artifact, {}).get("text"), str),
                )
            check(
                f"{scenario}: raw commands return code",
                all(item["returncode"] == 0 for item in payload["commands"]) and len(payload["commands"]) == 2,
            )
            if scenario == "table":
                check(
                    "table: det runtime received grasp/place",
                    [e["kind"] for e in rt["events"]]
                    == ["Accepted", "Started", "Completed", "Accepted", "Started", "Completed"],
                )
                check(
                    "table: command lines trace maps RUA skills",
                    payload["runtime"]["results"][0]["skill_id"] == serve.SKILL_IDS["grasp"]
                    and payload["runtime"]["results"][1]["skill_id"] == serve.SKILL_IDS["place"],
                )
                check(
                    "table: agent trace NDJSON matches trace events",
                    payload["artifacts"]["agent_trace"]["text"].strip().count("\n") + 1 == len(wb["trace"]["events"]),
                )

        code, payload = post_json(base, "/api/runtime/run", {"scenario": "cua-rua"})
        check("POST /api/runtime/run -> 200 ok", code == 200 and payload.get("ok") is True, str(payload)[:300])
        states = [(item["request_id"], item["state"], item["cancel_cause"]) for item in payload.get("results", [])]
        check(
            "CUA/RUA runtime final states",
            states == [(1, "Completed", "None"), (2, "Canceled", "User"), (3, "Completed", "None")],
            str(states),
        )
        kinds = [event["kind"] for event in payload.get("events", [])]
        check(
            "CUA/RUA runtime includes duplicate/cancel-confirmation events",
            all(kind in kinds for kind in ("RejectedDuplicate", "CancelRequested", "CancelDelivered", "Canceled")),
            str(kinds),
        )
        check(
            "CUA/RUA runtime artifact is JSONL",
            len([line for line in payload["artifacts"]["det_runtime"]["text"].splitlines() if line.strip()])
            == len(payload.get("responses", [])),
        )

        code, error_payload = post_json(base, "/api/run", {"scenario": "no-such"})
        check(
            "unknown scenario -> 400 structured error",
            code == 400 and error_payload.get("ok") is False and "error" in error_payload,
        )
        code, _ = post_json(base, "/api/nope", {})
        check("unknown POST -> 404", code == 404)
        body = json.dumps({"scenario": "table"}).encode("utf-8")
        code, _ = raw_post(base, "/api/run", body, {"Content-Type": "text/plain"})
        check("POST non-JSON Content-Type -> 400", code == 400)
        code, _ = raw_post(
            base, "/api/run", body, {"Content-Type": "application/json", "Origin": "https://evil.example"}
        )
        check("POST cross-origin -> 403", code == 403)
        code, _ = raw_post(base, "/api/run", body, {"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"})
        check("POST cross-site fetch metadata -> 403", code == 403)

        node = find_node()
        app_js = APP_DIR / "app.js"
        if node and app_js.is_file():
            completed = subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True, timeout=15)
            check("node --check app.js", completed.returncode == 0, completed.stderr.strip())
        else:
            print("[SKIP] node not found; app.js syntax check skipped")

        no_external = True
        for name in ("index.html", "styles.css", "app.js"):
            path = APP_DIR / name
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                if re.search(r"https?://", text):
                    no_external = False
        check("frontend has no external http(s) dependency literals", no_external)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    print(f"\nverify: {'ALL PASS' if FAIL == 0 else 'FAILED'} ({PASS} passed, {FAIL} failed)")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
