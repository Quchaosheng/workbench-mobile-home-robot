"""Optional phase-boundary trace recorder for RobotUseAgent runs.

The trace is local to Workbench: it records real monotonic timestamps around
the loop's existing phases and can export NDJSON.  It is not a measured
diagnosis, does not infer causality, and is empty when no trace sink is wired.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

AGENT_TRACE_PHASES = frozenset({"plan", "validate", "dispatch", "execute", "observe", "verify"})
_REQUIRED_KEYS = frozenset(
    {"run_id", "step_id", "action_id", "observation_id", "phase", "ts_ns", "end_ns", "pid"}
)
_OPTIONAL_KEYS = frozenset({"cpu"})


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and all(ord(char) >= 0x20 for char in value)


class AgentTraceRecorder:
    """In-memory trace sink; call ``write_ndjson`` to persist recorded events."""

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    @staticmethod
    def _validated(event: Mapping[str, object]) -> dict[str, object]:
        keys = set(event)
        if not _REQUIRED_KEYS <= keys or not keys <= (_REQUIRED_KEYS | _OPTIONAL_KEYS):
            raise ValueError("agent trace event has missing or unexpected fields")
        for name in ("run_id", "step_id", "action_id", "observation_id"):
            if not _valid_text(event[name]):
                raise ValueError(f"agent trace {name} must be a non-empty string without control characters")
        phase = event["phase"]
        if phase not in AGENT_TRACE_PHASES:
            raise ValueError(f"unsupported agent trace phase: {phase!r}")
        ts_ns, end_ns = event["ts_ns"], event["end_ns"]
        if type(ts_ns) is not int or type(end_ns) is not int or ts_ns < 0 or end_ns < ts_ns:
            raise ValueError("agent trace timestamps must be non-negative integers with end_ns >= ts_ns")
        pid = event["pid"]
        if type(pid) is not int or not 0 <= pid <= 2_147_483_647:
            raise ValueError("agent trace pid must be an integer in [0, 2147483647]")
        if "cpu" in event and (type(event["cpu"]) is not int or not 0 <= event["cpu"] <= 2_147_483_647):
            raise ValueError("agent trace cpu must be an integer in [0, 2147483647]")
        return dict(event)

    def __call__(self, event: Mapping[str, object]) -> None:
        self.events.append(self._validated(event))

    def write_ndjson(self, path: str | Path) -> int:
        """Write one JSON object per line; returns the number of events written."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as handle:
            for event in self.events:
                clean = self._validated(event)
                handle.write(json.dumps(clean, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        return len(self.events)
