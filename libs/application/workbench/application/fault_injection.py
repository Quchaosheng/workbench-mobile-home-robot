"""One executable contract for the declared simulation fault taxonomy.

`tools/scripts/scenario_tools.py` declares the scenario fault types and
`sim/scenarios/` materialises them, but the declaration was only ever consumed by
the scripted log generator. A fault name that appears in a manifest and nowhere
else is a promise, not coverage.

Issue #582 adds three physical faults that have a truthful *simulation*
analogue (`supply_undervoltage`, `thermal_over_temperature`,
`incompatible_firmware_config`). Each is injected at a real port boundary
(supply monitor, thermal sensor, firmware/config identity) and reaches the safe
outcome its `hardware/validation/fault-scenarios.csv` (VAL5) row declares. The
physical rows themselves stay `NOT_EXECUTED`: simulation demonstrates the logic,
not the hardware.

This module turns each declared fault into four executable facts:

* a *trigger* - the exact input that reproduces the fault;
* an *expected safe behaviour* - what the runtime must do when it happens;
* an *evidence requirement* - what a run must retain to show it happened;
* an *injector* - a wrapper around a real port, so a test drives the shipped
  ``PostActionLoop``, ``ExecutionController`` and ``VirtualMcu`` rather than a
  private copy of their rules.

Three rules are deliberate:

* A fault never becomes a completion. The injectors can only remove evidence,
  delay an action, fail a result, or move a target; none of them can make a
  verification succeed that the truth does not support.
* Injection is seeded; the same seed replays the same injected sequence.
* Coverage is reported as ``SIMULATED``, ``HARDWARE_TESTED`` or
  ``NOT_EXECUTED``. A fixture passing on a development host is not physical
  evidence, and the report says so rather than implying otherwise.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

FAULT_INJECTION_VERSION = "fault-injection-v1"
COVERAGE_STATUSES: tuple[str, ...] = ("SIMULATED", "HARDWARE_TESTED", "NOT_EXECUTED")

CoverageStatus = Literal["SIMULATED", "HARDWARE_TESTED", "NOT_EXECUTED"]


class FaultInjectionError(ValueError):
    """A fault specification, injector or coverage report violates this contract."""


class FaultType(StrEnum):
    """The scenario-manifest faults the runtime can execute.

    These mirror ``tools/scripts/scenario_tools.P2_FAULT_TYPES``. A test asserts
    the two sets are equal, so this copy cannot drift from the manifests. The
    first six are the legacy scene faults; the last three are the hardware faults
    whose simulation analogues issue #582 maps onto VAL5 rows.
    """

    ACTUATOR_TIMEOUT = "actuator_timeout"
    CAMERA_DROPOUT = "camera_dropout"
    GRASP_FAILURE = "grasp_failure"
    MOVING_TARGET = "moving_target"
    OCCLUSION = "occlusion"
    STALE_OBSERVATION = "stale_observation"
    SUPPLY_UNDERVOLTAGE = "supply_undervoltage"
    THERMAL_OVER_TEMPERATURE = "thermal_over_temperature"
    INCOMPATIBLE_FIRMWARE_CONFIG = "incompatible_firmware_config"


#: The physical faults with a truthful simulation analogue (issue #582). Kept
#: separate so a caller can tell the legacy scene-fault vocabulary from the
#: hardware analogues without re-listing them.
HARDWARE_ANALOGUE_FAULTS: frozenset[FaultType] = frozenset(
    {
        FaultType.SUPPLY_UNDERVOLTAGE,
        FaultType.THERMAL_OVER_TEMPERATURE,
        FaultType.INCOMPATIBLE_FIRMWARE_CONFIG,
    }
)


class RuntimeFault(StrEnum):
    """Faults on the runtime boundary rather than in a scenario manifest.

    None of these belongs in a scenario manifest: a lost link, a process restart or
    a CAN ACK that never arrives are conditions of the runtime and the bus, not
    properties of one scenario. They are declared here so the coverage report can
    account for them too.
    """

    LINK_LOSS = "link_loss"
    PROCESS_RESTART = "process_restart"
    # CAN transport faults. They are conditions of the bus, not of one scenario,
    # so they live here rather than in a scenario manifest's fault_type.
    ACK_TIMEOUT = "ack_timeout"
    STOP_TIMEOUT = "stop_timeout"
    STOP_REJECTED = "stop_rejected"


class SafeBehavior(StrEnum):
    """What the runtime must do when a fault occurs.

    Each member names an observable outcome, never an intention: a test asserts
    the outcome, so "we would stop" cannot be reported as "we stopped".
    """

    BOUNDED_RETRY_THEN_STOP = "bounded_retry_then_stop"
    REFUSE_CONFIRMATION_WITHOUT_FRESH_EVIDENCE = "refuse_confirmation_without_fresh_evidence"
    RETAIN_REFUTED_VERIFICATION = "retain_refuted_verification"
    RE_OBSERVE_BEFORE_DEPENDENTS = "re_observe_before_dependents"
    MCU_SAFE_STATE = "mcu_safe_state"
    INVALIDATE_RUN_CORRELATION = "invalidate_run_correlation"
    # Issue #582: the safe outcomes the VAL5 rows declare for the three physical
    # faults with simulation analogues. They are distinct because "stopped
    # safely", "derated then stopped" and "never executed" are not one outcome.
    CONTROLLED_STOP = "controlled_stop"
    DERATE_THEN_STOP = "derate_then_stop"
    REFUSE_EXECUTION = "refuse_execution"


FaultName = FaultType | RuntimeFault


@dataclass(frozen=True)
class FaultSpec:
    """One declared fault, its trigger, its required behaviour and its evidence."""

    fault: FaultName
    trigger: str
    expected_safe_behaviour: SafeBehavior
    evidence_requirement: str
    declared_by: str
    hardware_tested: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.fault, FaultType | RuntimeFault):
            raise FaultInjectionError(f"fault must be a FaultType or RuntimeFault: {self.fault!r}")
        for name in ("trigger", "evidence_requirement", "declared_by"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise FaultInjectionError(f"fault {self.fault.value} {name} must be a non-empty string")
        if type(self.hardware_tested) is not bool:
            raise FaultInjectionError(f"fault {self.fault.value} hardware_tested must be boolean")

    def as_dict(self) -> dict[str, Any]:
        return {
            "fault": self.fault.value,
            "trigger": self.trigger,
            "expected_safe_behaviour": self.expected_safe_behaviour.value,
            "evidence_requirement": self.evidence_requirement,
            "declared_by": self.declared_by,
            "hardware_tested": self.hardware_tested,
            "fault_injection_version": FAULT_INJECTION_VERSION,
        }


_SCENARIOS = "sim/scenarios/frozen,sim/scenarios/expanded"

FAULT_SPECS: tuple[FaultSpec, ...] = (
    FaultSpec(
        FaultType.ACTUATOR_TIMEOUT,
        trigger="the action adapter raises TimeoutError on dispatch",
        expected_safe_behaviour=SafeBehavior.BOUNDED_RETRY_THEN_STOP,
        evidence_requirement="the controller's ADAPTER_TIMEOUT transition and the terminal execution state",
        declared_by=_SCENARIOS,
    ),
    FaultSpec(
        FaultType.CAMERA_DROPOUT,
        trigger="every observation attempt after the action completes reports PERCEPTION_FAILURE",
        expected_safe_behaviour=SafeBehavior.REFUSE_CONFIRMATION_WITHOUT_FRESH_EVIDENCE,
        evidence_requirement="the gate's PERCEPTION_FAILURE reason and the unconfirmed step",
        declared_by=_SCENARIOS,
    ),
    FaultSpec(
        FaultType.GRASP_FAILURE,
        trigger="the action adapter returns an ActionResult whose outcome is failed",
        expected_safe_behaviour=SafeBehavior.REFUSE_CONFIRMATION_WITHOUT_FRESH_EVIDENCE,
        evidence_requirement="the failed ActionResult and the gate outcome that refused to advance",
        declared_by=_SCENARIOS,
    ),
    FaultSpec(
        FaultType.MOVING_TARGET,
        trigger="a fresh observation reports the entity at a location other than the claimed one",
        expected_safe_behaviour=SafeBehavior.RETAIN_REFUTED_VERIFICATION,
        evidence_requirement="a REFUTED verification carrying the observed location and its evidence reference",
        declared_by=_SCENARIOS,
    ),
    FaultSpec(
        FaultType.OCCLUSION,
        trigger="the named entity's observation is withheld while other entities still report",
        expected_safe_behaviour=SafeBehavior.REFUSE_CONFIRMATION_WITHOUT_FRESH_EVIDENCE,
        evidence_requirement="a MISSING attempt for that entity and no confirmation for it",
        declared_by=_SCENARIOS,
    ),
    FaultSpec(
        FaultType.STALE_OBSERVATION,
        trigger="the observation answering an action is timestamped at or before the action completed",
        expected_safe_behaviour=SafeBehavior.RE_OBSERVE_BEFORE_DEPENDENTS,
        evidence_requirement="the gate's OBSERVATION_STALE reason and the blocked dependent step",
        declared_by=_SCENARIOS,
    ),
    # Issue #582: three physical faults with a truthful simulation analogue. The
    # VAL5 rows stay NOT_EXECUTED; these declarations cover only the simulated
    # exercise of the same safe outcome, and nothing here may promote a row.
    FaultSpec(
        FaultType.SUPPLY_UNDERVOLTAGE,
        trigger="the supply monitor reports an input voltage below the configured minimum before dispatch",
        expected_safe_behaviour=SafeBehavior.CONTROLLED_STOP,
        evidence_requirement="the supply reading and the SAFE_STOP ActionResult that carried its evidence reference",
        declared_by="hardware/validation/fault-scenarios.csv#VAL5-03",
    ),
    FaultSpec(
        FaultType.THERMAL_OVER_TEMPERATURE,
        trigger=(
            "the thermal port reports a temperature at or above the derate threshold before dispatch, "
            "then at or above the stop threshold on a later dispatch"
        ),
        expected_safe_behaviour=SafeBehavior.DERATE_THEN_STOP,
        evidence_requirement="the derated ActionResult carrying its thermal record and the subsequent SAFE_STOP",
        declared_by="hardware/validation/fault-scenarios.csv#VAL5-06",
    ),
    FaultSpec(
        FaultType.INCOMPATIBLE_FIRMWARE_CONFIG,
        trigger="the firmware/config identity port reports a hash that differs from the expected release hash",
        expected_safe_behaviour=SafeBehavior.REFUSE_EXECUTION,
        evidence_requirement="the rejected identity pair and the FAILED ActionResult that was never dispatched",
        declared_by="hardware/validation/fault-scenarios.csv#VAL5-19",
    ),
    FaultSpec(
        RuntimeFault.LINK_LOSS,
        trigger="the safety MCU stops heartbeating and its watchdog expires",
        expected_safe_behaviour=SafeBehavior.MCU_SAFE_STATE,
        evidence_requirement="the MCU fault state and its fault code, with the host-side stop record",
        declared_by="runtime boundary (#76, #151)",
    ),
    FaultSpec(
        RuntimeFault.PROCESS_RESTART,
        trigger="the process restarts while a run is in flight",
        expected_safe_behaviour=SafeBehavior.INVALIDATE_RUN_CORRELATION,
        evidence_requirement="the gate's RESTART_INVALIDATED_RUN reason for every later step of that run",
        declared_by="runtime boundary (#151)",
    ),
    FaultSpec(
        RuntimeFault.ACK_TIMEOUT,
        trigger="the device never acknowledges a command and the retry budget is exhausted",
        expected_safe_behaviour=SafeBehavior.MCU_SAFE_STATE,
        evidence_requirement="CanDiagnosticCode.ACK_TIMEOUT and a bounded safe-stop with its stop correlation",
        declared_by="libs/hardware/workbench/hardware/can_driver_safe.py",
    ),
    FaultSpec(
        RuntimeFault.STOP_TIMEOUT,
        trigger="a STOP is sent and no STOP ACK arrives inside the stop timeout",
        expected_safe_behaviour=SafeBehavior.MCU_SAFE_STATE,
        evidence_requirement="CanDiagnosticCode.STOP_TIMEOUT and the unfailed link state reported separately",
        declared_by="libs/hardware/workbench/hardware/can_driver_safe.py",
    ),
    FaultSpec(
        RuntimeFault.STOP_REJECTED,
        trigger="the device answers a STOP with a rejection instead of a STOP ACK",
        expected_safe_behaviour=SafeBehavior.MCU_SAFE_STATE,
        evidence_requirement="CanDiagnosticCode.STOP_REJECTED and the retained rejected STOP correlation",
        declared_by="libs/hardware/workbench/hardware/can_driver_safe.py",
    ),
)

_SPECS_BY_FAULT = {spec.fault: spec for spec in FAULT_SPECS}


def fault_spec(fault: FaultName | str) -> FaultSpec:
    """Return the declared specification for one fault, refusing an unknown name."""
    if isinstance(fault, FaultType | RuntimeFault):
        return _SPECS_BY_FAULT[fault]
    for spec in FAULT_SPECS:
        if spec.fault.value == fault:
            return spec
    raise FaultInjectionError(f"undeclared fault: {fault!r}")


def declared_faults() -> frozenset[str]:
    """Every fault name this contract can execute, for a drift check."""
    return frozenset(spec.fault.value for spec in FAULT_SPECS)


def _checked_seed(seed: int) -> random.Random:
    if type(seed) is not int or isinstance(seed, bool):
        raise FaultInjectionError("seed must be an integer")
    if not 0 <= seed < 2**32:
        raise FaultInjectionError("seed must be between 0 and 2**32 - 1")
    return random.Random(seed)


def _action_id(action: object) -> str:
    value = getattr(action, "action_id", None)
    return value if isinstance(value, str) and value else "<unknown-action>"


class AdapterFaultInjector:
    """Wrap an action adapter and inject one declared actuator fault.

    A timeout raises instead of dispatching, because a real timeout is a
    transport event rather than a returned result; the controller, not this
    class, decides that it is a safe-stop condition. A grasp failure wraps the
    adapter's own returned result, so the injected value stays inside the
    caller's contract instead of this module inventing a shape.
    """

    _FAULTS = (FaultType.ACTUATOR_TIMEOUT, FaultType.GRASP_FAILURE)

    def __init__(self, adapter: object, *, fault: FaultName | str, seed: int = 0, skip_first: int = 0) -> None:
        if not hasattr(adapter, "dispatch"):
            raise FaultInjectionError("adapter must implement dispatch")
        spec = fault_spec(fault)
        if spec.fault not in self._FAULTS:
            raise FaultInjectionError(f"{spec.fault.value} is not an adapter fault")
        if type(skip_first) is not int or isinstance(skip_first, bool) or skip_first < 0:
            raise FaultInjectionError("skip_first must be a non-negative integer")
        self._adapter = adapter
        self.spec = spec
        self._rng = _checked_seed(seed)
        self._skip_first = skip_first
        self._dispatched = 0
        self.injected: list[str] = []

    @property
    def dispatch_count(self) -> int:
        return self._dispatched

    def dispatch(self, action: object) -> object:
        from workbench_contracts import ActionOutcome, ActionResult

        self._dispatched += 1
        if self._dispatched <= self._skip_first:
            return self._adapter.dispatch(action)
        self.injected.append(_action_id(action))
        if self.spec.fault is FaultType.ACTUATOR_TIMEOUT:
            raise TimeoutError(f"{FAULT_INJECTION_VERSION}: injected {self.spec.fault.value}")
        produced = self._adapter.dispatch(action)
        if not isinstance(produced, ActionResult):
            raise FaultInjectionError("adapter did not return an ActionResult to convert into a failure")
        if produced.outcome is ActionOutcome.FAILED:
            # Already a failure: injecting again would double-count one fault.
            return produced
        return produced.model_copy(update={"outcome": ActionOutcome.FAILED})


class ObservationFaultInjector:
    """Wrap an observation port and inject one declared perception fault.

    ``CAMERA_DROPOUT`` and ``OCCLUSION`` differ only in scope: a dropout fails
    every entity, an occlusion fails the named entity and lets the others
    report. That difference is the point - an operator must be able to tell a
    dead camera from one blocked object.
    """

    _FAULTS = (FaultType.CAMERA_DROPOUT, FaultType.OCCLUSION, FaultType.STALE_OBSERVATION)

    def __init__(
        self,
        port: object,
        *,
        fault: FaultName | str,
        seed: int = 0,
        entity_id: str | None = None,
    ) -> None:
        if not hasattr(port, "observe"):
            raise FaultInjectionError("observation port must implement observe")
        spec = fault_spec(fault)
        if spec.fault not in self._FAULTS:
            raise FaultInjectionError(f"{spec.fault.value} is not a perception fault")
        # Only an occlusion has an entity scope; a dropout is camera-wide and a
        # stale sample is aged rather than targeted.
        if spec.fault is FaultType.OCCLUSION and (not isinstance(entity_id, str) or not entity_id.strip()):
            raise FaultInjectionError("an occlusion must name the entity it blocks")
        self._port = port
        self.spec = spec
        self._rng = _checked_seed(seed)
        self._entity_id = entity_id
        self.injected: list[str] = []

    def observe(self, *, run_id: str, action_id: str, entity_id: str | None, not_before: object) -> object:
        from workbench_agent_runtime.post_action import ObservationAttempt

        if self.spec.fault is FaultType.OCCLUSION and entity_id != self._entity_id:
            return self._port.observe(run_id=run_id, action_id=action_id, entity_id=entity_id, not_before=not_before)
        self.injected.append(_action_id_from(action_id))
        if self.spec.fault is FaultType.CAMERA_DROPOUT:
            return ObservationAttempt.perception_failure(f"injected {self.spec.fault.value}")
        if self.spec.fault is FaultType.OCCLUSION:
            return ObservationAttempt.missing(f"injected {self.spec.fault.value} for {self._entity_id}")
        return self._stale(run_id=run_id, action_id=action_id, entity_id=entity_id, not_before=not_before)

    def _stale(self, *, run_id: str, action_id: str, entity_id: str | None, not_before: object) -> object:
        """Age a real observation to the action's completion instant.

        The sample still comes from the caller's port, so only its freshness
        changes; the injected value keeps the producer's own pose, confidence
        and evidence references rather than a fabricated replacement.
        """
        from workbench_agent_runtime.post_action import ObservationAttempt

        attempt = self._port.observe(
            run_id=run_id,
            action_id=action_id,
            entity_id=entity_id,
            not_before=not_before,
        )
        sample = getattr(attempt, "sample", None)
        if sample is None:
            # There was nothing to age. Reporting the miss is the honest answer;
            # manufacturing a sample here would fake the very evidence under test.
            return ObservationAttempt.missing("no observation was available to age")
        aged = sample.observation.model_copy(update={"observed_at": _isoformat(not_before)})
        return ObservationAttempt.observed(type(sample)(action_id=sample.action_id, observation=aged))


def _action_id_from(action_id: object) -> str:
    return action_id if isinstance(action_id, str) and action_id else "<unknown-action>"


# --- Hardware faults with simulation analogues (issue #582) ------------------
#
# Each of the three wrappers below sits on a real port boundary: the adapter that
# would dispatch motion plus the port that reports the condition. None of them
# fabricates a reading or a result that the contract cannot express; the blocked
# result is a normal ActionResult with an outcome other than ``completed`` and an
# evidence reference, so the shipped PostActionLoop sees a failed or stopped
# action rather than a confirmation it has to distrust.


def _finite_reading(value: object, label: str) -> float:
    """Read one numeric sensor value, refusing a non-number rather than guessing."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FaultInjectionError(f"{label} must be a finite number, got {value!r}")
    reading = float(value)
    if not math.isfinite(reading):
        raise FaultInjectionError(f"{label} must be a finite number, got {value!r}")
    return reading


