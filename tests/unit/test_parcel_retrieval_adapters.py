"""Issue #575: bounded parcel-retrieval adapters that do not require Gazebo/Nav2/MoveIt.

The vertical slice closes the *software* half of parcel retrieval: a ``navigate``
action resolves to one bounded ``NavigateToPose`` goal only for a known waypoint
on the committed map, and a ``grasp`` action reaches a dispatcher only after an
immutable preflight accepts it. Refusals produce typed failed ``ActionResult``s
with evidence references, never a dispatch and never a confirmation.

No Nav2, MoveIt or Gazebo package is installed on this host, so no real transport
is claimed here. These tests exercise the shipped ``ExecutionController`` through
the adapter ports with in-memory transports and assert the bounding rules. The
end-to-end Gazebo parcel scenario in a home world remains blocked (see the issue
report): there is no ``home_v1`` world, no mobile-arm MoveIt configuration, no
steer-drive controller (#540) and no head/gripper controllers (#548).
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "libs/contracts"),
    str(ROOT / "services/agent_runtime"),
    str(ROOT / "robot/mobile_base"),
]

from grasp_adapter import (
    GraspAdapterError,
    GraspPreflightVerdict,
    MoveItGraspAdapter,
)
from nav2_adapter import (
    DEFAULT_CONFIG_PATH,
    Nav2GoalAdapter,
    NavigationAdapterError,
    NavigationAdapterUnavailable,
    RosNavigateToPoseClient,
    WaypointTable,
    build_navigate_to_pose_goal,
)
from workbench_agent_runtime.execution_controller import ExecutionController
from workbench_agent_runtime.policy_validator import PolicyValidator
from workbench_contracts import (
    ActionOutcome,
    ActionResult,
    ActionType,
    DeviceState,
    DispatchState,
    SemanticAction,
    TaskGraph,
    TaskStep,
)

RUN_ID = "run-parcel-575"
AT = "2026-09-18T12:00:01Z"
POLICY_CONFIG = {"policy_version": "parcel-retrieval-v1", "high_impact_actions": frozenset()}
MAP_YAML = ROOT / "robot" / "mobile_base" / "maps" / "workbench_household_v0.2.yaml"
DESIGN_SPEC = ROOT / "hardware" / "mechanical" / "design-spec.json"


def navigate(target_id: str = "parcel_shelf", *, action_id: str = "act-nav-1") -> SemanticAction:
    return SemanticAction(action_id=action_id, action_type=ActionType.NAVIGATE, target_id=target_id, parameters={})


def grasp(target_id: str = "red_block", *, action_id: str = "act-grasp-1") -> SemanticAction:
    return SemanticAction(action_id=action_id, action_type=ActionType.GRASP, target_id=target_id, parameters={})


def graph(*steps: TaskStep) -> TaskGraph:
    return TaskGraph(
        task_id="task-parcel-retrieval",
        goal="retrieve the manifest-matched parcel",
        steps=list(steps),
        planner="template",
        model_route="template",
    )


def controller(adapter: object) -> ExecutionController:
    return ExecutionController(
        policy_validator=PolicyValidator(policy_config=POLICY_CONFIG),
        adapter=adapter,
    )


def mutated_config(tmp_path: Path, **changes: object) -> Path:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload.update(changes)
    path = tmp_path / "waypoints.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class RecordingNavClient:
    """In-memory transport that records every goal it was asked to send."""

    def __init__(self, *, ack: str = "nav2-result://test/ack-1", error: Exception | None = None) -> None:
        self.ack = ack
        self.error = error
        self.goals: list[dict[str, object]] = []

    def send_goal(self, goal: object) -> str:
        recorded = dict(goal)  # type: ignore[arg-type]
        self.goals.append(recorded)
        if self.error is not None:
            raise self.error
        return self.ack


# --- the committed waypoint table and map identity ---------------------------


def test_waypoint_table_is_bound_to_the_committed_map_and_speed_limits() -> None:
    table = WaypointTable.load(ROOT / "robot/mobile_base/config/waypoints.json")
    map_yaml = yaml.safe_load(MAP_YAML.read_text(encoding="utf-8"))
    design = json.loads(DESIGN_SPEC.read_text(encoding="utf-8"))

    assert table.map.revision == map_yaml["revision"]
    assert table.map.sha256 == map_yaml["sha256"]
    assert table.max_speed_mps == design["chassis"]["maximum_navigation_speed_mps"] == 1.2
    assert {"workbench_home", "parcel_shelf", "washer_front", "dish_rack_front"} <= set(table.waypoints)
    for waypoint in table.waypoints.values():
        assert 0 < waypoint.speed_limit_mps <= table.max_speed_mps
        assert table.map.is_clear(waypoint.x, waypoint.y, clearance_m=table.clearance_m), waypoint.target_id


def test_a_waypoint_on_an_occupied_cell_is_refused_at_load(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["waypoints"][0]["x"] = 0.0
    payload["waypoints"][0]["y"] = 0.0
    path = tmp_path / "waypoints.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(NavigationAdapterError, match="not clear on map"):
        WaypointTable.load(path, repo_root=ROOT)


def test_a_waypoint_speed_above_the_configured_maximum_is_refused(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["waypoints"][0]["speed_limit_mps"] = 2.5
    path = tmp_path / "waypoints.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(NavigationAdapterError, match="exceeds the configured maximum"):
        WaypointTable.load(path, repo_root=ROOT)


def test_a_tampered_map_digest_or_size_is_refused(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["map"]["sha256"] = "0" * 64
    digest_path = tmp_path / "digest.json"
    digest_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(NavigationAdapterError, match="digest"):
        WaypointTable.load(digest_path, repo_root=ROOT)

    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["map"]["size"] = [119, 100]
    size_path = tmp_path / "size.json"
    size_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(NavigationAdapterError, match="PGM dimensions"):
        WaypointTable.load(size_path, repo_root=ROOT)


def test_a_map_metadata_drift_is_refused(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["map"]["revision"] = "workbench-household-v9-map-9"
    path = tmp_path / "revision.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(NavigationAdapterError, match="does not declare revision"):
        WaypointTable.load(path, repo_root=ROOT)


def test_waypoint_ids_must_be_unique_and_stable(tmp_path: Path) -> None:
    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["waypoints"].append(dict(payload["waypoints"][0]))
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(NavigationAdapterError, match="more than once"):
        WaypointTable.load(duplicate, repo_root=ROOT)

    payload = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    payload["waypoints"][0]["target_id"] = "Workbench Home"
    unstable = tmp_path / "unstable.json"
    unstable.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(NavigationAdapterError, match="stable identity"):
        WaypointTable.load(unstable, repo_root=ROOT)


# --- navigate goal mapping and refusals ---------------------------------------


def test_a_known_target_maps_to_one_bounded_navigate_to_pose_goal() -> None:
    table = WaypointTable.load()
    client = RecordingNavClient()
    adapter = Nav2GoalAdapter(waypoints=table, client=client, run_id=RUN_ID, clock=lambda: AT)
    action = navigate("parcel_shelf")

    result = adapter.dispatch(action)

    assert result.outcome is ActionOutcome.COMPLETED
    assert result.dispatch_state is DispatchState.SENT
    assert result.device_state is DeviceState.CONFIRMED
    assert result.action_id == "act-nav-1"
    assert result.run_id == RUN_ID
    assert len(client.goals) == 1
    goal = client.goals[0]
    waypoint = table.waypoints["parcel_shelf"]
    assert goal["target_id"] == "parcel_shelf"
    assert goal["frame_id"] == "map"
    assert goal["map_revision"] == table.map.revision
    pose = goal["pose"]
    assert pose["position"] == {"x": waypoint.x, "y": waypoint.y, "z": 0.0}
    orientation = pose["orientation"]
    assert orientation["x"] == 0.0 and orientation["y"] == 0.0
    assert orientation["z"] == pytest.approx(math.sin(waypoint.yaw_rad / 2.0), abs=1e-12)
    assert orientation["w"] == pytest.approx(math.cos(waypoint.yaw_rad / 2.0), abs=1e-12)
    assert orientation["z"] ** 2 + orientation["w"] ** 2 == pytest.approx(1.0, abs=1e-12)
    assert goal["tolerance_m"] == waypoint.tolerance_m
    assert goal["speed_limit_mps"] == waypoint.speed_limit_mps <= table.max_speed_mps
    # The semantic action keeps its empty parameters; coordinates never travel in it.
    assert action.parameters == {}
    assert result.entity_id is None and result.resulting_location is None
    assert result.evidence_refs[0] == f"nav2-goal://{RUN_ID}/act-nav-1/parcel_shelf"
    assert result.evidence_refs[1] == "nav2-result://test/ack-1"
    assert result.started_at == result.ended_at == AT


def test_unknown_navigation_target_is_refused_before_the_client_is_called() -> None:
    table = WaypointTable.load()
    client = RecordingNavClient()
    adapter = Nav2GoalAdapter(waypoints=table, client=client, run_id=RUN_ID, clock=lambda: AT)

    result = adapter.dispatch(navigate("kitchen_counter", action_id="act-nav-unknown"))

    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.device_state is DeviceState.REJECTED
    assert result.error_reason is not None
    assert result.error_reason.startswith("unknown_navigation_target")
    assert "kitchen_counter" in result.error_reason
    assert client.goals == []
    assert adapter.sent_goals == []
    assert adapter.refusals == ["act-nav-unknown"]
    assert result.evidence_refs == [f"map://{table.map.revision}/waypoints"]


def test_a_navigate_action_cannot_smuggle_a_pose_or_velocity() -> None:
    table = WaypointTable.load()
    client = RecordingNavClient()
    adapter = Nav2GoalAdapter(waypoints=table, client=client, run_id=RUN_ID, clock=lambda: AT)
    malformed = SemanticAction.model_construct(
        action_id="act-nav-raw",
        action_type=ActionType.NAVIGATE,
        target_id="parcel_shelf",
        parameters={"x": 1.0, "y": 2.0, "velocity": 0.5},
    )

    result = adapter.dispatch(malformed)

    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.error_reason is not None and result.error_reason.startswith("invalid_navigate_action")
    assert client.goals == []


def test_a_non_navigate_action_is_refused_by_the_navigation_adapter() -> None:
    table = WaypointTable.load()
    client = RecordingNavClient()
    adapter = Nav2GoalAdapter(waypoints=table, client=client, run_id=RUN_ID, clock=lambda: AT)

    result = adapter.dispatch(grasp("red_block"))

    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.error_reason is not None and result.error_reason.startswith("not_a_navigate_action")
    assert client.goals == []


def test_navigation_timeout_and_transport_failure_become_typed_results() -> None:
    table = WaypointTable.load()
    timed_out = Nav2GoalAdapter(
        waypoints=table,
        client=RecordingNavClient(error=TimeoutError("simulated nav2 timeout")),
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    result = timed_out.dispatch(navigate("parcel_shelf"))
    assert result.outcome is ActionOutcome.TIMEOUT
    assert result.dispatch_state is DispatchState.SENT
    assert result.device_state is DeviceState.UNCONFIRMED
    assert result.error_reason is not None and "navigation_goal_timeout" in result.error_reason

    broken = Nav2GoalAdapter(
        waypoints=table,
        client=RecordingNavClient(error=RuntimeError("action server vanished")),
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    failed = broken.dispatch(navigate("parcel_shelf"))
    assert failed.outcome is ActionOutcome.FAILED
    assert failed.dispatch_state is DispatchState.SEND_FAILED
    assert failed.device_state is DeviceState.REJECTED
    assert failed.error_reason is not None and "runtimeerror" in failed.error_reason.lower()

    empty_ack = Nav2GoalAdapter(
        waypoints=table,
        client=RecordingNavClient(ack="   "),
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    no_ref = empty_ack.dispatch(navigate("parcel_shelf"))
    assert no_ref.outcome is ActionOutcome.FAILED
    assert no_ref.error_reason is not None and "no completion reference" in no_ref.error_reason


def test_navigation_adapter_drives_the_shipped_execution_controller() -> None:
    table = WaypointTable.load()
    known_client = RecordingNavClient()
    known = Nav2GoalAdapter(waypoints=table, client=known_client, run_id=RUN_ID, clock=lambda: AT)
    report = controller(known).execute(graph(TaskStep(step_id="nav-1", action=navigate("parcel_shelf"), depends_on=[])))
    assert report.terminal_state.value == "succeeded"
    assert len(known_client.goals) == 1

    unknown_client = RecordingNavClient()
    unknown = Nav2GoalAdapter(waypoints=table, client=unknown_client, run_id=RUN_ID, clock=lambda: AT)
    refused = controller(unknown).execute(graph(TaskStep(step_id="nav-1", action=navigate("nowhere"), depends_on=[])))
    assert refused.terminal_state.value == "failed"
    assert refused.reason_code.value == "action_failed"
    assert unknown_client.goals == []


def test_goal_builder_is_a_pure_function_of_the_waypoint() -> None:
    table = WaypointTable.load()
    waypoint = table.waypoints["washer_front"]
    first = build_navigate_to_pose_goal(waypoint, map_revision=table.map.revision)
    second = build_navigate_to_pose_goal(waypoint, map_revision=table.map.revision)
    assert first == second
    assert first["pose"]["position"]["x"] == waypoint.x
    assert first["speed_limit_mps"] == 0.15


def test_real_nav2_transport_is_named_unavailable_without_nav2() -> None:
    try:
        import nav2_msgs  # noqa: F401
        import rclpy  # noqa: F401
    except ImportError:
        with pytest.raises(NavigationAdapterUnavailable, match="Nav2"):
            RosNavigateToPoseClient(node=object())
    else:  # pragma: no cover - only on a host with Nav2 installed
        pytest.skip("Nav2 is installed on this host; the ROS transport is not exercised by this offline suite")


# --- grasp preflight and bounded dispatch -------------------------------------


class StaticPreflight:
    def __init__(self, verdict: object) -> None:
        self.verdict = verdict
        self.actions: list[str] = []

    def evaluate(self, action: SemanticAction) -> GraspPreflightVerdict:
        self.actions.append(action.action_id)
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return self.verdict  # type: ignore[return-value]


class RecordingDispatcher:
    def __init__(self, *, outcome: ActionOutcome = ActionOutcome.COMPLETED) -> None:
        self.outcome = outcome
        self.calls: list[tuple[dict[str, object], str]] = []
        self.error: Exception | None = None
        self.result: object = None

    def execute(self, plan: object, action: SemanticAction) -> object:
        self.calls.append((dict(plan), action.action_id))  # type: ignore[arg-type]
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        confirmed = self.outcome is ActionOutcome.COMPLETED
        return ActionResult(
            result_id=f"result-moveit-{action.action_id}",
            action_id=action.action_id,
            run_id=RUN_ID,
            outcome=self.outcome,
            dispatch_state=DispatchState.SENT,
            device_state=DeviceState.CONFIRMED if confirmed else DeviceState.REJECTED,
            started_at=AT,
            ended_at=AT,
            evidence_refs=[f"moveit-trace://{action.action_id}"],
        )


def accepted_verdict(plan: dict[str, object] | None = None) -> GraspPreflightVerdict:
    return GraspPreflightVerdict(
        accepted=True,
        evidence_ref=f"motion-preflight://{RUN_ID}/red_block/accepted",
        plan=plan or {"target": "red_block", "approach": "front"},
    )


def rejected_verdict(reason: str = "target outside the configured reach envelope") -> GraspPreflightVerdict:
    return GraspPreflightVerdict(
        accepted=False,
        evidence_ref=f"motion-preflight://{RUN_ID}/red_block/rejected",
        reason=reason,
    )


def test_rejected_preflight_produces_a_failed_result_with_evidence_and_no_dispatch() -> None:
    preflight = StaticPreflight(rejected_verdict())
    dispatcher = RecordingDispatcher()
    adapter = MoveItGraspAdapter(preflight=preflight, dispatcher=dispatcher, run_id=RUN_ID, clock=lambda: AT)

    result = adapter.dispatch(grasp())

    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.device_state is DeviceState.REJECTED
    assert result.error_reason is not None
    assert result.error_reason.startswith("grasp_preflight_rejected")
    assert "reach envelope" in result.error_reason
    assert result.evidence_refs == [rejected_verdict().evidence_ref]
    assert dispatcher.calls == [], "a rejected preflight must never reach the MoveIt dispatcher"
    assert adapter.dispatched_plans == []
    assert adapter.refusals == ["act-grasp-1"]
    assert preflight.actions == ["act-grasp-1"]


def test_accepted_preflight_dispatches_the_plan_and_keeps_the_preflight_evidence() -> None:
    preflight = StaticPreflight(accepted_verdict())
    dispatcher = RecordingDispatcher()
    adapter = MoveItGraspAdapter(preflight=preflight, dispatcher=dispatcher, run_id=RUN_ID, clock=lambda: AT)

    result = adapter.dispatch(grasp())

    assert result.outcome is ActionOutcome.COMPLETED
    assert result.dispatch_state is DispatchState.SENT
    assert result.device_state is DeviceState.CONFIRMED
    assert result.evidence_refs[0] == accepted_verdict().evidence_ref
    assert "moveit-trace://act-grasp-1" in result.evidence_refs
    assert f"moveit-grasp://{RUN_ID}/act-grasp-1" in result.evidence_refs
    assert dispatcher.calls == [({"target": "red_block", "approach": "front"}, "act-grasp-1")]
    assert adapter.dispatched_plans == [{"target": "red_block", "approach": "front"}]
    assert adapter.refusals == []


def test_preflight_faults_and_wrong_verdicts_are_refusals_not_dispatches() -> None:
    dispatcher = RecordingDispatcher()
    for verdict in (RuntimeError("preflight service down"), None, {"accepted": True}):
        adapter = MoveItGraspAdapter(
            preflight=StaticPreflight(verdict),
            dispatcher=dispatcher,
            run_id=RUN_ID,
            clock=lambda: AT,
        )
        result = adapter.dispatch(grasp())
        assert result.outcome is ActionOutcome.FAILED
        assert result.dispatch_state is DispatchState.NOT_SENT
        assert result.error_reason is not None and result.error_reason.startswith("grasp_preflight_error")
        assert dispatcher.calls == []
        assert adapter.dispatched_plans == []


def test_grasp_dispatch_timeout_error_and_bad_result_are_typed() -> None:
    preflight = StaticPreflight(accepted_verdict())
    timed_out_dispatcher = RecordingDispatcher()
    timed_out_dispatcher.error = TimeoutError("simulated moveit timeout")
    timed_out = MoveItGraspAdapter(
        preflight=preflight, dispatcher=timed_out_dispatcher, run_id=RUN_ID, clock=lambda: AT
    )
    result = timed_out.dispatch(grasp())
    assert result.outcome is ActionOutcome.TIMEOUT
    assert result.dispatch_state is DispatchState.SENT
    assert result.device_state is DeviceState.UNCONFIRMED
    assert result.error_reason is not None and "grasp_dispatch_timeout" in result.error_reason

    broken_dispatcher = RecordingDispatcher()
    broken_dispatcher.error = RuntimeError("moveit action server unavailable")
    broken = MoveItGraspAdapter(preflight=preflight, dispatcher=broken_dispatcher, run_id=RUN_ID, clock=lambda: AT)
    failed = broken.dispatch(grasp())
    assert failed.outcome is ActionOutcome.FAILED
    assert failed.dispatch_state is DispatchState.SEND_FAILED
    assert failed.device_state is DeviceState.REJECTED
    assert failed.error_reason is not None and "grasp_dispatch_failed" in failed.error_reason

    wrong_result_dispatcher = RecordingDispatcher()
    wrong_result_dispatcher.result = "not-an-action-result"
    wrong = MoveItGraspAdapter(preflight=preflight, dispatcher=wrong_result_dispatcher, run_id=RUN_ID, clock=lambda: AT)
    bad = wrong.dispatch(grasp())
    assert bad.outcome is ActionOutcome.FAILED
    assert bad.dispatch_state is DispatchState.SEND_FAILED
    assert bad.error_reason is not None and "matching ActionResult" in bad.error_reason


def test_grasp_adapter_drives_the_shipped_execution_controller() -> None:
    accepted = MoveItGraspAdapter(
        preflight=StaticPreflight(accepted_verdict()),
        dispatcher=RecordingDispatcher(),
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    report = controller(accepted).execute(graph(TaskStep(step_id="grasp-1", action=grasp(), depends_on=[])))
    assert report.terminal_state.value == "succeeded"

    dispatcher = RecordingDispatcher()
    refused = MoveItGraspAdapter(
        preflight=StaticPreflight(rejected_verdict()),
        dispatcher=dispatcher,
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    failed = controller(refused).execute(graph(TaskStep(step_id="grasp-1", action=grasp(), depends_on=[])))
    assert failed.terminal_state.value == "failed"
    assert failed.reason_code.value == "action_failed"
    assert dispatcher.calls == []


def test_grasp_action_for_another_type_is_refused() -> None:
    dispatcher = RecordingDispatcher()
    adapter = MoveItGraspAdapter(
        preflight=StaticPreflight(accepted_verdict()),
        dispatcher=dispatcher,
        run_id=RUN_ID,
        clock=lambda: AT,
    )
    result = adapter.dispatch(navigate("parcel_shelf"))
    assert result.outcome is ActionOutcome.FAILED
    assert result.dispatch_state is DispatchState.NOT_SENT
    assert result.error_reason is not None and result.error_reason.startswith("not_a_grasp_action")
    assert dispatcher.calls == []


def test_grasp_preflight_verdict_enforces_its_own_invariants() -> None:
    with pytest.raises(GraspAdapterError):
        GraspPreflightVerdict(accepted=False, evidence_ref="", reason="x")
    with pytest.raises(GraspAdapterError):
        GraspPreflightVerdict(accepted=False, evidence_ref="preflight://x", reason="")
    with pytest.raises(GraspAdapterError):
        GraspPreflightVerdict(accepted=True, evidence_ref="preflight://x", plan={})
    with pytest.raises(GraspAdapterError):
        GraspPreflightVerdict(accepted=True, evidence_ref="preflight://x", reason="because", plan={"a": 1})
    with pytest.raises(GraspAdapterError):
        GraspPreflightVerdict(accepted=False, evidence_ref="preflight://x", reason="no", plan={"a": 1})


def test_adapters_do_not_raise_the_evidence_class_themselves() -> None:
    """An adapter is transport, not evidence: it must not set eligibility or a class."""

    for name in ("nav2_adapter.py", "grasp_adapter.py"):
        source = (ROOT / "robot" / "mobile_base" / name).read_text(encoding="utf-8")
        for forbidden in ("release_eligible", "environment_class", "evidence_status", "GAZEBO", "PHYSICAL"):
            assert forbidden not in source, f"{name} must not claim {forbidden!r}"
