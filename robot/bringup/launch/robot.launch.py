"""One bringup launch for the mobile household robot (Issue #544).

Usage from the repository root:

    ros2 launch robot/bringup/launch/robot.launch.py robot:=revision_d \\
        world:=sim/worlds/workbench_household_v0.2.sdf --show-args

or, when the package is built into a workspace:

    ros2 launch workbench_bringup robot.launch.py robot:=revision_d world:=...

The launch resolves the documented argument surface through
``workbench_bringup.plan`` first: every optional group is off by default, and
enabling a group whose dependencies or entry point are missing fails with a
``BRINGUP_*`` code before any node starts. No default enables motion and this
file never publishes an enable, a goal or a trajectory.

The complete Gazebo full-group run is not available on this host (no Gazebo
binary, no ros_gz_sim/nav2/moveit/controller_manager); the preflight refusal is
the honest outcome there, not a partial start.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from launch import LaunchDescription
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    OpaqueFunction,
)
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

_SOURCE_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if (_SOURCE_PACKAGE_ROOT / "workbench_bringup").is_dir() and str(_SOURCE_PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(_SOURCE_PACKAGE_ROOT))

from workbench_bringup.plan import (
    BringupError,
    LiveProbe,
    plan_bringup,
    request_from_arguments,
    write_component_list,
)

ARGUMENT_NAMES = (
    "robot",
    "world",
    "map",
    "with_nav2",
    "with_moveit",
    "with_perception",
    "with_runtime",
    "record_dir",
    "repo_root",
)


def _discover_repo_root(explicit: str) -> Path:
    if explicit.strip():
        return Path(explicit).strip().resolve()
    environment = os.environ.get("WORKBENCH_REPO_ROOT", "").strip()
    if environment:
        return Path(environment).resolve()
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "robot").is_dir():
            return candidate
    source = Path(__file__).resolve().parents[3]
    if (source / "robot").is_dir():
        return source
    return cwd


def _include_repo_launch(
    repo_root: Path, relative: str, arguments: dict[str, str] | None = None
) -> IncludeLaunchDescription:
    launch_file = repo_root / relative
    if not launch_file.is_file():
        raise RuntimeError(f"BRINGUP_MISSING_DEPENDENCY: launch entry point not found: {relative}")
    return IncludeLaunchDescription(
        PythonLaunchDescriptionSource(str(launch_file)),
        launch_arguments=(arguments or {}).items(),
    )


def _setup(context, *_args, **_kwargs):
    from launch.logging import get_logger

    logger = get_logger("workbench_bringup")
    arguments = {name: LaunchConfiguration(name).perform(context) for name in ARGUMENT_NAMES}
    repo_root = _discover_repo_root(arguments.pop("repo_root", ""))
    try:
        request = request_from_arguments(arguments)
        plan = plan_bringup(request, probe=LiveProbe(), repo_root=repo_root)
        record_dir = Path(request.record_dir)
        if not record_dir.is_absolute():
            record_dir = repo_root / record_dir
        artifact = write_component_list(plan, record_dir)
    except BringupError as error:
        # Fail loudly and completely: no node of a partial robot is started.
        logger.fatal(str(error))
        raise RuntimeError(str(error)) from error

    logger.info(
        "BRINGUP_PLAN robot=%s components=%d groups=%s artifact=%s",
        request.robot,
        len(plan.components),
        ",".join(request.enabled_groups()) or "none",
        artifact,
    )

    actions = []
    if request.robot == "revision_d":
        actions.append(
            _include_repo_launch(
                repo_root,
                "robot/description/revision_d/launch/revision_d.launch.py",
                {"world": str(plan.world_path)},
            )
        )
    else:
        actions.append(_include_repo_launch(repo_root, "robot/control/workbench_motion/launch/sim_control.launch.py"))

    if request.with_nav2:
        from ament_index_python.packages import get_package_share_directory

        nav2_launch = Path(get_package_share_directory("nav2_bringup")) / "launch" / "bringup_launch.py"
        actions.append(
            IncludeLaunchDescription(
                PythonLaunchDescriptionSource(str(nav2_launch)),
                launch_arguments={"map": str(plan.map_path), "use_sim_time": "true"}.items(),
            )
        )
    if request.with_moveit:
        actions.append(_include_repo_launch(repo_root, "robot/control/workbench_motion/launch/move_group.launch.py"))
    if request.with_perception:
        actions.append(
            Node(
                package="workbench_perception",
                executable="workbench_perception_adapter",
                name="perception_adapter",
                output="screen",
            )
        )
    if request.with_runtime:
        actions.append(
            Node(
                package="task_orchestrator",
                executable="task_orchestrator_node",
                name="runtime_gateway",
                output="screen",
            )
        )
    return actions


def generate_launch_description() -> LaunchDescription:
    return LaunchDescription(
        [
            DeclareLaunchArgument(
                "robot",
                default_value="revision_d",
                description="Robot description stack: revision_d or tabletop.",
            ),
            DeclareLaunchArgument(
                "world",
                default_value="",
                description="Pinned world file or a name under sim/worlds/ (required; there is no implicit default).",
            ),
            DeclareLaunchArgument(
                "map",
                default_value="",
                description="Committed map yaml for navigation; required when with_nav2:=true.",
            ),
            DeclareLaunchArgument(
                "with_nav2",
                default_value="false",
                description="Start Nav2 on the fixed map. Off by default; missing dependencies fail preflight.",
            ),
            DeclareLaunchArgument(
                "with_moveit",
                default_value="false",
                description="Start MoveIt. Off by default; the mobile-arm config does not exist yet.",
            ),
            DeclareLaunchArgument(
                "with_perception",
                default_value="false",
                description="Start the perception adapter node. Off by default; no ROS adapter node exists yet.",
            ),
            DeclareLaunchArgument(
                "with_runtime",
                default_value="false",
                description="Start the runtime gateway. Off by default; the gateway package is not installed here.",
            ),
            DeclareLaunchArgument(
                "record_dir",
                default_value="runs/bringup",
                description="Directory for the machine-readable bringup-components.json run record.",
            ),
            DeclareLaunchArgument(
                "repo_root",
                default_value="",
                description="Repository root override; discovered from cwd or WORKBENCH_REPO_ROOT by default.",
            ),
            OpaqueFunction(function=_setup),
        ]
    )