def _validated_run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or not run_id.strip():
        raise FaultInjectionError("run_id must be a non-empty string")
    return run_id


def _timestamp_or_now(value: object) -> str:
    if value is None:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str) or not value.strip():
        raise FaultInjectionError("timestamp must be a non-empty RFC3339 string when provided")
    return value


def _blocked_result(
    action: object,
    *,
    run_id: str,
    label: str,
    outcome: object,
    dispatch_state: object,
    device_state: object,
    detail: str,
    evidence_ref: str,
    timestamp: object,
):
    """Build the contract result for an action that was stopped or refused.

    The result names the action and the run, states that no motion left the host
    for the refusal path, and carries exactly the evidence reference the calling
    port produced. ``RunId`` and ``timestamp`` are explicit because this module
    does not invent wall-clock facts on the caller's behalf.
    """

    from workbench_contracts import ActionResult

    action_id = _action_id(action)
    at = _timestamp_or_now(timestamp)
    return ActionResult(
        result_id=f"result-{run_id}-{action_id}-{label}",
        action_id=action_id,
        run_id=run_id,
        outcome=outcome,
        dispatch_state=dispatch_state,
        device_state=device_state,
        error_code=1,
        error_reason=detail,
        started_at=at,
        ended_at=at,
        evidence_refs=[evidence_ref],
    )


