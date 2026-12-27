"""Durable resource claims that keep two runs from owning one robot (Issue #573).

``ADR-0009`` fixes the boundary this module implements: the first release allows
one active run per robot, concurrency only between runs whose claims are disjoint,
a fixed total acquisition order, finite leases, release as part of the terminal
transition, explicit renewal, and restart recovery that records the reclaim
instead of assuming the resource is free.

This is the software slice the issue asks for, and it deliberately stops at the
boundary the issue names:

* **No event-store change.** The kernel Event Store's event vocabulary is a
  contract; a claim does not live there as a fact. Claims, refusals, renewals,
  releases and reclaims are appended to a dedicated durable journal with bounded
  metadata (identity, time range, reason, evidence reference). Projecting them
  into the shared Event Store needs its event vocabulary widened, which the issue
  explicitly makes a stop condition.
* **No safety-MCU authority.** A claim arbitrates who may dispatch work; it never
  gates the STOP path and it is not a substitute for STOP. Motion/MCU retain
  controller and emergency-stop authority.
* **No scheduler or queue.** A second claimant is refused immediately with the
  holder and its acquisition time. Nothing waits in line.
* **No claim values presented as product guarantees.** Lease seconds and the
  adapter dispatch bound are caller-supplied bounded values, validated here, not
  safety or performance claims.

The journal is a single append-only JSONL file guarded by an advisory sidecar
file lock, so two processes sharing one store observe the same claims. State is
derived by replaying the journal, which makes a restart a replay rather than a
guess.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from workbench_task_utils import exclusive_file_lock

RESOURCE_CLAIM_VERSION = "run-resource-claim-v1"

#: Fixed total acquisition order from ADR-0009 section 2. Within one kind the
#: resource identity breaks the tie, so two runs cannot deadlock by claiming the
#: same pair in opposite orders.
ACQUISITION_ORDER: tuple[str, ...] = ("robot", "arm", "camera", "workspace", "mcu_channel")

DEFAULT_LEASE_SECONDS = 60.0
MIN_LEASE_SECONDS = 0.001
MAX_LEASE_SECONDS = 24 * 60 * 60.0
DEFAULT_ADAPTER_DISPATCH_BOUND = 16
MAX_ADAPTER_DISPATCH_BOUND = 4096
MAX_JOURNAL_BYTES = 8 * 1024 * 1024


class ResourceClaimError(ValueError):
    """A claim operation is malformed, unavailable, or refused by the store."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ClaimRefusalReason(StrEnum):
    """Why a run did not receive the resources it asked for."""

    HELD_BY_ACTIVE_RUN = "held_by_active_run"
    OUT_OF_ORDER = "out_of_order_acquisition"
    DUPLICATE_REQUIREMENT = "duplicate_requirement"
    INVALID_REQUIREMENT = "invalid_requirement"


class ReclaimReason(StrEnum):
    """Why a claim was reclaimed during recovery."""

    OWNER_NOT_LIVE = "owner_process_not_live"
    LEASE_EXPIRED = "lease_expired"


