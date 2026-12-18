"""Explicit execution modes for the local RUA / CUA Console.

The console is a development harness, not a production robot controller.  The
default mode makes the simulated backend visible in every response and in the
health payload so a caller cannot mistake it for real hardware/LLM evidence.
"""
from __future__ import annotations

import os

CONSOLE_MODES = ("dev-sim", "production")
DEFAULT_MODE = "dev-sim"
_ENV_VAR = "RUA_CONSOLE_MODE"

# Known production blockers.  They are gates, not warnings: a mode that still
# lists blockers must refuse to report ok or start the server.
PRODUCTION_BLOCKERS = (
    "Workbench provider is a deterministic ScriptedProvider, not a reviewed production model",
    "Workbench executor/observer is the deterministic ConsoleWorld, not real perception/actuator hardware",
    "det SkillRuntime is single-threaded and non-persistent; runner backend only accepts start/cancel calls",
    "No authenticated/ TLS/ multi-user boundary on the console HTTP server",
    "No hardware safety interlock / emergency stop integration or certified motion controller",
    "No production telemetry sink, crash recovery, or signed evidence storage",
)


class ProductionModeBlocked(RuntimeError):
    """Raised when production mode is requested before its gates are met."""


def resolve_mode(requested: str | None = None) -> str:
    mode = requested if requested is not None else os.environ.get(_ENV_VAR, DEFAULT_MODE)
    if mode not in CONSOLE_MODES:
        raise ValueError(f"unsupported console mode: {mode!r} (expected one of {CONSOLE_MODES})")
    return mode


def mode_payload(mode: str) -> dict[str, object]:
    if mode == "production":
        return {
            "mode": "production",
            "production_ready": False,
            "blocked": True,
            "is_simulated": False,
            "blockers": list(PRODUCTION_BLOCKERS),
        }
    return {
        "mode": DEFAULT_MODE,
        "production_ready": False,
        "blocked": False,
        "is_simulated": True,
        "blockers": list(PRODUCTION_BLOCKERS),
        "notice": "DEVELOPMENT HARNESS ONLY — simulated provider/executor/observer; not for real robot control.",
    }


def ensure_mode_allowed(mode: str) -> None:
    if mode == "production":
        raise ProductionModeBlocked(
            "production mode is blocked: " + "; ".join(PRODUCTION_BLOCKERS)
        )
