# workbench_mobile_base — four-module steer-drive controller (#540)

One `controller_interface::ChainableControllerInterface` controller that maps a
bounded `geometry_msgs/Twist` to the eight steer-drive interfaces Revision D
declares, publishes wheel odometry and `odom -> base_footprint`, and refuses a
command it cannot satisfy instead of clamping it.

**What has actually run:** the ROS-free kinematics/odometry core and its 29 C++
tests (CMake/CTest and `pytest tests/unit -k steer_drive`), and a full compile +
link of the controller plugin against a local Jazzy `controller_interface`
4.50.0 overlay. **What has not run:** loading the plugin into
`controller_manager`, any Gazebo case, and any real hardware. Those stay
`NOT_EXECUTED`.

## Layout

| Path | What it is |
|---|---|
| `include/workbench_mobile_base/steer_drive_model.hpp`, `src/steer_drive_model.cpp` | ROS-free command conversion, speed/steer refusals, measured-state odometry |
| `include/workbench_mobile_base/steer_drive_controller.hpp`, `src/steer_drive_controller.cpp` | ros2_control chainable shell: `/cmd_vel`, eight interfaces, `/odom`, TF |
| `config/steer_drive.yaml` | Module geometry, limits, frame names and topic names |
| `test/test_steer_drive_model.cpp` | The 29 ROS-free tests (gtest) |
| `workbench_mobile_base.xml` | pluginlib description (`controller_interface::ChainableControllerInterface`) |

Build/test:

```bash
colcon build --packages-select workbench_mobile_base
colcon test --packages-select workbench_mobile_base
python3 -m pytest tests/unit -k steer_drive
```

The package builds the core and its tests even where `controller_interface` is
absent; only the plugin is guarded. That is deliberate, because the refusals are
where the value is and a host without ros2_control should still be able to test
them.

## Controller contract

- **Public surface:** plugin `workbench_mobile_base/SteerDriveController`;
  subscribes `cmd_vel_topic` (default `/cmd_vel`); publishes `odom_topic`
  (default `/odom`) and the `odom_frame -> base_frame` transform (defaults
  `odom -> base_footprint`). Reference interfaces exported for chaining:
  `linear/x`, `linear/y`, `angular/z`.
- **Command interfaces:** `<module>_steering_joint/position` and
  `<module>_drive_joint/velocity` for each module configured in `wheels`.
- **State interfaces:** `<module>_steering_joint/position` and
  `<module>_drive_joint/velocity`; odometry is integrated from these measured
  values only, never from the commanded twist.