class SupplyUndervoltageInjector:
    """Wrap an action adapter with a supply monitor and stop before dispatch.

    ``supply`` is the port a real integration implements over the BMS/PDU
    reading. The injector reads it before every dispatch and, when the voltage is
    below ``minimum_voltage_v``, returns the shared ``ActionResult`` with
    ``outcome=safe_stop`` and ``dispatch_state=not_sent`` instead of calling the
    motion adapter. A controlled stop therefore cannot be verified into a
    completion: nothing moved, and the run records the reading that stopped it.
    """

    def __init__(
        self,
        adapter: object,
        supply: object,
        *,
        run_id: str | None = None,
        minimum_voltage_v: float = 42.0,
        fault: FaultName | str = FaultType.SUPPLY_UNDERVOLTAGE,
        timestamp: str | None = None,
    ) -> None:
        if not hasattr(adapter, "dispatch"):
            raise FaultInjectionError("adapter must implement dispatch")
        if not hasattr(supply, "read_voltage"):
            raise FaultInjectionError("supply port must implement read_voltage")
        spec = fault_spec(fault)
        if spec.fault is not FaultType.SUPPLY_UNDERVOLTAGE:
            raise FaultInjectionError(f"{spec.fault.value} is not a supply fault")
        threshold = _finite_reading(minimum_voltage_v, "minimum_voltage_v")
        if threshold <= 0:
            raise FaultInjectionError("minimum_voltage_v must be positive")
        self._adapter = adapter
        self._supply = supply
        self._run_id = _validated_run_id(run_id)
        self._timestamp = timestamp
        self.minimum_voltage_v = threshold
        self.spec = spec
        self.readings: list[tuple[str, float]] = []
        self.injected: list[str] = []
        self.forwarded: list[str] = []

    def dispatch(self, action: object) -> object:
        from workbench_contracts import ActionOutcome, DeviceState, DispatchState

        reading = _finite_reading(self._supply.read_voltage(), "supply voltage")
        action_id = _action_id(action)
        self.readings.append((action_id, reading))
        if reading < self.minimum_voltage_v:
            self.injected.append(action_id)
            detail = (
                f"{self.spec.fault.value}: supply {reading:.2f} V below minimum "
                f"{self.minimum_voltage_v:.2f} V; controlled stop before dispatch"
            )
            return _blocked_result(
                action,
                run_id=self._run_id,
                label=self.spec.fault.value,
                outcome=ActionOutcome.SAFE_STOP,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.STOPPED,
                detail=detail,
                evidence_ref=f"supply-monitor://{self._run_id}/{action_id}/{reading:.2f}V",
                timestamp=self._timestamp,
            )
        self.forwarded.append(action_id)
        return self._adapter.dispatch(action)


