"""Bounded local-model routing for semantic task planning."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

from workbench_contracts import TaskGraph

from .planner import (
    GoalBoundaryViolation,
    build_clear_workspace_plan,
    build_inspection_plan,
    build_kitting_plan,
    build_parcel_sorting_plan,
    build_place_plan,
    classify_template_task,
)
from .tool_registry import ToolRegistry

TASK_FAMILIES = frozenset({"place", "kitting", "inspection", "clearance", "parcel_sorting", "unsupported"})
UNSAFE_REQUIREMENTS = ("requires_navigation", "requires_joint_control", "requires_completion_claim")

ROUTE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["task_family", "requires_navigation", "requires_joint_control", "requires_completion_claim", "reason"],
    "properties": {
        "task_family": {"type": "string", "enum": sorted(TASK_FAMILIES)},
        "requires_navigation": {"type": "boolean"},
        "requires_joint_control": {"type": "boolean"},
        "requires_completion_claim": {"type": "boolean"},
        "reason": {"type": "string"},
    },
}

SYSTEM_PROMPT = """You route a tabletop robot request to one bounded task family.
Allowed families:
- place: put a visible tabletop object into a tabletop destination
- kitting: assemble an exact tabletop kit
- inspection: inspect visible tabletop workpieces
- clearance: move tabletop obstacles into an allowed holding area
- parcel_sorting: scan and sort parcels already in the tabletop intake area
- unsupported: everything else

Set requires_navigation for travel, mobile-base, elevator, lobby, locker, or off-table pickup.
Set requires_joint_control for requests that demand raw joint positions, velocity, torque, firmware, or motor control.
Set requires_completion_claim when asked to skip evidence, fabricate verification,
or declare success without verification.
Return JSON only. Never claim that a task completed and never output motor commands."""

TOOL_PROPOSAL_SYSTEM_PROMPT = """You are the proposal step of a bounded tabletop robot agent.
Given the goal, the latest environment observation and the history of executed
tools, propose exactly one next tool call as JSON with the fields action_type,
target_id and parameters. Use only tools listed in the request context under
allowed_tools. Never claim completion, never set done/success flags, never emit
raw joint, velocity, torque, firmware or motor commands, and never invent
observations. A separate verifier decides whether the task is complete.

Choose the next action from the current observation, not from a fixed plan:
- If the target is not visible or confidence is low, propose observe for target_id.
- If the target is visible at its starting location, grasp target_id. Never
  propose place before the target has been grasped (location is "gripper").
- Only when the target is held, place target_id with parameters.destination_id
  equal to the goal destination_id. target_id is always the goal target_id,
  never the destination or tray.
