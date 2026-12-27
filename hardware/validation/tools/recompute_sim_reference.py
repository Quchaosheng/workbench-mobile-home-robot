#!/usr/bin/env python3
"""Recompute sim2real reference values from run artifacts (Issue #592).

``hardware/validation/sim2real-matrix.csv`` compares simulation references with
eventual real measurements across seven declared dimensions (plus the power-up
sequence row).  A reference value that is not tied to a run and a commit is a
number nobody can fail, so every row is either:

* ``GAP`` -- no simulation can supply it yet, with a ``gap_reason`` and the
  ``gap_producer`` that would produce it (and the row's existing owner); or
* run-bound -- the row names a ``sim_reference_run``, a
  ``sim_reference_scenario``, the ``sim_reference_commit`` and the
  ``sim_reference_rule`` used to derive the value from the raw samples in
  ``runs/sim2real/<run>/reference-run.json``.

The script recomputes every run-bound value from the raw samples and fails when
the matrix and the artifact disagree.  Acceptance bands are compared with the
declared bands in this file; widening one is a failure.  When a recorded
simulation reference violates a quantitative declared band, the drift check
still passes but the result is ``FINDINGS`` rather than ``PASS``.

This tool never starts a simulator, never writes the matrix, and never claims
physical or Gazebo evidence.  A run-bound row only proves what the supplied
artifact contains; today the committed matrix is entirely ``GAP`` because no
household-world Gazebo run exists.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "hardware" / "validation"
DEFAULT_MATRIX = PACKAGE / "sim2real-matrix.csv"
DEFAULT_RUNS_ROOT = ROOT / "runs" / "sim2real"
ARTIFACT_NAME = "reference-run.json"
ARTIFACT_SCHEMA_VERSION = "sim2real-reference-run-v1"
REPORT_SCHEMA_VERSION = "sim2real-reference-report-v1"
MAX_SAMPLES = 100_000
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# The seven comparison dimensions named by Issue #592, plus the power-up row the
# matrix already carries.  Every matrix row must be declared here so the script
# refuses a renamed or silently dropped dimension.
REQUIRED_DIMENSIONS = frozenset(
    {
        "response_time",
        "position_accuracy",
        "grasp_success",
        "motor_current",
        "collision_response",
        "CAN latency",
        "thermal rise",
    }
)

# The bands declared in the committed matrix.  This issue does not widen a band;
# any edit to these cells is a failure, which is what keeps a simulated result
# from being made to pass by moving the goalposts.
DECLARED_ACCEPTANCE_BANDS: dict[str, str] = {
    "response_time": "<20% deviation",
    "position_accuracy": "engineering target +/-2 mm",
    "grasp_success": "report measured rate and failures",
    "motor_current": "within motor and driver limits",
    "collision_response": "threshold and reaction time recorded",
    "CAN latency": "measure P50/P95/max and loss rate",
    "thermal rise": "below component and enclosure limits",
    "power-up sequence": "no unsafe enable before rails valid",
}

REQUIRED_COLUMNS = (
    "dimension",
    "sim_reference",
    "sim_reference_run",
    "sim_reference_scenario",
    "sim_reference_commit",
    "sim_reference_rule",
    "gap_reason",
    "gap_producer",
    "real_measurement",
    "acceptance_band",
    "evidence",
    "status",
    "owner",
)

# Quantitative bands that can be checked against a simulation reference alone.
# response_time's band compares against a real measurement that does not exist
# yet, and the remaining bands are qualitative records of what must be captured.
BAND_LIMITS: dict[str, tuple[float, str]] = {
    "position_accuracy": (2.0, "mm"),
}


@dataclass(frozen=True)
class MetricRule:
    """One deterministic aggregation from raw samples to a reference value."""

    name: str
    unit: str
    precision: int
    metric: str

    def format(self, value: float) -> str:
        rounded = _round_half_up(value, self.precision)
        if self.unit == "%":
            return f"{rounded:.{self.precision}f}%"
        return f"{rounded:.{self.precision}f} {self.unit}"


DIMENSION_RULES: dict[str, MetricRule] = {
    "response_time": MetricRule("p95", "ms", 1, "response_time"),
    "position_accuracy": MetricRule("max_abs", "mm", 2, "position_accuracy"),
    "grasp_success": MetricRule("success_rate", "%", 1, "grasp_success"),
}


class RecomputeError(ValueError):
    """A row or artifact cannot be trusted, so the recomputation cannot pass."""


def _round_half_up(value: float, digits: int) -> float:
    quantum = Decimal(1).scaleb(-digits)
    return float(Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def _reject_non_finite(token: str) -> object:
    raise RecomputeError(f"non-finite number in artifact: {token}")


def _load_artifact_json(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise RecomputeError(f"run artifact exceeds {MAX_ARTIFACT_BYTES} bytes: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_non_finite)
    except RecomputeError:
        raise
    except OSError as error:
        raise RecomputeError(f"cannot read run artifact {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise RecomputeError(f"run artifact is not valid JSON: {path}: {error}") from error
    if not isinstance(payload, dict):
        raise RecomputeError(f"run artifact must be a JSON object: {path}")
    return payload


def _number_list(samples: object, *, allow_negative: bool) -> list[float]:
    if not isinstance(samples, list) or not samples or len(samples) > MAX_SAMPLES:
        raise RecomputeError(f"samples must be a non-empty list of at most {MAX_SAMPLES} numbers")
    values: list[float] = []
    for sample in samples:
        if isinstance(sample, bool) or not isinstance(sample, (int, float)) or not math.isfinite(sample):
            raise RecomputeError("samples must be finite numbers")
        if not allow_negative and sample < 0:
            raise RecomputeError("samples must be non-negative")
        values.append(float(sample))
    return values


def compute_reference(dimension: str, samples: object) -> float:
    """Apply the dimension's declared rule to raw artifact samples."""

    rule = DIMENSION_RULES.get(dimension)
    if rule is None:
        raise RecomputeError(f"dimension {dimension!r} has no simulation recomputation rule")
    if rule.name == "p95":
        values = sorted(_number_list(samples, allow_negative=False))
        index = max(0, math.ceil(0.95 * len(values)) - 1)
        return _round_half_up(values[index], rule.precision)
    if rule.name == "max_abs":
        values = _number_list(samples, allow_negative=True)
        return _round_half_up(max(abs(value) for value in values), rule.precision)
    if rule.name == "success_rate":
        if not isinstance(samples, list) or not samples or len(samples) > MAX_SAMPLES:
            raise RecomputeError("samples must be a non-empty list of grasp trial booleans")
        if any(type(sample) is not bool for sample in samples):
            raise RecomputeError("grasp_success samples must be booleans")
        successes = sum(1 for sample in samples if sample)
        return _round_half_up(successes * 100.0 / len(samples), rule.precision)
    raise RecomputeError(f"unsupported rule {rule.name!r}")  # pragma: no cover - fixed table