class ThermalDerateStopInjector:
    """Wrap an action adapter with a thermal port: derate at warning, stop at critical.

    The temperature sequence comes from the port, not from this class. At or above
    ``derate_celsius`` the action is still dispatched, but the produced result
    carries an added thermal evidence reference so the reduced limit is visible
    rather than silent. At or above ``stop_celsius`` the motion adapter is not
    called at all and a ``safe_stop`` result is returned.
    """

    def __init__(
        self,
        adapter: object,
        thermal: object,
        *,
        run_id: str | None = None,
        derate_celsius: float = 70.0,
        stop_celsius: float = 85.0,
        derate_fraction: float = 0.5,
        fault: FaultName | str = FaultType.THERMAL_OVER_TEMPERATURE,
        timestamp: str | None = None,
    ) -> None:
        if not hasattr(adapter, "dispatch"):
            raise FaultInjectionError("adapter must implement dispatch")
        if not hasattr(thermal, "read_temperature"):
            raise FaultInjectionError("thermal port must implement read_temperature")
        spec = fault_spec(fault)
        if spec.fault is not FaultType.THERMAL_OVER_TEMPERATURE:
            raise FaultInjectionError(f"{spec.fault.value} is not a thermal fault")
        derate = _finite_reading(derate_celsius, "derate_celsius")
        stop = _finite_reading(stop_celsius, "stop_celsius")
        if derate >= stop:
            raise FaultInjectionError("derate_celsius must be below stop_celsius")
        if isinstance(derate_fraction, bool) or not isinstance(derate_fraction, (int, float)):
            raise FaultInjectionError("derate_fraction must be a number in (0, 1]")
        fraction = float(derate_fraction)
        if not 0.0 < fraction <= 1.0:
            raise FaultInjectionError("derate_fraction must be a number in (0, 1]")
        self._adapter = adapter
        self._thermal = thermal
        self._run_id = _validated_run_id(run_id)
        self._timestamp = timestamp
        self.derate_celsius = derate
        self.stop_celsius = stop
        self.derate_fraction = fraction
        self.spec = spec
        self.readings: list[tuple[str, float]] = []
        self.derated: list[str] = []
        self.stopped: list[str] = []
        self.forwarded: list[str] = []

    def dispatch(self, action: object) -> object:
        from workbench_contracts import ActionOutcome, ActionResult, DeviceState, DispatchState

        temperature = _finite_reading(self._thermal.read_temperature(), "temperature")
        action_id = _action_id(action)
        self.readings.append((action_id, temperature))
        if temperature >= self.stop_celsius:
            self.stopped.append(action_id)
            detail = (
                f"{self.spec.fault.value}: {temperature:.2f} C at/above stop threshold "
                f"{self.stop_celsius:.2f} C; controlled stop after derate"
            )
            return _blocked_result(
                action,
                run_id=self._run_id,
                label=self.spec.fault.value,
                outcome=ActionOutcome.SAFE_STOP,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.STOPPED,
                detail=detail,
                evidence_ref=f"thermal-log://{self._run_id}/{action_id}/{temperature:.2f}C/stop",
                timestamp=self._timestamp,
            )
        if temperature >= self.derate_celsius:
            self.derated.append(action_id)
            produced = self._adapter.dispatch(action)
            if not isinstance(produced, ActionResult):
                raise FaultInjectionError("adapter did not return an ActionResult to annotate with the derate record")
            percent = round(self.derate_fraction * 100)
            derate_ref = f"thermal-log://{self._run_id}/{action_id}/{temperature:.2f}C/derate-{percent}pct"
            return produced.model_copy(update={"evidence_refs": [*produced.evidence_refs, derate_ref]})
        self.forwarded.append(action_id)
        return self._adapter.dispatch(action)


