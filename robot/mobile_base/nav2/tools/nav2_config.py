#!/usr/bin/env python3
"""Offline configuration contract for bounded fixed-map Nav2 navigation (Issue #557).

This module is ROS-free on purpose. It turns ``hardware/mechanical/design-spec.json``
and the committed map into the bounds ``nav2_params.yaml`` must carry, resolves
the named waypoints ``waypoints.yaml`` declares against the committed occupancy
grid, and checks every anchor the issue asks for. No simulator, Nav2 process or
robot is started here: a passing check is a configuration pass, never navigation
evidence. The Gazebo cases stay NOT_EXECUTED until a run exists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
NAV2_DIR = Path(__file__).resolve().parents[1]
SPEC_PATH = REPO_ROOT / "hardware" / "mechanical" / "design-spec.json"
PARAMS_PATH = NAV2_DIR / "nav2_params.yaml"
WAYPOINTS_PATH = NAV2_DIR / "waypoints.yaml"
LIMITS_PATH = NAV2_DIR / "navigation_limits.yaml"

#: Resolution of the committed household map. The costmaps must match it so a
#: cell count is not silently resampled; the inflation derivation adds one cell.
MAP_RESOLUTION_M = 0.05


class NavigationOutcome(StrEnum):
    """Distinct result codes for the navigation boundary.

    The first block is decided by this offline resolver before a goal is sent.
    The second block names the runtime outcomes the closed #152 contract asks to
    keep distinct: so a timeout cannot be recorded as a blocked route, and stale
    localisation cannot be recorded as a planner rejection. They are vocabulary,
    not evidence that a runtime produced them.
    """

    WAYPOINT_RESOLVED = "waypoint_resolved"
    WAYPOINT_UNKNOWN = "waypoint_unknown"
    WAYPOINT_OUTSIDE_MAP = "waypoint_outside_map"
    WAYPOINT_OCCUPIED = "waypoint_occupied"
    WAYPOINT_UNKNOWN_SPACE = "waypoint_unknown_space"
    WAYPOINT_INSUFFICIENT_CLEARANCE = "waypoint_insufficient_clearance"
    MAP_REVISION_MISMATCH = "map_revision_mismatch"

    MISSING_TRANSFORM = "missing_transform"
    LOCALISATION_STALE = "localisation_stale"
    BLOCKED_ROUTE = "blocked_route"
    GOAL_REJECTED = "goal_rejected"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    STOPPED = "stopped"


class NavigationConfigError(ValueError):
    """A refusal carrying one of :class:`NavigationOutcome`'s distinct codes."""

    def __init__(self, outcome: NavigationOutcome, message: str) -> None:
        super().__init__(f"{outcome.value}: {message}")
        self.outcome = outcome
        self.message = message


class LimitOverrideError(ValueError):
    """A deployment override that tries to loosen a bounded speed."""

    def __init__(self, field: str, requested: float, default: float) -> None:
        super().__init__(
            f"{field} override {requested} would exceed the configured default {default}; "
            "a deployment override may only tighten a bound"
        )
        self.field = field
        self.requested = requested


@dataclass(frozen=True)
class MapData:
    path: Path
    revision: str
    sha256: str
    image: str
    resolution: float
    origin: tuple[float, float, float]
    occupied_thresh: float
    free_thresh: float
    negate: bool
    width: int
    height: int
    pixels: bytes

    def cell(self, x: float, y: float) -> tuple[int, int] | None:
        col = math.floor((x - self.origin[0]) / self.resolution)
        row_from_bottom = math.floor((y - self.origin[1]) / self.resolution)
        if not (0 <= col < self.width and 0 <= row_from_bottom < self.height):
            return None
        # PGM row 0 is the top of the map; OccupancyGrid row 0 is the bottom.
        return col, self.height - 1 - row_from_bottom

    def occupancy(self, col: int, row: int) -> float:
        pixel = self.pixels[row * self.width + col]
        return (255.0 - pixel) / 255.0 if not self.negate else pixel / 255.0

    def classify(self, col: int, row: int) -> str:
        probability = self.occupancy(col, row)
        if probability > self.occupied_thresh:
            return "occupied"
        if probability < self.free_thresh:
            return "free"
        return "unknown"

    def clear(self, x: float, y: float, half_x: float, half_y: float) -> bool:
        """Whether every cell centre inside an axis-aligned box is free."""
        if self.cell(x, y) is None:
            return False
        x0 = math.floor((x - half_x - self.origin[0]) / self.resolution)
        x1 = math.floor((x + half_x - self.origin[0]) / self.resolution)
        y0 = math.floor((y - half_y - self.origin[1]) / self.resolution)
        y1 = math.floor((y + half_y - self.origin[1]) / self.resolution)
        for col in range(x0, x1 + 1):
            for row_from_bottom in range(y0, y1 + 1):
                row = self.height - 1 - row_from_bottom
                if not (0 <= col < self.width and 0 <= row < self.height):
                    return False
                if self.classify(col, row) != "free":
                    return False
        return True


