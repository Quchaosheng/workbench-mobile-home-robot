"""Four-module steer-drive controller contract (Issue #540).

Two layers, as in the SocketCAN package:

* the **kinematics/odometry core** is ROS-free, so this module compiles and runs
  its C++ tests for real;
* the **controller plugin** needs `controller_interface`, `hardware_interface`
  and `realtime_tools`, which this host does not have installed as system
  packages. Its structure, refusals and public surface are asserted statically;
  the plugin was compiled and linked against a temporary Jazzy overlay while the
  change was developed, but it has never been loaded by controller_manager.

What neither layer proves: that the robot drove, rotated or stopped in Gazebo,
that odometry matched ground truth, or that any hardware moved. Those stay
NOT_EXECUTED.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "robot/mobile_base/workbench_mobile_base"
SPEC = ROOT / "hardware/mechanical/design-spec.json"
CONTROL_XACRO = ROOT / "robot/description/revision_d/revision_d_ros2_control.xacro"
NAV_LIMITS = ROOT / "robot/mobile_base/nav2/navigation_limits.yaml"

HAVE_COMPILER = shutil.which("g++") is not None or shutil.which("clang++") is not None
HAVE_GTEST = Path("/usr/include/gtest/gtest.h").is_file()


def _temp_directory_can_execute(tmp_path: Path) -> bool:
    probe = tmp_path / "exec-probe.sh"
    probe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    probe.chmod(0o755)
    try:
        subprocess.run([str(probe)], check=False, capture_output=True, timeout=30)
    except OSError:
        return False
    return True


@pytest.fixture(scope="module")
def config() -> dict:
    return yaml.safe_load((PACKAGE / "config/steer_drive.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def parameters(config: dict) -> dict:
    return config["steer_drive_controller"]["ros__parameters"]


@pytest.fixture(scope="module")
def spec() -> dict:
    import json

    return json.loads(SPEC.read_text(encoding="utf-8"))


class TestThePackageIsComplete:
    @pytest.mark.parametrize(
        "relative",
        [
            "CMakeLists.txt",
            "package.xml",
            "workbench_mobile_base.xml",
            "README.md",
            "config/steer_drive.yaml",
            "include/workbench_mobile_base/steer_drive_model.hpp",
            "include/workbench_mobile_base/steer_drive_controller.hpp",
            "src/steer_drive_model.cpp",
            "src/steer_drive_controller.cpp",
            "test/test_steer_drive_model.cpp",
        ],
    )
    def test_every_required_file_exists(self, relative: str) -> None:
        assert (PACKAGE / relative).is_file(), relative

    def test_package_declares_the_controller_dependencies(self) -> None:
        root = ET.parse(PACKAGE / "package.xml").getroot()
        depends = {element.text for element in root.findall("depend")}
        assert {
            "controller_interface",
            "hardware_interface",
            "pluginlib",
            "rclcpp",
            "rclcpp_lifecycle",
            "realtime_tools",
            "geometry_msgs",
            "nav_msgs",
            "tf2_ros",
        } <= depends

    def test_plugin_description_names_the_chainable_base_class(self) -> None:
        root = ET.parse(PACKAGE / "workbench_mobile_base.xml").getroot()
        plugin = root.find("class")
        assert plugin is not None
        assert plugin.get("base_class_type") == "controller_interface::ChainableControllerInterface"
        assert plugin.get("type") == "workbench_mobile_base::SteerDriveController"
        assert plugin.get("name") == "workbench_mobile_base/SteerDriveController"

    def test_the_controller_subclasses_the_chainable_interface(self) -> None:
        header = (PACKAGE / "include/workbench_mobile_base/steer_drive_controller.hpp").read_text(encoding="utf-8")
        source = (PACKAGE / "src/steer_drive_controller.cpp").read_text(encoding="utf-8")
        assert "class SteerDriveController : public controller_interface::ChainableControllerInterface" in header
        assert "PLUGINLIB_EXPORT_CLASS(" in source
        assert "workbench_mobile_base::SteerDriveController" in source
        assert "controller_interface::ChainableControllerInterface" in source

    def test_the_cmake_builds_the_core_even_without_ros(self) -> None:
        cmake = (PACKAGE / "CMakeLists.txt").read_text(encoding="utf-8")
        codec_index = cmake.index("add_library(steer_drive_model")
        guard_index = cmake.index("set(WORKBENCH_ROS_CONTROL_FOUND FALSE)")
        assert codec_index < guard_index, "the ROS-free core must be built before the ROS guard"
        assert "add_library(workbench_mobile_base SHARED" in cmake
        assert "pluginlib_export_plugin_description_file" in cmake

    def test_ros_free_core_has_no_ros_headers(self) -> None:
        for relative in (
            "include/workbench_mobile_base/steer_drive_model.hpp",
            "src/steer_drive_model.cpp",
        ):
            text = (PACKAGE / relative).read_text(encoding="utf-8")
            assert "rclcpp" not in text
            assert "hardware_interface" not in text
            assert "ament" not in text


class TestGeometryAndLimitsAreAnchored:
    def test_module_geometry_comes_from_track_and_wheelbase(self, parameters: dict, spec: dict) -> None:
        half_track = spec["chassis"]["track"] / 2000.0
        half_wheelbase = spec["chassis"]["wheelbase"] / 2000.0
        expected = {
            "drive_module_front_left": (-half_track, -half_wheelbase),
            "drive_module_front_right": (half_track, -half_wheelbase),
            "drive_module_rear_left": (-half_track, half_wheelbase),
            "drive_module_rear_right": (half_track, half_wheelbase),
        }
        assert sorted(parameters["wheels"]) == sorted(expected)
        for name, (x, y) in expected.items():
            assert parameters[f"wheels.{name}.x"] == pytest.approx(x)
            assert parameters[f"wheels.{name}.y"] == pytest.approx(y)

    def test_joint_names_exist_in_the_description(self, parameters: dict) -> None:
        xacro = pytest.importorskip("xacro", reason="xacro is required to expand the description")
        document = xacro.process_file(
            str(ROOT / "robot/description/revision_d/revision_d.urdf.xacro"),
            mappings={
                "sim_gz": "true",
                "controllers_yaml": str(ROOT / "robot/description/revision_d/revision_d_controllers.yaml"),
                "ros2_control_xacro": str(CONTROL_XACRO),
            },
        )
        expanded = ET.fromstring(document.toxml())
        # Both the URDF joints and the claimed ros2_control interfaces must name them.
        urdf_joints = {joint.get("name") for joint in expanded.iter("joint")}
        control_joints = {joint.get("name") for rc in expanded.iter("ros2_control") for joint in rc.findall("joint")}
        for name in parameters["wheels"]:
            assert parameters[f"wheels.{name}.steer_joint"] == f"{name}_steering_joint"
            assert parameters[f"wheels.{name}.drive_joint"] == f"{name}_drive_joint"
            assert f"{name}_steering_joint" in urdf_joints
            assert f"{name}_drive_joint" in urdf_joints
            assert f"{name}_steering_joint" in control_joints
            assert f"{name}_drive_joint" in control_joints

    def test_wheel_radius_comes_from_the_wheel_diameter(self, parameters: dict, spec: dict) -> None:
        assert parameters["wheel_radius"] == pytest.approx(spec["chassis"]["wheel_diameter_mm"] / 2000.0)

    def test_steer_limit_covers_the_continuous_steering_range(self, parameters: dict, spec: dict) -> None:
        assert "continuous_360" in spec["chassis"]["steering_range_deg"]
        assert parameters["steer_limit"] == pytest.approx(3.141592653589793)

    def test_speed_bounds_match_the_spec_and_the_nav_defaults(self, parameters: dict, spec: dict) -> None:
        assert parameters["max_linear_mps"] == pytest.approx(spec["chassis"]["maximum_navigation_speed_mps"])
        assert parameters["max_linear_mps"] == pytest.approx(1.2)
        nav_defaults = yaml.safe_load(NAV_LIMITS.read_text(encoding="utf-8"))["defaults"]
        assert parameters["max_angular_rps"] == pytest.approx(nav_defaults["max_angular_rps"])
        derived_cap = 1.2 / ((spec["chassis"]["track"] ** 2 + spec["chassis"]["wheelbase"] ** 2) ** 0.5 / 2000.0)
        assert parameters["max_angular_rps"] <= derived_cap

    def test_public_surface_parameters_are_present(self, parameters: dict) -> None:
        for key in (
            "wheels",
            "steer_limit",
            "max_linear_mps",
            "max_angular_rps",
            "odom_frame",
            "base_frame",
            "publish_rate",
        ):
            assert key in parameters, key
        assert parameters["odom_frame"] == "odom"
        assert parameters["base_frame"] == "base_footprint"
        assert parameters["publish_rate"] > 0.0

    def test_controller_is_declared_in_the_controller_manager_block(self, config: dict) -> None:
        manager = config["controller_manager"]["ros__parameters"]
        assert manager["steer_drive_controller"]["type"] == "workbench_mobile_base/SteerDriveController"


class TestTheCoreRefusalsAreRealCpp:
    """Compile and run the C++ test binary. A Python assertion is not the claim."""

    @pytest.mark.skipif(not HAVE_COMPILER, reason="no C++ compiler here")
    @pytest.mark.skipif(not HAVE_GTEST, reason="gtest is not installed here")
    def test_the_cpp_core_tests_pass(self, tmp_path: Path) -> None:
        if not _temp_directory_can_execute(tmp_path):
            pytest.skip(
                "this filesystem cannot execute a freshly built binary, so the compiled core "
                "tests cannot run from here; the container colcon job runs the same gtest cases."
            )
        compiler = shutil.which("g++") or shutil.which("clang++")
        binary = tmp_path / "test_steer_drive_model"
        compile_result = subprocess.run(
            [
                compiler,
                "-std=c++17",
                "-Wall",
                "-Wextra",
                "-Wpedantic",
                "-I",
                str(PACKAGE / "include"),
                str(PACKAGE / "src/steer_drive_model.cpp"),
                str(PACKAGE / "test/test_steer_drive_model.cpp"),
                "-lgtest",
                "-lgtest_main",
                "-pthread",
                "-o",
                str(binary),
            ],
            capture_output=True,
            text=True,
            cwd=ROOT,
            check=False,
        )
        assert compile_result.returncode == 0, compile_result.stderr
        run_result = subprocess.run([str(binary)], capture_output=True, text=True, cwd=ROOT, check=False)
        assert run_result.returncode == 0, run_result.stdout + run_result.stderr
        passed = re.search(r"\[\s+PASSED\s+\]\s+(\d+) tests?", run_result.stdout)
        assert passed is not None, run_result.stdout
        assert int(passed.group(1)) >= 29, run_result.stdout
        assert "FAILED" not in run_result.stdout


class TestTheControllerShellRefusesSafely:
    """Static checks on behaviour the core cannot express: wiring and safe stop."""

    @pytest.fixture(scope="class")
    @staticmethod
    def source() -> str:
        return (PACKAGE / "src/steer_drive_controller.cpp").read_text(encoding="utf-8")

    def test_it_subscribes_to_cmd_vel_and_publishes_odom_and_tf(self, source: str) -> None:
        assert "create_subscription<geometry_msgs::msg::Twist>" in source
        assert "create_publisher<nav_msgs::msg::Odometry>" in source
        assert "tf2_ros::TransformBroadcaster" in source
        assert "sendTransform" in source
        assert "odom_frame_" in source and "base_frame_" in source

    def test_it_exports_reference_interfaces_for_chaining(self, source: str) -> None:
        assert "on_export_reference_interfaces_list" in source
        assert '"linear/x"' in source and '"linear/y"' in source and '"angular/z"' in source
        assert "on_set_chained_mode" in source

    def test_it_uses_measured_state_only_for_odometry(self, source: str) -> None:
        header = (PACKAGE / "include/workbench_mobile_base/steer_drive_model.hpp").read_text(encoding="utf-8")
        assert "state_interfaces_" in source
        # Integrate receives measured samples only; the model API has no command input.
        assert "OdometryState integrate(const OdomSample & sample" in header
        assert "self.linear_x" not in source

    def test_a_refusal_holds_a_zero_drive_stop_rather_than_replaying(self, source: str) -> None:
        assert "write_stop" in source
        assert "if (!result.accepted())" in source
        refusal_block = source.split("if (!result.accepted())", 1)[1].split("return controller_interface", 1)[0]
        assert "write_stop(current_steering)" in refusal_block
        assert "write_commands(result.commands)" not in refusal_block
        # No cached last-good command member exists to replay.
        header = (PACKAGE / "include/workbench_mobile_base/steer_drive_controller.hpp").read_text(encoding="utf-8")
        assert "last_command" not in header
        assert "previous_command" not in header

    def test_zero_drive_and_measured_hold_are_written_on_stop(self, source: str) -> None:
        stop_block = source.split("bool SteerDriveController::write_stop", 1)[1].split(
            "bool SteerDriveController::write_commands", 1
        )[0]
        assert "set_value(0.0)" in stop_block
        assert "wrap_angle(current_steering[i])" in stop_block

    def test_missing_or_non_finite_state_holds_zero_drive(self, source: str) -> None:
        assert "all_states_finite" in source
        assert "write_stop(current_steering)" in source
        assert "missing or non-finite" in source

    def test_refusals_are_logged_with_their_distinct_status(self, source: str) -> None:
        assert "to_string(result.status)" in source
        assert "to_string(odometry.status)" in source
        assert "command refused" in source
        assert "odometry is stale" in source

    def test_it_never_clamps_a_refused_command(self) -> None:
        for relative in ("src/steer_drive_model.cpp", "src/steer_drive_controller.cpp"):
            text = (PACKAGE / relative).read_text(encoding="utf-8")
            assert "std::clamp" not in text
            assert "min(" not in text or "limit" not in text.split("min(", 1)[1][:80]
            assert "max_vel" not in text

    def test_reference_values_default_to_nan_not_zero(self, source: str) -> None:
        assert "quiet_NaN" in source
        assert "reset_command_references" in source

    def test_publish_rate_throttles_odometry(self, source: str) -> None:
        assert "publish_rate_hz_" in source
        assert "last_publish_time_" in source
        assert "1.0 / publish_rate_hz_" in source

    def test_no_navigation_or_localisation_claim_is_made(self, source: str) -> None:
        for forbidden in ("amcl", "NavfnPlanner", "costmap", "goal_pose", "NavigateToPose"):
            assert forbidden not in source
        readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
        assert "NOT_EXECUTED" in readme
        assert "no localisation, mapping or obstacle avoidance" in readme
        assert "Real hardware is `NOT_EXECUTED`" in readme

    def test_parameter_provenance_is_documented(self) -> None:
        readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
        for token in (
            "maximum_navigation_speed_mps",
            "wheel_diameter_mm",
            "track",
            "wheelbase",
            "steering_range_deg",
            "controller_manager",
            "axis convention",
        ):
            assert token in readme, token