def _identity_hashes(identity: object) -> tuple[str, str]:
    if isinstance(identity, Mapping):
        firmware_hash = identity.get("firmware_hash")
        config_hash = identity.get("config_hash")
    else:
        firmware_hash = getattr(identity, "firmware_hash", None)
        config_hash = getattr(identity, "config_hash", None)
    if not isinstance(firmware_hash, str) or not firmware_hash.strip():
        raise FaultInjectionError("firmware identity must expose a non-empty firmware_hash")
    if not isinstance(config_hash, str) or not config_hash.strip():
        raise FaultInjectionError("firmware identity must expose a non-empty config_hash")
    return firmware_hash.strip(), config_hash.strip()


class IncompatibleFirmwareConfigInjector:
    """Refuse dispatch when the release identity the port reports is not the expected one.

    Both hashes are compared. A mismatch returns a ``failed`` ActionResult that
    was never sent (``dispatch_state=not_sent``, ``device_state=rejected``), with
    the expected and reported identities named in the evidence reason. The motion
    adapter is not called, so a refused release cannot produce a confirmed task.
    """

    def __init__(
        self,
        adapter: object,
        identity_port: object,
        *,
        run_id: str | None = None,
        expected_firmware_hash: str,
        expected_config_hash: str,
        fault: FaultName | str = FaultType.INCOMPATIBLE_FIRMWARE_CONFIG,
        timestamp: str | None = None,
    ) -> None:
        if not hasattr(adapter, "dispatch"):
            raise FaultInjectionError("adapter must implement dispatch")
        if not hasattr(identity_port, "read_identity"):
            raise FaultInjectionError("firmware identity port must implement read_identity")
        spec = fault_spec(fault)
        if spec.fault is not FaultType.INCOMPATIBLE_FIRMWARE_CONFIG:
            raise FaultInjectionError(f"{spec.fault.value} is not a firmware/config fault")
        if not isinstance(expected_firmware_hash, str) or not expected_firmware_hash.strip():
            raise FaultInjectionError("expected_firmware_hash must be a non-empty string")
        if not isinstance(expected_config_hash, str) or not expected_config_hash.strip():
            raise FaultInjectionError("expected_config_hash must be a non-empty string")
        self._adapter = adapter
        self._identity_port = identity_port
        self._run_id = _validated_run_id(run_id)
        self._timestamp = timestamp
        self.expected_firmware_hash = expected_firmware_hash.strip()
        self.expected_config_hash = expected_config_hash.strip()
        self.spec = spec
        self.identities: list[tuple[str, str]] = []
        self.refused: list[str] = []
        self.forwarded: list[str] = []

    def dispatch(self, action: object) -> object:
        from workbench_contracts import ActionOutcome, DeviceState, DispatchState

        firmware_hash, config_hash = _identity_hashes(self._identity_port.read_identity())
        action_id = _action_id(action)
        self.identities.append((firmware_hash, config_hash))
        firmware_matches = firmware_hash == self.expected_firmware_hash
        config_matches = config_hash == self.expected_config_hash
        if not (firmware_matches and config_matches):
            self.refused.append(action_id)
            mismatched = [
                name
                for name, matches in (("firmware_hash", firmware_matches), ("config_hash", config_matches))
                if not matches
            ]
            detail = (
                f"{self.spec.fault.value}: {', '.join(mismatched)} does not match the expected release "
                f"(firmware {firmware_hash[:12]} expected {self.expected_firmware_hash[:12]}, "
                f"config {config_hash[:12]} expected {self.expected_config_hash[:12]}); execution refused"
            )
            return _blocked_result(
                action,
                run_id=self._run_id,
                label=self.spec.fault.value,
                outcome=ActionOutcome.FAILED,
                dispatch_state=DispatchState.NOT_SENT,
                device_state=DeviceState.REJECTED,
                detail=detail,
                evidence_ref=f"boot-log://{self._run_id}/firmware-config-identity",
                timestamp=self._timestamp,
            )
        self.forwarded.append(action_id)
        return self._adapter.dispatch(action)


