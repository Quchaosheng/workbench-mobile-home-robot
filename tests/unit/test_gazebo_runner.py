"""Issue #543: the reference adapter for the WORKBENCH_GAZEBO_COMMAND hook.

These tests exercise the adapter mechanics with a committed **test double**
(``sim/runner/fixtures/fixture_simulator.py``), not Gazebo. They prove that the
adapter:

* refuses an out-of-bounds manifest, a missing world or a missing driver before
  any simulator starts, and reports ``NOT_EXECUTED``;
* applies the manifest seed, world, fault type and timeout, and hands the
  resolved values to the driver;
* enforces the manifest timeout, discards partial output on a crash/timeout and
  never counts a stale event log;
* accepts only an event log the existing validator accepts, and records the
  scene hash and the "physics event order may differ" caveat;
* never writes ``release_eligible`` itself.

A bundle produced through the hook with the stand-in driver carries the
environment class ``GAZEBO`` because that is how ``sim_cli.py`` maps any started
``gazebo`` runner; the fixture marks every event ``"runner": "stand-in-fixture"`
and the test keeps the bundle in a temporary directory and deletes it. **No
Gazebo run is claimed anywhere in this file**, and no real Gazebo is available on
this host (no ``gz``/``gazebo`` binary, no ``ros_gz_sim``/``ros_gz_brige``).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "sim" / "runner" / "gazebo_runner.py"
FIXTURE = ROOT / "sim" / "runner" / "fixtures" / "fixture_simulator.py"
FROZEN_MANIFEST = ROOT / "sim" / "scenarios" / "frozen" / "normal-001.json"

sys.path[:0] = [
    str(ROOT / "sim/runner"),
    str(ROOT / "tools/scripts"),
    str(ROOT / "libs/kernel"),
    str(ROOT / "libs/contracts"),
]

import gazebo_runner

EXIT_OK = gazebo_runner.EXIT_OK
EXIT_NOT_EXECUTED = gazebo_runner.EXIT_NOT_EXECUTED
EXIT_SIMULATOR_FAILED = gazebo_runner.EXIT_SIMULATOR_FAILED
EXIT_TIMED_OUT = gazebo_runner.EXIT_TIMED_OUT
EXIT_INVALID_OUTPUT = gazebo_runner.EXIT_INVALID_OUTPUT


def _manifest(run_dir: Path, **overrides: object) -> tuple[Path, dict[str, object]]:
    payload = json.loads(FROZEN_MANIFEST.read_text(encoding="utf-8"))
    payload.update(overrides)
    path = run_dir / "source-manifest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path, payload


def _driver(mode: str, *extra: str) -> str:
    return shlex.join([sys.executable, str(FIXTURE), "--mode", mode, *extra])


def _argv(
    manifest: Path,
    run_dir: Path,
    *,
    seed: int | None = 1101,
    version: str = "adapter-test",
    output: Path | None = None,
) -> list[str]:
    args = [
        "--manifest",
        str(manifest),
        "--output",
        str(output if output is not None else run_dir / "events.jsonl"),
        "--run-dir",
        str(run_dir),
        "--version",
        version,
    ]
    if seed is not None:
        args += ["--seed", str(seed)]
    return args


def _record(run_dir: Path) -> dict[str, object]:
    return json.loads((run_dir / "gazebo-adapter.json").read_text(encoding="utf-8"))


# --- NOT_EXECUTED paths -------------------------------------------------------


def test_no_driver_configured_is_not_executed(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, payload = _manifest(run_dir)
    monkeypatch.delenv("WORKBENCH_GZ_SIM_COMMAND", raising=False)

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_NOT_EXECUTED
    captured = capsys.readouterr()
    assert "NOT_EXECUTED" in captured.err
    assert "no simulation driver configured" in captured.err
    assert not (run_dir / "events.jsonl").exists()
    record = _record(run_dir)
    assert record["status"] == "NOT_EXECUTED"
    assert record["exit_code"] == EXIT_NOT_EXECUTED
    assert record["resolved"]["fault_type"] == payload["fault_type"]
    assert record["ordering"]["physics_event_order_may_differ"] is True
    assert record["events"]["validated"] is False
    assert "release_eligible" not in record, "the adapter must not decide release eligibility"


def test_missing_driver_executable_is_not_executed(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", "definitely-not-installed-gz-driver --flag")

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_NOT_EXECUTED
    captured = capsys.readouterr()
    assert "NOT_EXECUTED" in captured.err
    assert "executable not found" in captured.err
    assert _record(run_dir)["status"] == "NOT_EXECUTED"
    assert not (run_dir / "events.jsonl").exists()


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"timeout_s": 601}, "timeout_s"),
        ({"timeout_s": 0}, "timeout_s"),
        ({"seed": -1}, "seed"),
        ({"seed": 2**32}, "seed"),
        ({"oracle_allowed": True}, "oracle_allowed"),
        ({"scenario_id": "Not A Safe Id"}, "scenario_id"),
        ({"world_version": "WorkbenchSim-v9"}, "world_version"),
        ({"fault_type": "earthquake"}, "fault_type"),
        ({"task_id": "task-unknown"}, "materialised"),
    ],
)
def test_out_of_bounds_manifest_is_refused_before_the_driver_starts(
    tmp_path, monkeypatch, capsys, overrides, expected
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir, **overrides)
    env_dump = tmp_path / "driver-env.json"
    monkeypatch.setenv("FIXTURE_ENV_DUMP", str(env_dump))
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_NOT_EXECUTED
    captured = capsys.readouterr()
    assert "NOT_EXECUTED" in captured.err
    assert expected in captured.err.lower() or expected in captured.err, captured.err
    assert not env_dump.exists(), "the simulator driver must not start for a refused manifest"
    assert not (run_dir / "events.jsonl").exists()
    assert _record(run_dir)["status"] == "NOT_EXECUTED"


def test_effective_seed_below_the_manifest_seed_is_refused(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir, seed=101)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir, seed=50))

    assert code == EXIT_NOT_EXECUTED
    assert "below the manifest seed" in capsys.readouterr().err


def test_output_outside_the_run_directory_is_refused(tmp_path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir, output=tmp_path / "elsewhere" / "events.jsonl"))

    assert code == EXIT_NOT_EXECUTED
    assert _record(run_dir)["status"] == "NOT_EXECUTED"


def test_a_mismatched_scene_for_the_same_seed_is_refused(tmp_path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    (run_dir / "scene.json").write_text(json.dumps({"scenario_id": "tampered"}), encoding="utf-8")
    env_dump = tmp_path / "driver-env.json"
    monkeypatch.setenv("FIXTURE_ENV_DUMP", str(env_dump))
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_NOT_EXECUTED
    assert not env_dump.exists()
    assert "does not match manifest seed" in _record(run_dir)["reason"]


# --- resolved inputs and acceptance ------------------------------------------


def test_driver_receives_resolved_manifest_and_a_valid_log_is_accepted(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, payload = _manifest(run_dir)
    env_dump = tmp_path / "driver-env.json"
    monkeypatch.setenv("FIXTURE_ENV_DUMP", str(env_dump))
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir, seed=1101, version="v-test"))

    assert code == EXIT_OK
    assert capsys.readouterr().err == ""
    events_path = run_dir / "events.jsonl"
    assert events_path.is_file() and events_path.stat().st_size > 0
    record = _record(run_dir)
    assert record["status"] == "EXECUTED"
    assert record["events"]["validated"] is True
    resolved = record["resolved"]
    assert resolved["scenario_id"] == payload["scenario_id"]
    assert resolved["seed"] == 1101
    assert resolved["manifest_seed"] == payload["seed"]
    assert resolved["world_version"] == payload["world_version"]
    assert resolved["fault_type"] == payload["fault_type"]
    assert resolved["timeout_s"] == payload["timeout_s"]
    assert resolved["world"].endswith("workbench_tabletop_v0.sdf")
    assert record["reset_isolation"]["stale_output_removed_before_start"] is False
    assert "release_eligible" not in record

    received = json.loads(env_dump.read_text(encoding="utf-8"))
    assert received["WORKBENCH_GZ_SCENARIO_ID"] == payload["scenario_id"]
    assert received["WORKBENCH_GZ_SEED"] == "1101"
    assert received["WORKBENCH_GZ_MANIFEST_SEED"] == str(payload["seed"])
    assert received["WORKBENCH_GZ_WORLD"].endswith("workbench_tabletop_v0.sdf")
    assert received["WORKBENCH_GZ_WORLD_VERSION"] == payload["world_version"]
    assert received["WORKBENCH_GZ_FAULT_TYPE"] == payload["fault_type"]
    assert received["WORKBENCH_GZ_TIMEOUT_S"] == str(payload["timeout_s"])
    assert received["WORKBENCH_GZ_SCENE_HASH"] == resolved["scene_hash"]
    assert received["WORKBENCH_GZ_OUTPUT"] == str(events_path.resolve())
    assert received["WORKBENCH_GZ_RUN_DIR"] == str(run_dir.resolve())
    assert received["WORKBENCH_GZ_VERSION"] == "v-test"
    assert received["WORKBENCH_GZ_COMMIT"]

    # The fixture event log is marked as a stand-in, so it cannot be mistaken for Gazebo evidence.
    first = json.loads(events_path.read_text(encoding="utf-8").splitlines()[0])
    assert first["evaluation"]["fixture"] is True
    assert first["evaluation"]["runner"] == "stand-in-fixture"


def test_effective_seed_defaults_to_the_manifest_seed(tmp_path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, payload = _manifest(run_dir)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir, seed=None))

    assert code == EXIT_OK
    assert _record(run_dir)["resolved"]["seed"] == payload["seed"]


def test_same_manifest_and_seed_produce_the_same_scene_and_hash(tmp_path, monkeypatch) -> None:
    scene_bytes: list[bytes] = []
    hashes: list[str] = []
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))
    for name in ("run-a", "run-b"):
        run_dir = tmp_path / name
        run_dir.mkdir()
        manifest, _ = _manifest(run_dir)
        assert gazebo_runner.run(_argv(manifest, run_dir)) == EXIT_OK
        scene_bytes.append((run_dir / "scene.json").read_bytes())
        hashes.append(str(_record(run_dir)["resolved"]["scene_hash"]))
    assert scene_bytes[0] == scene_bytes[1]
    assert hashes[0] == hashes[1]


def test_analogue_fault_scene_is_passed_through(tmp_path, monkeypatch) -> None:
    source = ROOT / "sim" / "scenarios" / "hardware-analogues" / "supply-undervoltage-001.json"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest = run_dir / "source-manifest.json"
    manifest.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))

    code = gazebo_runner.run(_argv(manifest, run_dir, seed=1301))

    assert code == EXIT_OK
    assert _record(run_dir)["resolved"]["fault_type"] == "supply_undervoltage"


# --- failure, timeout and stale-output paths ---------------------------------


def test_driver_crash_is_failed_and_partial_output_is_discarded(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("crash"))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_SIMULATOR_FAILED
    assert not (run_dir / "events.jsonl").exists(), "a partial log from a crashed simulator must not survive"
    record = _record(run_dir)
    assert record["status"] == "FAILED"
    assert record["simulator"]["exit_code"] == 3
    assert "status 3" in record["reason"]
    assert "FAILED" in capsys.readouterr().err


def test_driver_timeout_is_enforced_and_reported(tmp_path, monkeypatch, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir, timeout_s=1)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("sleep", "--sleep-s", "10"))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_TIMED_OUT
    assert not (run_dir / "events.jsonl").exists()
    record = _record(run_dir)
    assert record["status"] == "TIMED_OUT"
    assert record["simulator"]["timed_out"] is True
    assert "1s manifest timeout" in record["reason"]
    assert "TIMED_OUT" in capsys.readouterr().err


def test_two_runs_in_one_directory_do_not_count_a_stale_event_log(tmp_path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    output = run_dir / "events.jsonl"
    output.write_text('{"stale": true}\n', encoding="utf-8")
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("empty"))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_INVALID_OUTPUT
    assert not output.exists(), "the stale log must have been removed before launch"
    record = _record(run_dir)
    assert record["reset_isolation"]["stale_output_removed_before_start"] is True
    assert record["status"] == "INVALID_OUTPUT"
    assert "did not produce events.jsonl" in record["reason"]


def test_two_consecutive_run_directories_keep_independent_logs(tmp_path, monkeypatch) -> None:
    """The stale-log case above is not hiding a shared output path between runs."""

    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver("ok"))
    outputs: list[bytes] = []
    for name in ("first", "second"):
        run_dir = tmp_path / name
        run_dir.mkdir()
        manifest, _ = _manifest(run_dir)
        assert gazebo_runner.run(_argv(manifest, run_dir)) == EXIT_OK
        outputs.append((run_dir / "events.jsonl").read_bytes())
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("mode", ["garbage", "wrong-seed"])
def test_invalid_event_logs_are_refused(tmp_path, monkeypatch, capsys, mode) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest, _ = _manifest(run_dir)
    monkeypatch.setenv("WORKBENCH_GZ_SIM_COMMAND", _driver(mode))

    code = gazebo_runner.run(_argv(manifest, run_dir))

    assert code == EXIT_INVALID_OUTPUT
    assert not (run_dir / "events.jsonl").exists()
    record = _record(run_dir)
    assert record["status"] == "INVALID_OUTPUT"
    assert "event log failed validation" in record["reason"]
    assert "INVALID_OUTPUT" in capsys.readouterr().err


# --- the sim_cli hook ---------------------------------------------------------


def _hook_env(simulator_command: str | None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("WORKBENCH_GAZEBO_COMMAND", None)
    env.pop("WORKBENCH_GZ_SIM_COMMAND", None)
    env.pop("FIXTURE_ENV_DUMP", None)
    if simulator_command is not None:
        env["WORKBENCH_GZ_SIM_COMMAND"] = simulator_command
    env["WORKBENCH_GAZEBO_COMMAND"] = shlex.join(
        [
            sys.executable,
            str(ADAPTER),
            "--manifest",
            "{manifest}",
            "--output",
            "{output}",
            "--seed",
            "{seed}",
            "--version",
            "{version}",
            "--run-dir",
            "{run_dir}",
        ]
    )
    return env


def _sim_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools/scripts/sim_cli.py"), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def test_hook_without_a_driver_never_produces_a_pass(tmp_path) -> None:
    runs_root = tmp_path / "runs"
    result = _sim_cli(
        ["run", "normal-001", "--runner", "gazebo", "--output-dir", str(runs_root), "--version", "hook-refusal"],
        _hook_env(None),
    )

    assert result.returncode != 0
    bundles = [path for path in runs_root.iterdir() if path.is_dir()]
    assert len(bundles) == 1
    metadata = json.loads((bundles[0] / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] != "EXECUTED"
    assert metadata["release_eligible"] is False
    assert not (bundles[0] / "events.jsonl").exists()
    assert "NOT_EXECUTED: no simulation driver configured" in (bundles[0] / "stderr.log").read_text(encoding="utf-8")


def test_sim_cli_without_a_configured_hook_is_not_executed(tmp_path) -> None:
    runs_root = tmp_path / "runs"
    env = dict(os.environ)
    env.pop("WORKBENCH_GAZEBO_COMMAND", None)
    result = _sim_cli(
        ["run", "normal-001", "--runner", "gazebo", "--output-dir", str(runs_root), "--version", "no-hook"],
        env,
    )

    assert result.returncode == 2
    assert "NOT_EXECUTED" in result.stdout + result.stderr
    assert not runs_root.exists() or not list(runs_root.glob("*/events.jsonl"))


def test_hook_mechanics_with_stand_in_driver_produce_checkable_provenance(tmp_path) -> None:
    """Hook + stand-in driver mechanics only: this is NOT a Gazebo run.

    The stand-in driver marks every event ``fixture: true``. What is proven here
    is that the adapter's output (event log + resolved record) makes the run
    bundle's identity and provenance checkable by the existing gates. The bundle
    is written to a temporary directory and never cited as evidence.
    """

    runs_root = tmp_path / "runs"
    result = _sim_cli(
        ["run", "normal-001", "--runner", "gazebo", "--output-dir", str(runs_root), "--version", "hook-mechanics"],
        _hook_env(_driver("ok")),
    )

    assert result.returncode == 0, result.stderr
    assert "[EXECUTED]" in result.stdout
    bundles = [path for path in runs_root.iterdir() if path.is_dir()]
    assert len(bundles) == 1
    bundle = bundles[0]
    metadata = json.loads((bundle / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "EXECUTED"
    assert metadata["runner"] == "gazebo"
    assert metadata["release_eligible"] is False
    assert metadata["environment_class"] == "GAZEBO"
    assert (bundle / "events.jsonl").is_file()
    assert (bundle / "gazebo-adapter.json").is_file()
    adapter_record = json.loads((bundle / "gazebo-adapter.json").read_text(encoding="utf-8"))
    assert adapter_record["status"] == "EXECUTED"
    assert adapter_record["events"]["validated"] is True
    assert adapter_record["ordering"]["physics_event_order_may_differ"] is True
    assert "release_eligible" not in adapter_record

    first_event = json.loads((bundle / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert first_event["evaluation"]["fixture"] is True
    assert first_event["evaluation"]["runner"] == "stand-in-fixture"

    provenance = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tools/scripts/check_run_provenance.py"),
            "--runs-root",
            str(runs_root),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert provenance.returncode == 0, provenance.stdout + provenance.stderr
    assert "PASS" in provenance.stdout