@dataclass(frozen=True)
class ResolvedWaypoint:
    name: str
    x: float
    y: float
    yaw_rad: float
    tolerance_m: float
    map_revision: str
    col: int
    row: int


def load_spec(path: Path = SPEC_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_yaml(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} is not a YAML mapping")
    return payload


def derive_footprint(spec: dict[str, Any]) -> tuple[float, float]:
    """Return half extents in base_link x and y, in metres.

    The external envelope is ``enclosure.width`` (540 mm) by ``enclosure.depth``
    (520 mm). The current Revision D description places that envelope on
    base_link x and y respectively (see the axis note in nav2_params.yaml), so
    extending the same convention here keeps the footprint identical to the
    modelled base instead of silently rotating it 90 degrees.
    """
    return spec["enclosure"]["width"] / 2000.0, spec["enclosure"]["depth"] / 2000.0


def footprint_polygon(spec: dict[str, Any]) -> list[list[float]]:
    half_x, half_y = derive_footprint(spec)
    # Clockwise around the perimeter, starting at +x/+y.
    return [[half_x, half_y], [half_x, -half_y], [-half_x, -half_y], [-half_x, half_y]]


def derive_inflation_radius(spec: dict[str, Any]) -> float:
    """Inscribed radius + the spec's moving-to-fixed clearance + one map cell."""
    half_x, half_y = derive_footprint(spec)
    clearance = spec["minimum_clearances"]["moving_to_fixed"] / 1000.0
    return min(half_x, half_y) + clearance + MAP_RESOLUTION_M


def derive_hard_bounds(spec: dict[str, Any]) -> dict[str, float]:
    """The two speed bounds that cannot be relaxed.

    Linear speed is the 1.2 m/s the mechanical spec records and ADR-0007 names
    as the safe-speed target. ADR-0007 records no angular value, so the angular
    cap is derived from the same linear bound and the module radius
    ``hypot(track/2, wheelbase/2)``: at full wheel speed a rotate-in-place twist
    cannot exceed linear / module_radius.
    """
    linear = float(spec["chassis"]["maximum_navigation_speed_mps"])
    module_radius = math.hypot(spec["chassis"]["track"] / 2000.0, spec["chassis"]["wheelbase"] / 2000.0)
    return {"max_linear_mps": linear, "max_angular_rps": linear / module_radius}


def validate_limits_config(limits: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    hard = derive_hard_bounds(spec)
    declared_hard = limits.get("hard_bounds", {})
    declared_defaults = limits.get("defaults", {})
    provenance = limits.get("provenance", {})
    for field, derived in hard.items():
        value = declared_hard.get(field)
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            errors.append(f"hard_bounds.{field} must be a finite number, got {value!r}")
            continue
        if not math.isclose(float(value), derived, abs_tol=0.01):
            errors.append(f"hard_bounds.{field}={value} disagrees with the derived bound {derived:.4f}")
        default = declared_defaults.get(field)
        if not isinstance(default, (int, float)) or not math.isfinite(float(default)) or float(default) <= 0.0:
            errors.append(f"defaults.{field} must be a positive finite number, got {default!r}")
        elif float(default) > float(value) + 1e-9:
            errors.append(f"defaults.{field}={default} exceeds hard_bounds.{field}={value}")
        if not str(provenance.get(field, "")).strip():
            errors.append(f"provenance.{field} must state where the bound comes from")
    return errors


def apply_override(
    defaults: dict[str, float],
    overrides: dict[str, float] | None,
    spec: dict[str, Any],
) -> dict[str, float]:
    """Apply deployment speed overrides, refusing anything that loosens a bound."""
    effective = dict(defaults)
    hard = derive_hard_bounds(spec)
    for field, requested in (overrides or {}).items():
        if field not in hard:
            raise LimitOverrideError(field, float(requested), float("nan"))
        if not isinstance(requested, (int, float)) or not math.isfinite(float(requested)) or float(requested) < 0.0:
            raise ValueError(f"{field} override must be a non-negative finite number, got {requested!r}")
        if float(requested) > float(defaults[field]) + 1e-9:
            raise LimitOverrideError(field, float(requested), float(defaults[field]))
        effective[field] = float(requested)
    return effective


def load_map(map_yaml: Path) -> MapData:
    metadata = load_yaml(map_yaml)
    image = map_yaml.parent / str(metadata["image"])
    if not image.is_file():
        raise FileNotFoundError(f"map image {image} does not exist")
    raw = image.read_bytes()
    tokens = raw.split(b"\n", 3)
    if len(tokens) != 4 or tokens[0] != b"P5":
        raise ValueError(f"{image} is not a binary P5 PGM")
    width, height = (int(part) for part in tokens[1].split())
    max_value = int(tokens[2])
    pixels = tokens[3]
    if max_value != 255 or len(pixels) != width * height:
        raise ValueError(f"{image} header ({width}x{height}, max {max_value}) does not match its data")
    return MapData(
        path=map_yaml,
        revision=str(metadata["revision"]),
        sha256=str(metadata["sha256"]),
        image=str(metadata["image"]),
        resolution=float(metadata["resolution"]),
        origin=tuple(float(value) for value in metadata["origin"]),  # type: ignore[arg-type]
        occupied_thresh=float(metadata["occupied_thresh"]),
        free_thresh=float(metadata["free_thresh"]),
        negate=bool(metadata.get("negate", 0)),
        width=width,
        height=height,
        pixels=pixels,
    )


def validate_map(map_data: MapData) -> list[str]:
    errors: list[str] = []
    digest = hashlib.sha256(map_data.path.with_name(map_data.image).read_bytes()).hexdigest()
    if digest != map_data.sha256:
        errors.append(f"map sha256 {digest} does not match the committed sha256 {map_data.sha256}")
    if not map_data.revision.strip():
        errors.append("map revision must not be empty")
    if not math.isclose(map_data.resolution, MAP_RESOLUTION_M, abs_tol=1e-9):
        errors.append(f"map resolution {map_data.resolution} is not the expected {MAP_RESOLUTION_M}")
    if not 0.0 < map_data.free_thresh < map_data.occupied_thresh <= 1.0:
        errors.append("free_thresh and occupied_thresh must satisfy 0 < free < occupied <= 1")
    return errors


def resolve_waypoint(
    name: str,
    waypoints: dict[str, Any],
    map_data: MapData,
    spec: dict[str, Any],
) -> ResolvedWaypoint:
    """Resolve a configured waypoint name to a checked map pose or refuse it.

    Refusals are typed so a caller records ``waypoint_unknown`` differently from
    ``waypoint_occupied`` or ``waypoint_insufficient_clearance``; none of them
    sends a goal.
    """
    table = waypoints.get("waypoints", {})
    if name not in table:
        raise NavigationConfigError(NavigationOutcome.WAYPOINT_UNKNOWN, f"waypoint {name!r} is not configured")
    expected_revision = str(waypoints.get("map_revision", ""))
    if expected_revision != map_data.revision:
        raise NavigationConfigError(
            NavigationOutcome.MAP_REVISION_MISMATCH,
            f"waypoints declare map revision {expected_revision!r} but the map is {map_data.revision!r}",
        )
    entry = table[name]
    try:
        x, y = float(entry["x"]), float(entry["y"])
        yaw_deg = float(entry.get("yaw_deg", 0.0))
        tolerance = float(entry.get("tolerance_m", 0.0))
    except (KeyError, TypeError, ValueError) as exc:
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_UNKNOWN, f"waypoint {name!r} has an unreadable pose: {exc}"
        ) from exc
    for field, value in (("x", x), ("y", y), ("yaw_deg", yaw_deg), ("tolerance_m", tolerance)):
        if not math.isfinite(value):
            raise NavigationConfigError(
                NavigationOutcome.WAYPOINT_UNKNOWN, f"waypoint {name!r} field {field} is not finite"
            )
    if tolerance <= 0.0:
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_UNKNOWN, f"waypoint {name!r} tolerance_m must be positive"
        )

    cell = map_data.cell(x, y)
    if cell is None:
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_OUTSIDE_MAP,
            f"waypoint {name!r} at ({x}, {y}) lies outside the map bounds",
        )
    col, row = cell
    kind = map_data.classify(col, row)
    if kind == "occupied":
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_OCCUPIED,
            f"waypoint {name!r} at ({x}, {y}) lands on an occupied cell ({col}, {row})",
        )
    if kind != "free":
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_UNKNOWN_SPACE,
            f"waypoint {name!r} at ({x}, {y}) lands on unknown space, not a free cell",
        )

    half_x, half_y = derive_footprint(spec)
    clearance = spec["minimum_clearances"]["moving_to_fixed"] / 1000.0
    if not map_data.clear(x, y, half_x + clearance, half_y + clearance):
        raise NavigationConfigError(
            NavigationOutcome.WAYPOINT_INSUFFICIENT_CLEARANCE,
            f"waypoint {name!r} at ({x}, {y}) does not leave footprint clearance "
            f"{half_x + clearance:.3f} x {half_y + clearance:.3f} m of free map",
        )
    return ResolvedWaypoint(
        name=name,
        x=x,
        y=y,
        yaw_rad=math.radians(yaw_deg),
        tolerance_m=tolerance,
        map_revision=expected_revision,
        col=col,
        row=row,
    )


