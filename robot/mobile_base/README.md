# mobile_base

Mobile base integration. The verifier contract generalises to navigation goals,
so adding a mobile base doesn't require changing the verification layer.

Planned for v0.4. The verifier will check "robot reached goal pose within
tolerance, with confirmed localisation confidence."

Subdirectories:
- `maps/`           the committed occupancy map and its revision
- `hardware/`       the SocketCAN `ros2_control` interface (see below)
- `description/`    base URDF / TF (not present yet)
- `control/`        Nav2 integration (not present yet)
- `bringup/`        launch files (not present yet)

## hardware

`hardware/workbench_mobile_base_hardware/` is one
`hardware_interface::SystemInterface` that binds the same joint names the Gazebo
plugin binds, encodes them into frames
`interfaces/json_schema/mcu_protocol.schema.json` defines, and fails closed when
the bus is down, the arbitration id table is unset, or a state frame ages out.

The package has two layers on purpose:

- the **frame codec** (`joint_frame_codec`) is ROS-free, so its tests run with a
  C++ compiler alone. That is where the refusals live: an unset arbitration table,
  an out-of-range command, too many joints for a Classic CAN frame, a stale state.
- the **plugin** (`can_system_interface`) needs `hardware_interface`, which only the
  full-stack image carries, so it is built and tested there.

**Hardware status is `NOT_EXECUTED`.** Nothing in this package proves a frame
reached an MCU, that a joint moved, or that a stop was physically achieved. It
proves a command was valid and was handed to a bus. Every evidence table keeps the
hardware and HIL columns `NOT_EXECUTED` until a bring-up record exists.

The plugin parameter set is `can_interface`, `arbitration_id_table`,
`state_timeout_s` and `command_rate_hz`. A missing `can_interface` or table is a
configure error, never a default: a default destination is how a command reaches a
device nobody meant to address.

## navigation adapter (Issue #575)

`nav2_adapter.py` consumes the `navigate` semantic action and maps it onto one
bounded Nav2 `NavigateToPose` goal. It is deterministic, ROS-free at import, and
exercised in `tests/unit/test_parcel_retrieval_adapters.py`:

- `config/waypoints.json` names the goals for the committed v0.2 map
  (`workbench_home`, `parcel_shelf`, `washer_front`, `dish_rack_front`), each with
  a pose, tolerance and speed limit no higher than the 1.2 m/s design limit;
- the map identity is checked on load — PGM SHA-256, map yaml revision/digest,
  PGM dimensions — and every configured waypoint must sit on free cells with the
  configured clearance, so a stale waypoint table is refused rather than used;
- an unknown target, a target outside the map or a `navigate` action carrying its
  own coordinates/velocity is refused with a failed `ActionResult`
  (`dispatch_state=not_sent`) and an evidence reference; the client is never
  called;
- a known target produces the goal `{target_id, frame_id: map, map_revision,
  pose, tolerance_m, speed_limit_mps}` and dispatches through an injected
  `send_goal` port. A timeout or transport error becomes a typed result, never a
  raised exception and never a completion.

`RosNavigateToPoseClient` is the optional real transport. It raises
`NavigationAdapterUnavailable` when `rclpy`/`nav2_msgs` are not installed, which
is the case on this host. **No real Nav2 goal has been sent.** Nav2 lifecycle
configuration and map loading belong to Issue #557; this adapter only resolves
configured waypoints.

## grasp adapter (Issue #575)

`grasp_adapter.py` gives the `grasp` action the same bounded shape as the motion
module: an immutable `GraspPreflightVerdict` must accept the plan before the
dispatcher is called. A rejected preflight (or a preflight fault) returns a
failed `ActionResult` with the preflight's evidence reference and
`dispatch_state=not_sent`; the dispatcher is never reached. A dispatch timeout or
failure becomes a typed result. No MoveIt dispatcher is wired here: there is no
mobile-arm MoveIt configuration and no MoveIt/ROS 2 installation on this host, so
the MoveIt transport remains `NOT_EXECUTED`.

## What is still missing for the parcel-retrieval slice

The simulation vertical slice is not closed end to end. It is blocked on:

- head and gripper controllers (#548) and the steer-drive controller (#540);
  `revision_d_ros2_control.xacro` does not declare `neck_pan_joint`,
  `neck_tilt_joint` or a tool/gripper joint, so adding controller entries to
  `revision_d_controllers.yaml` alone would reference non-existent interfaces;
- Nav2 configuration for the fixed map (#557) and a mobile-base
  `home_v1` world (the committed world is `WorkbenchSim-v0.2`);
- a MoveIt mobile-arm configuration and a Gazebo/Nav2/MoveIt runtime, none of
  which exists on this host.

Nothing in this directory claims Gazebo, Nav2, MoveIt or physical evidence.