class RunTerminalState(StrEnum):
    """The terminal transition that ends a claim's life."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ResourceKind(StrEnum):
    """Resource classes the first-release claim covers (ADR-0009 table)."""

    ROBOT = "robot"
    ARM = "arm"
    CAMERA = "camera"
    WORKSPACE = "workspace"
    MCU_CHANNEL = "mcu_channel"


KIND_ORDER: dict[str, int] = {name: index for index, name in enumerate(ACQUISITION_ORDER)}


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ResourceClaimError("invalid_timestamp", "timestamps must carry a timezone offset")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_time(value: object, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ResourceClaimError("corrupt_journal", f"{label} must be a non-empty timestamp string")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ResourceClaimError("corrupt_journal", f"{label} is not an ISO-8601 timestamp: {value!r}") from error
    if parsed.tzinfo is None:
        raise ResourceClaimError("corrupt_journal", f"{label} must carry a timezone offset: {value!r}")
    return parsed.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _positive_seconds(value: object, field: str, *, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceClaimError("invalid_requirement", f"{field} must be a number of seconds")
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < MIN_LEASE_SECONDS or seconds > maximum:
        raise ResourceClaimError(
            "invalid_requirement", f"{field} must be finite and between {MIN_LEASE_SECONDS} and {maximum} seconds"
        )
    return seconds


def _positive_int(value: object, field: str, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ResourceClaimError("invalid_requirement", f"{field} must be an integer between 1 and {maximum}")
    return value


def _non_blank(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResourceClaimError("invalid_requirement", f"{field} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class ResourceRequirement:
    """One resource a run declares it needs. Scenario code declares, never acquires."""

    kind: ResourceKind
    resource: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ResourceKind):
            raise ResourceClaimError("invalid_requirement", "resource kind must be a ResourceKind")
        _non_blank(self.resource, "resource")

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind.value, self.resource.strip())

    @property
    def label(self) -> str:
        return f"{self.kind.value}:{self.resource.strip()}"

    def order_key(self) -> tuple[int, str]:
        return (KIND_ORDER[self.kind.value], self.resource.strip())

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind.value, "resource": self.resource.strip()}


@dataclass(frozen=True)
class RunResourceRequest:
    """A run's declared claims, lease and finite adapter dispatch bound."""

    run_id: str
    requirements: tuple[ResourceRequirement, ...]
    lease_seconds: float = DEFAULT_LEASE_SECONDS
    adapter_dispatch_bound: int = DEFAULT_ADAPTER_DISPATCH_BOUND
    owner_pid: int | None = None

    def __post_init__(self) -> None:
        _non_blank(self.run_id, "run_id")
        if not isinstance(self.requirements, tuple) or not self.requirements:
            raise ResourceClaimError("invalid_requirement", "requirements must be a non-empty tuple")
        if any(not isinstance(item, ResourceRequirement) for item in self.requirements):
            raise ResourceClaimError("invalid_requirement", "requirements must contain ResourceRequirement items")
        object.__setattr__(
            self, "lease_seconds", _positive_seconds(self.lease_seconds, "lease_seconds", maximum=MAX_LEASE_SECONDS)
        )
        object.__setattr__(
            self,
            "adapter_dispatch_bound",
            _positive_int(self.adapter_dispatch_bound, "adapter_dispatch_bound", maximum=MAX_ADAPTER_DISPATCH_BOUND),
        )
        if self.owner_pid is not None:
            if isinstance(self.owner_pid, bool) or not isinstance(self.owner_pid, int) or self.owner_pid <= 0:
                raise ResourceClaimError("invalid_requirement", "owner_pid must be a positive integer or None")

    @property
    def run(self) -> str:
        return self.run_id.strip()

    @property
    def effective_owner_pid(self) -> int:
        return self.owner_pid if self.owner_pid is not None else os.getpid()

    def canonical_requirements(self) -> tuple[ResourceRequirement, ...]:
        return tuple(sorted(self.requirements, key=lambda item: item.order_key()))

    def is_canonically_ordered(self) -> bool:
        keys = [item.order_key() for item in self.requirements]
        return keys == sorted(keys)

    def has_duplicates(self) -> bool:
        keys = [item.key for item in self.requirements]
        return len(keys) != len(set(keys))

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run,
            "requirements": [item.as_dict() for item in self.requirements],
            "lease_seconds": self.lease_seconds,
            "adapter_dispatch_bound": self.adapter_dispatch_bound,
            "owner_pid": self.effective_owner_pid,
        }


@dataclass(frozen=True)
class ResourceClaim:
    """One held lease. Acquisition time and expiry are always explicit."""

    claim_id: str
    run_id: str
    kind: ResourceKind
    resource: str
    acquired_at: datetime
    expires_at: datetime
    lease_seconds: float
    owner_pid: int
    renewal_count: int = 0
    last_renewed_at: datetime | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind.value, self.resource)

    @property
    def label(self) -> str:
        return f"{self.kind.value}:{self.resource}"

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at <= now

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "claim_id": self.claim_id,
            "run_id": self.run_id,
            "kind": self.kind.value,
            "resource": self.resource,
            "acquired_at": _iso(self.acquired_at),
            "expires_at": _iso(self.expires_at),
            "lease_seconds": self.lease_seconds,
            "owner_pid": self.owner_pid,
            "renewal_count": self.renewal_count,
        }
        if self.last_renewed_at is not None:
            payload["last_renewed_at"] = _iso(self.last_renewed_at)
        return payload

    @classmethod
    def from_dict(cls, payload: object) -> ResourceClaim:
        if not isinstance(payload, Mapping):
            raise ResourceClaimError("corrupt_journal", "claim record must be a mapping")
        try:
            kind = ResourceKind(str(payload["kind"]))
            lease_seconds = float(payload["lease_seconds"])
            owner_pid = int(payload["owner_pid"])
            renewal_count = int(payload.get("renewal_count", 0))
        except (KeyError, TypeError, ValueError) as error:
            raise ResourceClaimError("corrupt_journal", f"claim record is malformed: {error}") from error
        last_renewed_raw = payload.get("last_renewed_at")
        return cls(
            claim_id=_non_blank(payload.get("claim_id"), "claim_id"),
            run_id=_non_blank(payload.get("run_id"), "run_id"),
            kind=kind,
            resource=_non_blank(payload.get("resource"), "resource"),
            acquired_at=_parse_time(payload.get("acquired_at"), "acquired_at"),
            expires_at=_parse_time(payload.get("expires_at"), "expires_at"),
            lease_seconds=_positive_seconds(lease_seconds, "lease_seconds", maximum=MAX_LEASE_SECONDS),
            owner_pid=owner_pid,
            renewal_count=renewal_count,
            last_renewed_at=_parse_time(last_renewed_raw, "last_renewed_at") if last_renewed_raw is not None else None,
        )


