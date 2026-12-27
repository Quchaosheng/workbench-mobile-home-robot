"""Issue #567 (partial): appliance state as an independent evidence source.

The adapter turns one bounded appliance report into a contract-shaped
Observation with its own source, timestamp, confidence and per-attribute belief.
It refuses malformed/oversized reports and entities the World Model does not
hold, and it is read-only toward the appliance. Cross-source conflict reporting
is blocked on a ``services/world_model`` change and is exercised separately in
``tests/integration/test_appliance_second_source.py``.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts"), str(ROOT / "services/perception")]

from workbench_perception.appliance import (
    ApplianceEntity,
    ApplianceFreshnessBounds,
    ApplianceObservationAdapter,
    ApplianceReportRefusal,
    ApplianceReportRejected,
    load_known_entities,
)

SOURCE = "appliance://dishwasher-01"
POSE = {
    "frame_id": "workbench",
    "position": {"x": 1.2, "y": -0.3, "z": 0.85},
    "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
}
KNOWN = (ApplianceEntity(entity_id="dishwasher-01", entity_type="dishwasher", pose=POSE),)


def report(**updates: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "report_id": "rpt-0001",
        "run_id": "run-appliance",
        "entity_id": "dishwasher-01",
        "reported_at": "2026-12-01T00:00:00Z",
        "attributes": {"door_state": "open", "rack_state": "open"},
    }
    payload.update(updates)
    return payload


def adapter(**overrides: object) -> ApplianceObservationAdapter:
    values: dict[str, object] = {"source": SOURCE, "known_entities": KNOWN}
    values.update(overrides)
    return ApplianceObservationAdapter(**values)  # type: ignore[arg-type]


def encoded(payload: object) -> bytes:
    return json.dumps(payload, allow_nan=False).encode("utf-8")


def schema_registry() -> Registry:
    resources = [
        (path.name, Resource.from_contents(json.loads(path.read_text(encoding="utf-8"))))
        for path in sorted((ROOT / "interfaces" / "json_schema").glob("*.schema.json"))
    ]
    return Registry().with_resources(resources)


class TestApplianceObservation:
    def test_appliance_report_becomes_a_contract_observation_with_its_own_source(self) -> None:
        observation = adapter().make_observation(encoded(report()))

        assert observation["entity_id"] == "dishwasher-01"
        assert observation["entity_type"] == "dishwasher"
        assert observation["source"] == SOURCE
        assert observation["observed_at"] == "2026-12-01T00:00:00Z"
        assert observation["clock_id"] == "wall"
        assert observation["confidence"] == pytest.approx(0.99)
        assert observation["detector"] == "mock"
        assert observation["attributes"] == {"door_state": "open", "rack_state": "open"}
        assert observation["attributes_mode"] == "partial"
        assert observation["attributes_schema_version"] == "observed-attributes-v1"
        assert observation["evidence_refs"] == [f"{SOURCE}/reports/rpt-0001"]
        assert observation["pose"] == POSE
        assert observation["observation_id"] == "appliance:dishwasher-01:rpt-0001"

        for key in ("door_state", "rack_state"):
            metadata = observation["attribute_metadata"][key]
            assert metadata["source"] == SOURCE
            assert metadata["belief"] == "observed"
            assert metadata["clock_id"] == "wall"
            assert metadata["observed_at"] == "2026-12-01T00:00:00Z"
            assert metadata["confidence"] == pytest.approx(0.99)
            assert metadata["evidence_refs"] == [f"{SOURCE}/reports/rpt-0001"]

        schema = json.loads((ROOT / "interfaces/json_schema/observation.schema.json").read_text(encoding="utf-8"))
        errors = list(Draft202012Validator(schema, registry=schema_registry()).iter_errors(observation))
        assert errors == []

    def test_appliance_report_carries_its_own_timestamp_and_explicit_evidence(self) -> None:
        observation = adapter().make_observation(
            encoded(
                report(
                    reported_at="2026-12-01T01:02:03.500Z",
                    confidence=0.81,
                    evidence_ref="appliance://dishwasher-01/state/0007",
                )
            )
        )

        assert observation["observed_at"] == "2026-12-01T01:02:03.500Z"
        assert observation["confidence"] == pytest.approx(0.81)
        assert observation["evidence_refs"] == ["appliance://dishwasher-01/state/0007"]
        assert observation["attribute_metadata"]["door_state"]["evidence_refs"] == [
            "appliance://dishwasher-01/state/0007"
        ]

    def test_appliance_unknown_entity_is_refused_not_created(self) -> None:
        target = adapter()
        with pytest.raises(ApplianceReportRejected) as raised:
            target.make_observation(encoded(report(entity_id="dishwasher-99")))
        assert raised.value.reason is ApplianceReportRefusal.UNKNOWN_ENTITY
        assert "not held by the World Model" in str(raised.value)
        assert target.known_entity_ids == ("dishwasher-01",)

    def test_appliance_malformed_and_oversized_reports_are_refused_at_the_boundary(self) -> None:
        target = adapter(maximum_report_bytes=512)
        cases: list[tuple[bytes | str, ApplianceReportRefusal]] = [
            (b"x" * 513, ApplianceReportRefusal.OVERSIZED_REPORT),
            ("{" + '"pad":"' + "a" * 600 + '"}', ApplianceReportRefusal.OVERSIZED_REPORT),
            (b"\xff\xfe", ApplianceReportRefusal.MALFORMED_REPORT),
            (b"not json", ApplianceReportRefusal.MALFORMED_REPORT),
            (b"[]", ApplianceReportRefusal.MALFORMED_REPORT),
            (b'{"report_id":"a","report_id":"b"}', ApplianceReportRefusal.MALFORMED_REPORT),
            (
                b'{"report_id":"a","run_id":"r","entity_id":"dishwasher-01","reported_at":"2026-12-01T00:00:00Z","attributes":{"door_state":"open"},"confidence":NaN}',
                ApplianceReportRefusal.MALFORMED_REPORT,
            ),
            (encoded(report(unexpected=True)), ApplianceReportRefusal.MALFORMED_REPORT),
            (
                encoded({key: value for key, value in report().items() if key != "attributes"}),
                ApplianceReportRefusal.MALFORMED_REPORT,
            ),
            (encoded(report(attributes={})), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(attributes={"door_state": 1})), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(confidence=True)), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(confidence=1.5)), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(reported_at="2026-12-01T00:00:00")), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(reported_at="2026-12-01T00:00:00+02:00")), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(report_id="")), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(evidence_ref="x" * 300)), ApplianceReportRefusal.MALFORMED_REPORT),
            (encoded(report(attributes={"door_state": "ajar"})), ApplianceReportRefusal.UNSUPPORTED_ATTRIBUTE),
            (encoded(report(attributes={"parcel_uid": "p-1"})), ApplianceReportRefusal.UNSUPPORTED_ATTRIBUTE),
            (
                encoded(report(attributes={"door_state": "open" + " " * 300})),
                ApplianceReportRefusal.UNSUPPORTED_ATTRIBUTE,
            ),
            (object(), ApplianceReportRefusal.MALFORMED_REPORT),
        ]
        for raw, expected in cases:
            with pytest.raises(ApplianceReportRejected) as raised:
                target.make_observation(raw)  # type: ignore[arg-type]
            assert raised.value.reason is expected, f"unexpected refusal for {raw!r}: {raised.value}"

    def test_appliance_bounds_are_its_own_and_validated(self) -> None:
        target = adapter()
        assert target.freshness_bounds == ApplianceFreshnessBounds(stale_after_s=120.0, lost_after_s=600.0)
        assert target.freshness_bounds.stale_after_s > 1.0, "appliance bounds are not camera freshness"

        for values in (
            {"stale_after_s": 0.0, "lost_after_s": 10.0},
            {"stale_after_s": 20.0, "lost_after_s": 10.0},
            {"stale_after_s": float("nan"), "lost_after_s": 10.0},
            {"stale_after_s": True, "lost_after_s": 10.0},
        ):
            with pytest.raises(ValueError):
                ApplianceFreshnessBounds(**values)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="maximum_report_bytes"):
            adapter(maximum_report_bytes=0)
        with pytest.raises(ValueError, match="at least one known entity"):
            adapter(known_entities=[])
        with pytest.raises(ValueError, match="duplicate known entity"):
            adapter(known_entities=(KNOWN[0], KNOWN[0]))

    def test_appliance_adapter_is_read_only_and_returns_detached_records(self) -> None:
        target = adapter()
        public_names = {name for name in dir(target) if not name.startswith("_")}
        forbidden_fragments = ("command", "send", "write", "actuate", "set_state", "switch")
        assert not any(fragment in name.casefold() for name in public_names for fragment in forbidden_fragments), (
            f"adapter exposes a mutating surface: {sorted(public_names)}"
        )

        first = target.make_observation(encoded(report()))
        first["pose"]["position"]["x"] = 999.0  # type: ignore[index]
        second = target.make_observation(encoded(report(report_id="rpt-0002")))
        assert second["pose"] == POSE
        assert KNOWN[0].pose["position"] == {"x": 1.2, "y": -0.3, "z": 0.85}

    def test_appliance_known_entity_manifest_is_bounded_and_strict(self, tmp_path: Path) -> None:
        manifest = tmp_path / "entities.json"
        manifest.write_text(
            json.dumps(
                [
                    {
                        "entity_id": "dishwasher-01",
                        "entity_type": "dishwasher",
                        "pose": copy.deepcopy(POSE),
                    }
                ]
            ),
            encoding="utf-8",
        )
        entities = load_known_entities(manifest)
        assert len(entities) == 1
        assert entities[0].entity_id == "dishwasher-01"
        assert entities[0].pose == POSE

        duplicate = tmp_path / "duplicate.json"
        duplicate.write_text('{"entity_id":"a","entity_id":"b"}', encoding="utf-8")
        with pytest.raises(ValueError):
            load_known_entities(duplicate)
        oversized = tmp_path / "oversized.json"
        oversized.write_text("[" + " " * 70_000 + "]", encoding="utf-8")
        with pytest.raises(ValueError, match="65536-byte limit"):
            load_known_entities(oversized)
