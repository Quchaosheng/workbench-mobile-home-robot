"""Issue #573: durable resource claims stop two runs owning one robot.

These tests exercise the claim store directly with an injected clock. They do
not start ROS, Gazebo or hardware; the claim is a software arbitration rule, not
a safety case, and it never replaces STOP.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs" / "kernel"), str(ROOT / "libs" / "task_utils")]

from workbench.kernel.run_resources import (
    ACQUISITION_ORDER,
    AdapterDispatchBoundExceeded,
    ClaimLeaseExpired,
    ClaimRefusalReason,
    ClaimRefusedError,
    ResourceClaimError,
    ResourceClaimStore,
    ResourceKind,
    ResourceRequirement,
    RunResourceRequest,
    RunTerminalState,
)

START = datetime(2026, 12, 27, 8, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, start: datetime = START) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def req(kind: ResourceKind, resource: str) -> ResourceRequirement:
    return ResourceRequirement(kind=kind, resource=resource)


def standard_request(
    run_id: str = "run-a",
    *,
    robot: str = "robot-1",
    cameras: tuple[str, ...] = ("cam-head",),
    workspace: str = "workspace-kitchen",
    mcu: str = "can0",
    lease_seconds: float = 60.0,
    adapter_dispatch_bound: int = 4,
    owner_pid: int | None = None,
) -> RunResourceRequest:
    requirements = [
        req(ResourceKind.ROBOT, robot),
        *[req(ResourceKind.CAMERA, camera) for camera in cameras],
        req(ResourceKind.WORKSPACE, workspace),
        req(ResourceKind.MCU_CHANNEL, mcu),
    ]
    return RunResourceRequest(
        run_id=run_id,
        requirements=tuple(requirements),
        lease_seconds=lease_seconds,
        adapter_dispatch_bound=adapter_dispatch_bound,
        owner_pid=owner_pid,
    )


def make_store(tmp_path: Path, clock: FakeClock | None = None) -> ResourceClaimStore:
    return ResourceClaimStore(tmp_path / "resource_claims.jsonl", clock=clock or FakeClock())


def events_of(store: ResourceClaimStore) -> list[str]:
    return [str(event["event"]) for event in store.journal_events()]


def test_acquisition_order_is_fixed_and_total() -> None:
    assert ACQUISITION_ORDER == ("robot", "arm", "camera", "workspace", "mcu_channel")


def test_run_acquires_every_declared_resource_before_its_body_runs(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    request = standard_request(adapter_dispatch_bound=5)

    observed_active_inside_body: list[str] = []
    with store.claimed_run(request) as session:
        observed_active_inside_body = [claim.label for claim in store.active_claims()]
        assert session.begin_adapter_call("a-grasp") == 1
        assert session.adapter_calls == ("a-grasp",)
        assert session.claims[0].acquired_at == START
        assert session.claims[0].expires_at == START + timedelta(seconds=60)

    assert observed_active_inside_body == [
        "robot:robot-1",
        "camera:cam-head",
        "workspace:workspace-kitchen",
        "mcu_channel:can0",
    ]
    assert store.active_claims() == ()
    events = events_of(store)
    assert events[0] == "claim_requested"
    assert events[1] == "claim_granted"
    assert events[-1] == "claims_released"
    released = store.journal_events()[-1]["payload"]
    assert released["terminal"] == "completed"
    assert [claim["resource"] for claim in released["claims"]] == [
        "robot-1",
        "cam-head",
        "workspace-kitchen",
        "can0",
    ]


def test_second_run_is_refused_with_holder_and_acquisition_time_not_queued(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    holder = store.claimed_run(standard_request("run-holder"))
    with holder:
        result = store.acquire(standard_request("run-second"))
        assert result.granted is False
        assert result.claims == ()
        refusal = result.refusal
        assert refusal is not None
        assert refusal.reason is ClaimRefusalReason.HELD_BY_ACTIVE_RUN
        assert refusal.resource == req(ResourceKind.ROBOT, "robot-1")
        assert refusal.holder_run_id == "run-holder"
        assert refusal.holder_acquired_at == START
        assert refusal.holder_expires_at == START + timedelta(seconds=60)
        assert "run-holder" in refusal.detail
        assert "2026-12-27T08:00:00Z" in refusal.detail
        assert "queuing is not permitted" in refusal.detail
        # Only the holder was granted; the refused run does not appear in active claims.
        assert {claim.run_id for claim in store.active_claims()} == {"run-holder"}
        assert "claim_refused" in events_of(store)


def test_refused_context_manager_never_runs_the_body(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    ran = False
    with store.claimed_run(standard_request("run-holder")):
        with pytest.raises(ClaimRefusedError) as caught:
            with store.claimed_run(standard_request("run-second")):
                ran = True
    assert ran is False
    assert caught.value.refusal.holder_run_id == "run-holder"
    assert caught.value.code == "held_by_active_run"


def test_concurrency_is_only_admitted_for_disjoint_claims(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with store.claimed_run(standard_request("run-a", robot="robot-1")):
        different_robot = store.acquire(
            standard_request("run-b", robot="robot-2", cameras=("cam-2",), workspace="workspace-2", mcu="can1")
        )
        assert different_robot.granted is True
        same_robot = store.acquire(standard_request("run-c", robot="robot-1"))
        assert same_robot.granted is False
        assert same_robot.refusal.holder_run_id == "run-a"


def test_out_of_order_requirements_are_refused_rather_than_reordered(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    unordered = RunResourceRequest(
        run_id="run-unordered",
        requirements=(req(ResourceKind.CAMERA, "cam-head"), req(ResourceKind.ROBOT, "robot-1")),
    )
    result = store.acquire(unordered)

    assert result.granted is False
    assert result.refusal.reason is ClaimRefusalReason.OUT_OF_ORDER
    assert "expected order" in result.refusal.detail
    assert store.active_claims() == ()


def test_duplicate_requirements_are_refused(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    duplicate = RunResourceRequest(
        run_id="run-duplicate",
        requirements=(req(ResourceKind.ROBOT, "robot-1"), req(ResourceKind.ROBOT, "robot-1")),
    )
    result = store.acquire(duplicate)

    assert result.granted is False
    assert result.refusal.reason is ClaimRefusalReason.DUPLICATE_REQUIREMENT
    assert store.active_claims() == ()


def test_expired_claim_is_recorded_as_expired_and_a_new_run_may_acquire(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    assert store.acquire(standard_request("run-a", lease_seconds=10)).granted is True
    clock.advance(11)

    result = store.acquire(standard_request("run-b", lease_seconds=10))

    assert result.granted is True
    assert {claim.run_id for claim in store.active_claims()} == {"run-b"}
    expired_events = [event for event in store.journal_events() if event["event"] == "claim_expired"]
    assert len(expired_events) == 1
    assert expired_events[0]["payload"]["reason"] == "lease_expired"
    assert {claim["run_id"] for claim in expired_events[0]["payload"]["claims"]} == {"run-a"}
    assert len(expired_events[0]["payload"]["claims"]) == 4


def test_expired_claim_cannot_be_renewed_implicitly_or_revived(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    with store.claimed_run(standard_request("run-a", lease_seconds=10)) as session:
        clock.advance(11)
        with pytest.raises(ClaimLeaseExpired) as caught:
            session.renew()
        assert caught.value.code == "claim_lease_expired"
        assert "cannot revive an expired lease" in str(caught.value)
    # The expiry was recorded as a lifecycle event, not silently dropped.
    assert "claim_expired" in events_of(store)
    assert store.active_claims() == ()


def test_renewal_is_explicit_extending_and_recorded(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    with store.claimed_run(standard_request("run-a", lease_seconds=10)) as session:
        clock.advance(6)
        renewed = session.renew()
        assert all(claim.expires_at == START + timedelta(seconds=16) for claim in renewed)
        assert all(claim.renewal_count == 1 for claim in renewed)
        assert all(claim.acquired_at == START for claim in renewed)
        assert all(claim.last_renewed_at == START + timedelta(seconds=6) for claim in renewed)
        # Still held after the original deadline; the explicit renewal extended it.
        clock.advance(9)
        assert session.begin_adapter_call("a-grasp") == 1
        refusal = store.acquire(standard_request("run-b"))
        assert refusal.granted is False
    renew_events = [event for event in store.journal_events() if event["event"] == "claims_renewed"]
    assert len(renew_events) == 1
    assert renew_events[0]["payload"]["explicit"] is True
    assert renew_events[0]["payload"]["renewed_at"] == "2026-12-27T08:00:06Z"


def test_completed_failed_and_cancelled_runs_release_and_verify(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)

    completed = store.claimed_run(standard_request("run-complete"))
    with completed as session:
        assert session.begin_adapter_call("a1") == 1
    assert completed.release_report is not None
    assert completed.release_report.terminal is RunTerminalState.COMPLETED
    assert completed.release_report.verified is True
    assert completed.release_report.residual == ()

    failed = store.claimed_run(standard_request("run-fail"))
    with pytest.raises(RuntimeError, match="body exploded"):
        with failed:
            raise RuntimeError("body exploded")
    assert failed.release_report is not None
    assert failed.release_report.terminal is RunTerminalState.FAILED
    assert failed.release_report.verified is True

    cancelled = store.claimed_run(standard_request("run-cancel"))
    with cancelled as session:
        session.cancel()
    assert cancelled.release_report is not None
    assert cancelled.release_report.terminal is RunTerminalState.CANCELLED
    assert cancelled.release_report.verified is True

    assert store.active_claims() == ()
    terminal_values = [
        event["payload"]["terminal"] for event in store.journal_events() if event["event"] == "claims_released"
    ]
    assert terminal_values == ["completed", "failed", "cancelled"]


def test_claim_dispatch_bound_stops_a_retry_loop_scenario_did_not_bound(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with store.claimed_run(standard_request("run-retry", adapter_dispatch_bound=3)) as session:
        attempts = 0
        with pytest.raises(AdapterDispatchBoundExceeded) as caught:
            while True:
                attempts += 1
                session.begin_adapter_call("a-grasp")
        assert attempts == 4
        assert session.adapter_calls == ("a-grasp", "a-grasp", "a-grasp")
        assert caught.value.attempted == 4
        assert caught.value.bound == 3
        assert caught.value.code == "claim_adapter_bound_exceeded"
    refusals = [event for event in store.journal_events() if event["event"] == "adapter_bound_refused"]
    assert len(refusals) == 1
    assert refusals[0]["payload"]["attempted"] == 4
    assert refusals[0]["payload"]["adapter_dispatch_bound"] == 3


def test_expired_lease_stops_an_adapter_retry_loop(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    with store.claimed_run(standard_request("run-retry", lease_seconds=10, adapter_dispatch_bound=100)) as session:
        assert session.begin_adapter_call("a-grasp") == 1
        clock.advance(11)
        with pytest.raises(ClaimLeaseExpired):
            session.begin_adapter_call("a-grasp")
        assert "claim_expired" in events_of(store)


def test_recovery_reclaims_dead_owner_claim_and_records_it(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    # A PID that cannot be live in this test identifies a crashed owner.
    dead_pid = 2_147_483_000
    result = store.acquire(standard_request("run-crashed", owner_pid=dead_pid, lease_seconds=600))
    assert result.granted is True

    restarted = ResourceClaimStore(tmp_path / "resource_claims.jsonl", clock=clock)
    report = restarted.recover_stale_claims()

    assert {claim.run_id for claim in report.reclaimed_claims} == {"run-crashed"}
    assert len(report.reclaimed) == 4
    assert all(reason.value == "owner_process_not_live" for _, reason in report.reclaimed)
    assert report.remaining == ()
    reclaim_event = restarted.journal_events()[-1]
    assert reclaim_event["event"] == "claims_reclaimed"
    assert {claim["reclaim_reason"] for claim in reclaim_event["payload"]["claims"]} == {"owner_process_not_live"}
    # Once reclaimed, a restarted run can acquire the resources.
    assert restarted.acquire(standard_request("run-restarted")).granted is True


def test_recovery_leaves_a_live_owners_unexpired_claim_alone_until_expiry(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    assert store.acquire(standard_request("run-live", lease_seconds=10)).granted is True

    report = store.recover_stale_claims(live_run_ids=())
    assert report.reclaimed == ()
    assert {claim.run_id for claim in report.remaining} == {"run-live"}

    clock.advance(11)
    expired_report = store.recover_stale_claims()
    assert {claim.run_id for claim in expired_report.reclaimed_claims} == {"run-live"}
    assert all(reason.value == "lease_expired" for _, reason in expired_report.reclaimed)


def test_live_run_ids_keeps_a_running_claim_even_before_its_deadline(tmp_path: Path) -> None:
    clock = FakeClock()
    store = make_store(tmp_path, clock)
    dead_pid = 2_147_483_000
    assert store.acquire(standard_request("run-supervised", owner_pid=dead_pid)).granted is True

    report = store.recover_stale_claims(live_run_ids=["run-supervised"])
    assert report.reclaimed == ()
    assert {claim.run_id for claim in report.remaining} == {"run-supervised"}


def test_corrupt_or_unknown_journal_fails_closed(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    journal = tmp_path / "resource_claims.jsonl"
    journal.write_text("{not-json}\n", encoding="utf-8")
    with pytest.raises(ResourceClaimError) as caught:
        store.acquire(standard_request("run-a"))
    assert caught.value.code == "corrupt_journal"

    unknown = {
        "event_id": "resource-claim-000001",
        "event": "claim_teleported",
        "recorded_at": "2026-12-27T08:00:00Z",
        "payload": {},
    }
    journal.write_text(json.dumps(unknown) + "\n", encoding="utf-8")
    with pytest.raises(ResourceClaimError) as caught:
        store.active_claims()
    assert caught.value.code == "corrupt_journal"


def test_request_validation_is_bounded(tmp_path: Path) -> None:
    for kwargs in (
        {"lease_seconds": 0},
        {"lease_seconds": -1},
        {"lease_seconds": float("nan")},
        {"lease_seconds": float("inf")},
        {"adapter_dispatch_bound": 0},
        {"adapter_dispatch_bound": True},
        {"adapter_dispatch_bound": 10_000},
        {"owner_pid": 0},
    ):
        with pytest.raises(ResourceClaimError):
            standard_request(**kwargs)
    with pytest.raises(ResourceClaimError):
        RunResourceRequest(run_id=" ", requirements=(req(ResourceKind.ROBOT, "r"),))
    with pytest.raises(ResourceClaimError):
        RunResourceRequest(run_id="run-x", requirements=())
    with pytest.raises(ResourceClaimError):
        ResourceRequirement(kind=ResourceKind.ROBOT, resource=" ")  # type: ignore[arg-type]
    store = make_store(tmp_path)
    with pytest.raises(ResourceClaimError):
        store.acquire("not-a-request")  # type: ignore[arg-type]
