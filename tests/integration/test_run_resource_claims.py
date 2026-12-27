"""Issue #573 integration evidence: concurrent refusal, release and restart reclaim.

Two "runs" are real threads driving separate store instances over one shared
journal, so the file lock and replay path are exercised rather than a mock. The
crash case is a real child process that acquires claims and exits without
releasing; a fresh store recovers the stale claim on restart.

No ROS, Gazebo, MCU or hardware is involved. This proves the software arbitration
rule only, not motion safety.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs" / "kernel"), str(ROOT / "libs" / "task_utils")]

from workbench.kernel.run_resources import (
    ClaimRefusedError,
    ResourceClaimStore,
    ResourceKind,
    ResourceRequirement,
    RunResourceRequest,
)

JOURNAL_NAME = "resource_claims.jsonl"


def request(run_id: str) -> RunResourceRequest:
    return RunResourceRequest(
        run_id=run_id,
        requirements=(
            ResourceRequirement(ResourceKind.ROBOT, "robot-1"),
            ResourceRequirement(ResourceKind.CAMERA, "cam-head"),
            ResourceRequirement(ResourceKind.WORKSPACE, "workspace-kitchen"),
            ResourceRequirement(ResourceKind.MCU_CHANNEL, "can0"),
        ),
        lease_seconds=60.0,
        adapter_dispatch_bound=4,
    )


def test_two_concurrent_runs_one_is_refused_and_release_is_verified(tmp_path: Path) -> None:
    journal = tmp_path / JOURNAL_NAME
    first_store = ResourceClaimStore(journal)
    second_store = ResourceClaimStore(journal)

    first_admitted = threading.Event()
    second_finished = threading.Event()
    second_body_ran = False
    second_refusal: ClaimRefusedError | None = None
    first_released_inside: list[bool] = []

    def first_run() -> None:
        claimed = first_store.claimed_run(request("run-first"))
        with claimed as session:
            assert [claim.label for claim in session.claims] == [
                "robot:robot-1",
                "camera:cam-head",
                "workspace:workspace-kitchen",
                "mcu_channel:can0",
            ]
            first_admitted.set()
            assert second_finished.wait(5), "second run did not finish"
            # The first run is still active while the second was refused.
            still_held = {claim.run_id for claim in first_store.active_claims()}
            assert still_held == {"run-first"}
            session.begin_adapter_call("a-grasp")
        assert claimed.release_report is not None
        assert claimed.release_report.verified is True
        first_released_inside.append(True)

    def second_run() -> None:
        nonlocal second_body_ran, second_refusal
        assert first_admitted.wait(5), "first run never acquired"
        try:
            with second_store.claimed_run(request("run-second")) as session:  # pragma: no cover - must refuse
                second_body_ran = True
                session.begin_adapter_call("a-grasp")
        except ClaimRefusedError as error:
            second_refusal = error
        finally:
            second_finished.set()

    first_thread = threading.Thread(target=first_run)
    second_thread = threading.Thread(target=second_run)
    first_thread.start()
    second_thread.start()
    first_thread.join(timeout=10)
    second_thread.join(timeout=10)

    assert not first_thread.is_alive() and not second_thread.is_alive()
    assert first_released_inside == [True]
    assert second_body_ran is False
    assert second_refusal is not None
    refusal = second_refusal.refusal
    assert refusal.reason.value == "held_by_active_run"
    assert refusal.holder_run_id == "run-first"
    assert refusal.holder_acquired_at is not None
    assert refusal.resource is not None and refusal.resource.kind is ResourceKind.ROBOT
    assert "run-first" in refusal.detail

    # After both runs ended, no claim remains and the release was recorded.
    assert first_store.active_claims() == ()
    events = list(first_store.journal_events())
    names = [event["event"] for event in events]
    assert names.count("claim_granted") == 1
    assert names.count("claim_refused") == 1
    assert names.count("claims_released") == 1
    released = next(event for event in events if event["event"] == "claims_released")
    assert released["run_id"] == "run-first"
    assert released["payload"]["terminal"] == "completed"
    assert {claim["run_id"] for claim in released["payload"]["claims"]} == {"run-first"}
    assert len(released["payload"]["claims"]) == 4


CHILD_SCRIPT = """
import json
import os
import sys
from pathlib import Path

kernel_path, task_utils_path, journal_path = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path[:0] = [kernel_path, task_utils_path]
from workbench.kernel.run_resources import (
    ResourceClaimStore,
    ResourceKind,
    ResourceRequirement,
    RunResourceRequest,
)

store = ResourceClaimStore(Path(journal_path))
request = RunResourceRequest(
    run_id="run-crashed",
    requirements=(
        ResourceRequirement(ResourceKind.ROBOT, "robot-1"),
        ResourceRequirement(ResourceKind.CAMERA, "cam-head"),
        ResourceRequirement(ResourceKind.WORKSPACE, "workspace-kitchen"),
        ResourceRequirement(ResourceKind.MCU_CHANNEL, "can0"),
    ),
    lease_seconds=600.0,
)
result = store.acquire(request)
print(json.dumps({"granted": result.granted, "run_id": result.run_id}))
sys.stdout.flush()
# Simulate a process that dies while holding its claims: no release runs.
os._exit(0)
"""


def test_restart_reclaims_a_crashed_runs_claim_and_records_the_recovery(tmp_path: Path) -> None:
    journal = tmp_path / JOURNAL_NAME
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(ROOT / "libs" / "kernel"), str(ROOT / "libs" / "task_utils")]),
    }
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            CHILD_SCRIPT,
            str(ROOT / "libs" / "kernel"),
            str(ROOT / "libs" / "task_utils"),
            str(journal),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = child.communicate(timeout=30)
    assert child.returncode == 0, stderr
    assert json.loads(stdout.strip()) == {"granted": True, "run_id": "run-crashed"}

    # Restart: a brand-new store sees the crashed run's claim still in the journal.
    restarted = ResourceClaimStore(journal)
    held_before = restarted.active_claims()
    assert {claim.run_id for claim in held_before} == {"run-crashed"}
    assert all(claim.owner_pid == child.pid for claim in held_before)
    assert all(claim.expires_at > datetime.now(UTC) for claim in held_before)

    recovery = restarted.recover_stale_claims()
    assert {claim.run_id for claim in recovery.reclaimed_claims} == {"run-crashed"}
    assert {reason.value for _, reason in recovery.reclaimed} == {"owner_process_not_live"}
    assert recovery.remaining == ()
    assert recovery.event_id is not None
    reclaim_event = restarted.journal_events()[-1]
    assert reclaim_event["event"] == "claims_reclaimed"
    assert reclaim_event["payload"]["reclaimed_at"]
    assert {claim["run_id"] for claim in reclaim_event["payload"]["claims"]} == {"run-crashed"}

    # The restarted run can now acquire the same resources, and clean up itself.
    claimed = restarted.claimed_run(request("run-restarted"))
    with claimed:
        assert {claim.run_id for claim in restarted.active_claims()} == {"run-restarted"}
    assert claimed.release_report is not None
    assert claimed.release_report.verified is True
    assert restarted.active_claims() == ()
