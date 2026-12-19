#!/usr/bin/env python3
"""Executable production-readiness gate for the local RUA / CUA Console.

Run with the Workbench venv:
    .venv/bin/python apps/rua-console/production_gate.py

Exit 0 means the gate behaved correctly: the prototype is scanned, simulated
components are visible, and production mode is blocked.  Exit 1 means a safety
property is missing (for example production mode became reachable or the source
no longer shows the simulated boundaries).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO = APP_DIR.parent.parent
sys.path.insert(0, str(APP_DIR))
import run_mode
import serve

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[BLOCKED-OK] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def main() -> int:
    print("RUA/CUA production readiness gate — current status: NOT_PRODUCTION_READY")
    for blocker in run_mode.PRODUCTION_BLOCKERS:
        check("production blocker", True, blocker)

    check("default mode is dev-sim", run_mode.resolve_mode() == "dev-sim")
    check("dev-sim health payload marks simulated mode", run_mode.mode_payload("dev-sim")["is_simulated"] is True)
    try:
        run_mode.ensure_mode_allowed("production")
    except run_mode.ProductionModeBlocked:
        check("production mode raises ProductionModeBlocked", True)
    else:
        check("production mode raises ProductionModeBlocked", False)

    if serve.WORKBENCH_IMPORT_ERROR is not None:
        check("Workbench imports", False, str(serve.WORKBENCH_IMPORT_ERROR))
        return 1

    server = serve.make_server("127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=10) as response:
            health = json.loads(response.read())
        mode = health.get("console_mode", {})
        check(
            "/api/health exposes dev-sim + production_ready=false + blockers",
            mode.get("mode") == "dev-sim"
            and mode.get("is_simulated") is True
            and mode.get("production_ready") is False
            and len(mode.get("blockers", [])) >= 4,
            f"mode={mode.get('mode')} production_ready={mode.get('production_ready')}",
        )
        # A real dev-sim scenario still runs, but carries the mode notice.
        code, body = post(base, "/api/run", {"scenario": "table"})
        check(
            "dev-sim /api/run succeeds and labels simulated mode",
            code == 200 and body.get("ok") is True and body.get("console_mode", {}).get("is_simulated") is True,
            f"http={code}",
        )
        code, body = post(base, "/api/run", {"scenario": "table", "mode": "production"})
        check(
            "production-mode request is rejected with 403 PRODUCTION_MODE_BLOCKED",
            code == 403 and body.get("code") == "PRODUCTION_MODE_BLOCKED",
            f"http={code} body={body.get('code')}",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # CLI mode must fail closed without starting a server.
    completed = subprocess.run(
        [sys.executable, str(APP_DIR / "serve.py"), "--mode", "production"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=15,
    )
    check(
        "serve.py --mode production refuses to start (exit 3, blockers printed)",
        completed.returncode == 3 and "production mode is blocked" in completed.stderr,
        f"rc={completed.returncode}",
    )

    # Static checks: the documented simulated boundaries must remain in source.
    serve_text = (APP_DIR / "serve.py").read_text(encoding="utf-8")
    index_text = (APP_DIR / "index.html").read_text(encoding="utf-8")
    check(
        "serve.py still labels ScriptedProvider/ConsoleWorld",
        "class ScriptedProvider" in serve_text and "class ConsoleWorld" in serve_text,
    )
    check(
        "index.html states scripted provider / no real robot",
        "scripted provider" in index_text and "不连接真实机器人" in index_text,
    )
    check(
        "production readiness document exists and says NOT PRODUCTION READY",
        (APP_DIR / "PRODUCTION-READINESS.md").is_file()
        and "NOT PRODUCTION READY" in (APP_DIR / "PRODUCTION-READINESS.md").read_text(encoding="utf-8"),
    )
    print(f"\nproduction_gate: {'ALL PASS' if FAIL == 0 else 'FAILED'} ({PASS} passed, {FAIL} failed)")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
