"""Issue #592: bind sim2real reference values to runs or mark them GAP.

The committed matrix cannot cite a simulation result that does not exist, so
these tests first prove the committed rows are honest ``GAP`` entries (each with
a reason, a producer and its owner, and the declared acceptance band).  They then
drive the recomputation with a synthetic run artifact to prove the two failure
paths the issue requires: a run-bound value that disagrees with its backing
artifact fails, and a reference that exceeds a declared band is reported as a
finding rather than a pass.

The synthetic artifact lives only in the test temporary directory.  It is not
Gazebo evidence, not a committed run and not a physical measurement.
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "hardware" / "validation" / "tools"
sys.path.insert(0, str(TOOLS))

import recompute_sim_reference as recompute

MATRIX_PATH = ROOT / "hardware" / "validation" / "sim2real-matrix.csv"
SCRIPT = TOOLS / "recompute_sim_reference.py"
RUN_ID = "gazebo-pick-place-2027-01-15-r1"
SCENARIO = "pick-place-red-block@1.0"
COMMIT = "a" * 40
RESPONSE_SAMPLES = [38.0, 39.0, 40.0, 41.0, 42.0]
POSITION_SAMPLES = [-0.4, 0.7, -0.2]
GRASP_SAMPLES = [True, True, False, True]


def _matrix_rows() -> list[dict[str, str]]:
    with MATRIX_PATH.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _write_matrix(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(recompute.REQUIRED_COLUMNS))
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row.get(name, "") for name in recompute.REQUIRED_COLUMNS})


def _write_artifact(
    runs_root: Path,
    *,
    run_id: str = RUN_ID,
    scenario: str = SCENARIO,
    commit: str = COMMIT,
    measurements: dict | None = None,
    overrides: dict | None = None,
) -> Path:
    payload = {
        "schema_version": recompute.ARTIFACT_SCHEMA_VERSION,
        "run_id": run_id,
        "scenario_identity": scenario,
        "commit": commit,
        "runner": "gazebo",
        "evidence_boundary": {"scope": "simulation-only", "physical": False, "mcu": False},
        "measurements": measurements
        if measurements is not None
        else {
            "response_time": {"unit": "ms", "samples": RESPONSE_SAMPLES},
            "position_accuracy": {"unit": "mm", "samples": POSITION_SAMPLES},
            "grasp_success": {"unit": "%", "samples": GRASP_SAMPLES},
        },
    }
    payload.update(overrides or {})
    path = runs_root / run_id / recompute.ARTIFACT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _bound_rows(*, response: str = "42.0 ms", position: str = "0.70 mm", grasp: str = "75.0%") -> list[dict[str, str]]:
    rows = _matrix_rows()
    bindings = {
        "response_time": (response, "p95"),
        "position_accuracy": (position, "max_abs"),
        "grasp_success": (grasp, "success_rate"),
    }
    for row in rows:
        binding = bindings.get(row["dimension"])
        if binding is None:
            continue
        row["sim_reference"] = binding[0]
        row["sim_reference_run"] = RUN_ID
        row["sim_reference_scenario"] = SCENARIO
        row["sim_reference_commit"] = COMMIT
        row["sim_reference_rule"] = binding[1]
        row["gap_reason"] = ""
        row["gap_producer"] = ""
    return rows


def test_committed_sim2real_matrix_has_no_invented_references() -> None:
    report = recompute.evaluate_matrix()

    assert report["status"] == "PASS"
    assert report["failures"] == []
    assert report["findings"] == []
    assert report["gap_count"] == len(report["rows"])
    assert report["run_bound_count"] == 0
    assert recompute.REQUIRED_DIMENSIONS <= {row["dimension"] for row in report["rows"]}
    for row in report["rows"]:
        assert row["status"] == "GAP", row["dimension"]
        assert row["sim_reference"] == "GAP"
        assert row["gap_reason"].strip(), row["dimension"]
        assert row["producer"].strip(), row["dimension"]
        assert row["owner"].strip(), row["dimension"]
        assert row["acceptance_band"] == recompute.DECLARED_ACCEPTANCE_BANDS[row["dimension"]]


def test_cli_recompute_passes_on_the_committed_matrix(tmp_path: Path) -> None:
    report_path = tmp_path / "sim2real-report.json"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--report", str(report_path)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "RESULT: PASS (8 GAP, 0 run-bound, 0 finding(s))" in result.stdout
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "PASS"
    assert report["schema_version"] == recompute.REPORT_SCHEMA_VERSION


def test_run_bound_references_are_recomputed_from_run_artifacts(tmp_path: Path) -> None:
    matrix = tmp_path / "sim2real-matrix.csv"
    runs_root = tmp_path / "runs"
    _write_matrix(matrix, _bound_rows())
    _write_artifact(runs_root)

    report = recompute.evaluate_matrix(matrix, runs_root)

    assert report["status"] == "PASS", report["failures"]
    assert report["run_bound_count"] == 3
    rows = {row["dimension"]: row for row in report["rows"]}
    assert rows["response_time"]["status"] == "MATCH"
    assert rows["response_time"]["computed"] == "42.0 ms"
    assert rows["position_accuracy"]["computed"] == "0.70 mm"
    assert rows["grasp_success"]["computed"] == "75.0%"
    assert rows["motor_current"]["status"] == "GAP"


def test_edited_reference_without_a_matching_run_fails(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    _write_artifact(runs_root)

    edited = _bound_rows(response="43.0 ms")
    matrix = tmp_path / "edited.csv"
    _write_matrix(matrix, edited)
    report = recompute.evaluate_matrix(matrix, runs_root)
    assert report["status"] == "FAIL"
    assert any("records '43.0 ms'" in failure and "recomputes '42.0 ms'" in failure for failure in report["failures"])

    missing = _bound_rows()
    matrix = tmp_path / "missing-run.csv"
    _write_matrix(matrix, missing)
    report = recompute.evaluate_matrix(matrix, tmp_path / "empty-runs")
    assert report["status"] == "FAIL"
    assert any("no backing run artifact" in failure for failure in report["failures"])

    unbacked = _matrix_rows()
    next(row for row in unbacked if row["dimension"] == "response_time")["sim_reference"] = "50 ms"
    matrix = tmp_path / "unbacked.csv"
    _write_matrix(matrix, unbacked)
    report = recompute.evaluate_matrix(matrix, runs_root)
    assert report["status"] == "FAIL"
    assert any("not bound to a run" in failure for failure in report["failures"])


def test_gap_rows_need_reason_producer_owner_and_declared_band(tmp_path: Path) -> None:
    cases = (
        ("gap_reason", "", "must name why no simulation reference exists"),
        ("gap_producer", "", "must name what would produce the reference"),
        ("owner", "", "owner is required"),
        ("acceptance_band", "<50% deviation", "acceptance band changed"),
    )
    for field, value, expected in cases:
        rows = _matrix_rows()
        next(row for row in rows if row["dimension"] == "response_time")[field] = value
        matrix = tmp_path / f"{field}.csv"
        _write_matrix(matrix, rows)
        report = recompute.evaluate_matrix(matrix, tmp_path / "runs")
        assert report["status"] == "FAIL", field
        assert any(expected in failure for failure in report["failures"]), (field, report["failures"])

    rows = [row for row in _matrix_rows() if row["dimension"] != "thermal rise"]
    matrix = tmp_path / "dropped.csv"
    _write_matrix(matrix, rows)
    report = recompute.evaluate_matrix(matrix, tmp_path / "runs")
    assert report["status"] == "FAIL"
    assert any("thermal rise: required dimension is missing" in failure for failure in report["failures"])


def test_unachievable_sim_reference_is_reported_as_a_finding_not_a_pass(tmp_path: Path) -> None:
    matrix = tmp_path / "sim2real-matrix.csv"
    runs_root = tmp_path / "runs"
    rows = _bound_rows(position="3.00 mm")
    _write_matrix(matrix, rows)
    _write_artifact(
        runs_root,
        measurements={
            "response_time": {"unit": "ms", "samples": RESPONSE_SAMPLES},
            "position_accuracy": {"unit": "mm", "samples": [3.0, -1.0, 0.5]},
            "grasp_success": {"unit": "%", "samples": GRASP_SAMPLES},
        },
    )

    report = recompute.evaluate_matrix(matrix, runs_root)

    assert report["status"] == "FINDINGS"
    assert report["failures"] == []
    assert report["finding_count"] == 1
    assert "exceeds the declared band" in report["findings"][0]
    assert "3.00 mm" in report["findings"][0]
    rows_by_dimension = {row["dimension"]: row for row in report["rows"]}
    assert rows_by_dimension["position_accuracy"]["status"] == "FINDING"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--matrix", str(matrix), "--runs-root", str(runs_root)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 1
    assert "RESULT: FINDINGS" in result.stdout


def test_run_artifact_must_bind_the_row_and_stay_simulation_only(tmp_path: Path) -> None:
    bad_artifacts = (
        ("commit mismatch", {"commit": "b" * 40}),
        ("scenario mismatch", {"scenario": "sort-parcels@0.2"}),
        (
            "physical boundary",
            {"overrides": {"evidence_boundary": {"scope": "simulation-only", "physical": True, "mcu": False}}},
        ),
        ("wrong schema", {"overrides": {"schema_version": "other-v1"}}),
    )
    for label, kwargs in bad_artifacts:
        matrix = tmp_path / f"{label.replace(' ', '-')}.csv"
        runs_root = tmp_path / f"runs-{label.replace(' ', '-')}"
        _write_matrix(matrix, _bound_rows())
        _write_artifact(runs_root, **kwargs)
        report = recompute.evaluate_matrix(matrix, runs_root)
        assert report["status"] == "FAIL", label
        assert report["failures"], label

    matrix = tmp_path / "gpio.csv"
    runs_root = tmp_path / "runs-gpio"
    rows = _matrix_rows()
    next(row for row in rows if row["dimension"] == "motor_current").update(
        {
            "sim_reference": "1.2 A",
            "sim_reference_run": RUN_ID,
            "sim_reference_scenario": SCENARIO,
            "sim_reference_commit": COMMIT,
            "sim_reference_rule": "p95",
            "gap_reason": "",
            "gap_producer": "",
        }
    )
    _write_matrix(matrix, rows)
    _write_artifact(runs_root)
    report = recompute.evaluate_matrix(matrix, runs_root)
    assert report["status"] == "FAIL"
    assert any("simulation cannot supply it" in failure for failure in report["failures"])
