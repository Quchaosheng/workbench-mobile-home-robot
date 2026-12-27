# Robot bringup (Owner: Integration)

One composed entry point for the household robot (Issue #544). It resolves the
documented argument surface, refuses missing dependencies before any node starts,
writes a machine-readable component list for the run record and includes the
existing component launches. It exposes health information per component domain
(the domains in `apps/dashboard/data/health/health.jsonl`).

## Usage

```bash
# show the documented arguments
ros2 launch robot/bringup/launch/robot.launch.py --show-args

# base stack only: description, ros2_control and joint_state_broadcaster
ros2 launch robot/bringup/launch/robot.launch.py robot:=revision_d \
  world:=sim/worlds/workbench_household_v0.2.sdf

# optional groups are off by default and must be named explicitly
ros2 launch robot/bringup/launch/robot.launch.py robot:=revision_d \
  world:=sim/worlds/workbench_household_v0.2.sdf with_nav2:=true \
  map:=robot/mobile_base/maps/workbench_household_v0.2.yaml
```

When the package is built into a ROS workspace, `ros2 launch workbench_bringup
robot.launch.py ...` works the same way.

## Argument surface

| argument | default | meaning |
| --- | --- | --- |
| `robot` | `revision_d` | `revision_d` or `tabletop` |
| `world` | *(empty, required)* | pinned world file or a name under `sim/worlds/`; there is no implicit default |
| `map` | *(empty)* | committed map yaml; required when `with_nav2:=true` |
| `with_nav2` | `false` | Nav2 on the fixed map (off by default) |
| `with_moveit` | `false` | MoveIt stack (off by default; the mobile-arm config does not exist yet) |
| `with_perception` | `false` | perception adapter node (off by default; no ROS adapter node exists yet) |
| `with_runtime` | `false` | runtime gateway node (off by default; the package is not installed here) |
| `record_dir` | `runs/bringup` | where `bringup-components.json` is written |
| `repo_root` | *(discovered)* | repository root override; discovered from cwd, `WORKBENCH_REPO_ROOT`, or the source tree |

No argument enables motion, sends a goal or publishes an enable/trajectory. A task
needs an explicit goal through the normal agent/runtime path.

## Preflight and failure codes

`workbench_bringup.plan` validates the request before any node starts:

| code | preflight CLI exit | when |
| --- | --- | --- |
| `BRINGUP_UNKNOWN_ROBOT` | 10 | `robot` is neither `revision_d` nor `tabletop` |
| `BRINGUP_MISSING_WORLD` | 11 | `world` is empty or does not resolve to a committed file |
| `BRINGUP_MISSING_MAP` | 12 | `map` is given but missing, or `with_nav2:=true` without a map |
| `BRINGUP_MISSING_DEPENDENCY` | 13 | base or an enabled optional group lacks a package, executable, module or entry point |
| `BRINGUP_INVALID_ARGUMENT` | 14 | a boolean flag or path argument is malformed |

The standalone preflight returns these distinct exit codes:

```bash
PYTHONPATH=robot/bringup python3 -m workbench_bringup.plan \
  --robot revision_d --world workbench_household_v0.2.sdf --json
```

The ROS launch surfaces the same `BRINGUP_*` code in its fatal error line and
exits non-zero (`ros2 launch` maps any launch exception to exit code 1); it does
not start a partial robot. A controller that fails to load or a failed spawn is
handled inside the included `revision_d.launch.py`, which exits the launch and
names the failed step; the composed launch does not reimplement those checks.

## Component list for the run record

Every successful preflight writes `<record_dir>/bringup-components.json`
(`schema_version: bringup-components-v1`) with:

- the resolved arguments, world path, map path and enabled groups;
- each component's name, kind (`repo_launch`/`package_launch`/`node`), entry
  point, group, health domain and how it is managed;
- `domains`: component names grouped by health domain (`robot`, `task`, ...);
- `limitations` and `motion_enabled: false`.

It describes what would be started and which domain each component feeds. It is
not evidence that a run happened.

## What is NOT delivered / blocked

- **No full-group headless Gazebo run.** This host has no `gz`/`gazebo` binary and
  no `ros_gz_sim`, `ros_gz_bridge`, `controller_manager`, `nav2_bringup` or
  `moveit_*` packages, so the base `revision_d` preflight fails with
  `BRINGUP_MISSING_DEPENDENCY` and no node starts. That is the honest outcome,
  not a partial pass.
- **The mobile-arm MoveIt configuration does not exist**; enabling `with_moveit`
  on `revision_d` reports the missing configuration instead of reusing the
  tabletop one.
- **Perception adapter and runtime gateway are not ROS nodes here**; enabling
  their groups fails preflight naming the missing executable/package until those
  integrations exist (`integrations/embodied_agent_runtime/ros2_ws`).
- **Health aggregation is mapped, not wired.** The component list maps every
  component to its health domain, but this launch does not yet feed
  `/diagnostics` or the dashboard health snapshot; independent supervision of
  every node beyond the included launches' own starter chains is outstanding.
- **`colcon test --packages-select workbench_bringup`** has no package-local test
  cases; the planning and launch tests live in `tests/unit/test_bringup_plan.py`.
