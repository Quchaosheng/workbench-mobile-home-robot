"""Issue #576: negative conformance for the evidence-class promotion path.

These tests drive the *software* promotion path with a stand-in runner supplied
through ``WORKBENCH_GAZEBO_COMMAND``.  No Gazebo simulator, world or hardware is
involved, so a pass here checks the mapping rules on the software axis only; it
is not real Gazebo or physical evidence.

Both directions of the promotion rule are exercised:

* a run recorded by the stand-in runner is a real run artifact for a registered
  scenario identity, and a registry manifest that declares ``GAZEBO`` promotes
  its readiness row to ``gazebo: true`` and ``release_eligible: true`` while
  ``physical`` stays false;
* the same successful runner with a manifest that still declares
  ``SCRIPTED_FIXTURE`` refuses to raise the class and keeps the row release
  ineligible;
* a runner that exits non-zero is recorded as a failure, never as an executed
  pass, and a ``SCRIPTED_FIXTURE`` row stays off the Gazebo and physical axes.

``sim_cli`` distinguishes a launched runner that failed (``FAILED``) from one
that never started (``NOT_EXECUTED``).  This suite asserts that implemented,
truthful state rather than relabelling a failed execution as not executed; the
important guarantee for the report is that the row is never promoted to a pass.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "tools" / "scripts"
sys.path[:0] = [
    str(SCRIPTS),
    str(ROOT / "libs/kernel"),
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/world_model"),
]

import readiness_report as readiness
import sim_cli
from sim_cli import load_scenarios, run_scenario

SCENARIO_PATH = ROOT / "sim" / "scenarios" / "frozen" / "normal-001.json"
REGISTRY_MANIFEST = ROOT / "sim" / "registry" / "pick-place-red-block.json"
CORPUS_PATH = ROOT / "tools" / "qa" / "scenario-conformance-v1.json"
IDENTITY = "pick-place-red-block@1.0"
RUN_VERSION = "standin-evidence-class-v1"
TEST_MODULE = "tests/integration/test_evidence_class_promotion.py"
PROMOTION_TESTS = (
    f"{TEST_MODULE}::test_evidence_class_promotion_gazebo_manifest_with_stand_in_runner",
    f"{TEST_MODULE}::test_evidence_class_promotion_refuses_scripted_fixture_manifest_with_stand_in_runner",
    f"{TEST_MODULE}::test_evidence_class_promotion_rejects_failing_stand_in_runner",
)


def _write_stand_in_runner(tmp_path: Path, *, exit_code: int = 0) -> Path:
    """Write the small synthetic runner used instead of Gazebo.

    It imports the repository's own scripted event generator so the run
    artifact passes the normal event-log validation; that makes the successful
    case a real recorded run without any simulator installed.
    """

    script = tmp_path / "standin_gazebo.py"
    if exit_code:
        script.write_text(
            "import sys\nprint('stand-in runner refused the run', file=sys.stderr)\nraise SystemExit(7)\n",
            encoding="utf-8",
        )
        return script
    commit = sim_cli._git_commit()
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "from run_evaluation import scripted_events\n"
        "output, manifest_path, seed_base = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "manifest = json.loads(manifest_path.read_text(encoding='utf-8'))\n"
        f"events = scripted_events({RUN_VERSION!r}, manifest, {commit!r}, seed_base)\n"
        "output.write_text(''.join(json.dumps(event) + '\\n' for event in events), encoding='utf-8')\n",
        encoding="utf-8",
    )
    return script


def _run_stand_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, exit_code: int = 0
) -> tuple[sim_cli.RunResult, Path]:
    runner = _write_stand_in_runner(tmp_path, exit_code=exit_code)
    command = shlex.join([sys.executable, str(runner), "{output}", "{manifest}", "1000"])
    monkeypatch.setenv("WORKBENCH_GAZEBO_COMMAND", command)
    scenario = load_scenarios([SCENARIO_PATH])[0]
    result = run_scenario(
        scenario,
        runner="gazebo",
        output_dir=tmp_path / "runs",
        version=RUN_VERSION,
    )
    return result, Path(result.artifact_dir)


def _registry_with_status(tmp_path: Path, evidence_status: str) -> Path:
    payload = json.loads(REGISTRY_MANIFEST.read_text(encoding="utf-8"))
    payload["evidence_status"] = evidence_status
    root = tmp_path / f"registry-{evidence_status.lower()}"
    root.mkdir()
    (root / REGISTRY_MANIFEST.name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return root


def _report_row(report: dict, identity: str) -> dict:
    rows = [row for row in report["scenarios"] if row["identity"] == identity]
    assert len(rows) == 1, f"expected one readiness row for {identity}, found {len(rows)}"
    return rows[0]


def test_evidence_class_promotion_gazebo_manifest_with_stand_in_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, artifact = _run_stand_in(tmp_path, monkeypatch)

    assert result.status == "EXECUTED"
    assert result.executed is True
    # A run artifact never claims release eligibility by itself; the report
    # derives it from the committed manifest status.
    assert result.release_eligible is False
    metadata = json.loads((artifact / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["runner"] == "gazebo"
    assert metadata["registry_identity"] == IDENTITY
    assert metadata["status"] == "EXECUTED"
    assert metadata["process_exit_code"] == 0
    assert (artifact / "events.jsonl").is_file()
    assert (artifact / "source-manifest.json").is_file()

    monkeypatch.setattr(readiness, "REGISTRY_ROOT", _registry_with_status(tmp_path, "GAZEBO"))
    row = _report_row(readiness.build_report(), IDENTITY)

    assert row["execution_status"] == "GAZEBO"
    assert row["evidence_classes"] == {
        "software": True,
        "scripted_fixture": True,
        "gazebo": True,
        "physical": False,
    }
    assert row["release_eligible"] is True
    assert row["rendered_as_success"] is True


def test_evidence_class_promotion_refuses_scripted_fixture_manifest_with_stand_in_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, artifact = _run_stand_in(tmp_path, monkeypatch)

    # The stand-in runner succeeded, but the manifest still declares a scripted
    # fixture, so execution success alone must not promote the row.
    assert result.status == "EXECUTED"
    assert (artifact / "events.jsonl").is_file()
    monkeypatch.setattr(readiness, "REGISTRY_ROOT", _registry_with_status(tmp_path, "SCRIPTED_FIXTURE"))
    row = _report_row(readiness.build_report(), IDENTITY)

    assert row["execution_status"] == "SCRIPTED_FIXTURE"
    assert row["evidence_classes"] == {
        "software": True,
        "scripted_fixture": True,
        "gazebo": False,
        "physical": False,
    }
    assert row["release_eligible"] is False
    assert row["rendered_as_success"] is False


def test_evidence_class_promotion_rejects_failing_stand_in_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, artifact = _run_stand_in(tmp_path, monkeypatch, exit_code=7)

    assert result.status == "FAILED"
    assert result.status not in {"EXECUTED", "SCRIPTED_FIXTURE", "NOT_EXECUTED"}
    assert result.release_eligible is False
    assert result.exit_code == sim_cli.EXIT_CODES["FAILED"]
    metadata = json.loads((artifact / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "FAILED"
    assert metadata["process_exit_code"] == 7
    assert "runner exited with status 7" in metadata["reason"]
    assert "stand-in runner refused the run" in (artifact / "stderr.log").read_text(encoding="utf-8")

    monkeypatch.setattr(readiness, "REGISTRY_ROOT", _registry_with_status(tmp_path, "SCRIPTED_FIXTURE"))
    row = _report_row(readiness.build_report(), IDENTITY)

    assert row["evidence_classes"]["gazebo"] is False
    assert row["evidence_classes"]["physical"] is False
    assert row["release_eligible"] is False
    assert row["rendered_as_success"] is False


def test_evidence_class_promotion_is_recorded_as_a_software_axis_check() -> None:
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    checks = corpus.get("software_axis_checks")
    assert isinstance(checks, list)
    recorded = {
        reference
        for check in checks
        if isinstance(check, dict) and check.get("scope") == "software-axis"
        for reference in check.get("tests", [])
    }
    assert set(PROMOTION_TESTS) <= recorded
    for reference in PROMOTION_TESTS:
        relative_path, _, function_name = reference.partition("::")
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert f"def {function_name}(" in source
