#!/usr/bin/env python3
"""Reference adapter for the ``WORKBENCH_GAZEBO_COMMAND`` hook (Issue #543).

``tools/scripts/sim_cli.py`` already documents a tokenized external command for a
real simulator, and publishes ``NOT_EXECUTED`` when none is configured. What was
missing is an implementation of that hook: something that validates the manifest
before a simulator starts, applies the manifest seed, world, fault type and
timeout, guarantees per-run isolation and stale-log hygiene, and accepts only an
event log that the existing validator accepts.

This script is that adapter. It is deliberately split into two commands:

* the **adapter** (this file) owns validation, process supervision, timeout,
  scene consistency and event-log validation;
* the **simulator driver** (``WORKBENCH_GZ_SIM_COMMAND``) owns launching the
  pinned world and robot and writing the event log at ``{output}``.

The host this was written on has no Gazebo binary or ROS Gazebo packages, and the
repository has no scenario driver yet, so a real run cannot reach the ``GAZEBO``
environment class today. The adapter therefore fails closed as ``NOT_EXECUTED``
with a named reason instead of substituting a fixture. Nothing in this file
writes ``release_eligible``: that is decided by the existing eligibility rules.

See ``sim/runner/README.md`` for the hook wiring, placeholder table, exit codes
and the ordering/reset-isolation contract.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TOOLS_SCRIPTS = ROOT / "tools" / "scripts"
if str(TOOLS_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(TOOLS_SCRIPTS))

EXIT_OK = 0
EXIT_NOT_EXECUTED = 2
EXIT_SIMULATOR_FAILED = 3
EXIT_TIMED_OUT = 4
EXIT_INVALID_OUTPUT = 5

STATUS_BY_EXIT = {
    EXIT_OK: "EXECUTED",
    EXIT_NOT_EXECUTED: "NOT_EXECUTED",
    EXIT_SIMULATOR_FAILED: "FAILED",
    EXIT_TIMED_OUT: "TIMED_OUT",
    EXIT_INVALID_OUTPUT: "INVALID_OUTPUT",
}

ADAPTER_SCHEMA = "gazebo-runner-v1"
ADAPTER_RECORD_NAME = "gazebo-adapter.json"
MAX_MANIFEST_BYTES = 65536
MAX_SEED = 2**32 - 1
MIN_TIMEOUT_S = 1
MAX_TIMEOUT_S = 600
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SCENARIO_ID = re.compile(r"^[a-z0-9]+(?:[-_.][a-z0-9]+)*$")
TERMINATE_GRACE_S = 2.0
POLL_INTERVAL_S = 0.05


class AdapterError(RuntimeError):
    """A refusal or failure with the exit code and status it maps to."""

    def __init__(self, message: str, *, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.status = STATUS_BY_EXIT[exit_code]


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _refuse(message: str) -> AdapterError:
    return AdapterError(message, exit_code=EXIT_NOT_EXECUTED)


def _load_manifest(path: Path) -> tuple[dict[str, Any], Path, dict[str, Any], str]:
    """Read, validate and materialise one manifest before any simulator starts."""

    from _jsonio import JsonInputError, load_json
    from scenario_tools import canonical_hash, materialize_scenario, validate_simulation_manifest
    from validate_scenarios import world_path

    try:
        size = path.stat().st_size
    except OSError as exc:
        raise _refuse(f"cannot read scenario manifest {path}: {exc}") from exc
    if size > MAX_MANIFEST_BYTES:
        raise _refuse(f"scenario manifest exceeds {MAX_MANIFEST_BYTES} bytes: {path}")
    try:
        payload = load_json(path)
    except (OSError, json.JSONDecodeError, JsonInputError) as exc:
        raise _refuse(f"invalid scenario manifest {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise _refuse(f"scenario manifest must be an object: {path}")
    try:
        validate_simulation_manifest(payload)
    except ValueError as exc:
        raise _refuse(f"scenario manifest outside the committed contract: {exc}") from exc

    # Committed bounds the shared validator does not carry. They are what makes
    # "outside its committed bounds" a refusal rather than a late simulator error.
    seed = payload.get("seed")
    if not isinstance(seed, int) or isinstance(seed, bool) or not 0 <= seed <= MAX_SEED:
        raise _refuse(f"manifest seed must be an integer in [0, {MAX_SEED}], got {seed!r}")
    timeout_s = payload.get("timeout_s")
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or not MIN_TIMEOUT_S <= timeout_s <= MAX_TIMEOUT_S:
        raise _refuse(f"manifest timeout_s must be an integer in [{MIN_TIMEOUT_S}, {MAX_TIMEOUT_S}], got {timeout_s!r}")
    if payload.get("oracle_allowed") is not False:
        raise _refuse("oracle_allowed manifests are not eligible for execution evidence; expected false")
    scenario_id = payload.get("scenario_id")
    if (
        not isinstance(scenario_id, str)
        or SCENARIO_ID.fullmatch(scenario_id) is None
        or not SAFE_ID.fullmatch(scenario_id)
    ):
        raise _refuse(f"scenario_id is not a stable filesystem-safe identity: {scenario_id!r}")

    try:
        world = world_path(payload["world_version"])
    except RuntimeError as exc:
        raise _refuse(str(exc)) from exc
    try:
        scene = materialize_scenario(payload)
    except (ValueError, KeyError) as exc:
        raise _refuse(f"manifest cannot be materialised: {exc}") from exc
    return payload, world, scene, canonical_hash(scene)


def _resolved_command(raw: str, placeholders: dict[str, str]) -> list[str]:
    try:
        tokens = shlex.split(raw, posix=os.name != "nt")
    except ValueError as exc:
        raise _refuse(f"cannot parse WORKBENCH_GZ_SIM_COMMAND: {exc}") from exc
    if not tokens or len(tokens) > 64:
        raise _refuse("WORKBENCH_GZ_SIM_COMMAND must contain 1-64 argv tokens")
    formatted: list[str] = []
    for token in tokens:
        if not token:
            raise _refuse("WORKBENCH_GZ_SIM_COMMAND contains an empty token")
        try:
            formatted.append(token.format(**placeholders))
        except (KeyError, ValueError) as exc:
            raise _refuse(f"invalid simulator command token {token!r}: {exc}") from exc
    executable = formatted[0]
    if shutil.which(executable) is None and not (Path(executable).is_file() and os.access(executable, os.X_OK)):
        raise _refuse(f"simulation driver executable not found: {executable!r}")
    return formatted


def _terminate_process_tree(process: subprocess.Popen[Any], grace_s: float = TERMINATE_GRACE_S) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        process.terminate()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    if os.name == "nt":
        process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:  # pragma: no cover - the group is killed above
        pass


def _unlink_output(output: Path) -> bool:
    try:
        output.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _refuse(f"cannot clear stale event log {output}: {exc}") from exc
    return True


def _validate_events(path: Path, *, version: str, scenario_id: str, seed: int, commit: str) -> str | None:
    """Return an error description, or None when the existing validator accepts the log."""

    if not path.is_file() or path.stat().st_size == 0:
        return "simulator exited successfully but did not produce events.jsonl"
    try:
        from run_evaluation import validate_event_log

        validate_event_log(
            path,
            f"{version}--{scenario_id}",
            scenario_id=scenario_id,
            seed=seed,
            commit=commit,
        )
    except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
        return f"event log failed validation: {exc}"
    return None


def _git_commit(root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reference adapter for the WORKBENCH_GAZEBO_COMMAND hook (Issue #543).",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="source scenario manifest (sim_cli {manifest})")
    parser.add_argument(
        "--output", type=Path, required=True, help="events.jsonl path inside --run-dir (sim_cli {output})"
    )
    parser.add_argument("--run-dir", type=Path, required=True, help="per-run workspace (sim_cli {run_dir})")
    parser.add_argument(
        "--seed", type=int, default=None, help="effective seed (sim_cli {seed}); defaults to the manifest seed"
    )
    parser.add_argument("--version", default="gazebo-adapter", help="run version label (sim_cli {version})")
    parser.add_argument("--commit", default=None, help="commit the simulator should stamp in the event log")
    parser.add_argument(
        "--simulator",
        default=None,
        help="per-scenario simulator driver command; defaults to WORKBENCH_GZ_SIM_COMMAND",
    )
    return parser


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest_path = args.manifest.resolve()
    run_dir = args.run_dir.resolve()
    output = args.output.resolve()
    record_path = run_dir / ADAPTER_RECORD_NAME
    started_at = _now()
    record: dict[str, Any] = {
        "schema_version": ADAPTER_SCHEMA,
        "adapter": "sim/runner/gazebo_runner.py",
        "issue": 543,
        "status": "NOT_EXECUTED",
        "exit_code": EXIT_NOT_EXECUTED,
        "reason": None,
        "started_at": started_at,
        "finished_at": None,
        "resolved": {
            "manifest": str(manifest_path),
            "run_dir": str(run_dir),
            "output": str(output),
        },
        "ordering": {
            "physics_event_order_may_differ": True,
            "note": (
                "the materialised scene and its hash are seed-deterministic; Gazebo physics event order, timing "
                "and sensor noise are not, and sequence_no remains the authoritative order"
            ),
        },
        "reset_isolation": {
            "mode": "one simulator process per manifest in a fresh run directory",
            "shared_state": False,
            "stale_output_removed_before_start": False,
        },
        "simulator": {"command": None, "exit_code": None, "timed_out": False},
        "events": {"path": output.name, "validated": False, "bytes": None},
        # Never set release_eligible here: the existing eligibility gates own it.
    }
    exit_code = EXIT_NOT_EXECUTED

    def finish(code: int, reason: str | None) -> int:
        nonlocal exit_code
        exit_code = code
        record.update(
            {
                "status": STATUS_BY_EXIT[code],
                "exit_code": code,
                "reason": reason,
                "finished_at": _now(),
            }
        )
        if run_dir.is_dir():
            _write_json(record_path, record)
        if reason:
            print(f"{STATUS_BY_EXIT[code]}: {reason}", file=sys.stderr)
        return code

    try:
        if not run_dir.is_dir():
            raise _refuse(f"run directory does not exist: {run_dir}")
        if output.parent != run_dir:
            raise _refuse(f"--output must live inside --run-dir; got {output} and {run_dir}")
        if not SAFE_ID.fullmatch(args.version):
            raise _refuse(f"version must be ASCII and filesystem-safe: {args.version!r}")
        payload, world, scene, scene_hash = _load_manifest(manifest_path)
        scenario_id = str(payload["scenario_id"])
        manifest_seed = int(payload["seed"])
        effective_seed = manifest_seed if args.seed is None else args.seed
        if not isinstance(effective_seed, int) or isinstance(effective_seed, bool):
            raise _refuse(f"effective seed must be an integer, got {effective_seed!r}")
        if not 0 <= effective_seed <= MAX_SEED:
            raise _refuse(f"effective seed must be in [0, {MAX_SEED}], got {effective_seed}")
        if effective_seed < manifest_seed:
            raise _refuse(
                f"effective seed {effective_seed} is below the manifest seed {manifest_seed}; "
                "seed base comes from sim_cli and cannot be negative"
            )

        scene_path = run_dir / "scene.json"
        if scene_path.is_file():
            try:
                existing_scene = json.loads(scene_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise _refuse(f"existing scene.json is unreadable: {exc}") from exc
            if existing_scene != scene:
                raise _refuse(
                    f"materialised scene in {scene_path} does not match manifest seed {manifest_seed}; "
                    "refusing to run a different scene under the same identity"
                )
        else:
            _write_json(scene_path, scene)

        commit = args.commit or _git_commit(ROOT)
        if not isinstance(commit, str) or not commit.strip():
            raise _refuse("could not determine the commit to attribute this run to")
        commit = commit.strip()
        resolved = {
            "manifest": str(manifest_path),
            "output": str(output),
            "run_dir": str(run_dir),
            "world": str(world),
            "world_version": str(payload["world_version"]),
            "scene": str(scene_path),
            "scene_hash": scene_hash,
            "seed": str(effective_seed),
            "manifest_seed": str(manifest_seed),
            "fault_type": str(payload["fault_type"]),
            "timeout_s": str(payload["timeout_s"]),
            "version": args.version,
            "scenario_id": scenario_id,
            "commit": commit,
            "adapter_record": str(record_path),
        }
        record["resolved"] = {
            "manifest": str(manifest_path),
            "run_dir": str(run_dir),
            "output": str(output),
            "world": str(world),
            "world_version": str(payload["world_version"]),
            "scene_hash": scene_hash,
            "seed": effective_seed,
            "manifest_seed": manifest_seed,
            "fault_type": str(payload["fault_type"]),
            "timeout_s": int(payload["timeout_s"]),
            "version": args.version,
            "scenario_id": scenario_id,
            "commit": commit,
        }
        raw_command = (args.simulator or os.environ.get("WORKBENCH_GZ_SIM_COMMAND", "")).strip()
        if not raw_command:
            raise _refuse(
                "no simulation driver configured: set WORKBENCH_GZ_SIM_COMMAND to the per-scenario driver that "
                "launches the pinned world and robot and writes the event log; a bare Gazebo binary cannot apply "
                "the manifest or emit the event-log contract"
            )
        command = _resolved_command(raw_command, resolved)
        record["simulator"]["command"] = command

        # Stale-log hygiene: anything already at --output belongs to an earlier
        # invocation and must not be accepted as this run's evidence.
        record["reset_isolation"]["stale_output_removed_before_start"] = _unlink_output(output)

        env = dict(os.environ)
        env.update({f"WORKBENCH_GZ_{key.upper()}": value for key, value in resolved.items()})
        timeout_s = int(payload["timeout_s"])
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        launch_started = time.monotonic()
        try:
            process = subprocess.Popen(
                command,
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=None,
                stderr=None,
                start_new_session=os.name != "nt",
                creationflags=creation_flags,
            )
        except (FileNotFoundError, OSError) as exc:
            raise _refuse(f"simulation driver could not start: {exc}") from exc

        try:
            return_code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(process)
            record["simulator"].update({"exit_code": process.poll(), "timed_out": True})
            record["events"]["bytes"] = output.stat().st_size if output.is_file() else None
            _unlink_output(output)
            return finish(
                EXIT_TIMED_OUT,
                f"simulator exceeded the {timeout_s}s manifest timeout and was terminated; partial output discarded",
            )
        elapsed_s = round(time.monotonic() - launch_started, 3)
        record["simulator"].update({"exit_code": return_code, "elapsed_s": elapsed_s})

        if return_code != 0:
            _unlink_output(output)
            return finish(
                EXIT_SIMULATOR_FAILED,
                f"simulator exited with status {return_code}; partial output discarded, run is not a pass",
            )

        validation_error = _validate_events(
            output,
            version=args.version,
            scenario_id=scenario_id,
            seed=effective_seed,
            commit=commit,
        )
        if validation_error is not None:
            _unlink_output(output)
            return finish(EXIT_INVALID_OUTPUT, validation_error)

        record["events"].update({"bytes": output.stat().st_size, "validated": True})
        return finish(EXIT_OK, None)
    except AdapterError as exc:
        return finish(exc.exit_code, str(exc))
    except Exception as exc:  # noqa: BLE001 - an unexpected adapter error must not read as a pass
        # Scratch state (adapter record, scene) may exist; the event log must not.
        try:
            _unlink_output(output)
        except AdapterError:
            pass
        record["events"]["validated"] = False
        return finish(EXIT_INVALID_OUTPUT, f"adapter error: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
