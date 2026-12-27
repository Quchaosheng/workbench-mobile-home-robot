"""One bringup entry point for the mobile household robot (Issue #544).

The repository starts each component by hand from a different place: the
Revision D launch under ``robot/description/revision_d/launch``, the tabletop
motion launches under ``robot/control/workbench_motion/launch``, the runtime
packages under ``integrations/embodied_agent_runtime/ros2_ws``. Nothing composed
them, so no run could say which components and health domains were actually up.

This module is the deterministic half of the composed launch:

* it resolves and validates the documented argument surface
  (``robot:=revision_d|tabletop``, ``world:=``, ``map:=``, ``with_nav2``,
  ``with_moveit``, ``with_perception``, ``with_runtime``);
* every optional group is **off by default**, and enabling a group whose
  dependencies or entry point are missing fails with a named ``BRINGUP_*`` code
  before any node starts, instead of starting a partial robot;
* it produces a machine-readable component list with the resolved parameters and
  the health domain each component belongs to (the domain vocabulary comes from
  ``apps/dashboard/data/health/health.jsonl``), for the run record;
* it never enables motion: there is no argument that sends a goal or an enable
  command, and no default turns a group on.

The ROS launch file in ``launch/robot.launch.py`` is the thin layer that performs
these checks and includes the existing component launches. This module itself is
ROS-free, so the planning and refusal logic is tested without sourcing ROS.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[3]
COMPONENT_LIST_SCHEMA = "bringup-components-v1"
ROBOT_VARIANTS = ("revision_d", "tabletop")
OPTIONAL_GROUPS = ("nav2", "moveit", "perception", "runtime")
DEFAULT_RECORD_DIR = "runs/bringup"

#: Health domains present in apps/dashboard/data/health/health.jsonl. A component
#: maps to one of these so a dead component can be reported as a domain fault.
HEALTH_DOMAINS = ("application", "communication", "compute", "power", "robot", "safety", "task")

#: Exit codes for the standalone preflight CLI. The launch file surfaces the same
#: BRINGUP_* code in its fatal log line; the distinct exit codes are exercised by
#: `python3 -m workbench_bringup.plan --check ...`.
EXIT_CODES: dict[str, int] = {
    "BRINGUP_UNKNOWN_ROBOT": 10,
    "BRINGUP_MISSING_WORLD": 11,
    "BRINGUP_MISSING_MAP": 12,
    "BRINGUP_MISSING_DEPENDENCY": 13,
    "BRINGUP_INVALID_ARGUMENT": 14,
    "BRINGUP_UNKNOWN_GROUP": 15,
}


class BringupError(RuntimeError):
    """A bringup request that cannot start a complete robot."""

    def __init__(self, code: str, message: str) -> None:
        if code not in EXIT_CODES:
            raise ValueError(f"unknown bringup error code: {code!r}")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.exit_code = EXIT_CODES[code]


@dataclass(frozen=True)
class BringupRequest:
    """The documented launch argument surface, already parsed."""

    robot: str = "revision_d"
    world: str = ""
    map: str = ""
    with_nav2: bool = False
    with_moveit: bool = False
    with_perception: bool = False
    with_runtime: bool = False
    record_dir: str = DEFAULT_RECORD_DIR

    def enabled_groups(self) -> tuple[str, ...]:
        enabled: list[str] = []
        if self.with_nav2:
            enabled.append("nav2")
        if self.with_moveit:
            enabled.append("moveit")
        if self.with_perception:
            enabled.append("perception")
        if self.with_runtime:
            enabled.append("runtime")
        return tuple(enabled)

    def as_dict(self) -> dict[str, Any]:
        return {
            "robot": self.robot,
            "world": self.world,
            "map": self.map,
            "with_nav2": self.with_nav2,
            "with_moveit": self.with_moveit,
            "with_perception": self.with_perception,
            "with_runtime": self.with_runtime,
            "record_dir": self.record_dir,
        }


@dataclass(frozen=True)
class Component:
    """One started component, its entry point and the health domain it feeds."""

    name: str
    kind: str  # "repo_launch" | "package_launch" | "node"
    domain: str
    group: str  # "base" | optional group name
    entrypoint: str
    package: str | None = None
    managed_by: str = "process supervision inherited from the included launch"
    notes: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "domain": self.domain,
            "group": self.group,
            "entrypoint": self.entrypoint,
            "package": self.package,
            "managed_by": self.managed_by,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class Requirement:
    """What a group needs before it may start."""

    packages: tuple[str, ...] = ()
    executables: tuple[str, ...] = ()
    python_modules: tuple[str, ...] = ()
    repo_files: tuple[str, ...] = ()

    def missing(self, probe: EnvironmentProbe, repo_root: Path) -> list[str]:
        missing: list[str] = []
        for package in self.packages:
            if not probe.has_package(package):
                missing.append(f"package:{package}")
        for executable in self.executables:
            if not probe.has_executable(executable):
                missing.append(f"executable:{executable}")
        for module in self.python_modules:
            if not probe.has_python_module(module):
                missing.append(f"python-module:{module}")
        for relative in self.repo_files:
            if not (repo_root / relative).is_file():
                missing.append(f"repo-file:{relative}")
        return missing


class EnvironmentProbe(Protocol):
    def has_package(self, name: str) -> bool: ...
    def has_executable(self, name: str) -> bool: ...
    def has_python_module(self, name: str) -> bool: ...


class LiveProbe:
    """The real environment: ament index, PATH and the source tree."""

    def has_package(self, name: str) -> bool:
        try:
            from ament_index_python.packages import get_package_share_directory
        except ImportError:
            return False
        try:
            get_package_share_directory(name)
        except Exception:  # noqa: BLE001 - a missing package raises PackageNotFoundError
            return False
        return True

    def has_executable(self, name: str) -> bool:
        return shutil.which(name) is not None

    def has_python_module(self, name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            return False


#: Base requirements per robot variant. The optional groups add their own on top.
BASE_REQUIREMENTS: dict[str, Requirement] = {
    "revision_d": Requirement(
        packages=("robot_state_publisher", "ros_gz_sim", "ros_gz_bridge", "controller_manager"),
        executables=("gz", "xacro"),
        repo_files=("robot/description/revision_d/launch/revision_d.launch.py",),
    ),
    "tabletop": Requirement(
        packages=("robot_state_publisher", "workbench_motion"),
        executables=("xacro",),
        repo_files=("robot/control/workbench_motion/launch/sim_control.launch.py",),
    ),
}

#: Each optional group requires a real dependency and a real entry point. If the
#: entry point is not present, enabling the group fails loudly rather than
#: "starting" nothing.
GROUP_REQUIREMENTS: dict[str, Requirement] = {
    "nav2": Requirement(
        packages=("nav2_bringup", "nav2_msgs"),
        repo_files=(),
    ),
    "moveit": Requirement(
        packages=("moveit_ros_move_group", "moveit_configs_utils"),
    ),
    "perception": Requirement(
        python_modules=("workbench_perception",),
        packages=("rclpy",),
        # No ROS perception node exists in this repository yet.
        executables=("workbench_perception_adapter",),
    ),
    "runtime": Requirement(
        packages=("task_orchestrator",),
        # The runtime gateway package lives in the embodied-agent-runtime ROS
        # workspace and is not installed into this checkout's environment.
        executables=("task_orchestrator_node",),
    ),
}

#: Extra requirements for one group on one robot variant.
GROUP_VARIANT_REQUIREMENTS: dict[tuple[str, str], Requirement] = {
    ("moveit", "revision_d"): Requirement(
        # The mobile-arm MoveIt configuration does not exist yet; the tabletop
        # config is not silently reused for the mobile robot.
        repo_files=("robot/description/revision_d/moveit/revision_d.srdf",),
    ),
    ("moveit", "tabletop"): Requirement(
        repo_files=("robot/control/workbench_motion/launch/move_group.launch.py",),
    ),
}

BASE_COMPONENTS: dict[str, tuple[Component, ...]] = {
    "revision_d": (
        Component(
            name="robot_description",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py starter chain; a failed spawn/controller exits the launch",
            notes="expands Revision D xacro and starts robot_state_publisher, Gazebo and the controller spawners",
        ),
        Component(
            name="ros2_control",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py starter chain",
            notes="gz_ros2_control system declared in revision_d_ros2_control.xacro",
        ),
        Component(
            name="joint_state_broadcaster",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py controller spawner chain",
        ),
        Component(
            name="lift_trajectory_controller",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py controller spawner chain",
        ),
        Component(
            name="left_arm_trajectory_controller",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py controller spawner chain",
        ),
        Component(
            name="right_arm_trajectory_controller",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/description/revision_d/launch/revision_d.launch.py",
            managed_by="revision_d.launch.py controller spawner chain",
        ),
    ),
    "tabletop": (
        Component(
            name="tabletop_stack",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/control/workbench_motion/launch/sim_control.launch.py",
            managed_by="workbench_motion sim_control.launch.py; GUI/RViz off by default",
            notes="UR5e tabletop description, ros2_control and controller spawners",
        ),
        Component(
            name="joint_state_broadcaster",
            kind="repo_launch",
            domain="robot",
            group="base",
            entrypoint="robot/control/workbench_motion/launch/sim_control.launch.py",
            managed_by="workbench_motion sim_control.launch.py",
        ),
    ),
}

GROUP_COMPONENTS: dict[str, tuple[Component, ...]] = {
    "nav2": (
        Component(
            name="nav2_bringup",
            kind="package_launch",
            domain="robot",
            group="nav2",
            entrypoint="launch/bringup_launch.py",
            package="nav2_bringup",
            managed_by="nav2 lifecycle manager (not supervised by this launch yet)",
            notes="fixed-map navigation; a task needs an explicit goal, the launch sends none",
        ),
    ),
    "moveit": (
        Component(
            name="move_group",
            kind="repo_launch",
            domain="robot",
            group="moveit",
            entrypoint="robot/control/workbench_motion/launch/move_group.launch.py",
            managed_by="workbench_motion move_group launch",
            notes="tabletop MoveIt stack; the mobile-arm MoveIt configuration does not exist yet",
        ),
    ),
    "perception": (
        Component(
            name="perception_adapter",
            kind="node",
            domain="robot",
            group="perception",
            entrypoint="workbench_perception_adapter",
            package="workbench_perception",
            managed_by="not wired: no perception ROS node exists yet",
            notes="enabling this without an adapter node fails at preflight",
        ),
    ),
    "runtime": (
        Component(
            name="runtime_gateway",
            kind="node",
            domain="task",
            group="runtime",
            entrypoint="task_orchestrator_node",
            package="task_orchestrator",
            managed_by="not wired: runtime gateway lives in the embodied-agent-runtime workspace",
            notes="enabling this without the runtime package fails at preflight",
        ),
    ),
}


@dataclass(frozen=True)
class BringupPlan:
    """A resolved, dependency-complete bringup plan."""

    request: BringupRequest
    repo_root: Path
    world_path: Path
    map_path: Path | None
    components: tuple[Component, ...]
    domains: Mapping[str, tuple[str, ...]]
    limitations: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": COMPONENT_LIST_SCHEMA,
            "issue": 544,
            "resolved_arguments": {
                **self.request.as_dict(),
                "world_path": str(self.world_path),
                "map_path": None if self.map_path is None else str(self.map_path),
                "enabled_groups": list(self.request.enabled_groups()),
            },
            "components": [component.as_dict() for component in self.components],
            "domains": {domain: list(names) for domain, names in sorted(self.domains.items())},
            "limitations": list(self.limitations),
            "motion_enabled": False,
            "note": (
                "no launch default enables motion; a task needs an explicit goal. This artifact describes what "
                "would be started and the health domain each component feeds; it is not evidence that a run happened."
            ),
        }


def _resolve_file(repo_root: Path, value: str, *, search: tuple[str, ...]) -> Path | None:
    candidates = [repo_root / value] + [repo_root / directory / value for directory in search]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def check_requirements(group: str, request: BringupRequest, probe: EnvironmentProbe, repo_root: Path) -> list[str]:
    """Return the missing dependencies for one group (``base`` or an optional group)."""

    problems: list[str] = []
    if group == "base":
        problems.extend(BASE_REQUIREMENTS[request.robot].missing(probe, repo_root))
        return problems
    if group not in GROUP_REQUIREMENTS:
        raise BringupError(
            "BRINGUP_UNKNOWN_GROUP", f"unknown bringup group {group!r}; expected one of {OPTIONAL_GROUPS}"
        )
    problems.extend(GROUP_REQUIREMENTS[group].missing(probe, repo_root))
    variant = GROUP_VARIANT_REQUIREMENTS.get((group, request.robot))
    if variant is not None:
        problems.extend(variant.missing(probe, repo_root))
    return problems


def plan_bringup(
    request: BringupRequest,
    *,
    probe: EnvironmentProbe | None = None,
    repo_root: Path = ROOT,
) -> BringupPlan:
    """Resolve and validate one bringup request, failing closed before any node starts."""

    active_probe = probe if probe is not None else LiveProbe()
    repo_root = Path(repo_root).resolve()
    if request.robot not in ROBOT_VARIANTS:
        raise BringupError(
            "BRINGUP_UNKNOWN_ROBOT",
            f"robot must be one of {', '.join(ROBOT_VARIANTS)}, got {request.robot!r}",
        )
    if not isinstance(request.record_dir, str) or not request.record_dir.strip():
        raise BringupError("BRINGUP_INVALID_ARGUMENT", "record_dir must be a non-empty path")

    if not isinstance(request.world, str) or not request.world.strip():
        raise BringupError(
            "BRINGUP_MISSING_WORLD",
            "world is required; pass the pinned world file or a name under sim/worlds/ (for example "
            "workbench_household_v0.2.sdf)",
        )
    world_path = _resolve_file(repo_root, request.world.strip(), search=("sim/worlds",))
    if world_path is None:
        raise BringupError(
            "BRINGUP_MISSING_WORLD",
            f"world {request.world!r} does not exist at that path or under sim/worlds/",
        )

    map_path: Path | None = None
    if isinstance(request.map, str) and request.map.strip():
        map_path = _resolve_file(repo_root, request.map.strip(), search=("robot/mobile_base/maps",))
        if map_path is None:
            raise BringupError(
                "BRINGUP_MISSING_MAP",
                f"map {request.map!r} does not exist at that path or under robot/mobile_base/maps/",
            )
    elif request.with_nav2:
        raise BringupError("BRINGUP_MISSING_MAP", "with_nav2=true requires map:=<committed map yaml>")

    base_problems = check_requirements("base", request, active_probe, repo_root)
    if base_problems:
        raise BringupError(
            "BRINGUP_MISSING_DEPENDENCY",
            f"base group for robot {request.robot!r} is missing: {', '.join(base_problems)}; refusing to start a "
            "partial robot",
        )
    for group in request.enabled_groups():
        problems = check_requirements(group, request, active_probe, repo_root)
        if problems:
            raise BringupError(
                "BRINGUP_MISSING_DEPENDENCY",
                f"group {group!r} cannot start: missing {', '.join(problems)}; refusing to start a partial robot",
            )

    components: list[Component] = list(BASE_COMPONENTS[request.robot])
    for group in request.enabled_groups():
        components.extend(GROUP_COMPONENTS[group])

    domains: dict[str, list[str]] = {}
    for component in components:
        if component.domain not in HEALTH_DOMAINS:
            raise BringupError("BRINGUP_INVALID_ARGUMENT", f"component {component.name!r} names unknown health domain")
        domains.setdefault(component.domain, []).append(component.name)

    limitations = (
        "no full-group headless Gazebo run is claimed: this host has no Gazebo binary and no ros_gz_sim, "
        "nav2, moveit or controller_manager packages",
        "aggregate health is mapped per component domain in this artifact, but the /diagnostics and dashboard "
        "health snapshot are not fed by this launch yet",
        "components outside the starter chains of the included launches are not independently supervised",
    )
    return BringupPlan(
        request=request,
        repo_root=repo_root,
        world_path=world_path,
        map_path=map_path,
        components=tuple(components),
        domains={domain: tuple(names) for domain, names in sorted(domains.items())},
        limitations=limitations,
    )


def write_component_list(plan: BringupPlan, directory: Path) -> Path:
    """Write the machine-readable component list for the run record."""

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "bringup-components.json"
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_text(
        json.dumps(plan.as_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(target)
    return target


def _parse_bool(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no", ""}:
            return False
    raise BringupError("BRINGUP_INVALID_ARGUMENT", f"{name} must be true or false, got {value!r}")


def request_from_arguments(arguments: Mapping[str, Any]) -> BringupRequest:
    """Build a request from launch-style string values, failing on a bad flag."""

    return BringupRequest(
        robot=str(arguments.get("robot", "revision_d")),
        world=str(arguments.get("world", "")),
        map=str(arguments.get("map", "")),
        with_nav2=_parse_bool(arguments.get("with_nav2", False), "with_nav2"),
        with_moveit=_parse_bool(arguments.get("with_moveit", False), "with_moveit"),
        with_perception=_parse_bool(arguments.get("with_perception", False), "with_perception"),
        with_runtime=_parse_bool(arguments.get("with_runtime", False), "with_runtime"),
        record_dir=str(arguments.get("record_dir", DEFAULT_RECORD_DIR)),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resolve and validate one Workbench bringup request without starting any node (Issue #544).",
    )
    parser.add_argument("--robot", default="revision_d", help="revision_d or tabletop")
    parser.add_argument("--world", default="", help="pinned world file or a name under sim/worlds/")
    parser.add_argument("--map", default="", help="committed map yaml (required for with-nav2)")
    parser.add_argument("--with-nav2", action="store_true")
    parser.add_argument("--with-moveit", action="store_true")
    parser.add_argument("--with-perception", action="store_true")
    parser.add_argument("--with-runtime", action="store_true")
    parser.add_argument("--record-dir", default=DEFAULT_RECORD_DIR)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    parser.add_argument("--write-components", action="store_true", help="write <record-dir>/bringup-components.json")
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    request = BringupRequest(
        robot=args.robot,
        world=args.world,
        map=args.map,
        with_nav2=args.with_nav2,
        with_moveit=args.with_moveit,
        with_perception=args.with_perception,
        with_runtime=args.with_runtime,
        record_dir=args.record_dir,
    )
    try:
        plan = plan_bringup(request, repo_root=args.repo_root)
        if args.write_components:
            write_component_list(plan, args.repo_root / request.record_dir)
    except BringupError as error:
        print(str(error), file=sys.stderr)
        return error.exit_code
    if args.as_json:
        print(json.dumps(plan.as_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"BRINGUP_READY: robot={request.robot} components={len(plan.components)}")
        for component in plan.components:
            print(f"  {component.group:10s} {component.name:30s} domain={component.domain}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
