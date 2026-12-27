"""Issue #544: the composed bringup argument surface, preflight and component list.

The planning logic is ROS-free and tested directly; the real launch file is
exercised through ``ros2 launch --show-args`` and its missing-world refusal when a
ROS 2 Jazzy installation is present on the host. A full-group Gazebo run is not
claimed: this host has no Gazebo binary and no Nav2/MoveIt/controller_manager
packages, and the preflight refuses those groups loudly instead of starting a
partial robot.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRINGUP_ROOT = ROOT / "robot" / "bringup"
LAUNCH_FILE = BRINGUP_ROOT / "launch" / "robot.launch.py"
sys.path[:0] = [str(BRINGUP_ROOT)]

from workbench_bringup import plan as plan_module
from workbench_bringup.plan import (
    BASE_COMPONENTS,
    COMPONENT_LIST_SCHEMA,
    EXIT_CODES,
    HEALTH_DOMAINS,
    BringupError,
    BringupRequest,
    plan_bringup,
    request_from_arguments,
    write_component_list,
)

WORLD_NAME = "workbench_household_v0.2.sdf"
MAP_NAME = "workbench_household_v0.2.yaml"


class FakeProbe:
    def __init__(
        self,
        *,
        packages: set[str] | None = None,
        executables: set[str] | None = None,
        modules: set[str] | None = None,
    ) -> None:
        self.packages = set(packages or ())
        self.executables = set(executables or ())
        self.modules = set(modules or ())

    def has_package(self, name: str) -> bool:
        return name in self.packages

    def has_executable(self, name: str) -> bool:
        return name in self.executables

    def has_python_module(self, name: str) -> bool:
        return name in self.modules


def revision_d_probe() -> FakeProbe:
    return FakeProbe(
        packages={"robot_state_publisher", "ros_gz_sim", "ros_gz_bridge", "controller_manager"},
        executables={"gz", "xacro"},
    )


def tabletop_probe() -> FakeProbe:
    return FakeProbe(packages={"robot_state_publisher", "workbench_motion"}, executables={"xacro"})


def request(**overrides: object) -> BringupRequest:
    base = {"robot": "revision_d", "world": WORLD_NAME}
    base.update(overrides)
    return BringupRequest(**base)  # type: ignore[arg-type]


def code_of(callable_, *args, **kwargs) -> tuple[str, int]:
    with pytest.raises(BringupError) as caught:
        callable_(*args, **kwargs)
    return caught.value.code, caught.value.exit_code


# --- argument validation and distinct refusal codes ---------------------------


def test_a_missing_world_is_refused_with_its_own_exit_code() -> None:
    code, exit_code = code_of(
        plan_bringup, BringupRequest(robot="revision_d"), probe=revision_d_probe(), repo_root=ROOT
    )
    assert (code, exit_code) == ("BRINGUP_MISSING_WORLD", 11)
    assert exit_code == EXIT_CODES["BRINGUP_MISSING_WORLD"]


def test_an_unknown_robot_is_refused_before_anything_else() -> None:
    code, exit_code = code_of(plan_bringup, request(robot="biped"), probe=revision_d_probe(), repo_root=ROOT)
    assert (code, exit_code) == ("BRINGUP_UNKNOWN_ROBOT", 10)


def test_a_world_that_is_not_committed_is_refused() -> None:
    code, exit_code = code_of(
        plan_bringup, request(world="no_such_world.sdf"), probe=revision_d_probe(), repo_root=ROOT
    )
    assert (code, exit_code) == ("BRINGUP_MISSING_WORLD", 11)


def test_a_missing_map_is_refused_with_its_own_exit_code() -> None:
    code, exit_code = code_of(
        plan_bringup,
        request(with_nav2=True),
        probe=revision_d_probe(),
        repo_root=ROOT,
    )
    assert (code, exit_code) == ("BRINGUP_MISSING_MAP", 12)

    code, exit_code = code_of(
        plan_bringup,
        request(map="no_such_map.yaml"),
        probe=revision_d_probe(),
        repo_root=ROOT,
    )
    assert (code, exit_code) == ("BRINGUP_MISSING_MAP", 12)


def test_a_missing_base_dependency_fails_loudly_and_names_everything_missing() -> None:
    with pytest.raises(BringupError) as caught:
        plan_bringup(request(), probe=FakeProbe(), repo_root=ROOT)
    error = caught.value
    assert error.code == "BRINGUP_MISSING_DEPENDENCY"
    assert error.exit_code == 13
    for expected in (
        "package:robot_state_publisher",
        "package:ros_gz_sim",
        "package:ros_gz_bridge",
        "package:controller_manager",
        "executable:gz",
        "executable:xacro",
    ):
        assert expected in error.message
    assert "partial robot" in error.message


def test_an_enabled_optional_group_with_missing_dependencies_fails_loudly() -> None:
    probe = revision_d_probe()  # has base, lacks every optional group
    with pytest.raises(BringupError) as caught:
        plan_bringup(request(with_nav2=True, map=MAP_NAME), probe=probe, repo_root=ROOT)
    assert caught.value.code == "BRINGUP_MISSING_DEPENDENCY"
    assert "group 'nav2'" in caught.value.message
    assert "package:nav2_bringup" in caught.value.message

    with pytest.raises(BringupError) as caught:
        plan_bringup(request(with_perception=True), probe=probe, repo_root=ROOT)
    assert "group 'perception'" in caught.value.message
    assert "executable:workbench_perception_adapter" in caught.value.message

    with pytest.raises(BringupError) as caught:
        plan_bringup(request(with_runtime=True), probe=probe, repo_root=ROOT)
    assert "group 'runtime'" in caught.value.message
    assert "package:task_orchestrator" in caught.value.message


def test_the_mobile_arm_moveit_config_is_reported_missing_rather_than_reusing_the_tabletop_one() -> None:
    probe = revision_d_probe()
    probe.packages |= {"moveit_ros_move_group", "moveit_configs_utils"}
    with pytest.raises(BringupError) as caught:
        plan_bringup(request(with_moveit=True), probe=probe, repo_root=ROOT)
    assert caught.value.code == "BRINGUP_MISSING_DEPENDENCY"
    assert "repo-file:robot/description/revision_d/moveit/revision_d.srdf" in caught.value.message


def test_flag_values_and_record_dir_are_validated() -> None:
    with pytest.raises(BringupError) as caught:
        request_from_arguments({"with_nav2": "maybe"})
    assert caught.value.code == "BRINGUP_INVALID_ARGUMENT"
    with pytest.raises(BringupError) as caught:
        plan_bringup(request(record_dir="  "), probe=revision_d_probe(), repo_root=ROOT)
    assert caught.value.code == "BRINGUP_INVALID_ARGUMENT"


# --- defaults, groups and component list --------------------------------------


def test_defaults_start_only_the_base_stack_and_enable_no_motion() -> None:
    plan = plan_bringup(request(), probe=revision_d_probe(), repo_root=ROOT)
    assert plan.request.enabled_groups() == ()
    assert {component.group for component in plan.components} == {"base"}
    assert [component.name for component in plan.components] == [
        component.name for component in BASE_COMPONENTS["revision_d"]
    ]
    assert plan.world_path == (ROOT / "sim" / "worlds" / WORLD_NAME).resolve()
    payload = plan.as_dict()
    assert payload["motion_enabled"] is False
    assert payload["resolved_arguments"]["enabled_groups"] == []
    assert payload["resolved_arguments"]["with_nav2"] is False
    assert "task needs an explicit goal" in payload["note"]
    assert plan.map_path is None


def test_the_tabletop_variant_resolves_its_own_base_components() -> None:
    plan = plan_bringup(request(robot="tabletop"), probe=tabletop_probe(), repo_root=ROOT)
    assert {component.group for component in plan.components} == {"base"}
    assert any(component.name == "tabletop_stack" for component in plan.components)
    assert all(component.domain in HEALTH_DOMAINS for component in plan.components)


def test_enabling_a_complete_group_adds_its_components_and_domain() -> None:
    probe = revision_d_probe()
    probe.packages |= {"nav2_bringup", "nav2_msgs"}
    plan = plan_bringup(request(with_nav2=True, map=MAP_NAME), probe=probe, repo_root=ROOT)
    names = [component.name for component in plan.components]
    assert "nav2_bringup" in names
    assert plan.request.enabled_groups() == ("nav2",)
    assert plan.map_path == (ROOT / "robot" / "mobile_base" / "maps" / MAP_NAME).resolve()
    nav2 = next(component for component in plan.components if component.name == "nav2_bringup")
    assert nav2.group == "nav2"
    assert nav2.domain == "robot"
    assert nav2.package == "nav2_bringup"


def test_complete_tabletop_moveit_and_optional_nodes_can_be_planned_with_injected_probes() -> None:
    probe = tabletop_probe()
    probe.packages |= {
        "moveit_ros_move_group",
        "moveit_configs_utils",
        "nav2_bringup",
        "nav2_msgs",
        "rclpy",
        "task_orchestrator",
    }
    probe.executables |= {"workbench_perception_adapter", "task_orchestrator_node"}
    probe.modules |= {"workbench_perception"}
    plan = plan_bringup(
        request(
            robot="tabletop",
            map=MAP_NAME,
            with_nav2=True,
            with_moveit=True,
            with_perception=True,
            with_runtime=True,
        ),
        probe=probe,
        repo_root=ROOT,
    )
    assert plan.request.enabled_groups() == ("nav2", "moveit", "perception", "runtime")
    groups = {(component.group, component.name) for component in plan.components}
    assert ("moveit", "move_group") in groups
    assert ("nav2", "nav2_bringup") in groups
    assert ("perception", "perception_adapter") in groups
    assert ("runtime", "runtime_gateway") in groups
    # The runtime gateway is in the task domain; everything else is the robot domain.
    assert "runtime_gateway" in plan.domains["task"]
    assert "move_group" in plan.domains["robot"]
    assert set(plan.domains) <= set(HEALTH_DOMAINS)


def test_writing_the_component_list_is_deterministic_and_carries_resolved_parameters(tmp_path: Path) -> None:
    plan = plan_bringup(request(with_nav2=True, map=MAP_NAME), probe=_nav2_probe(), repo_root=ROOT)
    first = write_component_list(plan, tmp_path / "a")
    second = write_component_list(plan, tmp_path / "b")
    assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")
    payload = json.loads(first.read_text(encoding="utf-8"))
    assert payload["schema_version"] == COMPONENT_LIST_SCHEMA
    assert payload["issue"] == 544
    assert payload["motion_enabled"] is False
    resolved = payload["resolved_arguments"]
    assert resolved["robot"] == "revision_d"
    assert resolved["world_path"] == str((ROOT / "sim" / "worlds" / WORLD_NAME).resolve())
    assert resolved["map_path"] == str((ROOT / "robot" / "mobile_base" / "maps" / MAP_NAME).resolve())
    assert resolved["enabled_groups"] == ["nav2"]
    components = {entry["name"]: entry for entry in payload["components"]}
    assert "robot_description" in components
    assert "joint_state_broadcaster" in components
    assert components["nav2_bringup"]["domain"] == "robot"
    assert components["nav2_bringup"]["kind"] == "package_launch"
    assert payload["limitations"], "the artifact must state what is not claimed"


def _nav2_probe() -> FakeProbe:
    probe = revision_d_probe()
    probe.packages |= {"nav2_bringup", "nav2_msgs"}
    return probe


# --- CLI distinct exits -------------------------------------------------------


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join([str(BRINGUP_ROOT), environment.get("PYTHONPATH", "")])
    return subprocess.run(
        [sys.executable, "-m", "workbench_bringup.plan", *args],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )


def _missing_dependency_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI with a controlled probe so the preflight branch is deterministic.

    The real ``--robot revision_d --world ...`` invocation succeeds on a runner that
    has the declared ROS packages installed, as the CI container does; relying on
    the host to be missing a package made this test environment-dependent.
    """

    script = (
        "import sys\n"
        "from workbench_bringup import plan\n"
        "class Probe:\n"
        "    has_package = staticmethod(lambda name: False)\n"
        "    has_executable = staticmethod(lambda name: False)\n"
        "    has_python_module = staticmethod(lambda name: False)\n"
        "plan.LiveProbe = Probe\n"
        "raise SystemExit(plan.main(sys.argv[1:]))\n"
    )
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(BRINGUP_ROOT), os.environ.get("PYTHONPATH", "")])},
        capture_output=True,
        text=True,
    )


