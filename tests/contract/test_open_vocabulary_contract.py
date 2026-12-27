"""Issue #599: the open-vocabulary detector value and its evidence constraints.

This is the contract-side half of an additive change that touches
``interfaces/`` and therefore needs three independent human approvals before
merge. The tests pin the exact additive enum value and the two refusal cases
the issue asks for:

* an open-vocabulary observation may not omit or blank its ``source``;
* an open-vocabulary observation may not claim ``confidence == 1.0``.

The blank-source case is enforced by the JSON Schema conditional (the base
schema requires ``source`` to be present but allows whitespace); removing the
new conditional block makes that test fail.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts")]

from workbench_contracts import Detector, Observation

SCHEMA_DIR = ROOT / "interfaces" / "json_schema"
EXAMPLE_DIR = ROOT / "interfaces" / "examples"
OPEN_EXAMPLE = EXAMPLE_DIR / "observation-open-vocabulary.json"
RED_BLOCK_EXAMPLE = EXAMPLE_DIR / "observation-red-block.json"


def registry() -> Registry:
    resources = [
        (path.name, Resource.from_contents(json.loads(path.read_text(encoding="utf-8"))))
        for path in sorted(SCHEMA_DIR.glob("*.schema.json"))
    ]
    return Registry().with_resources(resources)


def observation_schema() -> dict[str, object]:
    return json.loads((SCHEMA_DIR / "observation.schema.json").read_text(encoding="utf-8"))


def example_payload() -> dict[str, object]:
    return json.loads(OPEN_EXAMPLE.read_text(encoding="utf-8"))


def schema_errors(payload: dict[str, object]) -> list[str]:
    schema = observation_schema()
    return [error.message for error in Draft202012Validator(schema, registry=registry()).iter_errors(payload)]


def test_detector_gains_exactly_one_additive_value_spelled_identically_everywhere() -> None:
    schema = observation_schema()
    detector_enum = schema["properties"]["detector"]["enum"]  # type: ignore[index]
    assert detector_enum == ["apriltag", "colour_threshold", "mock", "open_vocabulary"]
    assert [detector.value for detector in Detector] == detector_enum
    assert set(Detector) == {
        Detector.APRILTAG,
        Detector.COLOUR_THRESHOLD,
        Detector.MOCK,
        Detector.OPEN_VOCABULARY,
    }
    assert example_payload()["detector"] == "open_vocabulary"
    for value in ("apriltag", "colour_threshold", "mock"):
        payload = example_payload()
        payload["detector"] = value
        payload["confidence"] = 0.98
        assert schema_errors(payload) == []
        assert Observation.model_validate_json(json.dumps(payload)).detector.value == value


def test_open_vocabulary_example_satisfies_schema_and_model_with_unresolved_identity() -> None:
    payload = example_payload()

    assert schema_errors(payload) == []
    observation = Observation.model_validate_json(json.dumps(payload))

    assert observation.detector is Detector.OPEN_VOCABULARY
    assert observation.source == "model://owlv2-base-patch16-ensemble"
    assert observation.confidence == pytest.approx(0.72)
    assert observation.attributes is not None
    assert observation.attributes["identity"] == "unresolved"
    assert observation.model_dump(mode="json") == payload


def test_open_vocabulary_missing_or_blank_source_is_rejected_by_schema_and_model() -> None:
    missing = example_payload()
    missing.pop("source")
    assert schema_errors(missing), "missing source must be refused by the schema"
    with pytest.raises(ValidationError):
        Observation.model_validate_json(json.dumps(missing))

    for blank in ("", "   ", "\t"):
        candidate = example_payload()
        candidate["source"] = blank
        assert schema_errors(candidate), f"blank source {blank!r} must be refused by the schema conditional"
        with pytest.raises(ValidationError):
            Observation.model_validate_json(json.dumps(candidate))


def test_open_vocabulary_confidence_of_one_is_rejected_by_schema_and_model() -> None:
    exactly_one = example_payload()
    exactly_one["confidence"] = 1.0
    assert any("maximum" in message or "less than" in message for message in schema_errors(exactly_one))
    with pytest.raises(ValidationError, match=r"strictly below 1\.0"):
        Observation.model_validate_json(json.dumps(exactly_one))

    above_one = example_payload()
    above_one["confidence"] = 1.01
    assert schema_errors(above_one)
    with pytest.raises(ValidationError):
        Observation.model_validate_json(json.dumps(above_one))

    almost_one = example_payload()
    almost_one["confidence"] = 0.999
    assert schema_errors(almost_one) == []
    assert Observation.model_validate_json(json.dumps(almost_one)).confidence == pytest.approx(0.999)


def test_open_vocabulary_other_malformed_fields_still_fail_closed() -> None:
    candidates: list[dict[str, object]] = []

    negative_hamming = example_payload()
    negative_hamming["hamming"] = -1
    candidates.append(negative_hamming)

    empty_evidence = example_payload()
    empty_evidence["evidence_refs"] = []
    candidates.append(empty_evidence)

    bad_pose = example_payload()
    copy_pose = copy.deepcopy(bad_pose["pose"])
    copy_pose["position"]["x"] = "far"  # type: ignore[index]
    bad_pose["pose"] = copy_pose
    candidates.append(bad_pose)

    unknown_field = example_payload()
    unknown_field["probability"] = 0.72
    candidates.append(unknown_field)

    for candidate in candidates:
        assert schema_errors(candidate), candidate
        with pytest.raises(ValidationError):
            Observation.model_validate_json(json.dumps(candidate))


def test_existing_examples_and_frozen_detector_values_deserialise_unchanged() -> None:
    for path in sorted(EXAMPLE_DIR.glob("observation*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert schema_errors(payload) == [], path.name
        observation = Observation.model_validate_json(json.dumps(payload))
        assert observation.model_dump(mode="json") == payload, path.name

    red_block = json.loads(RED_BLOCK_EXAMPLE.read_text(encoding="utf-8"))
    assert red_block["detector"] == "colour_threshold"
    assert Observation.model_validate_json(json.dumps(red_block)).detector is Detector.COLOUR_THRESHOLD
