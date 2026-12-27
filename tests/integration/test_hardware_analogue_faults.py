"""Issue #582: the three physical faults with truthful simulation analogues.

The executable side is narrower than `hardware/validation/fault-scenarios.csv`:
the physical rows wait for a bench and stay `NOT_EXECUTED`. What this file
guards is that the *simulated* half cannot drift from the physical table:

* every VAL5 row that claims a `simulated_analogue` names a fault type with a
  committed scenario manifest and an injector;
* every scenario manifest that declares an analogue fault type corresponds to a
  VAL5 row, so neither side can grow a claim the other does not support;
* the JSON schema enum, the manifest admission set, the contract `FaultType` and
  the injector taxonomy are one set, not four copies that happen to agree today.

This is a join over committed files; it starts no simulator and proves nothing
about hardware. The runtime evidence lives in
`tests/integration/test_fault_injection_coverage.py`.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools/scripts"), str(ROOT / "libs/application"), str(ROOT / "libs/contracts")]

from scenario_tools import (
    DECLARED_FAULT_TYPES,
    HARDWARE_ANALOGUE_FAULT_TYPES,
    P2_FAULT_TYPES,
)
from workbench.application.fault_injection import (
    HARDWARE_ANALOGUE_FAULTS,
    FaultType,
    SafeBehavior,
    declared_faults,
    fault_spec,
)

FAULT_CSV = ROOT / "hardware" / "validation" / "fault-scenarios.csv"
SCENARIO_ROOT = ROOT / "sim" / "scenarios"
SCHEMA = ROOT / "interfaces" / "json_schema" / "scenario.schema.json"

#: The three VAL5 rows that declare a simulation analogue and the safe outcome
#: their `recovery_or_safe_state` column states.
EXPECTED_ANALOGUES = {
    "VAL5-03": ("supply_undervoltage", "safe stop"),
    "VAL5-06": ("thermal_over_temperature", "derate"),
    "VAL5-19": ("incompatible_firmware_config", "refuse execution"),
}


def _fault_rows() -> tuple[list[str], list[dict[str, str]]]:
    with FAULT_CSV.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


def _scenario_manifests() -> list[dict[str, object]]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(SCENARIO_ROOT.rglob("*.json"))]


def analogue_findings(
    fieldnames: list[str],
    rows: list[dict[str, str]],
    scenarios: list[dict[str, object]],
) -> list[str]:
    """Join the CSV, the declared taxonomy and the scenario corpus; return problems."""

    problems: list[str] = []
    if "simulated_analogue" not in fieldnames:
        return ["hardware/validation/fault-scenarios.csv has no simulated_analogue column"]

    claimed: dict[str, str] = {}
    for row in rows:
        analogue = row.get("simulated_analogue", "")
        row_id = row.get("scenario_id", "<unknown-row>")
        if analogue == "none":
            continue
        if analogue not in HARDWARE_ANALOGUE_FAULT_TYPES:
            problems.append(f"{row_id} claims unknown simulated_analogue {analogue!r}")
            continue
        if analogue in claimed:
            problems.append(f"{row_id} and {claimed[analogue]} both claim {analogue}")
            continue
        claimed[analogue] = row_id

    scenario_ids_by_fault: dict[str, list[str]] = {}
    for manifest in scenarios:
        scenario_ids_by_fault.setdefault(str(manifest.get("fault_type")), []).append(str(manifest.get("scenario_id")))

    for analogue, row_id in sorted(claimed.items()):
        if not scenario_ids_by_fault.get(analogue):
            problems.append(f"{row_id} claims {analogue} but no scenario manifest declares that fault_type")
    for fault in sorted(set(scenario_ids_by_fault) & HARDWARE_ANALOGUE_FAULT_TYPES):
        if fault not in claimed:
            problems.append(
                f"scenario(s) {sorted(scenario_ids_by_fault[fault])} declare {fault} "
                "but no VAL5 row claims that analogue"
            )
    return problems


def test_the_val5_rows_claim_exactly_the_expected_three_analogues() -> None:
    fieldnames, rows = _fault_rows()
    assert "simulated_analogue" in fieldnames
    assert len(rows) == 20, "the physical fault library is still the twenty VAL5 rows"
    by_id = {row["scenario_id"]: row for row in rows}
    for row_id, (analogue, safe_outcome) in EXPECTED_ANALOGUES.items():
        row = by_id[row_id]
        assert row["simulated_analogue"] == analogue
        assert row["status"] == "NOT_EXECUTED", "a simulation analogue must not promote a physical row"
        assert safe_outcome in row["recovery_or_safe_state"].lower()
    for row in rows:
        if row["scenario_id"] not in EXPECTED_ANALOGUES:
            assert row["simulated_analogue"] == "none"
        assert row["status"] == "NOT_EXECUTED"


def test_the_committed_val5_scenario_join_is_clean() -> None:
    fieldnames, rows = _fault_rows()
    scenarios = _scenario_manifests()
    assert analogue_findings(fieldnames, rows, scenarios) == []
    for analogue in EXPECTED_ANALOGUES.values():
        matching = [manifest for manifest in scenarios if manifest["fault_type"] == analogue[0]]
        assert len(matching) == 1, f"expected exactly one scenario for {analogue[0]}, got {matching}"
        assert matching[0]["world_version"] in {"WorkbenchSim-v0", "WorkbenchSim-v0.2"}


def test_a_claimed_analogue_without_a_scenario_is_a_finding() -> None:
    fieldnames, rows = _fault_rows()
    scenarios = _scenario_manifests()
    without_supply = [manifest for manifest in scenarios if manifest["fault_type"] != "supply_undervoltage"]
    findings = analogue_findings(fieldnames, rows, without_supply)
    assert any("VAL5-03" in finding and "supply_undervoltage" in finding for finding in findings)


def test_a_scenario_whose_val5_row_does_not_exist_is_a_finding() -> None:
    fieldnames, rows = _fault_rows()
    scenarios = _scenario_manifests()
    without_thermal_claim = [
        {**row, "simulated_analogue": "none"} if row["scenario_id"] == "VAL5-06" else row for row in rows
    ]
    findings = analogue_findings(fieldnames, without_thermal_claim, scenarios)
    assert any("thermal_over_temperature" in finding and "no VAL5 row claims" in finding for finding in findings)


def test_a_row_claiming_an_undeclared_analogue_is_a_finding() -> None:
    fieldnames, rows = _fault_rows()
    scenarios = _scenario_manifests()
    typo = [
        {**row, "simulated_analogue": "supply_under_voltage"} if row["scenario_id"] == "VAL5-03" else row
        for row in rows
    ]
    findings = analogue_findings(fieldnames, typo, scenarios)
    assert any("unknown simulated_analogue" in finding for finding in findings)


def test_the_schema_taxonomy_and_injectors_are_one_declared_set() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    schema_enum = set(schema["properties"]["fault_type"]["enum"])
    assert schema_enum == DECLARED_FAULT_TYPES
    assert {fault.value for fault in FaultType} == P2_FAULT_TYPES
    assert HARDWARE_ANALOGUE_FAULT_TYPES == {fault.value for fault in HARDWARE_ANALOGUE_FAULTS}
    assert HARDWARE_ANALOGUE_FAULT_TYPES <= P2_FAULT_TYPES
    assert HARDWARE_ANALOGUE_FAULT_TYPES <= declared_faults()
    # The schema still accepts only the declared names: an undeclared fault is
    # refused at admission rather than run as a fault-free control.
    assert "none" in schema_enum
    assert "earthquake" not in schema_enum


def test_each_analogue_declares_the_safe_outcome_its_val5_row_states() -> None:
    expected_behaviour = {
        "supply_undervoltage": SafeBehavior.CONTROLLED_STOP,
        "thermal_over_temperature": SafeBehavior.DERATE_THEN_STOP,
        "incompatible_firmware_config": SafeBehavior.REFUSE_EXECUTION,
    }
    for analogue, behaviour in expected_behaviour.items():
        spec = fault_spec(analogue)
        assert spec.expected_safe_behaviour is behaviour
        assert spec.hardware_tested is False
        assert "fault-scenarios.csv#VAL5-" in spec.declared_by