@dataclass(frozen=True)
class ClaimRefusal:
    """Why a request was refused, with the holder named when one exists."""

    reason: ClaimRefusalReason
    detail: str
    requested_by_run_id: str
    resource: ResourceRequirement | None = None
    holder_run_id: str | None = None
    holder_acquired_at: datetime | None = None
    holder_expires_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reason": self.reason.value,
            "detail": self.detail,
            "requested_by_run_id": self.requested_by_run_id,
        }
        if self.resource is not None:
            payload["resource"] = self.resource.as_dict()
        if self.holder_run_id is not None:
            payload["holder_run_id"] = self.holder_run_id
        if self.holder_acquired_at is not None:
            payload["holder_acquired_at"] = _iso(self.holder_acquired_at)
        if self.holder_expires_at is not None:
            payload["holder_expires_at"] = _iso(self.holder_expires_at)
        return payload


@dataclass(frozen=True)
class AcquisitionResult:
    """All-or-nothing result of one claim request."""

    granted: bool
    run_id: str
    claims: tuple[ResourceClaim, ...] = ()
    refusal: ClaimRefusal | None = None
    event_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.granted

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "granted": self.granted,
            "run_id": self.run_id,
            "claims": [claim.as_dict() for claim in self.claims],
        }
        if self.refusal is not None:
            payload["refusal"] = self.refusal.as_dict()
        if self.event_id is not None:
            payload["event_id"] = self.event_id
        return payload


@dataclass(frozen=True)
class ReleaseReport:
    """Evidence that a terminal transition released every claim the run held."""

    run_id: str
    terminal: RunTerminalState
    released: tuple[ResourceClaim, ...]
    residual: tuple[ResourceClaim, ...]
    event_id: str | None
    verified: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "terminal": self.terminal.value,
            "released": [claim.as_dict() for claim in self.released],
            "residual": [claim.as_dict() for claim in self.residual],
            "event_id": self.event_id,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """What a restart recovery reclaimed and why."""

    reclaimed: tuple[tuple[ResourceClaim, ReclaimReason], ...]
    remaining: tuple[ResourceClaim, ...]
    event_id: str | None

    @property
    def reclaimed_claims(self) -> tuple[ResourceClaim, ...]:
        return tuple(claim for claim, _ in self.reclaimed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "reclaimed": [{"claim": claim.as_dict(), "reason": reason.value} for claim, reason in self.reclaimed],
            "remaining": [claim.as_dict() for claim in self.remaining],
            "event_id": self.event_id,
        }


class ClaimRefusedError(RuntimeError):
    """Raised by the context-manager form when admission is refused."""

    def __init__(self, refusal: ClaimRefusal) -> None:
        self.refusal = refusal
        self.code = refusal.reason.value
        super().__init__(f"{refusal.reason.value}: {refusal.detail}")


class RunClaimError(RuntimeError):
    """Base class for claim-bound and lease failures inside a running session."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class AdapterDispatchBoundExceeded(RunClaimError):
    """The claim's own finite dispatch bound stopped a retry loop."""

    def __init__(self, run_id: str, attempted: int, bound: int, action_id: str) -> None:
        self.run_id = run_id
        self.attempted = attempted
        self.bound = bound
        self.action_id = action_id
        super().__init__(
            "claim_adapter_bound_exceeded",
            f"run {run_id!r} attempted adapter call {attempted} for {action_id!r}; the claim-bound budget is {bound}",
        )


class ClaimLeaseExpired(RunClaimError):
    """An expired claim can only be renewed explicitly before it expires."""

    def __init__(self, run_id: str, expired: tuple[ResourceClaim, ...]) -> None:
        self.run_id = run_id
        self.expired = expired
        labels = ", ".join(claim.label for claim in expired)
        super().__init__(
            "claim_lease_expired",
            f"run {run_id!r} holds expired claims ({labels}); renewal is explicit and cannot revive an expired lease",
        )