def test_cli_preflight_returns_distinct_exit_codes() -> None:
    unknown_robot = _cli("--robot", "biped", "--world", WORLD_NAME)
    assert unknown_robot.returncode == 10
    assert "BRINGUP_UNKNOWN_ROBOT" in unknown_robot.stderr

    missing_world = _cli("--robot", "revision_d")
    assert missing_world.returncode == 11
    assert "BRINGUP_MISSING_WORLD" in missing_world.stderr

    missing_map = _cli("--robot", "tabletop", "--world", WORLD_NAME, "--map", "nope.yaml")
    assert missing_map.returncode == 12
    assert "BRINGUP_MISSING_MAP" in missing_map.stderr

    missing_dependency = _missing_dependency_cli("--robot", "revision_d", "--world", WORLD_NAME)
    assert missing_dependency.returncode == 13
    assert "BRINGUP_MISSING_DEPENDENCY" in missing_dependency.stderr


def test_cli_preflight_can_write_the_component_list_with_an_injected_probe(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(plan_module, "LiveProbe", lambda: _nav2_probe())
    record_dir = tmp_path / "record"
    exit_code = plan_module.main(
        [
            "--robot",
            "revision_d",
            "--world",
            WORLD_NAME,
            "--with-nav2",
            "--map",
            MAP_NAME,
            "--record-dir",
            str(record_dir),
            "--write-components",
        ]
    )
    assert exit_code == 0
    payload = json.loads((record_dir / "bringup-components.json").read_text(encoding="utf-8"))
    assert payload["resolved_arguments"]["enabled_groups"] == ["nav2"]


# --- the real launch file -----------------------------------------------------


ROS_SOURCE = Path("/opt/ros/jazzy/setup.bash")
# The sandbox cannot write the default ~/.ros log directory, so point ROS at a
# temporary log/home root for these subprocess checks.
ROS_RUNTIME_ROOT = Path(tempfile.mkdtemp(prefix="wb-sim-ros-runtime-"))


def _ros_launch(*args: str, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["ROS_LOG_DIR"] = str(ROS_RUNTIME_ROOT / "log")
    environment["ROS_HOME"] = str(ROS_RUNTIME_ROOT / "home")
    command = f"source {ROS_SOURCE} && ros2 launch {LAUNCH_FILE} " + " ".join(args)
    return subprocess.run(
        ["bash", "-lc", command],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


@pytest.mark.skipif(not ROS_SOURCE.is_file(), reason="ROS 2 Jazzy is not installed on this host")
def test_ros2_launch_show_args_exposes_the_documented_argument_surface() -> None:
    result = _ros_launch("--show-args")
    assert result.returncode == 0, result.stdout + result.stderr
    for argument in (
        "robot",
        "world",
        "map",
        "with_nav2",
        "with_moveit",
        "with_perception",
        "with_runtime",
        "record_dir",
    ):
        assert f"'{argument}':" in result.stdout, f"{argument} missing from --show-args"
    # No argument is a motion enable or goal; the only boolean groups default false.
    assert "enable" not in result.stdout.lower()


@pytest.mark.skipif(not ROS_SOURCE.is_file(), reason="ROS 2 Jazzy is not installed on this host")
def test_ros2_launch_refuses_a_missing_world_as_a_visible_failure() -> None:
    result = _ros_launch("robot:=revision_d")
    assert result.returncode != 0, "a missing world must not start a partial robot or pass"
    combined = result.stdout + result.stderr
    assert "BRINGUP_MISSING_WORLD" in combined, combined
    assert "partial robot" not in combined.split("BRINGUP_MISSING_WORLD")[0]


@pytest.mark.skipif(not ROS_SOURCE.is_file(), reason="ROS 2 Jazzy is not installed on this host")
def test_ros2_launch_refuses_missing_groups_loudly_instead_of_starting_a_partial_robot() -> None:
    result = _ros_launch(f"robot:=revision_d world:={WORLD_NAME} with_nav2:=true map:={MAP_NAME}")
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "BRINGUP_MISSING_DEPENDENCY" in combined
    # On a host with no base dependencies either, the base refusal is the one that fires;
    # either way the refusal is named and no partial node is started.
    assert "refusing to start a partial robot" in combined


def test_the_package_metadata_matches_the_launch_layout() -> None:
    assert (BRINGUP_ROOT / "package.xml").is_file()
    assert (BRINGUP_ROOT / "setup.py").is_file()
    assert (BRINGUP_ROOT / "resource" / "workbench_bringup").is_file()
    assert (BRINGUP_ROOT / "launch" / "robot.launch.py").is_file()
    setup_source = (BRINGUP_ROOT / "setup.py").read_text(encoding="utf-8")
    assert "launch/robot.launch.py" in setup_source
    assert "workbench_bringup_preflight" in setup_source