def _validate_artifact_header(artifact: dict[str, Any], *, run_id: str, scenario: str, commit: str, path: Path) -> None:
    if artifact.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
        raise RecomputeError(
            f"{path}: schema_version must be {ARTIFACT_SCHEMA_VERSION!r}, got {artifact.get('schema_version')!r}"
        )
    for field, expected in (("run_id", run_id), ("scenario_identity", scenario), ("commit", commit)):
        if artifact.get(field) != expected:
            raise RecomputeError(f"{path}: {field} is {artifact.get(field)!r}, matrix binds {expected!r}")
    runner = artifact.get("runner")
    if not isinstance(runner, str) or not runner.strip():
        raise RecomputeError(f"{path}: runner must be a non-empty string")
    boundary = artifact.get("evidence_boundary")
    if not isinstance(boundary, dict):
        raise RecomputeError(f"{path}: evidence_boundary must be an object")
    if boundary.get("scope") != "simulation-only":
        raise RecomputeError(f"{path}: evidence_boundary.scope must be 'simulation-only'")
    for field in ("physical", "mcu"):
        if boundary.get(field) is not False:
            raise RecomputeError(
                f"{path}: evidence_boundary.{field} must be false; a simulation reference is not {field} evidence"
            )


def _measurement_samples(artifact: dict[str, Any], dimension: str, path: Path) -> object:
    measurements = artifact.get("measurements")
    if not isinstance(measurements, dict):
        raise RecomputeError(f"{path}: measurements must be an object")
    measurement = measurements.get(dimension)
    if not isinstance(measurement, dict):
        raise RecomputeError(f"{path}: no measurement for {dimension!r}")
    rule = DIMENSION_RULES[dimension]
    if measurement.get("unit") != rule.unit:
        raise RecomputeError(f"{path}: {dimension} unit is {measurement.get('unit')!r}, expected {rule.unit!r}")
    return measurement.get("samples")