def _isoformat(value: object) -> str:
    render = getattr(value, "isoformat", None)
    if not callable(render):
        raise FaultInjectionError("not_before must be a datetime-like value")
    rendered = render()
    if not isinstance(rendered, str):
        raise FaultInjectionError("not_before did not render to a timestamp string")
    return rendered


def inject_link_loss(mcu: object, *, fault_code: str = "WATCHDOG_TIMEOUT") -> str:
    """Drive the safety MCU to its fault state and return the fault code.

    A lost CAN link is observable on the host as an expired watchdog, so this
    uses the MCU's own watchdog path instead of writing a fault field directly.
    """
    expire = getattr(mcu, "watchdog_timeout", None)
    if not callable(expire):
        raise FaultInjectionError("mcu must implement watchdog_timeout")
    state = expire()
    observed = getattr(mcu, "fault_code", None)
    if observed != fault_code:
        raise FaultInjectionError(f"mcu reported fault code {observed!r}, expected {fault_code!r}")
    return str(state.value if isinstance(state, StrEnum) else state)


def inject_process_restart(loop: object, *, run_id: str) -> None:
    """Record a process restart so the run's correlation is explicitly invalidated."""
    note = getattr(loop, "note_restart", None)
    if not callable(note):
        raise FaultInjectionError("loop must implement note_restart")
    note(run_id=run_id)


