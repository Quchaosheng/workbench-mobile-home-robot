"""Bounded Nav2 goal adapter for the ``navigate`` semantic action (Issue #575).

The semantic action contract already accepts ``navigate`` with a required
``target_id`` and an empty ``parameters`` object, and forbids coordinates or
velocities in the action (Issue #162). No adapter consumed it, so a scenario
could name a navigation goal and nothing downstream could act on it.

This module is that adapter, kept to the deterministic, software-only half:

* a **waypoint table** loaded from ``robot/mobile_base/config/waypoints.json``
  ties named targets to poses on the committed ``v0.2`` occupancy map;
* the map identity is verified (SHA-256 of the PGM and the metadata revision) and
  a waypoint must lie inside the map with the configured clearance, so an unknown
  target or a pose on an occupied cell is refused before anything is sent;
* a ``navigate`` action becomes one ``NavigateToPose`` goal through an injected
  client port, never a raw pose or velocity; an unknown target produces a failed
  ``ActionResult`` with ``dispatch_state=not_sent`` and an evidence reference;
* no environment or evidence class is raised by this module: a scripted or
  in-memory client is ``SCRIPTED_FIXTURE``, and a real Nav2 transport only claims
  what the run's provenance gate derives from the runner that executed it.

The repository has no Nav2 configuration or map lifecycle yet (Issue #557 owns
that), and this host has no Nav2 packages installed. ``RosNavigateToPoseClient``
is therefore a lazy optional transport: constructing it raises
``NavigationAdapterUnavailable`` when ``rclpy``/``nav2_msgs`` are absent, and the
end-to-end Gazebo/Nav2 run stays ``NOT_EXECUTED``. The bounding rules above are
exercised without ROS in ``tests/unit/test_parcel_retrieval_adapters.py``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from workbench_contracts import ActionResult, SemanticAction

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT / "robot" / "mobile_base" / "config" / "waypoints.json"
CONFIG_SCHEMA_VERSION = "mobile-base-waypoints-v1"
WAYPOINT_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:[-_.][a-z0-9]+)*$")
#: PGM value below which a cell is treated as occupied. The committed map only
#: uses 0 (occupied) and 254 (free); the midpoint is the same classification the
#: map yaml's occupied_thresh/free_thresh would produce for those two values.
OCCUPIED_BELOW = 128


class NavigationAdapterError(ValueError):
    """The waypoint table, map identity or adapter input is not usable."""


class NavigationAdapterUnavailable(RuntimeError):
    """The real Nav2 transport cannot be constructed in this environment."""


@dataclass(frozen=True)
class Waypoint:
    """One named goal the adapter is allowed to resolve."""

    target_id: str
    x: float
    y: float
    yaw_rad: float
    tolerance_m: float
    speed_limit_mps: float


@dataclass(frozen=True)
class OccupancyMap:
    """The committed occupancy map, identity-checked on load."""

    revision: str
    image_path: Path
    resolution_m: float
    origin_x: float
    origin_y: float
    width: int
    height: int
    sha256: str
    cells: bytes

    @classmethod
    def load(cls, map_config: Mapping[str, Any], *, repo_root: Path = ROOT) -> OccupancyMap:
        if not isinstance(map_config, Mapping):
            raise NavigationAdapterError("map configuration must be an object")
        revision = map_config.get("revision")
        if not isinstance(revision, str) or not revision.strip():
            raise NavigationAdapterError("map revision must be a non-empty string")
        image = map_config.get("image")
        if not isinstance(image, str) or not image.strip():
            raise NavigationAdapterError("map image must be a repository-relative path")
        resolution_m = _finite_number(map_config.get("resolution_m"), "map.resolution_m")
        if resolution_m <= 0:
            raise NavigationAdapterError("map.resolution_m must be positive")
        origin = map_config.get("origin")
        if not isinstance(origin, list) or len(origin) != 2:
            raise NavigationAdapterError("map.origin must be [x, y]")
        origin_x = _finite_number(origin[0], "map.origin[0]")
        origin_y = _finite_number(origin[1], "map.origin[1]")
        size = map_config.get("size")
        if not isinstance(size, list) or len(size) != 2:
            raise NavigationAdapterError("map.size must be [width, height]")
        width, height = size
        if (
            not isinstance(width, int)
            or isinstance(width, bool)
            or not isinstance(height, int)
            or isinstance(height, bool)
        ):
            raise NavigationAdapterError("map.size values must be integers")
        if width <= 0 or height <= 0:
            raise NavigationAdapterError("map.size values must be positive")
        expected_sha = map_config.get("sha256")
        if not isinstance(expected_sha, str) or re.fullmatch(r"[0-9a-f]{64}", expected_sha) is None:
            raise NavigationAdapterError("map.sha256 must be a 64-character lowercase hex digest")

        image_path = (repo_root / image).resolve()
        try:
            raw = image_path.read_bytes()
        except OSError as exc:
            raise NavigationAdapterError(f"cannot read map image {image}: {exc}") from exc
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise NavigationAdapterError(
                f"map image {image} digest {actual_sha} does not match the configured {expected_sha}; "
                "the waypoint table names a different map revision"
            )
        width_from_file, height_from_file, cells = _parse_pgm(raw)
        if (width_from_file, height_from_file) != (width, height):
            raise NavigationAdapterError(
                f"map.size [{width}, {height}] disagrees with the PGM dimensions "
                f"[{width_from_file}, {height_from_file}]"
            )

        metadata = map_config.get("metadata")
        if metadata is not None:
            _check_map_metadata(repo_root, metadata, revision=revision, expected_sha=expected_sha)
        return cls(
            revision=revision,
            image_path=image_path,
            resolution_m=resolution_m,
            origin_x=origin_x,
            origin_y=origin_y,
            width=width,
            height=height,
            sha256=actual_sha,
            cells=cells,
        )

    def cell_index(self, x: float, y: float) -> tuple[int, int] | None:
        """Return ``(row, column)`` for a world position, or None when outside the map."""

        col = math.floor((x - self.origin_x) / self.resolution_m)
        row = self.height - 1 - math.floor((y - self.origin_y) / self.resolution_m)
        if not (0 <= col < self.width and 0 <= row < self.height):
            return None
        return row, col

    def is_clear(self, x: float, y: float, *, clearance_m: float = 0.0) -> bool:
        """True when the position and the clearance disc around it are free cells."""

        cell = self.cell_index(x, y)
        if cell is None:
            return False
        row, col = cell
        radius_cells = math.ceil(clearance_m / self.resolution_m)
        for candidate_row in range(max(0, row - radius_cells), min(self.height, row + radius_cells + 1)):
            for candidate_col in range(max(0, col - radius_cells), min(self.width, col + radius_cells + 1)):
                dy = (candidate_row - row) * self.resolution_m
                dx = (candidate_col - col) * self.resolution_m
                if math.hypot(dx, dy) > clearance_m + self.resolution_m / 2.0:
                    continue
                if self.cells[candidate_row * self.width + candidate_col] < OCCUPIED_BELOW:
                    return False
        return True


@dataclass(frozen=True)
class WaypointTable:
    """Named navigation goals bound to one verified map."""

    map: OccupancyMap
    waypoints: Mapping[str, Waypoint]
    max_speed_mps: float
    clearance_m: float
    source: str

    @classmethod
    def load(cls, path: Path | None = None, *, repo_root: Path = ROOT) -> WaypointTable:
        config_path = (path or DEFAULT_CONFIG_PATH).resolve()
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NavigationAdapterError(f"cannot read waypoint table {config_path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise NavigationAdapterError("waypoint table must be a JSON object")
        if payload.get("schema_version") != CONFIG_SCHEMA_VERSION:
            raise NavigationAdapterError(
                f"waypoint table schema_version must be {CONFIG_SCHEMA_VERSION!r}, "
                f"got {payload.get('schema_version')!r}"
            )
        limits = payload.get("limits")
        if not isinstance(limits, Mapping):
            raise NavigationAdapterError("waypoint table must declare limits")
        max_speed = _finite_number(limits.get("max_speed_mps"), "limits.max_speed_mps")
        if max_speed <= 0:
            raise NavigationAdapterError("limits.max_speed_mps must be positive")
        clearance = _finite_number(limits.get("min_waypoint_clearance_m"), "limits.min_waypoint_clearance_m")
        if clearance < 0:
            raise NavigationAdapterError("limits.min_waypoint_clearance_m must be non-negative")
        occupancy = OccupancyMap.load(payload.get("map"), repo_root=repo_root)

        entries = payload.get("waypoints")
        if not isinstance(entries, list) or not entries:
            raise NavigationAdapterError("waypoint table must contain at least one waypoint")
        waypoints: dict[str, Waypoint] = {}
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise NavigationAdapterError(f"waypoints[{index}] must be an object")
            target_id = entry.get("target_id")
            if not isinstance(target_id, str) or WAYPOINT_ID_PATTERN.fullmatch(target_id) is None:
                raise NavigationAdapterError(f"waypoints[{index}].target_id is not a stable identity: {target_id!r}")
            if target_id in waypoints:
                raise NavigationAdapterError(f"waypoint {target_id!r} is declared more than once")
            x = _finite_number(entry.get("x"), f"{target_id}.x")
            y = _finite_number(entry.get("y"), f"{target_id}.y")
            yaw = _finite_number(entry.get("yaw_rad"), f"{target_id}.yaw_rad")
            tolerance = _finite_number(entry.get("tolerance_m"), f"{target_id}.tolerance_m")
            if tolerance <= 0:
                raise NavigationAdapterError(f"{target_id}.tolerance_m must be positive")
            speed = _finite_number(entry.get("speed_limit_mps"), f"{target_id}.speed_limit_mps")
            if speed <= 0:
                raise NavigationAdapterError(f"{target_id}.speed_limit_mps must be positive")
            if speed > max_speed:
                raise NavigationAdapterError(
                    f"{target_id}.speed_limit_mps {speed} exceeds the configured maximum {max_speed}"
                )
            if not occupancy.is_clear(x, y, clearance_m=clearance):
                raise NavigationAdapterError(
                    f"waypoint {target_id!r} at ({x}, {y}) is not clear on map {occupancy.revision} "
                    f"with clearance {clearance} m"
                )
            waypoints[target_id] = Waypoint(
                target_id=target_id,
                x=x,
                y=y,
                yaw_rad=yaw,
                tolerance_m=tolerance,
                speed_limit_mps=speed,
            )
        return cls(
            map=occupancy,
            waypoints=waypoints,
            max_speed_mps=max_speed,
            clearance_m=clearance,
            source=str(config_path),
        )

    def resolve(self, target_id: object) -> Waypoint | None:
        if not isinstance(target_id, str):
            return None
        return self.waypoints.get(target_id)


class NavigateToPoseClient(Protocol):
    """The transport port one ``NavigateToPose`` goal is sent through."""

    def send_goal(self, goal: Mapping[str, Any]) -> str:
        """Send one goal and return an evidence reference; raise on failure."""


def build_navigate_to_pose_goal(waypoint: Waypoint, *, map_revision: str) -> dict[str, Any]:
    """The goal payload a Nav2 ``NavigateToPose`` action carries.

    The pose is resolved from configuration, never from the ``SemanticAction``;
    the action's empty ``parameters`` stays empty. The yaw becomes a unit
    quaternion because the contract's pose representation is quaternion-based.
    """

    half = waypoint.yaw_rad / 2.0
    return {
        "target_id": waypoint.target_id,
        "frame_id": "map",
        "map_revision": map_revision,
        "pose": {
            "position": {"x": waypoint.x, "y": waypoint.y, "z": 0.0},
            "orientation": {"x": 0.0, "y": 0.0, "z": math.sin(half), "w": math.cos(half)},
        },
        "tolerance_m": waypoint.tolerance_m,
        "speed_limit_mps": waypoint.speed_limit_mps,
    }


def _finite_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NavigationAdapterError(f"{label} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise NavigationAdapterError(f"{label} must be a finite number, got {value!r}")
    return number


def _parse_pgm(raw: bytes) -> tuple[int, int, bytes]:
    """Parse a binary P5 PGM strictly; a malformed map is refused, not guessed."""

    index = 0
    tokens: list[bytes] = []
    length = len(raw)
    while len(tokens) < 4:
        while index < length and raw[index : index + 1].isspace():
            index += 1
        if index >= length:
            raise NavigationAdapterError("map PGM header is truncated")
        if raw[index : index + 1] == b"#":
            while index < length and raw[index : index + 1] not in (b"\n", b"\r"):
                index += 1
            continue
        start = index
        while index < length and not raw[index : index + 1].isspace():
            index += 1
        tokens.append(raw[start:index])
    index += 1
    if tokens[0] != b"P5":
        raise NavigationAdapterError(f"map must be a binary P5 PGM, got {tokens[0]!r}")
    try:
        width, height, max_value = int(tokens[1]), int(tokens[2]), int(tokens[3])
    except ValueError as exc:
        raise NavigationAdapterError("map PGM header numbers are not integers") from exc
    if width <= 0 or height <= 0 or max_value != 255:
        raise NavigationAdapterError("map PGM must be 8-bit with positive dimensions")
    cells = raw[index:]
    if len(cells) != width * height:
        raise NavigationAdapterError(
            f"map PGM payload is {len(cells)} bytes, expected {width * height} for {width}x{height}"
        )
    return width, height, cells


def _check_map_metadata(repo_root: Path, metadata: object, *, revision: str, expected_sha: str) -> None:
    if not isinstance(metadata, str) or not metadata.strip():
        raise NavigationAdapterError("map.metadata must be a repository-relative path")
    path = (repo_root / metadata).resolve()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise NavigationAdapterError(f"cannot read map metadata {metadata}: {exc}") from exc
    found_revision = re.search(r"^revision:\s*(\S+)\s*$", text, flags=re.MULTILINE)
    found_sha = re.search(r"^sha256:\s*([0-9a-f]{64})\s*$", text, flags=re.MULTILINE)
    if found_revision is None or found_revision.group(1) != revision:
        raise NavigationAdapterError(
            f"map metadata {metadata} does not declare revision {revision!r}; the waypoint table and map drifted apart"
        )
    if found_sha is None or found_sha.group(1) != expected_sha:
        raise NavigationAdapterError(
            f"map metadata {metadata} sha256 does not match the configured digest; "
            "the waypoint table and map drifted apart"
        )


def _timestamp(clock: Callable[[], str] | None) -> str:
    if clock is not None:
        moment = clock()
        if not isinstance(moment, str) or not moment.strip():
            raise NavigationAdapterError("clock must return a non-empty RFC3339 timestamp")
        return moment
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class Nav2GoalAdapter:
    """Map a ``navigate`` action onto one bounded ``NavigateToPose`` goal.

    Unknown targets, targets outside the map and occupied targets are refused
    with ``dispatch_state=not_sent`` and a failed ``ActionResult``; the client
    is never called. A client timeout or exception also returns a typed
    ``ActionResult`` rather than raising through the execution controller.
    """

    def __init__(
        self,
        *,
        waypoints: WaypointTable,
        client: NavigateToPoseClient,
        run_id: str,
        clock: Callable[[], str] | None = None,
        clearance_m: float | None = None,
    ) -> None:
        if not isinstance(waypoints, WaypointTable):
            raise NavigationAdapterError("waypoints must be a loaded WaypointTable")
        if not hasattr(client, "send_goal"):
            raise NavigationAdapterError("client must implement send_goal")
        if not isinstance(run_id, str) or not run_id.strip():
            raise NavigationAdapterError("run_id must be a non-empty string")
        if clock is not None and not callable(clock):
            raise NavigationAdapterError("clock must be callable")
        resolved_clearance = (
            waypoints.clearance_m if clearance_m is None else _finite_number(clearance_m, "clearance_m")
        )
        if resolved_clearance < 0:
            raise NavigationAdapterError("clearance_m must be non-negative")
        self.waypoints = waypoints
        self.client = client
        self.run_id = run_id
        self._clock = clock
        self.clearance_m = resolved_clearance
        self.sent_goals: list[dict[str, Any]] = []
        self.refusals: list[str] = []

    def dispatch(self, action: SemanticAction) -> ActionResult:
        from workbench_contracts import (
            ActionOutcome,
            ActionType,
            DeviceState,
            DispatchState,
            SemanticAction,
        )

        at = _timestamp(self._clock)
        action_id = getattr(action, "action_id", "<unknown-action>")
        if not isinstance(action_id, str) or not action_id:
            action_id = "<unknown-action>"
        if not isinstance(action, SemanticAction) or action.action_type is not ActionType.NAVIGATE:
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason="not_a_navigate_action: Nav2GoalAdapter only dispatches navigate actions",
                evidence_refs=[f"nav2-adapter://{self.run_id}/{action_id}/invalid-action"],
            )
        target_id = action.target_id
        if not isinstance(target_id, str) or not target_id.strip() or action.parameters:
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason="invalid_navigate_action: a navigate action requires a target_id and no parameters",
                evidence_refs=[f"nav2-adapter://{self.run_id}/{action_id}/invalid-action"],
            )

        waypoint = self.waypoints.resolve(target_id)
        if waypoint is None:
            self.refusals.append(action_id)
            known = ", ".join(sorted(self.waypoints.waypoints)) or "(none)"
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason=(
                    f"unknown_navigation_target: {target_id!r} is not a configured waypoint for map "
                    f"{self.waypoints.map.revision} (known: {known})"
                ),
                evidence_refs=[f"map://{self.waypoints.map.revision}/waypoints"],
            )
        if not self.waypoints.map.is_clear(waypoint.x, waypoint.y, clearance_m=self.clearance_m):
            self.refusals.append(action_id)
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                error_reason=(
                    f"waypoint_not_clear_in_map: {target_id!r} at ({waypoint.x}, {waypoint.y}) is outside the free "
                    f"space of map {self.waypoints.map.revision} with clearance {self.clearance_m} m"
                ),
                evidence_refs=[f"map://{self.waypoints.map.revision}#{target_id}"],
            )

        goal = build_navigate_to_pose_goal(waypoint, map_revision=self.waypoints.map.revision)
        request_ref = f"nav2-goal://{self.run_id}/{action_id}/{target_id}"
        self.sent_goals.append(goal)
        try:
            ack_ref = self.client.send_goal(goal)
        except TimeoutError as exc:
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.TIMEOUT,
                dispatch_state=DispatchState.SENT,
                device_state=DeviceState.UNCONFIRMED,
                error_reason=f"navigation_goal_timeout: {exc or 'NavigateToPose goal timed out'}",
                evidence_refs=[request_ref],
            )
        except Exception as exc:  # noqa: BLE001 - a transport failure becomes a typed failed result
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.SEND_FAILED,
                device_state=DeviceState.REJECTED,
                error_reason=f"navigation_dispatch_failed: {type(exc).__name__}: {exc}",
                evidence_refs=[request_ref],
            )
        if not isinstance(ack_ref, str) or not ack_ref.strip():
            return self._result(
                action_id=action_id,
                at=at,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.SENT,
                device_state=DeviceState.UNCONFIRMED,
                error_reason="navigation_dispatch_failed: client returned no completion reference",
                evidence_refs=[request_ref],
            )
        return self._result(
            action_id=action_id,
            at=at,
            outcome=ActionOutcome.COMPLETED,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.CONFIRMED,
            error_reason=None,
            evidence_refs=[request_ref, ack_ref.strip()],
        )

    def _result(
        self,
        *,
        action_id: str,
        at: str,
        outcome: object,
        dispatch_state: object,
        device_state: object,
        error_reason: str | None,
        evidence_refs: list[str],
    ) -> ActionResult:
        from workbench_contracts import ActionResult

        return ActionResult(
            result_id=f"result-{self.run_id}-{action_id}-navigation",
            action_id=action_id,
            run_id=self.run_id,
            outcome=outcome,
            dispatch_state=dispatch_state,
            device_state=device_state,
            error_code=None if error_reason is None else 1,
            error_reason=error_reason,
            started_at=at,
            ended_at=at,
            evidence_refs=evidence_refs,
        )


class RosNavigateToPoseClient:
    """Optional real Nav2 transport: one ``NavigateToPose`` action client.

    Constructing it imports ``rclpy`` and ``nav2_msgs`` lazily and raises
    ``NavigationAdapterUnavailable`` when they are not installed, so importing
    this module never requires ROS and a missing Nav2 is a named refusal rather
    than an import crash. This transport is **not exercised** in this checkout
    (no Nav2 package is installed here); the goal-construction and refusal
    behaviour it consumes are covered by the ROS-free tests.
    """

    def __init__(self, *, node: Any, action_name: str = "navigate_to_pose", timeout_s: float = 60.0) -> None:
        try:
            from nav2_msgs.action import NavigateToPose
            from rclpy.action import ActionClient
        except ImportError as exc:  # pragma: no cover - depends on the host ROS install
            raise NavigationAdapterUnavailable(
                "Nav2 packages (rclpy/nav2_msgs) are not installed in this environment; "
                "the NavigateToPose transport stays NOT_EXECUTED until they are"
            ) from exc
        if not isinstance(action_name, str) or not action_name.strip():
            raise NavigationAdapterError("action_name must be a non-empty string")
        timeout = _finite_number(timeout_s, "timeout_s")
        if timeout <= 0:
            raise NavigationAdapterError("timeout_s must be positive")
        self._node = node
        self._action_name = action_name
        self._timeout_s = timeout
        self._client = ActionClient(node, NavigateToPose, action_name)
        self._goal_uuid = uuid.uuid4().hex

    def send_goal(self, goal: Mapping[str, Any]) -> str:  # pragma: no cover - requires a ROS/Nav2 runtime
        import rclpy
        from action_msgs.msg import GoalStatus
        from nav2_msgs.action import NavigateToPose

        pose = goal.get("pose")
        if not isinstance(pose, Mapping):
            raise NavigationAdapterError("goal must carry a pose object")
        position = pose.get("position")
        orientation = pose.get("orientation")
        if not isinstance(position, Mapping) or not isinstance(orientation, Mapping):
            raise NavigationAdapterError("goal pose must carry position and orientation")
        request = NavigateToPose.Goal()
        request.pose.header.frame_id = str(goal.get("frame_id", "map"))
        request.pose.header.stamp = self._node.get_clock().now().to_msg()
        request.pose.pose.position.x = float(position["x"])
        request.pose.pose.position.y = float(position["y"])
        request.pose.pose.position.z = float(position.get("z", 0.0))
        request.pose.pose.orientation.x = float(orientation["x"])
        request.pose.pose.orientation.y = float(orientation["y"])
        request.pose.pose.orientation.z = float(orientation["z"])
        request.pose.pose.orientation.w = float(orientation["w"])
        if not self._client.wait_for_server(timeout_sec=self._timeout_s):
            raise TimeoutError(f"Nav2 action server {self._action_name!r} was not available")
        send_future = self._client.send_goal_async(request)
        rclpy.spin_until_future_complete(self._node, send_future, timeout_sec=self._timeout_s)
        if not send_future.done():
            raise TimeoutError("NavigateToPose goal was not accepted within the timeout")
        goal_handle = send_future.result()
        if goal_handle is None or not goal_handle.accepted:
            raise RuntimeError("Nav2 rejected the NavigateToPose goal")
        result_future = goal_handle.get_result_async()
        rclpy.spin_until_future_complete(self._node, result_future, timeout_sec=self._timeout_s)
        if not result_future.done():
            raise TimeoutError("NavigateToPose goal did not finish within the timeout")
        result = result_future.result()
        if result is None or result.status != GoalStatus.STATUS_SUCCEEDED:
            status = None if result is None else result.status
            raise RuntimeError(f"Nav2 NavigateToPose goal ended with status {status}")
        return f"nav2-result://{self._action_name}/{self._goal_uuid}"


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "Nav2GoalAdapter",
    "NavigateToPoseClient",
    "NavigationAdapterError",
    "NavigationAdapterUnavailable",
    "OccupancyMap",
    "RosNavigateToPoseClient",
    "Waypoint",
    "WaypointTable",
    "build_navigate_to_pose_goal",
]
