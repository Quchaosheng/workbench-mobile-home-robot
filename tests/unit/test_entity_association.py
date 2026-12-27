"""Issue #597: bounded entity association for open-vocabulary detections.

The matcher proposes deterministic ``entity_id`` values under a spatial gate, a
class agreement and the World Model's own aging rule. It refuses ambiguous pairs
visibly, never writes ``WorldState``, and records one decision per detection.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/perception"),
    str(ROOT / "services/world_model"),
]

from workbench_perception.association import (
    AssociationRefused,
    BoundedEntityMatcher,
    Detection,
)
from workbench_world_model import FreshnessThresholds, ObservationFreshnessPolicy

BASE = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def policy(
    *,
    lost_after_s: float = 20.0,
    stale_after_s: float = 5.0,
    entity_types: tuple[str, ...] = ("mug", "cup"),
) -> ObservationFreshnessPolicy:
    return ObservationFreshnessPolicy(
        rules={
            ("camera", entity_type): FreshnessThresholds(
                stale_after_s=stale_after_s,
                lost_after_s=lost_after_s,
            )
            for entity_type in entity_types
        }
    )


def detection(
    detection_id: str,
    *,
    entity_type: str = "mug",
    position: tuple[float, float, float] = (1.0, 0.0, 0.0),
    at: float = 0.0,
    confidence: float = 0.95,
) -> Detection:
    return Detection(
        detection_id=detection_id,
        entity_type=entity_type,
        position_m=position,
        observed_at=ts(at),
        confidence=confidence,
        evidence_refs=(f"frame://camera/{detection_id}",),
    )


def matcher(**overrides: object) -> BoundedEntityMatcher:
    values: dict[str, object] = {
        "run_id": "run-association",
        "aging_policy": policy(),
        "match_radius_m": 0.25,
        "separation_m": 0.06,
    }
    values.update(overrides)
    return BoundedEntityMatcher(**values)  # type: ignore[arg-type]


class TestAssociationMatching:
    def test_match_requires_spatial_bound_and_class_agreement(self) -> None:
        entity_matcher = matcher()
        first = entity_matcher.associate(detection("d0"))
        assert first.decisions[0].outcome == "new"
        assert first.decisions[0].reason == "new_no_existing_track"
        entity_id = first.assignments()["d0"]
        assert re.fullmatch(r"mug-[0-9a-f]{12}", entity_id)

        matched = entity_matcher.associate(detection("d1", position=(1.1, 0.0, 0.0), at=1.0))
        decision = matched.decisions[0]
        assert decision.outcome == "matched"
        assert decision.entity_id == entity_id
        assert decision.reason == "matched_spatial_and_class"
        assert decision.detail["distance_m"] == pytest.approx(0.1)
        assert decision.detail["age_s"] == pytest.approx(1.0)
        assert decision.detail["aging_bound_s"] == pytest.approx(20.0)

        other_class = entity_matcher.associate(detection("d2", entity_type="cup", position=(1.1, 0.0, 0.0), at=1.0))
        assert other_class.decisions[0].outcome == "new"
        assert other_class.decisions[0].entity_id != entity_id
        assert other_class.decisions[0].reason == "new_class_mismatch"

        outside = entity_matcher.associate(detection("d3", position=(2.0, 0.0, 0.0), at=1.0))
        assert outside.decisions[0].outcome == "new"
        assert outside.decisions[0].reason == "new_outside_match_radius"
        assert outside.decisions[0].entity_id != entity_id
        assert outside.decisions[0].detail["nearest_same_class_entity_id"] == entity_id

    def test_identity_is_deterministic_across_replays(self) -> None:
        frames = [
            [detection("d0", at=0.0)],
            [detection("d1", position=(1.1, 0.0, 0.0), at=1.0)],
            [detection("d2", position=(2.0, 0.0, 0.0), at=1.0)],
        ]
        first = BoundedEntityMatcher(run_id="run-replay-a", aging_policy=policy())
        second = BoundedEntityMatcher(run_id="run-replay-a", aging_policy=policy())
        other_run = BoundedEntityMatcher(run_id="run-replay-b", aging_policy=policy())
        recorded_first = [first.associate(frame).as_dict() for frame in frames]
        recorded_second = [second.associate(frame).as_dict() for frame in frames]
        recorded_other = [other_run.associate(frame).as_dict() for frame in frames]

        assert json.dumps(recorded_first, sort_keys=True) == json.dumps(recorded_second, sort_keys=True)
        ids_first = [decision["entity_id"] for frame in recorded_first for decision in frame["decisions"]]
        ids_other = [decision["entity_id"] for frame in recorded_other for decision in frame["decisions"]]
        assert ids_first[0] != ids_other[0], "a different run is a different id space"
        assert ids_first[2] != ids_first[0]

    def test_two_same_class_detections_too_close_are_refused_as_ambiguous_pair(self) -> None:
        entity_matcher = matcher()
        result = entity_matcher.associate(
            [
                detection("left", position=(1.0, 0.0, 0.0)),
                detection("right", position=(1.02, 0.0, 0.0)),
                detection("far", position=(2.0, 0.0, 0.0)),
            ]
        )

        decisions = {decision.detection_id: decision for decision in result.decisions}
        assert decisions["left"].outcome == "refused"
        assert decisions["right"].outcome == "refused"
        assert decisions["left"].reason == "ambiguous_pair"
        assert decisions["left"].detail["other_detection_ids"] == ["right"]
        assert decisions["left"].detail["closest_m"] == pytest.approx(0.02)
        assert decisions["far"].outcome == "new"
        assert set(result.assignments()) == {"far"}
        assert {decision.detection_id for decision in result.refusals()} == {"left", "right"}
        assert list(entity_matcher.tracks()) == [result.assignments()["far"]]
        with pytest.raises(AssociationRefused) as raised:
            result.require_complete()
        assert {decision.detection_id for decision in raised.value.refusals} == {"left", "right"}

    def test_a_detection_between_two_existing_tracks_is_refused_as_ambiguous_match(self) -> None:
        entity_matcher = matcher(match_radius_m=0.3)
        entity_matcher.associate([detection("a0", position=(0.0, 0.0, 0.0), at=0.0)])
        entity_matcher.associate([detection("b0", position=(1.0, 0.0, 0.0), at=0.0)])
        entity_matcher.associate([detection("a1", position=(0.25, 0.0, 0.0), at=1.0)])
        result = entity_matcher.associate([detection("b1", position=(0.75, 0.0, 0.0), at=1.0)])
        assert result.decisions[0].outcome == "matched"
        assert len(entity_matcher.tracks()) == 2

        between = entity_matcher.associate([detection("mid", position=(0.5, 0.0, 0.0), at=2.0)])
        decision = between.decisions[0]
        assert decision.outcome == "refused"
        assert decision.reason == "ambiguous_match"
        assert len(decision.detail["candidate_entity_ids"]) == 2
        assert len(entity_matcher.tracks()) == 2, "a refused detection creates no track"


class TestAssociationAging:
    def test_entity_past_its_aging_rule_is_not_matched_and_fresh_detection_gets_new_id(self) -> None:
        entity_matcher = matcher(aging_policy=policy(lost_after_s=10.0, stale_after_s=2.0))
        original = entity_matcher.associate([detection("d0", at=0.0)]).assignments()["d0"]

        stale_but_alive = entity_matcher.associate([detection("d1", position=(1.05, 0.0, 0.0), at=5.0)])
        assert stale_but_alive.decisions[0].outcome == "matched"
        assert stale_but_alive.decisions[0].entity_id == original

        exactly_at_bound = entity_matcher.associate([detection("d2", position=(1.05, 0.0, 0.0), at=15.0)])
        decision = exactly_at_bound.decisions[0]
        assert decision.outcome == "new"
        assert decision.reason == "new_existing_track_aged_out"
        assert decision.detail["aged_out_entity_ids"] == [original]
        assert decision.detail["aging_bound_s"] == pytest.approx(10.0)
        assert decision.entity_id != original

    def test_the_injected_world_model_rule_decides_the_bound(self) -> None:
        frames = [detection("d0", at=0.0), detection("d1", position=(1.05, 0.0, 0.0), at=15.0)]
        short = matcher(aging_policy=policy(lost_after_s=10.0))
        long = matcher(aging_policy=policy(lost_after_s=30.0))
        short_id = short.associate(frames[0]).assignments()["d0"]
        long_id = long.associate(frames[0]).assignments()["d0"]

        short_second = short.associate(frames[1]).decisions[0]
        long_second = long.associate(frames[1]).decisions[0]

        assert short_second.outcome == "new" and short_second.entity_id != short_id
        assert long_second.outcome == "matched" and long_second.entity_id == long_id

    def test_a_class_with_no_aging_rule_fails_closed_and_is_never_matched(self) -> None:
        entity_matcher = matcher(aging_policy=policy(entity_types=("mug",)))
        first = entity_matcher.associate([detection("d0", entity_type="towel", at=0.0)])
        second = entity_matcher.associate([detection("d1", entity_type="towel", position=(1.05, 0.0, 0.0), at=1.0)])

        assert first.decisions[0].outcome == "new"
        assert first.decisions[0].reason == "new_no_aging_rule_for_class"
        assert second.decisions[0].outcome == "new"
        assert second.decisions[0].reason == "new_no_aging_rule_for_class"
        assert second.decisions[0].entity_id != first.decisions[0].entity_id


class TestAssociationDecisions:
    def test_one_decision_is_recorded_per_detection_with_a_reason(self) -> None:
        entity_matcher = matcher()
        result = entity_matcher.associate(
            [
                detection("d0", at=0.0),
                detection("d1", position=(1.1, 0.0, 0.0), at=0.5),
                detection("d2", position=(2.0, 0.0, 0.0), at=0.5),
            ]
        )
        decisions = [decision.as_dict() for decision in result.decisions]
        assert [decision["detection_id"] for decision in decisions] == ["d0", "d1", "d2"]
        assert [decision["outcome"] for decision in decisions] == ["new", "matched", "new"]
        assert all(decision["reason"] for decision in decisions)
        assert decisions[1]["detail"]["matched_entity_id"] == decisions[0]["entity_id"]
        assert decisions[0]["detail"]["derivation"] == "sha256(run_id|entity_type|observed_at|position_mm)[:12]"
        assert json.loads(json.dumps(result.as_dict()))["run_id"] == "run-association"
        assert result.frame_id == "workbench"

    def test_configuration_and_detections_are_bounded_and_validated(self) -> None:
        with pytest.raises(ValueError):
            matcher(match_radius_m=0.0)
        with pytest.raises(ValueError):
            matcher(separation_m=0.4, match_radius_m=0.25)
        with pytest.raises(ValueError):
            matcher(aging_policy=object())  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            Detection(detection_id="", entity_type="mug", position_m=(0.0, 0.0, 0.0), observed_at=ts(0))
        with pytest.raises(ValueError):
            Detection(
                detection_id="d",
                entity_type="mug",
                position_m=(0.0, float("nan"), 0.0),
                observed_at=ts(0),
            )
        with pytest.raises(ValueError):
            Detection(
                detection_id="d",
                entity_type="mug",
                position_m=(0.0, 0.0, 0.0),
                observed_at="2026-12-01T00:00:00",
            )
        with pytest.raises(ValueError):
            Detection(
                detection_id="d",
                entity_type="mug",
                position_m=(0.0, 0.0, 0.0),
                observed_at="2026-12-01T00:00:00+02:00",
            )
        with pytest.raises(ValueError):
            Detection(
                detection_id="d",
                entity_type="mug",
                position_m=(0.0, 0.0, 0.0),
                observed_at=ts(0),
                confidence=1.5,
            )
        entity_matcher = matcher()
        with pytest.raises(ValueError):
            entity_matcher.associate([detection("same"), detection("same")])
        with pytest.raises(ValueError):
            entity_matcher.associate([object()])  # type: ignore[list-item]