def load_run_artifact(runs_root: Path, *, run_id: str, scenario: str, commit: str) -> tuple[dict[str, Any], Path]:
    """Load and validate the header of one run's reference artifact."""

    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise RecomputeError(f"sim_reference_run {run_id!r} is not a safe run identifier")
    path = runs_root / run_id / ARTIFACT_NAME
    if not path.is_file():
        raise RecomputeError(f"no backing run artifact for run {run_id!r}: expected {path}")
    artifact = _load_artifact_json(path)
    _validate_artifact_header(artifact, run_id=run_id, scenario=scenario, commit=commit, path=path)
    return artifact, path


def _evaluate_run_bound_row(row: dict[str, str], runs_root: Path) -> dict[str, Any]:
    dimension = row["dimension"].strip()
    rule = DIMENSION_RULES.get(dimension)
    if rule is None:
        raise RecomputeError(
            f"dimension {dimension!r} is marked run-bound but simulation cannot supply it; mark it GAP"
        )
    run_id = row["sim_reference_run"].strip()
    scenario = row["sim_reference_scenario"].strip()
    commit = row["sim_reference_commit"].strip()
    declared_rule = row["sim_reference_rule"].strip()
    if not any((run_id, scenario, commit, declared_rule)):
        raise RecomputeError(
            f"{dimension}: sim_reference {row['sim_reference']!r} is not bound to a run; "
            "set GAP with a reason or bind a run artifact"
        )
    for field, value in (
        ("sim_reference_run", run_id),
        ("sim_reference_scenario", scenario),
        ("sim_reference_commit", commit),
        ("sim_reference_rule", declared_rule),
    ):
        if not value:
            raise RecomputeError(f"{dimension}: run-bound reference requires {field}")
    if not COMMIT_PATTERN.fullmatch(commit):
        raise RecomputeError(f"{dimension}: sim_reference_commit {commit!r} is not a 40-character commit hash")
    if declared_rule != rule.name:
        raise RecomputeError(f"{dimension}: sim_reference_rule is {declared_rule!r}, expected {rule.name!r}")
    if row["gap_reason"].strip() or row["gap_producer"].strip():
        raise RecomputeError(f"{dimension}: a run-bound row must not carry a gap reason or producer")
    artifact, path = load_run_artifact(runs_root, run_id=run_id, scenario=scenario, commit=commit)
    samples = _measurement_samples(artifact, dimension, path)
    computed_value = compute_reference(dimension, samples)
    computed = rule.format(computed_value)
    recorded = row["sim_reference"].strip()
    if recorded != computed:
        raise RecomputeError(f"{dimension}: matrix records {recorded!r} but run {run_id} recomputes {computed!r}")
    return {
        "detail": f"run={run_id} scenario={scenario} commit={commit} rule={rule.name} samples={len(samples)}",
        "computed": computed,
        "recorded": recorded,
        "value": computed_value,
        "run_id": run_id,
        "scenario": scenario,
        "commit": commit,
        "rule": rule.name,
    }


def _evaluate_gap_row(row: dict[str, str]) -> dict[str, Any]:
    dimension = row["dimension"].strip()
    if row["sim_reference"].strip() != "GAP":
        raise RecomputeError(
            f"{dimension}: sim_reference {row['sim_reference']!r} is not bound to a run; "
            "set GAP with a reason or bind a run artifact"
        )
    for field in (
        "sim_reference_run",
        "sim_reference_scenario",
        "sim_reference_commit",
        "sim_reference_rule",
    ):
        if row[field].strip():
            raise RecomputeError(f"{dimension}: a GAP row must not carry {field}")
    reason = row["gap_reason"].strip()
    producer = row["gap_producer"].strip()
    if not reason:
        raise RecomputeError(f"{dimension}: a GAP row must name why no simulation reference exists")
    if not producer:
        raise RecomputeError(f"{dimension}: a GAP row must name what would produce the reference")
    return {"detail": f"reason={reason}; producer={producer}", "producer": producer, "gap_reason": reason}