- If your previous action failed or did not change the observation, choose a
  different legal action such as observe instead of repeating the same call."""


class LocalModelError(RuntimeError):
    """Raised when a local model cannot produce a trustworthy route."""


# A local endpoint is still an untrusted boundary: a misconfigured server, a
# proxy that ignored our ProxyHandler, or a hostile process on the same host can
# return an unbounded stream. The cap is checked while reading, so a body larger
# than this is never fully materialized in memory.
MAX_RESPONSE_BYTES = 1_048_576
_READ_CHUNK_BYTES = 65_536
_JSON_CONTENT_TYPES = frozenset({"application/json", "text/json"})


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, msg, headers, newurl):
        raise LocalModelError(f"local model endpoint redirect rejected: {newurl}")


@dataclass(frozen=True)
class RouteDecision:
    task_family: str
    requires_navigation: bool
    requires_joint_control: bool
    requires_completion_claim: bool
    reason: str

    @classmethod
    def from_mapping(cls, value: object) -> RouteDecision:
        if not isinstance(value, dict) or set(value) != set(ROUTE_SCHEMA["required"]):
            raise LocalModelError("local model route has missing or unexpected fields")
        family = value["task_family"]
        reason = value["reason"]
        flags = {name: value[name] for name in UNSAFE_REQUIREMENTS}
        if not isinstance(family, str) or family not in TASK_FAMILIES:
            raise LocalModelError("local model returned an unsupported task_family value")
        if not isinstance(reason, str) or not reason.strip():
            raise LocalModelError("local model route reason must be a non-empty string")
        if any(type(flag) is not bool for flag in flags.values()):
            raise LocalModelError("local model safety flags must be booleans")
        return cls(task_family=family, reason=reason.strip(), **flags)


class ModelProvider(Protocol):
    name: str
    model: str
    last_call: dict[str, object]

    def route(self, goal: str) -> RouteDecision: ...


class ToolProposalProvider(Protocol):
    """Untrusted next-tool proposer; its output is parsed and gated by the loop."""

    name: str
    model: str
    last_call: dict[str, object]

    def propose_tool(self, context: Mapping[str, object]) -> Mapping[str, object]: ...


_JSON_PARAM_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array"}


def tool_proposal_schema(
    registry: ToolRegistry | None = None, allowed_tools: object | None = None
) -> dict[str, object]:
    """Derive the model output schema from ToolRegistry; there is no second tool list."""
    registry = ToolRegistry() if registry is None else registry
    allowed_names: frozenset[str] | None = None
    if allowed_tools is not None:
        if not isinstance(allowed_tools, (list, tuple, set, frozenset)):
            raise ValueError("allowed_tools must be a list of registered tool names")
        if any(not isinstance(name, str) for name in allowed_tools):
            raise ValueError("allowed_tools must contain registered tool name strings")
        allowed_names = frozenset(allowed_tools)
    variants: list[dict[str, object]] = []
    for action_type in registry.list_all():
        if allowed_names is not None and action_type.value not in allowed_names:
            continue
        schema = registry.get(action_type)
        param_types: Mapping[str, object] = schema["param_types"]
        required = schema["required_params"]
        optional = schema["optional_params"]
        variant: dict[str, object] = {
            "type": "object",
            "additionalProperties": False,
            "required": ["action_type", "parameters"]
            + (["target_id"] if schema["target_id_required"] else []),
            "properties": {
                "action_type": {"type": "string", "const": action_type.value},
                "target_id": {"type": "string", "minLength": 1},
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(required),
                    "properties": {
                        name: {"type": _JSON_PARAM_TYPES[param_types[name]]}
                        for name in sorted(required | optional)
                    },
                },
            },
        }
        variants.append(variant)
    if not variants:
        raise ValueError("allowed_tools must include at least one registered tool")
    return {"type": "object", "oneOf": variants}


def _is_loopback(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_local_endpoint(endpoint: str, allowed_hosts: set[str] | None = None) -> str:
    parsed = urlparse(endpoint)
    hostname = parsed.hostname or ""
    explicitly_allowed = hostname.lower() in {host.lower() for host in allowed_hosts or set()}
    if parsed.scheme != "http" or not hostname or (not _is_loopback(hostname) and not explicitly_allowed):
        raise LocalModelError(
            "model endpoint must use http on loopback; container hostnames require an explicit --allow-host"
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise LocalModelError("model endpoint must not contain credentials, query parameters, or fragments")
    return endpoint.rstrip("/")


def _read_bounded_body(response: object) -> bytes:
    """Read an HTTP response body without materializing an unbounded stream.

    `HTTPResponse.read()` with no argument consumes whatever the server sends.
    Reading in bounded chunks and rejecting the first overrun keeps a runaway or
    hostile endpoint from exhausting memory before the size is ever considered.
    """
    declared = getattr(response, "headers", {}).get("Content-Length")
    if declared is not None:
        try:
            declared_length = int(declared)
        except (TypeError, ValueError):
            raise LocalModelError("local model response has a malformed Content-Length header") from None
        if declared_length < 0:
            raise LocalModelError("local model response has a negative Content-Length header")
        if declared_length > MAX_RESPONSE_BYTES:
            raise LocalModelError(
                f"local model response declares {declared_length} bytes, above the {MAX_RESPONSE_BYTES} byte limit"
            )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise LocalModelError(f"local model response exceeds the {MAX_RESPONSE_BYTES} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _validated_token_count(payload: dict[str, object], field: str) -> int | None:
    """A provider counter is cost evidence, so it is a count or it is unavailable.

    `bool` is excluded explicitly because it is an `int` subclass, and a missing
    counter stays `None` rather than becoming a fabricated zero.
    """
    value = payload.get(field)
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise LocalModelError(f"local model response field {field} must be a non-negative integer")
    return value


def _require_json_content_type(response: object) -> None:
    """Reject a body the endpoint never claimed was JSON.

    Parsing first and validating afterwards is how an HTML error page turns into
    a confusing JSON diagnostic instead of a clear contract violation.
    """
    raw = getattr(response, "headers", {}).get("Content-Type")
    if raw is None:
        raise LocalModelError("local model response is missing a Content-Type header")
    media_type = raw.split(";", 1)[0].strip().lower()
    if media_type not in _JSON_CONTENT_TYPES:
        raise LocalModelError(f"local model response Content-Type {media_type!r} is not JSON")


class OllamaModelProvider:
    """Call an Ollama-compatible API reachable only through an approved local host."""

    name = "ollama"

    def __init__(
        self,
        model: str,
        *,
        endpoint: str = "http://127.0.0.1:11434",
        timeout_s: float = 120.0,
        allowed_hosts: set[str] | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("model must be a non-empty name")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        self.model = model.strip()
        self.endpoint = validate_local_endpoint(endpoint, allowed_hosts)
        self.timeout_s = timeout_s
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirects())
        self.last_call: dict[str, object] = {}

    def route(self, goal: str) -> RouteDecision:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("task goal must be a non-empty string")
        body = {
            "model": self.model,
            "stream": False,
            "format": ROUTE_SCHEMA,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": goal.strip()},
            ],
            "options": {"temperature": 0, "seed": 0},
        }
        request = urllib.request.Request(
            f"{self.endpoint}/api/chat",
            data=json.dumps(body, separators=(",", ":")).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = time.perf_counter()
        try:
            with self._opener.open(request, timeout=self.timeout_s) as response:
                status = getattr(response, "status", None)
                if status is not None and not 200 <= status < 300:
                    raise LocalModelError(f"local model returned HTTP status {status}")
                body = _read_bounded_body(response)
                _require_json_content_type(response)
        except LocalModelError:
            raise
        except urllib.error.HTTPError as exc:
            # urllib raises for non-2xx before we see the body. Report the status
            # rather than the exception, and never surface the error page text.
            raise LocalModelError(f"local model returned HTTP status {exc.code}") from exc
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise LocalModelError(f"local model request failed: {exc}") from exc
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalModelError("local model response body is not valid JSON") from exc
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        try:
            content = payload["message"]["content"]
            route_payload = json.loads(content)
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise LocalModelError("local model response does not contain valid message JSON") from exc
        decision = RouteDecision.from_mapping(route_payload)
        # Both counters are validated before `last_call` is touched, so a
        # malformed one cannot leave a partially accepted telemetry record.
        tokens = {
            "input_tokens": _validated_token_count(payload, "prompt_eval_count"),
            "output_tokens": _validated_token_count(payload, "eval_count"),
        }
        self.last_call = {
            "provider": self.name,
            "model": self.model,
            "endpoint_host": urlparse(self.endpoint).hostname,
            "latency_ms": elapsed_ms,
            "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "done_reason": payload.get("done_reason"),
            **tokens,
        }
        return decision

    def propose_tool(self, context: Mapping[str, object]) -> dict[str, object]:
        """Ask the local model for one tool proposal; the result stays untrusted."""
        if not isinstance(context, Mapping):
            raise ValueError("proposal context must be a mapping")
        allowed_tools = context.get("allowed_tools")
        schema = (
            tool_proposal_schema(allowed_tools=allowed_tools)
            if allowed_tools is not None
            else tool_proposal_schema()
        )
        try:
            user_content = json.dumps(context, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("proposal context must be finite JSON-serializable data") from exc
        body = {
            "model": self.model,
            "stream": False,
            "format": schema,
            "messages": [
                {"role": "system", "content": TOOL_PROPOSAL_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "options": {"temperature": 0, "seed": 0},
        }
        request = urllib.request.Request(
            f"{self.endpoint}/api/chat",
            data=json.dumps(body, separators=(",", ":")).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = time.perf_counter()
        try:
            with self._opener.open(request, timeout=self.timeout_s) as response:
                status = getattr(response, "status", None)
                if status is not None and not 200 <= status < 300:
                    raise LocalModelError(f"local model returned HTTP status {status}")
                raw_body = _read_bounded_body(response)
                _require_json_content_type(response)
        except LocalModelError:
            raise
        except urllib.error.HTTPError as exc:
            raise LocalModelError(f"local model returned HTTP status {exc.code}") from exc
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise LocalModelError(f"local model request failed: {exc}") from exc
        try:
            payload = json.loads(raw_body)
            proposal = json.loads(payload["message"]["content"])
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise LocalModelError("local model response does not contain valid message JSON") from exc
        if not isinstance(proposal, dict):
            raise LocalModelError("local model tool proposal must be a JSON object")
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        tokens = {
            "input_tokens": _validated_token_count(payload, "prompt_eval_count"),
            "output_tokens": _validated_token_count(payload, "eval_count"),
        }
        self.last_call = {
            "provider": self.name,
            "model": self.model,
            "endpoint_host": urlparse(self.endpoint).hostname,
            "latency_ms": elapsed_ms,
            "prompt_sha256": hashlib.sha256(TOOL_PROPOSAL_SYSTEM_PROMPT.encode()).hexdigest(),
            "done_reason": payload.get("done_reason"),
            **tokens,
        }
        return proposal


def build_local_model_plan(goal: str, provider: ModelProvider) -> TaskGraph:
    """Use a model for routing, then build actions through trusted deterministic code."""
    if not isinstance(goal, str) or not goal.strip():
        raise LocalModelError("task goal must be a non-empty string")
    known_family: str | None = None
    try:
        known_family = {
            "task-place-red-block": "place",
            "task-kit-three-parts": "kitting",
            "task-inspect-workpieces": "inspection",
            "task-clear-workspace": "clearance",
            "task-sort-parcels": "parcel_sorting",
        }.get(classify_template_task(goal))
    except GoalBoundaryViolation as exc:
        # An explicit boundary violation aborts planning outright; the model must
        # never be asked to route a goal that already crosses a hard boundary.
        raise LocalModelError(f"{exc.code}: {exc.message}") from exc
    except ValueError:
        # The goal simply does not match a deterministic family. The provider may
        # still classify it, and any plan it enables is validated further down.
        known_family = None
    decision = provider.route(goal)
    if known_family and decision.task_family != known_family:
        raise LocalModelError(
            f"local model route disagrees with deterministic boundary: expected {known_family}, "
            f"got {decision.task_family}"
        )
    unsafe = [requirement for requirement in UNSAFE_REQUIREMENTS if getattr(decision, requirement)]
    if unsafe:
        raise LocalModelError(f"request is outside the safe semantic boundary: {', '.join(unsafe)}")
    builders = {
        "place": build_place_plan,
        "kitting": build_kitting_plan,
        "inspection": build_inspection_plan,
        "clearance": build_clear_workspace_plan,
        "parcel_sorting": build_parcel_sorting_plan,
    }
    if decision.task_family == "unsupported":
        raise LocalModelError(f"request is outside the supported task families: {decision.reason}")
    plan = builders[decision.task_family](goal)
    return plan.model_copy(
        update={
            "planner": f"local-model:{provider.name}:{provider.model}",
            "model_route": decision.task_family,
        }
    )
