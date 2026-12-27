# Bounded fixed-map Nav2 configuration (#557)

This directory is the checked-in Nav2 configuration for the Revision D mobile
base on the committed household map (`robot/mobile_base/maps/workbench_household_v0.2.yaml`).
It is a **configuration and contract slice**. No Nav2 process, Gazebo model or
robot was run to produce it; the Gazebo cases, TF trace, stop bound and real
hardware are `NOT_EXECUTED`.

## What is here

| File | Purpose |
|---|---|
| `nav2_params.yaml` | AMCL, BT navigator, DWB controller, both costmaps, map server, NavFn planner, smoother, behaviours, velocity smoother, collision monitor, lifecycle manager |
| `navigation_limits.yaml` | Hard speed bounds with provenance and the tighter deployment defaults |
| `waypoints.yaml` | Named waypoint table, map revision, and the only mapping from a NAVIGATE `target_id` to a pose |
| `tools/nav2_config.py` | ROS-free validator, spec derivation and waypoint resolver used by tests and CI |

Run the offline check:

```bash
python3 robot/mobile_base/nav2/tools/nav2_config.py
python3 robot/mobile_base/nav2/tools/nav2_config.py --json
python3 -m pytest tests/unit -k nav
```

A pass means the configuration agrees with `hardware/mechanical/design-spec.json`,
the committed map and the waypoint table. It is **not** navigation evidence.

## What is anchored to a source

- **Footprint** — `enclosure.width` x `enclosure.depth` (540 x 520 mm) from
  `design-spec.json`, applied to both costmaps. `robot_radius` is forbidden:
  a copied radius would hide the real outline.
- **Inflation radius** — inscribed radius `min(width, depth)/2 = 0.26 m`, plus
  `minimum_clearances.moving_to_fixed = 8 mm`, plus one map cell `0.05 m`:
  `0.318 m`. The validator recomputes it from the spec and refuses another value.
- **Linear speed** — `chassis.maximum_navigation_speed_mps = 1.2 m/s`, the same
  value ADR-0007 lists as the safe speed (`ESTIMATE`, no guarded physical test).
- **Angular speed** — ADR-0007 records no angular value, so the hard bound is
  derived from the wheel-speed limit: `1.2 m/s / hypot(track/2, wheelbase/2)`
  with module radius 0.30155 m gives `3.98 rad/s`. The configured default is
  tightened to `1.0 rad/s`.
- **Map and revision** — `map_server` reads the committed map; the validator
  checks its sha256, resolution, revision and that `waypoints.yaml` names the
  same revision.
- **Named waypoints** — resolved against the occupancy grid before any goal is
  sent; unknown, outside-map, occupied, unknown-space and insufficient-clearance
  poses each raise a distinct `NavigationOutcome`.

### Deployment overrides

`nav2_config.apply_override(defaults, overrides, spec)` accepts a partial
override and returns the effective bounds. An override above the configured
default (which is already at or below the hard bound) raises
`LimitOverrideError`; negative, non-finite or unknown fields are refused. A
deployment may therefore only make navigation slower, never faster.

## Waypoints

| Name | x (m) | y (m) | yaw (deg) | Note |
|---|---|---|---|---|
| `workbench_home` | 0.0 | 1.4 | -90 | also anchors AMCL's initial pose |
| `inspection_table` | 0.0 | 2.0 | -90 | |
| `shelf_approach` | 1.6 | 1.0 | 90 | stand facing the shelf |
| `parcel_bay_approach` | -1.4 | -0.4 | -90 | |
| `tray_approach` | -0.35 | -1.3 | 90 | |

Every pose is checked against the **committed occupancy map**: the right cell
must be free and a box of footprint half-extents plus the 8 mm moving clearance
must be free around it.

## Failure outcomes

`NavigationOutcome` in `tools/nav2_config.py` is the shared vocabulary. Offline
refusals are `waypoint_unknown`, `waypoint_outside_map`, `waypoint_occupied`,
`waypoint_unknown_space`, `waypoint_insufficient_clearance` and
`map_revision_mismatch`. Runtime outcomes the closed #152 contract asks to keep
distinct are `missing_transform`, `localisation_stale`, `blocked_route`,
`goal_rejected`, `timeout`, `cancelled` and `stopped`. The runtime cases are a
vocabulary only until a Nav2 run records them; nothing here claims they fired.

## Blockers before this can be run honestly

1. **No range sensor / `/scan` producer.** Revision D declares an IMU, bumper
   and cameras; `amcl` and both costmaps expect `/scan`. Without a scan source,
   `map -> odom` localisation cannot be valid and the collision monitor has no
   observation. Configuring a scan consumer without a producer is not a
   localisation claim.
2. **No steer-drive controller yet.** `/cmd_vel` has no consumer until
   `robot/mobile_base/workbench_mobile_base` (#540) lands and is loaded.
3. **Base axis convention.** `FRAMES.md` declares base_link `x` forward while
   `revision_d.urdf.xacro` places track along `x` (+/-0.23) and wheelbase along
   `y` (+/-0.195); the description tests assert those magnitudes. This config
   uses the actual description extents (x = enclosure width, y = enclosure
   depth) so it matches the modelled base. Reconciling the description's axis
   assignment is an owner decision for `robot/description/revision_d/`; until
   then Nav2's `x` forward and the physical front label disagree.
4. **Map / v0.2 world layout mismatch.** The committed map's obstacle blocks do
   not sit where the `WorkbenchSim-v0.2` world fixtures are: e.g. the map has an
   obstacle block around `(-1.5, 1.6)` while `shelf_frame` in the world is at
   `(1.6, 1.9)`, and the map's central block spans roughly `x -0.8..0.55,
   y -0.8..0.0` while `inspection_table` is at `(0, 0.35)`. Waypoints are
   validated against the committed map; a Gazebo waypoint case must first
   reconcile (or regenerate) the map against the world, or it will drive into
   fixtures the map does not contain.
5. **Launch wiring not added.** `nav2_params.yaml` is consumed by
   `nav2_bringup` (pass this file as the params file, the committed map as the
   map, and remap `cmd_vel` to the steer-drive controller). No launch file was
   added here because the integration wiring and the five Gazebo cases need
   Integration review and a simulator this host does not have.

## Not executed

- Gazebo: waypoint success, blocked-path failure, stale localisation,
  cancellation, restart recovery.
- TF trace for `map -> odom -> base_link`, and the measured stop bound for
  cancel/STOP.
- Recording of the runtime failure outcomes above.
- Real hardware (always `NOT_EXECUTED`).