def _params(params: dict[str, Any], node: str, nested: str | None = None) -> dict[str, Any]:
    section = params.get(node, {})
    if nested is not None:
        section = section.get(nested, {})
    return section.get("ros__parameters", {})


def _parse_footprint(raw: Any) -> list[list[float]]:
    value = yaml.safe_load(raw) if isinstance(raw, str) else raw
    return [[float(point[0]), float(point[1])] for point in value]


def validate_params(
    params: dict[str, Any],
    spec: dict[str, Any],
    limits: dict[str, Any],
    waypoints: dict[str, Any],
    map_data: MapData,
) -> list[str]:
    """Check every anchored value in nav2_params.yaml; return each violation."""
    errors: list[str] = []
    effective = {key: float(value) for key, value in limits["defaults"].items()}
    footprint = footprint_polygon(spec)
    inflation = derive_inflation_radius(spec)

    # ------------------------------------------------------------- costmaps
    for node, nested in (("local_costmap", "local_costmap"), ("global_costmap", "global_costmap")):
        costmap = _params(params, node, nested)
        actual = _parse_footprint(costmap.get("footprint", []))
        if actual != footprint:
            errors.append(f"{node} footprint {actual} is not the spec-derived {footprint}")
        if "robot_radius" in costmap:
            errors.append(f"{node} sets robot_radius; the spec-derived footprint must be used instead")
        layer = costmap.get("inflation_layer", {})
        if not math.isclose(float(layer.get("inflation_radius", -1)), inflation, abs_tol=1e-6):
            errors.append(f"{node} inflation_radius {layer.get('inflation_radius')} is not the derived {inflation:.3f}")
        if float(layer.get("cost_scaling_factor", 0)) <= 0.0:
            errors.append(f"{node} cost_scaling_factor must be positive")
        if not math.isclose(float(costmap.get("resolution", -1)), map_data.resolution, abs_tol=1e-9):
            errors.append(f"{node} resolution must match the committed map resolution {map_data.resolution}")

    # --------------------------------------------------------------- speeds
    controller = _params(params, "controller_server")
    follow = controller.get("FollowPath", {})
    if not str(follow.get("plugin", "")).endswith("DWBLocalPlanner"):
        errors.append("FollowPath must use dwb_core::DWBLocalPlanner so its bounds are explicit")
    for field, limit_field in (
        ("max_vel_x", "max_linear_mps"),
        ("max_speed_xy", "max_linear_mps"),
        ("max_vel_theta", "max_angular_rps"),
    ):
        value = follow.get(field)
        if not isinstance(value, (int, float)) or not math.isclose(float(value), effective[limit_field], abs_tol=1e-9):
            errors.append(f"FollowPath.{field}={value} is not the configured bound {effective[limit_field]}")
        if isinstance(value, (int, float)) and float(value) > float(limits["hard_bounds"][limit_field]) + 1e-9:
            errors.append(f"FollowPath.{field}={value} exceeds the hard bound {limits['hard_bounds'][limit_field]}")
    if float(follow.get("max_vel_y", 0.0)) != 0.0:
        errors.append("DWB is configured differential (max_vel_y=0); a holonomic controller path is out of scope")
    if float(follow.get("min_vel_x", 0.0)) < 0.0:
        errors.append("FollowPath.min_vel_x must not allow reverse travel beyond the recovery behaviours")
    for field in ("acc_lim_x", "acc_lim_theta"):
        if float(follow.get(field, 0.0)) <= 0.0:
            errors.append(f"FollowPath.{field} must be positive")
    for field in ("decel_lim_x", "decel_lim_theta"):
        if float(follow.get(field, 0.0)) >= 0.0:
            errors.append(f"FollowPath.{field} must be negative")

    smoother = _params(params, "velocity_smoother")
    max_velocity = [float(value) for value in smoother.get("max_velocity", [])]
    if len(max_velocity) != 3 or not math.isclose(max_velocity[0], effective["max_linear_mps"], abs_tol=1e-9):
        errors.append(
            f"velocity_smoother.max_velocity={max_velocity} must bound linear speed at {effective['max_linear_mps']}"
        )
    if len(max_velocity) == 3 and not math.isclose(max_velocity[2], effective["max_angular_rps"], abs_tol=1e-9):
        errors.append(
            f"velocity_smoother.max_velocity theta {max_velocity[2]} must equal {effective['max_angular_rps']}"
        )
    for value in smoother.get("min_velocity", []):
        if abs(float(value)) > effective["max_linear_mps"] + 1e-9:
            errors.append(f"velocity_smoother.min_velocity entry {value} exceeds the linear bound")
    behavior = _params(params, "behavior_server")
    for field in ("max_rotational_vel", "min_rotational_vel"):
        value = float(behavior.get(field, -1.0))
        if value < 0.0 or value > effective["max_angular_rps"] + 1e-9:
            errors.append(f"behavior_server.{field}={value} is outside [0, {effective['max_angular_rps']}]")

    # ----------------------------------------------------------------- frames
    amcl = _params(params, "amcl")
    expected_frames = {
        "amcl.global_frame_id": (amcl.get("global_frame_id"), "map"),
        "amcl.odom_frame_id": (amcl.get("odom_frame_id"), "odom"),
        "amcl.base_frame_id": (amcl.get("base_frame_id"), "base_footprint"),
        "bt_navigator.global_frame": (_params(params, "bt_navigator").get("global_frame"), "map"),
        "bt_navigator.robot_base_frame": (_params(params, "bt_navigator").get("robot_base_frame"), "base_link"),
        "local_costmap.global_frame": (_params(params, "local_costmap", "local_costmap").get("global_frame"), "odom"),
        "local_costmap.robot_base_frame": (
            _params(params, "local_costmap", "local_costmap").get("robot_base_frame"),
            "base_link",
        ),
        "global_costmap.global_frame": (_params(params, "global_costmap", "global_costmap").get("global_frame"), "map"),
        "global_costmap.robot_base_frame": (
            _params(params, "global_costmap", "global_costmap").get("robot_base_frame"),
            "base_link",
        ),
        "collision_monitor.base_frame_id": (
            _params(params, "collision_monitor").get("base_frame_id"),
            "base_footprint",
        ),
        "collision_monitor.odom_frame_id": (_params(params, "collision_monitor").get("odom_frame_id"), "odom"),
    }
    for label, (actual, expected) in expected_frames.items():
        if actual != expected:
            errors.append(f"{label}={actual!r} must be {expected!r} for the map -> odom -> base_link chain")
    if amcl.get("tf_broadcast") is not True:
        errors.append("amcl.tf_broadcast must be true so map -> odom has a publisher")
    if amcl.get("scan_topic") != "/scan":
        errors.append("amcl.scan_topic must be /scan; there is no other range source configured")
    initial = amcl.get("initial_pose", {})
    home = waypoints.get("waypoints", {}).get("workbench_home")
    if not isinstance(home, dict):
        errors.append("waypoints must configure workbench_home to anchor AMCL's initial pose")
    else:
        for field, key in (("x", "x"), ("y", "y"), ("yaw", "yaw_deg")):
            expected_value = float(home[key])
            if key == "yaw_deg":
                expected_value = math.radians(expected_value)
            actual_value = float(initial.get(field, float("nan")))
            if not math.isclose(actual_value, expected_value, abs_tol=1e-6):
                errors.append(
                    f"amcl.initial_pose.{field}={actual_value} does not match workbench_home {expected_value}"
                )

    # --------------------------------------------------------------- map/revision
    map_server = _params(params, "map_server")
    declared_map = map_server.get("yaml_filename")
    if declared_map != waypoints.get("map"):
        errors.append(f"map_server.yaml_filename={declared_map!r} must resolve to the waypoints map")
    if waypoints.get("map_revision") != map_data.revision:
        errors.append(
            f"waypoints.map_revision={waypoints.get('map_revision')!r} "
            f"does not match map revision {map_data.revision!r}"
        )
    if waypoints.get("frame_id") != "map":
        errors.append("waypoints.frame_id must be map")

    # ------------------------------------------------------------ planner/lifecycle
    planner = _params(params, "planner_server")
    grid = planner.get("GridBased", {})
    if not str(grid.get("plugin", "")).endswith("NavfnPlanner"):
        errors.append("planner_server.GridBased must be nav2_navfn_planner::NavfnPlanner")
    if grid.get("allow_unknown") is not False:
        errors.append("planner_server.GridBased.allow_unknown must be false for fixed-map navigation")
    lifecycle = _params(params, "lifecycle_manager")
    nodes = set(lifecycle.get("node_names", []))
    required_nodes = {
        "map_server",
        "amcl",
        "controller_server",
        "smoother_server",
        "planner_server",
        "behavior_server",
        "bt_navigator",
        "velocity_smoother",
        "collision_monitor",
    }
    missing = sorted(required_nodes - nodes)
    if missing:
        errors.append(f"lifecycle_manager.node_names is missing configured nodes: {missing}")
    if any("slam" in name or "cartographer" in name for name in nodes):
        errors.append("fixed-map navigation must not start SLAM")
    return errors