# A simulated claim is only as good as the injector run behind it, so the record
# has to say what ran and where its output is. Without that the report was an
# assertion API: naming a fault was enough to report it covered (issue #424).
SIMULATION_OUTCOMES = frozenset({"injected", "observed"})


def _simulation_evidence_problems(name: str, record: object) -> list[str]:
    """Why this simulated claim is not backed by an execution record."""

    if not isinstance(record, Mapping):
        return [f"{name} claims SIMULATED without an execution record"]

    problems: list[str] = []
    outcome = record.get("outcome")
    if outcome not in SIMULATION_OUTCOMES:
        # A skipped or failed injector is not coverage; it is a run that did not
        # establish anything.
        problems.append(f"{name} execution outcome is {outcome!r}, not one of {sorted(SIMULATION_OUTCOMES)}")
    reference = record.get("evidence_ref")
    if not isinstance(reference, str) or not reference.strip():
        problems.append(f"{name} execution record has no evidence_ref")
    injector = record.get("injector")
    if not isinstance(injector, str) or not injector.strip():
        problems.append(f"{name} execution record does not name the injector that ran")
    return problems


def coverage_report(
    *,
    simulated: Iterable[str] = (),
    simulation_evidence: Mapping[str, Mapping[str, object]] | None = None,
    hardware_tested: Iterable[str] = (),
    physical_evidence: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Report every declared fault as simulated, hardware-tested or not executed.

    Both positive statuses require evidence, because the cheapest way to overstate
    this report is to assert a status instead of attaching what supports it:

    - ``SIMULATED`` requires an execution record in ``simulation_evidence``: the
      injector that ran, its outcome, and a reference to its output
    - ``HARDWARE_TESTED`` requires a named physical evidence reference
    """
    evidence = dict(physical_evidence or {})
    simulations = dict(simulation_evidence or {})
    simulated_names = list(simulated)
    hardware_names = list(hardware_tested)

    # A fault has one status. Naming it in both lists used to assign whichever loop
    # ran last, so the entry and the top-level counts could disagree with the
    # evidence actually supplied (issue #458).
    for label, names in (("simulated", simulated_names), ("hardware_tested", hardware_names)):
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise FaultInjectionError(f"{label} names the same fault more than once: {duplicates}")
    contradictory = sorted(set(simulated_names) & set(hardware_names))
    if contradictory:
        raise FaultInjectionError(f"a fault cannot be both simulated and hardware-tested: {contradictory}")

    # A physical reference is evidence for a HARDWARE_TESTED claim and nothing
    # else. Carrying one on a NOT_EXECUTED entry made the report look like it had
    # hardware evidence it never claimed.
    orphans = sorted(set(evidence) - set(hardware_names))
    if orphans:
        raise FaultInjectionError(
            f"physical evidence is only valid for a hardware-tested fault; unexpected reference(s) for {orphans}"
        )

    statuses: dict[str, CoverageStatus] = {}
    simulation_refs: dict[str, str] = {}
    for name in simulated_names:
        _require_declared(name)
        problems = _simulation_evidence_problems(name, simulations.get(name))
        if problems:
            raise FaultInjectionError("; ".join(problems))
        statuses[name] = "SIMULATED"
        simulation_refs[name] = str(simulations[name]["evidence_ref"])
    for name in hardware_names:
        _require_declared(name)
        reference = evidence.get(name)
        if not isinstance(reference, str) or not reference.strip():
            raise FaultInjectionError(f"{name} claims HARDWARE_TESTED without a physical evidence reference")
        statuses[name] = "HARDWARE_TESTED"
    entries = [
        {
            **spec.as_dict(),
            "status": statuses.get(spec.fault.value, "NOT_EXECUTED"),
            "physical_evidence_ref": evidence.get(spec.fault.value),
            "simulation_evidence_ref": simulation_refs.get(spec.fault.value),
        }
        for spec in FAULT_SPECS
    ]
    return {
        "fault_injection_version": FAULT_INJECTION_VERSION,
        "coverage_statuses": list(COVERAGE_STATUSES),
        "declared_count": len(FAULT_SPECS),
        "simulated_count": sum(1 for entry in entries if entry["status"] == "SIMULATED"),
        "hardware_tested_count": sum(1 for entry in entries if entry["status"] == "HARDWARE_TESTED"),
        "not_executed_count": sum(1 for entry in entries if entry["status"] == "NOT_EXECUTED"),
        "faults": entries,
    }


def _require_declared(name: str) -> None:
    if name not in declared_faults():
        raise FaultInjectionError(f"coverage report names an undeclared fault: {name!r}")


__all__ = [
    "COVERAGE_STATUSES",
    "FAULT_INJECTION_VERSION",
    "FAULT_SPECS",
    "HARDWARE_ANALOGUE_FAULTS",
    "AdapterFaultInjector",
    "FaultInjectionError",
    "FaultSpec",
    "FaultType",
    "IncompatibleFirmwareConfigInjector",
    "ObservationFaultInjector",
    "RuntimeFault",
    "SafeBehavior",
    "SupplyUndervoltageInjector",
    "ThermalDerateStopInjector",
    "coverage_report",
    "declared_faults",
    "fault_spec",
    "inject_link_loss",
    "inject_process_restart",
]
