"""Offline contract for bounded fixed-map Nav2 navigation (Issue #557).

These tests run without ROS, Nav2 or Gazebo. They prove the checked-in
configuration is anchored to `hardware/mechanical/design-spec.json`, that the
named waypoints resolve against the committed occupancy map, and that a loosened
speed or mismatched footprint fails. They do **not** prove a robot navigated
anywhere: the five Gazebo cases, the TF trace, the stop bound and real hardware
stay NOT_EXECUTED.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAV2 = ROOT / "robot/mobile_base/nav2"
TOOLS = NAV2 / "tools"
sys.path.insert(0, str(TOOLS))

import nav2_config as nav


@pytest.fixture(scope="module")
def spec() -> dict:
    return nav.load_spec()


@pytest.fixture(scope="module")
def params() -> dict:
    return nav.load_yaml(NAV2 / "nav2_params.yaml")


@pytest.fixture(scope="module")
def limits() -> dict:
    return nav.load_yaml(NAV2 / "navigation_limits.yaml")


@pytest.fixture(scope="module")
def waypoints() -> dict:
    return nav.load_yaml(NAV2 / "waypoints.yaml")


@pytest.fixture(scope="module")
def map_data() -> nav.MapData:
    return nav.load_map(ROOT / "robot/mobile_base/maps/workbench_household_v0.2.yaml")


class TestConfigIsAnchoredToTheSpec:
    def test_the_validator_passes_on_the_committed_configuration(self) -> None:
        summary = nav.validate_all()
        assert summary["status"] == "pass", summary["errors"]
        assert summary["map"]["revision"] == "workbench-household-v0.2-map-1"

    def test_footprint_comes_from_the_spec_enclosure(self, spec: dict) -> None:
        half_x, half_y = nav.derive_footprint(spec)
        assert half_x == pytest.approx(spec["enclosure"]["width"] / 2000.0)
        assert half_y == pytest.approx(spec["enclosure"]["depth"] / 2000.0)
        assert nav.footprint_polygon(spec) == [
            [0.27, 0.26],
            [0.27, -0.26],
            [-0.27, -0.26],
            [-0.27, 0.26],
        ]

    def test_inflation_radius_is_derived_not_copied(self, spec: dict) -> None:
        expected = min(spec["enclosure"]["width"], spec["enclosure"]["depth"]) / 2000.0
        expected += spec["minimum_clearances"]["moving_to_fixed"] / 1000.0
        expected += nav.MAP_RESOLUTION_M
        assert nav.derive_inflation_radius(spec) == pytest.approx(expected)
        assert nav.derive_inflation_radius(spec) == pytest.approx(0.318)

    def test_both_costmaps_use_the_spec_footprint_and_inflation(self, params: dict, spec: dict) -> None:
        for node in ("local_costmap", "global_costmap"):
            costmap = params[node][node]["ros__parameters"]
            assert nav._parse_footprint(costmap["footprint"]) == nav.footprint_polygon(spec)
            assert "robot_radius" not in costmap
            assert costmap["inflation_layer"]["inflation_radius"] == pytest.approx(nav.derive_inflation_radius(spec))

    def test_linear_bound_is_the_adr_safe_speed(self, spec: dict) -> None:
        assert spec["chassis"]["maximum_navigation_speed_mps"] == 1.2
        assert nav.derive_hard_bounds(spec)["max_linear_mps"] == pytest.approx(1.2)

    def test_angular_bound_is_derived_from_the_wheel_speed_limit(self, spec: dict) -> None:
        module_radius = (spec["chassis"]["track"] ** 2 + spec["chassis"]["wheelbase"] ** 2) ** 0.5 / 2000.0
        derived = nav.derive_hard_bounds(spec)["max_angular_rps"]
        assert derived == pytest.approx(1.2 / module_radius)
        assert derived == pytest.approx(3.98, abs=0.01)
        assert nav.load_yaml(NAV2 / "navigation_limits.yaml")["defaults"]["max_angular_rps"] == 1.0
        assert 1.0 < derived, "the configured default must be tighter than the derived wheel cap"

    def test_dwb_bounds_match_the_configured_limits(self, params: dict, limits: dict) -> None:
        follow = params["controller_server"]["ros__parameters"]["FollowPath"]
        assert follow["plugin"] == "dwb_core::DWBLocalPlanner"
        assert follow["max_vel_x"] == limits["defaults"]["max_linear_mps"]
        assert follow["max_speed_xy"] == limits["defaults"]["max_linear_mps"]
        assert follow["max_vel_theta"] == limits["defaults"]["max_angular_rps"]
        assert follow["max_vel_y"] == 0.0

    def test_velocity_smoother_cannot_exceed_the_controller_bounds(self, params: dict, limits: dict) -> None:
        smoother = params["velocity_smoother"]["ros__parameters"]
        assert smoother["max_velocity"] == [1.2, 0.0, 1.0]
        assert abs(smoother["min_velocity"][0]) <= limits["defaults"]["max_linear_mps"]
        assert abs(smoother["min_velocity"][2]) <= limits["defaults"]["max_angular_rps"]

    def test_map_revision_and_hash_match_the_committed_map(
        self, map_data: nav.MapData, waypoints: dict, params: dict
    ) -> None:
        assert nav.validate_map(map_data) == []
        assert waypoints["map_revision"] == map_data.revision
        assert params["map_server"]["ros__parameters"]["yaml_filename"] == waypoints["map"]


class TestDeploymentOverridesCanOnlyTighten:
    def test_a_tighter_override_is_accepted(self, spec: dict) -> None:
        effective = nav.apply_override({"max_linear_mps": 1.2, "max_angular_rps": 1.0}, {"max_linear_mps": 0.5}, spec)
        assert effective == {"max_linear_mps": 0.5, "max_angular_rps": 1.0}

    @pytest.mark.parametrize(
        ("field", "requested"),
        [("max_linear_mps", 1.21), ("max_angular_rps", 1.01), ("max_linear_mps", 2.0)],
    )
    def test_a_looser_override_is_refused(self, spec: dict, field: str, requested: float) -> None:
        with pytest.raises(nav.LimitOverrideError):
            nav.apply_override({"max_linear_mps": 1.2, "max_angular_rps": 1.0}, {field: requested}, spec)

    def test_a_non_finite_or_negative_override_is_refused(self, spec: dict) -> None:
        for value in (float("nan"), float("inf"), -0.1):
            with pytest.raises(ValueError):
                nav.apply_override({"max_linear_mps": 1.2, "max_angular_rps": 1.0}, {"max_linear_mps": value}, spec)

    def test_an_unknown_override_field_is_refused(self, spec: dict) -> None:
        with pytest.raises(nav.LimitOverrideError):
            nav.apply_override({"max_linear_mps": 1.2, "max_angular_rps": 1.0}, {"max_speed": 0.2}, spec)

    def test_the_limits_yaml_must_agree_with_the_derived_hard_bounds(self, spec: dict, limits: dict) -> None:
        mutated = copy.deepcopy(limits)
        mutated["hard_bounds"]["max_linear_mps"] = 2.0
        errors = nav.validate_limits_config(mutated, spec)
        assert any("disagrees with the derived bound" in error for error in errors)


class TestWaypointResolution:
    def test_every_configured_waypoint_resolves(self, waypoints: dict, map_data: nav.MapData, spec: dict) -> None:
        for name in waypoints["waypoints"]:
            resolved = nav.resolve_waypoint(name, waypoints, map_data, spec)
            assert resolved.name == name
            assert resolved.map_revision == map_data.revision
            assert resolved.tolerance_m > 0.0

    def test_an_unknown_name_is_refused_as_waypoint_unknown(
        self, waypoints: dict, map_data: nav.MapData, spec: dict
    ) -> None:
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("does_not_exist", waypoints, map_data, spec)
        assert caught.value.outcome is nav.NavigationOutcome.WAYPOINT_UNKNOWN

    def test_a_pose_outside_the_map_is_refused(self, waypoints: dict, map_data: nav.MapData, spec: dict) -> None:
        mutated = copy.deepcopy(waypoints)
        mutated["waypoints"]["workbench_home"].update({"x": 50.0, "y": 50.0})
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("workbench_home", mutated, map_data, spec)
        assert caught.value.outcome is nav.NavigationOutcome.WAYPOINT_OUTSIDE_MAP

    def test_a_pose_on_an_occupied_cell_is_refused(self, waypoints: dict, map_data: nav.MapData, spec: dict) -> None:
        mutated = copy.deepcopy(waypoints)
        # (0.0, 0.0) is inside the committed map's central obstacle block.
        mutated["waypoints"]["workbench_home"].update({"x": 0.0, "y": 0.0})
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("workbench_home", mutated, map_data, spec)
        assert caught.value.outcome is nav.NavigationOutcome.WAYPOINT_OCCUPIED

    def test_a_pose_without_footprint_clearance_is_refused(
        self, waypoints: dict, map_data: nav.MapData, spec: dict
    ) -> None:
        mutated = copy.deepcopy(waypoints)
        # One cell from the west wall leaves less than the derived half width.
        mutated["waypoints"]["workbench_home"].update({"x": -2.8, "y": 0.0})
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("workbench_home", mutated, map_data, spec)
        assert caught.value.outcome is nav.NavigationOutcome.WAYPOINT_INSUFFICIENT_CLEARANCE

    def test_unknown_space_is_a_distinct_outcome(self, waypoints: dict, map_data: nav.MapData, spec: dict) -> None:
        width = map_data.width
        col, row = map_data.cell(0.0, 1.4)  # type: ignore[misc]
        pixels = bytearray(map_data.pixels)
        pixels[row * width + col] = 128  # between free_thresh and occupied_thresh
        patched = replace(map_data, pixels=bytes(pixels))
        assert patched.classify(col, row) == "unknown"
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("workbench_home", waypoints, patched, spec)
        assert caught.value.outcome is nav.NavigationOutcome.WAYPOINT_UNKNOWN_SPACE

    def test_a_map_revision_mismatch_is_refused(self, waypoints: dict, map_data: nav.MapData, spec: dict) -> None:
        mutated = copy.deepcopy(waypoints)
        mutated["map_revision"] = "workbench-household-v99-map-1"
        with pytest.raises(nav.NavigationConfigError) as caught:
            nav.resolve_waypoint("workbench_home", mutated, map_data, spec)
        assert caught.value.outcome is nav.NavigationOutcome.MAP_REVISION_MISMATCH

    def test_waypoint_refusals_never_send_a_goal(self) -> None:
        """The resolver has no dispatch side effect: it only returns or raises."""
        source = (TOOLS / "nav2_config.py").read_text(encoding="utf-8")
        assert "rclpy" not in source
        assert "NavigateToPose" not in source
        assert "action_client" not in source


class TestMutationsFailClosed:
    @staticmethod
    def _errors(params: dict, spec: dict, limits: dict, waypoints: dict, map_data: nav.MapData) -> list[str]:
        return nav.validate_params(params, spec, limits, waypoints, map_data)

    def test_a_loosened_linear_speed_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["controller_server"]["ros__parameters"]["FollowPath"]["max_vel_x"] = 1.5
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("FollowPath.max_vel_x" in error for error in errors)

    def test_speeds_above_the_derived_angular_hard_bound_fail(self, params, spec, limits, waypoints, map_data) -> None:
        mutated_limits = copy.deepcopy(limits)
        mutated_limits["defaults"]["max_angular_rps"] = 5.0
        mutated = copy.deepcopy(params)
        mutated["controller_server"]["ros__parameters"]["FollowPath"]["max_vel_theta"] = 5.0
        errors = self._errors(mutated, spec, mutated_limits, waypoints, map_data)
        assert any("exceeds the hard bound" in error for error in errors)

    def test_a_mismatched_footprint_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["local_costmap"]["local_costmap"]["ros__parameters"]["footprint"] = (
            "[[0.2, 0.2], [0.2, -0.2], [-0.2, -0.2], [-0.2, 0.2]]"
        )
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("local_costmap footprint" in error for error in errors)

    def test_a_copied_inflation_radius_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["global_costmap"]["global_costmap"]["ros__parameters"]["inflation_layer"]["inflation_radius"] = 0.7
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("global_costmap inflation_radius" in error for error in errors)

    def test_a_velocity_smoother_above_the_bound_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["velocity_smoother"]["ros__parameters"]["max_velocity"] = [1.5, 0.0, 1.0]
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("velocity_smoother.max_velocity" in error for error in errors)

    def test_a_broken_tf_chain_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["amcl"]["ros__parameters"]["odom_frame_id"] = "world"
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("amcl.odom_frame_id" in error for error in errors)

    def test_planning_through_unknown_space_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["planner_server"]["ros__parameters"]["GridBased"]["allow_unknown"] = True
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("allow_unknown" in error for error in errors)

    def test_an_initial_pose_that_disagrees_with_home_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["amcl"]["ros__parameters"]["initial_pose"]["x"] = 2.0
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("initial_pose.x" in error for error in errors)

    def test_a_lifecycle_list_missing_a_node_fails(self, params, spec, limits, waypoints, map_data) -> None:
        mutated = copy.deepcopy(params)
        mutated["lifecycle_manager"]["ros__parameters"]["node_names"].remove("amcl")
        errors = self._errors(mutated, spec, limits, waypoints, map_data)
        assert any("missing configured nodes" in error for error in errors)

    def test_a_map_hash_mismatch_fails(self, map_data) -> None:
        errors = nav.validate_map(replace(map_data, sha256="0" * 64))
        assert any("sha256" in error for error in errors)


class TestOutcomeVocabulary:
    def test_required_outcomes_are_distinct_values(self) -> None:
        values = [outcome.value for outcome in nav.NavigationOutcome]
        assert len(values) == len(set(values))
        for required in (
            "missing_transform",
            "localisation_stale",
            "blocked_route",
            "goal_rejected",
            "timeout",
            "cancelled",
            "stopped",
            "waypoint_unknown",
            "waypoint_outside_map",
            "waypoint_occupied",
            "waypoint_insufficient_clearance",
        ):
            assert required in values

    def test_no_slam_is_configured(self, params: dict) -> None:
        text = json.dumps(params)
        assert "slam_toolbox" not in text
        assert "cartographer" not in text


class TestHonestNotExecutedAndCommand:
    def test_the_summary_marks_runtime_evidence_not_executed(self) -> None:
        summary = nav.validate_all()
        joined = " ".join(summary["not_executed"])
        for token in ("Gazebo", "TF trace", "stop bound", "real hardware"):
            assert token in joined
        assert '{"status"' not in json.dumps(summary["not_executed"])

    def test_the_validator_runs_as_a_command(self) -> None:
        result = subprocess.run(
            [sys.executable, str(TOOLS / "nav2_config.py")],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Nav2 configuration validation: pass" in result.stdout
        assert "NOT_EXECUTED" in result.stdout

    def test_the_readme_records_the_blockers(self) -> None:
        readme = (NAV2 / "README.md").read_text(encoding="utf-8")
        for token in ("NOT_EXECUTED", "scan", "steer-drive", "axis"):
            assert token in readme