class ClaimSession:
    """One admitted run's handle to its claims, dispatch bound and terminal release."""

    def __init__(self, store: ResourceClaimStore, request: RunResourceRequest, acquisition: AcquisitionResult) -> None:
        self._store = store
        self._request = request
        self._claims = acquisition.claims
        self._acquisition = acquisition
        self._adapter_calls = 0
        self._adapter_call_log: list[str] = []
        self._released = False
        self._cancelled = False
        self._release_report: ReleaseReport | None = None

    @property
    def run_id(self) -> str:
        return self._request.run

    @property
    def claims(self) -> tuple[ResourceClaim, ...]:
        return self._claims

    @property
    def acquisition(self) -> AcquisitionResult:
        return self._acquisition

    @property
    def adapter_dispatch_bound(self) -> int:
        return self._request.adapter_dispatch_bound

    @property
    def adapter_calls(self) -> tuple[str, ...]:
        return tuple(self._adapter_call_log)

    @property
    def released(self) -> bool:
        return self._released

    @property
    def release_report(self) -> ReleaseReport | None:
        return self._release_report

    def cancel(self) -> None:
        """Mark the run cancelled; the terminal release records ``cancelled``."""
        self._cancelled = True

    def begin_adapter_call(self, action_id: str) -> int:
        """Charge one adapter dispatch against the claim's own finite bound.

        A lease that has expired refuses the call before the bound is charged, so
        an adapter retry loop cannot outlive the claim that authorized it.
        """
        if self._released:
            raise RunClaimError("claim_released", f"run {self.run_id!r} has already released its claims")
        action = _non_blank(action_id, "action_id")
        now = self._store._clock()
        expired = tuple(claim for claim in self._claims if claim.is_expired(now))
        if expired:
            # Record the observed expiry; the lease is already over.
            self._store._expire_run_claims(self.run_id, now)
            raise ClaimLeaseExpired(self.run_id, expired)
        attempted = self._adapter_calls + 1
        if attempted > self._request.adapter_dispatch_bound:
            self._store._record_adapter_bound_refusal(
                self.run_id, action_id=action, attempted=attempted, bound=self._request.adapter_dispatch_bound
            )
            raise AdapterDispatchBoundExceeded(self.run_id, attempted, self._request.adapter_dispatch_bound, action)
        self._adapter_calls = attempted
        self._adapter_call_log.append(action)
        return attempted

    def renew(self, *, extension_seconds: float | None = None) -> tuple[ResourceClaim, ...]:
        """Explicitly extend every claim the run holds; recorded in the journal."""
        if self._released:
            raise RunClaimError("claim_released", f"run {self.run_id!r} has already released its claims")
        renewed = self._store.renew(self.run_id, extension_seconds=extension_seconds)
        self._claims = renewed
        return renewed

    def release(self, terminal: RunTerminalState | None = None) -> ReleaseReport:
        """Release every claim and return the verified release evidence."""
        if self._released and self._release_report is not None:
            return self._release_report
        if terminal is None:
            terminal = RunTerminalState.CANCELLED if self._cancelled else RunTerminalState.COMPLETED
        if not isinstance(terminal, RunTerminalState):
            raise ResourceClaimError("invalid_terminal", "terminal must be a RunTerminalState")
        if self._cancelled and terminal is not RunTerminalState.CANCELLED:
            terminal = RunTerminalState.CANCELLED
        report = self._store.release(self.run_id, terminal=terminal)
        self._release_report = report
        self._released = True
        return report


class ClaimedRun:
    """Context manager: acquire atomically, yield the session, release verified.

    Refusal happens before the body runs, so a refused run executes no step.
    """

    def __init__(self, store: ResourceClaimStore, request: RunResourceRequest) -> None:
        self._store = store
        self._request = request
        self.session: ClaimSession | None = None
        self.release_report: ReleaseReport | None = None

    def __enter__(self) -> ClaimSession:
        result = self._store.acquire(self._request)
        if not result.granted or result.refusal is not None:
            refusal = result.refusal or ClaimRefusal(
                reason=ClaimRefusalReason.INVALID_REQUIREMENT,
                detail="claim store returned no grant and no refusal",
                requested_by_run_id=self._request.run,
            )
            raise ClaimRefusedError(refusal)
        self.session = ClaimSession(self._store, self._request, result)
        return self.session

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        if self.session is None:
            return False
        terminal = RunTerminalState.FAILED if exc_type is not None else None
        self.release_report = self.session.release(terminal)
        return False