- **Shortest rotation:** each module's contact velocity `(vx - omega*y,
  vy + omega*x)` can be produced by pointing the wheel at the velocity and
  rolling forward, or pointing it the other way and rolling backward. Both are
  candidates; the one needing less steering travel from the measured angle wins,
  so a target is never more than 90 degrees from the current steering. With
  `steer_limit = pi` (continuous 360 degree steering) both always fit.
- **Refusals (`CommandStatus`):** `invalid_command` for a non-finite twist or
  unusable steering state; `limit_exceeded` for `hypot(vx, vy)` above
  `max_linear_mps` or `|omega|` above `max_angular_rps`; `steer_limit_exceeded`
  when neither candidate fits `steer_limit`. On refusal the controller writes
  zero drive velocity and holds steering at the measured angle; the previous
  accepted command is never replayed.
- **Odometry (`OdomStatus`):** `ok`; `missing_joint_state` for a missing,
  invalid, non-finite, duplicate or unknown measurement; `stale_joint_state`
  when the sample age exceeds `state_timeout_s` or its timestamp is ahead of the
  clock; `geometry_degenerate`; `invalid_period`. A non-`ok` result leaves the
  pose untouched and publishes zero twist; a zero twist is never integrated in
  place of missing data.
- **No claim:** no localisation, mapping or obstacle avoidance; odometry
  covariance is modelled noise, not a measured error estimate.

## Parameters and provenance

| Parameter | Value in `config/steer_drive.yaml` | Source |
|---|---|---|
| `wheels` | four `drive_module_*` names | URDF joint prefix |
| `wheels.<name>.x` / `.y` | `+/-0.23`, `+/-0.195` m | `chassis.track/2 = 460/2 mm`, `chassis.wheelbase/2 = 390/2 mm` |
| `wheels.<name>.steer_joint` / `.drive_joint` | `<name>_steering_joint`, `<name>_drive_joint` | `revision_d.urdf.xacro` |
| `wheel_radius` | 0.070 m | `chassis.wheel_diameter_mm = 140` |
| `steer_limit` | pi rad | `chassis.steering_range_deg = continuous_360...`; shorter rotation always within pi |
| `max_linear_mps` | 1.2 | `chassis.maximum_navigation_speed_mps`; ADR-0007 safe speed (`ESTIMATE`) |
| `max_angular_rps` | 1.0 | same tight default as `robot/mobile_base/nav2/navigation_limits.yaml`; derived wheel-speed cap is 3.98 rad/s |
| `odom_frame` / `base_frame` | `odom` / `base_footprint` | `FRAMES.md` tree; robot_state_publisher owns `base_footprint -> base_link` |
| `publish_rate` | 50 Hz | odometry/TF publish throttle; controller update rate is the manager's |
| `state_timeout_s` | 0.2 s | maximum age accepted by odometry; ESTIMATE |
| `cmd_vel_timeout_s` | 0.5 s | no fresh command means a zero twist; ESTIMATE |
| `cmd_vel_topic` / `odom_topic` | `/cmd_vel` / `/odom` | public topics |

Geometry and limits have **no defaults**: a missing parameter stays NaN/empty and
`on_init` fails with a logged reason rather than starting with a guessed corner
or speed.

## Not done here / blockers

1. **Gazebo cases are NOT_EXECUTED.** Straight drive, rotate in place, diagonal
   drive and the out-of-limit refusal need a simulator and a controller_manager
   run; this host has neither Gazebo nor ros2_control installed. The core tests
   cover the deterministic behaviour those cases would exercise, but they are
   not a simulation result.
2. **Plugin is compiled, not loaded.** It built and linked against a temporary
   Jazzy 4.50.0 overlay (controller_interface, hardware_interface,
   realtime_tools and dependencies fetched from packages.ros.org); no
   lifecycle transition, subscription, publisher or TF message was observed at
   runtime. Loading it needs a full-stack image and is the first thing a
   Gazebo case should do.
3. **Base axis convention.** `FRAMES.md` declares base_link `x` forward while
   `revision_d.urdf.xacro` places track along `x` (+/-0.23) and wheelbase along
   `y` (+/-0.195). This controller mirrors the **actual description geometry**
   so the kinematics match the modelled module positions; `design-spec.json`'s
   `robot_base` is itself labelled `x = right, y = rear`. Reconciling the
   description's facing convention is an owner decision for
   `robot/description/revision_d/`; until then ROS/Nav2 "forward" and the
   physical front label disagree.
4. **Not wired into the Revision D controller set.** `#540` scopes changes to
   `robot/mobile_base/`; `robot/description/revision_d/revision_d_controllers.yaml`
   and the launch file still list only the existing controller set. Merge the
   `steer_drive_controller` entry from `config/steer_drive.yaml` and load it
   after `joint_state_broadcaster`; `robot/control/` is untouched.
5. **Not in the container colcon package list.** `Makefile`'s
   `COLCON_PACKAGES` and `.github/workflows/colcon-motion.yml` path patterns
   currently build `workbench_motion` and `workbench_mobile_base_hardware`.
   Adding this package there is integration wiring (and outside this issue's
   allowed paths); until it lands, CI does not compile the plugin.
6. **Map/world mismatch is separate.** See `robot/mobile_base/nav2/README.md`.

Real hardware is `NOT_EXECUTED`.