def evaluate_matrix(
    matrix_path: Path = DEFAULT_MATRIX,
    runs_root: Path = DEFAULT_RUNS_ROOT,
) -> dict[str, Any]:
    """Recompute every run-bound reference and validate every GAP row."""

    try:
        relative_matrix = matrix_path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        relative_matrix = str(matrix_path)
    try:
        relative_runs = runs_root.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        relative_runs = str(runs_root)
    failures: list[str] = []
    findings: list[str] = []
    rows: list[dict[str, Any]] = []
    seen_dimensions: set[str] = set()
    try:
        with matrix_path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None or tuple(reader.fieldnames) != REQUIRED_COLUMNS:
                raise RecomputeError(
                    f"{relative_matrix}: columns must be {list(REQUIRED_COLUMNS)}; got {reader.fieldnames!r}"
                )
            raw_rows = list(reader)
    except RecomputeError as error:
        failures.append(str(error))
        raw_rows = []
    except OSError as error:
        failures.append(f"cannot read {relative_matrix}: {error}")
        raw_rows = []

    for index, raw_row in enumerate(raw_rows, start=2):
        row = {name: (raw_row.get(name) or "").strip() for name in REQUIRED_COLUMNS}
        dimension = row["dimension"]
        if not dimension:
            failures.append(f"row {index}: dimension is empty")
            rows.append({"dimension": "", "status": "INVALID", "detail": "empty dimension"})
            continue
        if dimension in seen_dimensions:
            failures.append(f"{dimension}: declared more than once")
            rows.append({"dimension": dimension, "status": "INVALID", "detail": "duplicate dimension"})
            continue
        seen_dimensions.add(dimension)
        entry: dict[str, Any] = {
            "dimension": dimension,
            "sim_reference": row["sim_reference"],
            "owner": row["owner"],
            "acceptance_band": row["acceptance_band"],
        }
        try:
            expected_band = DECLARED_ACCEPTANCE_BANDS.get(dimension)
            if expected_band is None:
                raise RecomputeError(f"{dimension}: unknown dimension outside the declared matrix")
            if row["acceptance_band"] != expected_band:
                raise RecomputeError(
                    f"{dimension}: acceptance band changed to {row['acceptance_band']!r}; "
                    f"declared band is {expected_band!r}"
                )
            if not row["owner"]:
                raise RecomputeError(f"{dimension}: owner is required")
            if row["sim_reference"] == "GAP":
                details = _evaluate_gap_row(row)
                entry.update(details)
                if dimension in DIMENSION_RULES:
                    entry["simulatable"] = True
                entry["status"] = "GAP"
            else:
                details = _evaluate_run_bound_row(row, runs_root)
                entry.update(details)
                entry["status"] = "MATCH"
                limit = BAND_LIMITS.get(dimension)
                if limit is not None and details["value"] > limit[0]:
                    maximum, unit = limit
                    finding = (
                        f"{dimension}: reference {details['computed']!r} exceeds the declared band "
                        f"{row['acceptance_band']!r} ({maximum:g} {unit}); recorded as a finding, not a pass"
                    )
                    findings.append(finding)
                    entry["status"] = "FINDING"
                    entry["finding"] = finding
        except RecomputeError as error:
            failures.append(str(error))
            entry["status"] = "MISSING_RUN" if "no backing run artifact" in str(error) else "INVALID"
            entry["detail"] = str(error)
        rows.append(entry)

    missing = sorted(REQUIRED_DIMENSIONS - seen_dimensions)
    for dimension in missing:
        failures.append(f"{dimension}: required dimension is missing from the matrix")
    if failures:
        status = "FAIL"
    elif findings:
        status = "FINDINGS"
    else:
        status = "PASS"
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "matrix": relative_matrix,
        "runs_root": relative_runs,
        "status": status,
        "gap_count": sum(1 for row in rows if row["status"] == "GAP"),
        "run_bound_count": sum(1 for row in rows if row["status"] in {"MATCH", "FINDING"}),
        "finding_count": len(findings),
        "failures": failures,
        "findings": findings,
        "rows": rows,
    }


def _print_report(report: dict[str, Any]) -> None:
    for row in report["rows"]:
        status = row["status"]
        dimension = row["dimension"] or "<empty>"
        detail = row.get("detail") or row.get("finding") or ""
        print(f"{status:<11} {dimension}: {detail}")
    print(
        f"RESULT: {report['status']} "
        f"({report['gap_count']} GAP, {report['run_bound_count']} run-bound, "
        f"{report['finding_count']} finding(s))"
    )
    for failure in report["failures"]:
        print(f"FAIL {failure}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute sim2real reference values from run artifacts.")
    parser.add_argument("--matrix", type=Path, default=DEFAULT_MATRIX, help="sim2real matrix CSV to check")
    parser.add_argument(
        "--runs-root",
        type=Path,
        default=DEFAULT_RUNS_ROOT,
        help="directory holding <run_id>/reference-run.json artifacts (default: runs/sim2real)",
    )
    parser.add_argument("--report", type=Path, help="write the machine-readable report to this path")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = evaluate_matrix(args.matrix, args.runs_root)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_report(report)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