class ResourceClaimStore:
    """Durable, cross-process claim store backed by an append-only journal."""

    def __init__(self, journal_path: Path, *, clock: Callable[[], datetime] | None = None) -> None:
        if not isinstance(journal_path, (Path, str)) or not str(journal_path).strip():
            raise ResourceClaimError("invalid_store", "journal_path must be a non-empty path")
        self.journal_path = Path(journal_path)
        self._lock_path = self.journal_path.with_name(f".{self.journal_path.name}.lock")
        self._clock = clock if clock is not None else _utc_now
        if not callable(self._clock):
            raise ResourceClaimError("invalid_store", "clock must be callable")

    # -- journal ---------------------------------------------------------- #

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            with exclusive_file_lock(self._lock_path):
                yield
        except OSError as error:
            raise ResourceClaimError("store_unavailable", f"claim journal could not be locked: {error}") from error

    def _read_events(self) -> list[dict[str, Any]]:
        if not self.journal_path.exists():
            return []
        try:
            size = self.journal_path.stat().st_size
        except OSError as error:
            raise ResourceClaimError("store_unavailable", f"cannot stat claim journal: {error}") from error
        if size > MAX_JOURNAL_BYTES:
            raise ResourceClaimError(
                "store_unavailable", f"claim journal is {size} bytes; the limit is {MAX_JOURNAL_BYTES}"
            )
        events: list[dict[str, Any]] = []
        try:
            with self.journal_path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError as error:
                        raise ResourceClaimError(
                            "corrupt_journal", f"claim journal line {line_number} is not valid JSON: {error}"
                        ) from error
                    if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                        raise ResourceClaimError(
                            "corrupt_journal", f"claim journal line {line_number} is not an event object"
                        )
                    events.append(event)
        except OSError as error:
            raise ResourceClaimError("store_unavailable", f"cannot read claim journal: {error}") from error
        return events

    def _replay(self, events: Sequence[dict[str, Any]]) -> dict[tuple[str, str], ResourceClaim]:
        active: dict[tuple[str, str], ResourceClaim] = {}
        for event in events:
            name = event.get("event")
            payload = event.get("payload")
            if not isinstance(payload, Mapping):
                raise ResourceClaimError("corrupt_journal", f"event {name!r} has no payload mapping")
            if name == "claim_requested":
                continue
            if name == "claim_refused":
                continue
            if name == "adapter_bound_refused":
                continue
            if name == "claim_granted":
                claims = payload.get("claims")
                if not isinstance(claims, list):
                    raise ResourceClaimError("corrupt_journal", "claim_granted is missing its claims list")
                for item in claims:
                    claim = ResourceClaim.from_dict(item)
                    active[claim.key] = claim
                continue
            if name == "claims_renewed":
                claims = payload.get("claims")
                if not isinstance(claims, list):
                    raise ResourceClaimError("corrupt_journal", "claims_renewed is missing its claims list")
                for item in claims:
                    claim = ResourceClaim.from_dict(item)
                    active[claim.key] = claim
                continue
            if name in {"claims_released", "claims_reclaimed", "claim_expired"}:
                claims = payload.get("claims")
                if not isinstance(claims, list):
                    raise ResourceClaimError("corrupt_journal", f"{name} is missing its claims list")
                for item in claims:
                    if not isinstance(item, Mapping) or "claim_id" not in item:
                        raise ResourceClaimError("corrupt_journal", f"{name} carries a malformed claim")
                    claim_id = item.get("claim_id")
                    kind = item.get("kind")
                    resource = item.get("resource")
                    if not isinstance(kind, str) or not isinstance(resource, str):
                        raise ResourceClaimError("corrupt_journal", f"{name} carries a claim without its key")
                    key = (kind, resource)
                    existing = active.get(key)
                    if existing is not None and existing.claim_id == claim_id:
                        del active[key]
                continue
            raise ResourceClaimError("corrupt_journal", f"unknown claim journal event: {name!r}")
        return active

    def _append_locked(
        self,
        events: Sequence[dict[str, Any]],
        specs: Sequence[Mapping[str, Any]],
        *,
        now: datetime,
    ) -> list[dict[str, Any]]:
        next_index = len(events)
        written: list[dict[str, Any]] = []
        lines: list[str] = []
        for offset, spec in enumerate(specs):
            event = {
                "event_id": f"resource-claim-{next_index + offset + 1:06d}",
                "event": spec["event"],
                "recorded_at": _iso(now),
                "payload": spec["payload"],
            }
            if "run_id" in spec:
                event["run_id"] = spec["run_id"]
            lines.append(json.dumps(event, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
            written.append(event)
        try:
            with self.journal_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.writelines(line + "\n" for line in lines)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            raise ResourceClaimError("store_unavailable", f"claim journal could not be appended: {error}") from error
        return written

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ResourceClaimError("invalid_clock", "claim store clock must return a timezone-aware datetime")
        return now.astimezone(UTC)

    # -- helpers ---------------------------------------------------------- #

    @staticmethod
    def _claims_for(active: Mapping[tuple[str, str], ResourceClaim], run_id: str) -> list[ResourceClaim]:
        return sorted(
            (claim for claim in active.values() if claim.run_id == run_id),
            key=lambda claim: (KIND_ORDER[claim.kind.value], claim.resource),
        )

    @staticmethod
    def _sorted_claims(claims: Iterable[ResourceClaim]) -> tuple[ResourceClaim, ...]:
        return tuple(sorted(claims, key=lambda claim: (KIND_ORDER[claim.kind.value], claim.resource, claim.run_id)))

    def active_claims(self, *, run_id: str | None = None) -> tuple[ResourceClaim, ...]:
        """Currently granted claims, from replay. Expiry is handled by acquire/recover."""
        with self._locked():
            events = self._read_events()
            active = self._replay(events)
        claims = active.values() if run_id is None else [claim for claim in active.values() if claim.run_id == run_id]
        return self._sorted_claims(claims)

    def journal_events(self) -> tuple[dict[str, Any], ...]:
        """Read-only view of the recorded claim lifecycle, for reviewer evidence."""
        with self._locked():
            return tuple(self._read_events())

    # -- acquire ---------------------------------------------------------- #

    def acquire(self, request: RunResourceRequest) -> AcquisitionResult:
        """Try to claim every declared resource or refuse the whole request."""
        if not isinstance(request, RunResourceRequest):
            raise ResourceClaimError("invalid_requirement", "request must be a RunResourceRequest")
        now = self._now()
        requested_by = request.run
        with self._locked():
            events = self._read_events()
            active = self._replay(events)

            # Expired claims are observably over. Reclaim them first and record it.
            expired = [claim for claim in active.values() if claim.is_expired(now)]
            if expired:
                ordered = self._sorted_claims(expired)
                written = self._append_locked(
                    events,
                    [
                        {
                            "event": "claim_expired",
                            "payload": {
                                "reason": ReclaimReason.LEASE_EXPIRED.value,
                                "claims": [claim.as_dict() for claim in ordered],
                            },
                        }
                    ],
                    now=now,
                )
                events = [*events, *written]
                for claim in ordered:
                    active.pop(claim.key, None)

            def refuse(
                reason: ClaimRefusalReason,
                detail: str,
                *,
                resource: ResourceRequirement | None = None,
                holder: ResourceClaim | None = None,
            ) -> AcquisitionResult:
                refusal = ClaimRefusal(
                    reason=reason,
                    detail=detail,
                    requested_by_run_id=requested_by,
                    resource=resource,
                    holder_run_id=holder.run_id if holder is not None else None,
                    holder_acquired_at=holder.acquired_at if holder is not None else None,
                    holder_expires_at=holder.expires_at if holder is not None else None,
                )
                wrote = self._append_locked(
                    events,
                    [
                        {"event": "claim_requested", "run_id": requested_by, "payload": request.as_dict()},
                        {
                            "event": "claim_refused",
                            "run_id": requested_by,
                            "payload": {"refusal": refusal.as_dict()},
                        },
                    ],
                    now=now,
                )
                return AcquisitionResult(
                    granted=False, run_id=requested_by, refusal=refusal, event_id=wrote[-1]["event_id"]
                )

            if request.has_duplicates():
                return refuse(
                    ClaimRefusalReason.DUPLICATE_REQUIREMENT,
                    "a resource requirement appears more than once; claims are all-or-nothing and never double-held",
                )
            if not request.is_canonically_ordered():
                expected = ", ".join(item.label for item in request.canonical_requirements())
                return refuse(
                    ClaimRefusalReason.OUT_OF_ORDER,
                    f"requirements must follow the fixed total acquisition order; expected order: {expected}",
                )

            for requirement in request.requirements:
                holder = active.get(requirement.key)
                if holder is not None:
                    if holder.run_id == requested_by:
                        detail = (
                            f"run {requested_by!r} already holds {requirement.label} since {_iso(holder.acquired_at)}; "
                            "renew the existing claim explicitly instead of re-acquiring"
                        )
                    else:
                        detail = (
                            f"{requirement.label} is held by run {holder.run_id!r} since {_iso(holder.acquired_at)} "
                            f"until {_iso(holder.expires_at)}; queuing is not permitted"
                        )
                    return refuse(
                        ClaimRefusalReason.HELD_BY_ACTIVE_RUN,
                        detail,
                        resource=requirement,
                        holder=holder,
                    )

            claims = tuple(
                ResourceClaim(
                    claim_id=f"claim:{requested_by}:{requirement.kind.value}:{requirement.resource}",
                    run_id=requested_by,
                    kind=requirement.kind,
                    resource=requirement.resource,
                    acquired_at=now,
                    expires_at=now + timedelta(seconds=request.lease_seconds),
                    lease_seconds=request.lease_seconds,
                    owner_pid=request.effective_owner_pid,
                )
                for requirement in request.requirements
            )
            wrote = self._append_locked(
                events,
                [
                    {"event": "claim_requested", "run_id": requested_by, "payload": request.as_dict()},
                    {
                        "event": "claim_granted",
                        "run_id": requested_by,
                        "payload": {
                            "claims": [claim.as_dict() for claim in claims],
                            "lease_seconds": request.lease_seconds,
                            "adapter_dispatch_bound": request.adapter_dispatch_bound,
                        },
                    },
                ],
                now=now,
            )
            return AcquisitionResult(granted=True, run_id=requested_by, claims=claims, event_id=wrote[-1]["event_id"])

    def claimed_run(self, request: RunResourceRequest) -> ClaimedRun:
        """Return a context manager that acquires before the body and releases after."""
        return ClaimedRun(self, request)

    # -- renew ------------------------------------------------------------ #

    def renew(self, run_id: str, *, extension_seconds: float | None = None) -> tuple[ResourceClaim, ...]:
        """Explicitly extend a live run's claims. An expired claim cannot be revived."""
        run = _non_blank(run_id, "run_id")
        requested_extension = (
            None
            if extension_seconds is None
            else _positive_seconds(extension_seconds, "extension_seconds", maximum=MAX_LEASE_SECONDS)
        )
        now = self._now()
        with self._locked():
            events = self._read_events()
            active = self._replay(events)
            held = self._claims_for(active, run)
            if not held:
                raise ResourceClaimError("no_active_claims", f"run {run!r} holds no active claims to renew")
            expired = [claim for claim in held if claim.is_expired(now)]
            if expired:
                self._append_locked(
                    events,
                    [
                        {
                            "event": "claim_expired",
                            "run_id": run,
                            "payload": {
                                "reason": ReclaimReason.LEASE_EXPIRED.value,
                                "claims": [claim.as_dict() for claim in expired],
                            },
                        }
                    ],
                    now=now,
                )
                raise ClaimLeaseExpired(run, tuple(expired))
            renewed: list[ResourceClaim] = []
            for claim in held:
                extension = requested_extension if requested_extension is not None else claim.lease_seconds
                new_expiry = now + timedelta(seconds=extension)
                if new_expiry <= claim.expires_at:
                    raise ResourceClaimError(
                        "renewal_not_extending",
                        f"renewal for {claim.label} must extend expiry beyond {_iso(claim.expires_at)}",
                    )
                renewed.append(
                    ResourceClaim(
                        claim_id=claim.claim_id,
                        run_id=claim.run_id,
                        kind=claim.kind,
                        resource=claim.resource,
                        acquired_at=claim.acquired_at,
                        expires_at=new_expiry,
                        lease_seconds=extension,
                        owner_pid=claim.owner_pid,
                        renewal_count=claim.renewal_count + 1,
                        last_renewed_at=now,
                    )
                )
            written = self._append_locked(
                events,
                [
                    {
                        "event": "claims_renewed",
                        "run_id": run,
                        "payload": {
                            "explicit": True,
                            "renewed_at": _iso(now),
                            "claims": [claim.as_dict() for claim in renewed],
                        },
                    }
                ],
                now=now,
            )
            del written
            return tuple(renewed)

    # -- release ---------------------------------------------------------- #

    def release(self, run_id: str, *, terminal: RunTerminalState = RunTerminalState.COMPLETED) -> ReleaseReport:
        """Release every claim a run holds and verify none remain."""
        run = _non_blank(run_id, "run_id")
        if not isinstance(terminal, RunTerminalState):
            raise ResourceClaimError("invalid_terminal", "terminal must be a RunTerminalState")
        now = self._now()
        with self._locked():
            events = self._read_events()
            active = self._replay(events)
            held = self._claims_for(active, run)
            if not held:
                return ReleaseReport(
                    run_id=run,
                    terminal=terminal,
                    released=(),
                    residual=(),
                    event_id=None,
                    verified=True,
                )
            written = self._append_locked(
                events,
                [
                    {
                        "event": "claims_released",
                        "run_id": run,
                        "payload": {
                            "terminal": terminal.value,
                            "released_at": _iso(now),
                            "claims": [claim.as_dict() for claim in held],
                        },
                    }
                ],
                now=now,
            )
            events = [*events, *written]
            residual = self._claims_for(self._replay(events), run)
            return ReleaseReport(
                run_id=run,
                terminal=terminal,
                released=tuple(held),
                residual=tuple(residual),
                event_id=written[-1]["event_id"],
                verified=not residual,
            )

    # -- restart recovery ------------------------------------------------- #

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    def recover_stale_claims(
        self,
        *,
        live_run_ids: Iterable[str] = (),
        now: datetime | None = None,
    ) -> RecoveryReport:
        """Reclaim claims whose lease expired or whose owning process is gone.

        Called after a restart. The reclaim is appended as a lifecycle event and
        never assumed silently; a live process's unexpired claim is left alone
        even when its run id is not in ``live_run_ids``.
        """
        live = {_non_blank(run, "live_run_ids") for run in live_run_ids}
        instant = self._now() if now is None else now
        if not isinstance(instant, datetime) or instant.tzinfo is None:
            raise ResourceClaimError("invalid_timestamp", "now must be a timezone-aware datetime")
        instant = instant.astimezone(UTC)
        with self._locked():
            events = self._read_events()
            active = self._replay(events)
            reclaimed: list[tuple[ResourceClaim, ReclaimReason]] = []
            for claim in self._sorted_claims(active.values()):
                if claim.is_expired(instant):
                    reclaimed.append((claim, ReclaimReason.LEASE_EXPIRED))
                elif claim.run_id in live:
                    continue
                elif not self._pid_alive(claim.owner_pid):
                    reclaimed.append((claim, ReclaimReason.OWNER_NOT_LIVE))
            event_id: str | None = None
            if reclaimed:
                ordered = self._sorted_claims(claim for claim, _ in reclaimed)
                reasons = {claim.claim_id: reason.value for claim, reason in reclaimed}
                written = self._append_locked(
                    events,
                    [
                        {
                            "event": "claims_reclaimed",
                            "run_id": None,
                            "payload": {
                                "reclaimed_at": _iso(instant),
                                "claims": [
                                    {
                                        **claim.as_dict(),
                                        "reclaim_reason": reasons[claim.claim_id],
                                    }
                                    for claim in ordered
                                ],
                            },
                        }
                    ],
                    now=instant,
                )
                event_id = written[-1]["event_id"]
                for claim in ordered:
                    active.pop(claim.key, None)
            remaining = self._sorted_claims(active.values())
            return RecoveryReport(reclaimed=tuple(reclaimed), remaining=remaining, event_id=event_id)

    # -- session support -------------------------------------------------- #

    def _expire_run_claims(self, run_id: str, now: datetime) -> tuple[ResourceClaim, ...]:
        with self._locked():
            events = self._read_events()
            active = self._replay(events)
            expired = [claim for claim in self._claims_for(active, run_id) if claim.is_expired(now)]
            if not expired:
                return ()
            written = self._append_locked(
                events,
                [
                    {
                        "event": "claim_expired",
                        "run_id": run_id,
                        "payload": {
                            "reason": ReclaimReason.LEASE_EXPIRED.value,
                            "claims": [claim.as_dict() for claim in expired],
                        },
                    }
                ],
                now=now,
            )
            del written
            return tuple(expired)

    def _record_adapter_bound_refusal(self, run_id: str, *, action_id: str, attempted: int, bound: int) -> str:
        now = self._now()
        with self._locked():
            events = self._read_events()
            written = self._append_locked(
                events,
                [
                    {
                        "event": "adapter_bound_refused",
                        "run_id": run_id,
                        "payload": {
                            "refused_at": _iso(now),
                            "action_id": action_id,
                            "attempted": attempted,
                            "adapter_dispatch_bound": bound,
                            "reason": "claim_adapter_bound_exceeded",
                        },
                    }
                ],
                now=now,
            )
            return written[-1]["event_id"]


__all__ = [
    "ACQUISITION_ORDER",
    "DEFAULT_ADAPTER_DISPATCH_BOUND",
    "DEFAULT_LEASE_SECONDS",
    "KIND_ORDER",
    "MAX_ADAPTER_DISPATCH_BOUND",
    "MAX_LEASE_SECONDS",
    "RESOURCE_CLAIM_VERSION",
    "AcquisitionResult",
    "AdapterDispatchBoundExceeded",
    "ClaimLeaseExpired",
    "ClaimRefusal",
    "ClaimRefusalReason",
    "ClaimRefusedError",
    "ClaimSession",
    "ClaimedRun",
    "ReclaimReason",
    "RecoveryReport",
    "ReleaseReport",
    "ResourceClaim",
    "ResourceClaimError",
    "ResourceClaimStore",
    "ResourceKind",
    "ResourceRequirement",
    "RunClaimError",
    "RunResourceRequest",
    "RunTerminalState",
]