def validate_all(
    *,
    spec_path: Path = SPEC_PATH,
    params_path: Path = PARAMS_PATH,
    waypoints_path: Path = WAYPOINTS_PATH,
    limits_path: Path = LIMITS_PATH,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Run every offline check and return a JSON-serialisable summary."""
    spec = load_spec(spec_path)
    params = load_yaml(params_path)
    waypoints = load_yaml(waypoints_path)
    limits = load_yaml(limits_path)
    map_rel = str(waypoints.get("map", ""))
    map_data = load_map(repo_root / map_rel)

    errors: list[str] = []
    errors.extend(validate_map(map_data))
    errors.extend(validate_limits_config(limits, spec))
    errors.extend(validate_params(params, spec, limits, waypoints, map_data))

    resolved: list[str] = []
    refused: dict[str, str] = {}
    for name in waypoints.get("waypoints", {}):
        try:
            resolved_waypoint = resolve_waypoint(name, waypoints, map_data, spec)
        except NavigationConfigError as exc:
            refused[name] = exc.outcome.value
            errors.append(f"waypoint {name}: {exc}")
        else:
            resolved.append(
                f"{resolved_waypoint.name}=({resolved_waypoint.x:.2f},{resolved_waypoint.y:.2f},"
                f"{math.degrees(resolved_waypoint.yaw_rad):.0f}deg)"
            )

    return {
        "status": "pass" if not errors else "fail",
        "errors": errors,
        "map": {
            "path": map_rel,
            "revision": map_data.revision,
            "size": [map_data.width, map_data.height],
            "resolution": map_data.resolution,
        },
        "derived": {
            "footprint": footprint_polygon(spec),
            "inflation_radius": derive_inflation_radius(spec),
            "hard_bounds": derive_hard_bounds(spec),
            "effective_limits": limits.get("defaults", {}),
        },
        "resolved_waypoints": resolved,
        "refused_waypoints": refused,
        "not_executed": [
            "Gazebo waypoint success, blocked-path failure, stale localisation, cancellation and restart recovery",
            "TF trace and measured stop bound",
            "runtime failure-outcome recording",
            "real hardware",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the full JSON summary")
    args = parser.parse_args(argv)

    summary = validate_all()
    if args.as_json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"Nav2 configuration validation: {summary['status']}")
        print(f"map: {summary['map']['path']} rev={summary['map']['revision']} size={summary['map']['size']}")
        print(f"footprint: {summary['derived']['footprint']}")
        print(f"inflation_radius: {summary['derived']['inflation_radius']:.3f}")
        print(
            "speed bounds: "
            + ", ".join(f"{key}={value:.3f}" for key, value in summary["derived"]["effective_limits"].items())
        )
        print("waypoints: " + ", ".join(summary["resolved_waypoints"]))
        for error in summary["errors"]:
            print(f"FAIL: {error}", file=sys.stderr)
        print("NOT_EXECUTED: " + "; ".join(summary["not_executed"]))
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
