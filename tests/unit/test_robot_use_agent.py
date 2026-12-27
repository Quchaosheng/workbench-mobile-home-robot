"""Deterministic tests for the first Robot-Use Agent slice.

Fake provider, fake executor and fake observer only: no real LLM, simulator or
hardware is exercised here.
"""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "libs/contracts"), str(ROOT / "services/agent_runtime")]

from workbench_agent_runtime import (
    AGENT_TRACE_PHASES,
    AgentTraceRecorder,
    EnvironmentObservation,
    LocalModelError,
    OllamaModelProvider,
    RobotUseAgent,
    RuaOutcome,
    RuaReasonCode,
    parse_tool_proposal,
    tool_proposal_schema,
    verify_at_destination,
)
from workbench_agent_runtime.policy_validator import PolicyValidator
from workbench_agent_runtime.tool_registry import ToolRegistry
from workbench_contracts import (
    ActionOutcome,
    ActionResult,
    ActionType,
    DeviceState,
    DispatchState,
    SemanticAction,
    VerificationStatus,
)

GOAL = "Put the red block from the table into the tray."
TARGET = "red_block"
DESTINATION = "tray"


def _result(action, outcome=ActionOutcome.COMPLETED):
    return ActionResult(
        result_id=f"result-{action.action_id}",
        action_id=action.action_id,
        run_id="run-rua-test",
        outcome=outcome,
        dispatch_state=DispatchState.SENT,
        device_state=DeviceState.CONFIRMED if outcome is ActionOutcome.COMPLETED else DeviceState.REJECTED,
        started_at="2026-12-17T00:00:00Z",
        ended_at="2026-12-17T00:00:01Z",
        evidence_refs=[f"evidence-{action.action_id}"],
    )


class FakeWorld:
    """Deterministic fake executor (ActionAdapter) and independent observer."""

    def __init__(self, location="table", confidence=0.99, *, target_id=TARGET, moves=True, fail_once=()):
        self.location = location
        self.confidence = confidence
        self.target_id = target_id
        self.moves = moves
        self.fail_once = set(fail_once)
        self.observed = []
        self.actions = []

    def observe(self, target_id):
        self.observed.append(target_id)
        return EnvironmentObservation(self.target_id, self.location, self.confidence)

    def dispatch(self, action):
        self.actions.append(action)
        if action.action_type is ActionType.GRASP and "grasp" in self.fail_once:
            self.fail_once.discard("grasp")
            return _result(action, ActionOutcome.FAILED)
        if action.action_type is ActionType.GRASP and self.moves and self.location == "table":
            self.location = "gripper"
        elif (
            action.action_type is ActionType.PLACE
            and self.moves
            and self.location == "gripper"
            and action.parameters.get("destination_id") == DESTINATION
        ):
            self.location = DESTINATION
        return _result(action)


class ScriptedProvider:
    name = "scripted"
    model = "rua-test-v1"

    def __init__(self, policy):
        self._policy = policy
        self.contexts = []

    def propose_tool(self, context):
        self.contexts.append(json.loads(json.dumps(context)))
        return self._policy(context)


def _tabletop_policy(context):
    observation = context["observation"]
    if not observation["visible"]:
        return {"action_type": "observe", "target_id": TARGET, "parameters": {"attributes": ["presence"]}}
    if observation["location"] == "gripper":
        return {"action_type": "place", "target_id": TARGET, "parameters": {"destination_id": DESTINATION}}
    if observation["location"] == "table":
        return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
    return {"action_type": "observe", "target_id": TARGET, "parameters": {"attributes": ["presence"]}}


def _policy(high_impact=()):
    return PolicyValidator(
        ToolRegistry(),
        policy_config={"policy_version": "rua-test-v1", "high_impact_actions": frozenset(high_impact)},
    )


def _agent(provider, world, *, high_impact=(), confirm=None, policy=None, **kwargs):
    return RobotUseAgent(
        provider=provider,
        observer=world,
        adapter=world,
        registry=ToolRegistry(),
        policy_validator=_policy(high_impact) if policy is None else policy,
        confirm=confirm,
        **kwargs,
    )


class ThreeEnvironmentTests(unittest.TestCase):
    def test_three_environments_choose_different_bounded_next_steps(self):
        # Target on the table -> grasp, then feedback moves the proposal to place.
        table_world = FakeWorld("table")
        table_provider = ScriptedProvider(_tabletop_policy)
        table_report = _agent(
            table_provider, table_world, high_impact={ActionType.PLACE}, confirm=lambda action: True
        ).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(table_report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertTrue(table_report.completed)
        self.assertEqual(table_report.verification_status, VerificationStatus.CONFIRMED)
        self.assertEqual([action.action_type for action in table_world.actions], [ActionType.GRASP, ActionType.PLACE])
        self.assertEqual(
            [(step.action.action_type, step.action.target_id) for step in table_report.steps],
            [(ActionType.GRASP, TARGET), (ActionType.PLACE, TARGET)],
        )
        self.assertEqual((table_report.decisions, table_report.tool_calls), (2, 2))
        self.assertEqual(table_report.observation.location, DESTINATION)

        # Already in the tray -> independent verification completes it, no model call, no dispatch.
        tray_world = FakeWorld("tray")
        tray_provider = ScriptedProvider(_tabletop_policy)
        tray_report = _agent(tray_provider, tray_world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(tray_report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertTrue(tray_report.completed)
        self.assertEqual((tray_report.decisions, tray_report.tool_calls), (0, 0))
        self.assertEqual((tray_world.actions, tray_provider.contexts, tray_report.steps), ([], [], ()))

        # Not visible -> one bounded observe, then repeating it without progress is blocked.
        hidden_world = FakeWorld(None)
        hidden_provider = ScriptedProvider(_tabletop_policy)
        hidden_report = _agent(hidden_provider, hidden_world).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION
        )
        self.assertEqual(hidden_report.outcome, RuaOutcome.NO_PROGRESS)
        self.assertEqual(hidden_report.reason_code, RuaReasonCode.REPEATED_INEFFECTIVE_ACTION)
        self.assertFalse(hidden_report.completed)
        self.assertEqual([action.action_type for action in hidden_world.actions], [ActionType.OBSERVE])
        self.assertEqual((hidden_report.decisions, hidden_report.tool_calls), (2, 1))
        self.assertEqual(hidden_report.verification_status, VerificationStatus.INSUFFICIENT_EVIDENCE)
        self.assertIsNone(hidden_report.observation.location)
        self.assertFalse(hidden_provider.contexts[0]["observation"]["visible"])

        next_steps = {
            ("table", table_report.steps[0].action.action_type.value),
            ("tray", tray_report.outcome.value),
            ("not-visible", hidden_report.steps[0].action.action_type.value),
        }
        self.assertEqual(len(next_steps), 3)
        self.assertEqual(
            [context["allowed_tools"] for context in table_provider.contexts],
            [["grasp", "observe"], ["observe", "place"]],
        )
        self.assertEqual(hidden_provider.contexts[0]["allowed_tools"], ["observe"])

    def test_high_impact_place_requires_exact_confirmation_before_dispatch(self):
        for confirm in (None, lambda action: False, lambda action: 1, lambda action: "yes"):
            with self.subTest(confirm=confirm):
                world = FakeWorld("table")
                report = _agent(
                    ScriptedProvider(_tabletop_policy), world, high_impact={ActionType.PLACE}, confirm=confirm
                ).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
                self.assertEqual(report.outcome, RuaOutcome.CONFIRMATION_REQUIRED)
                self.assertEqual(report.reason_code, RuaReasonCode.CONFIRMATION_REQUIRED)
                self.assertFalse(report.completed)
                self.assertEqual([action.action_type for action in world.actions], [ActionType.GRASP])

        def broken_confirm(action):
            raise RuntimeError("operator console offline")

        world = FakeWorld("table")
        report = _agent(
            ScriptedProvider(_tabletop_policy),
            world,
            high_impact={ActionType.PLACE},
            confirm=broken_confirm,
        ).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(report.outcome, RuaOutcome.CONFIRMATION_REQUIRED)
        self.assertEqual([action.action_type for action in world.actions], [ActionType.GRASP])

    def test_feedback_changes_next_proposal_after_failure_and_after_state_change(self):
        def policy(context):
            history = context["history"]
            if not history:
                return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
            last = history[-1]
            if last["action"]["action_type"] == "grasp" and not last["succeeded"]:
                return {"action_type": "observe", "target_id": TARGET, "parameters": {"attributes": ["presence"]}}
            if context["observation"]["location"] == "gripper":
                return {"action_type": "place", "target_id": TARGET, "parameters": {"destination_id": DESTINATION}}
            if last["action"]["action_type"] == "observe" and last["succeeded"]:
                return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
            return {"action_type": "grasp", "target_id": TARGET, "parameters": {}}

        world = FakeWorld("table", fail_once={"grasp"})
        provider = ScriptedProvider(policy)
        report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertEqual(
            [action.action_type for action in world.actions],
            [ActionType.GRASP, ActionType.OBSERVE, ActionType.GRASP, ActionType.PLACE],
        )
        self.assertEqual((report.decisions, report.tool_calls), (4, 4))
        first, second, third, fourth = provider.contexts
        self.assertEqual(first["history"], [])
        self.assertEqual(first["observation"]["location"], "table")
        self.assertEqual(second["observation"]["location"], "table")
        self.assertFalse(second["history"][-1]["succeeded"])
        self.assertEqual(second["history"][-1]["action"]["action_type"], "grasp")
        self.assertEqual(second["history"][-1]["execution_state"], "failed")
        self.assertEqual(third["history"][-1]["action"]["action_type"], "observe")
        self.assertTrue(third["history"][-1]["succeeded"])
        self.assertEqual(fourth["observation"]["location"], "gripper")
        self.assertEqual(fourth["history"][-1]["action"]["action_type"], "grasp")
        self.assertTrue(fourth["history"][-1]["succeeded"])


class FailClosedTests(unittest.TestCase):
    def test_illegal_proposals_are_rejected_before_any_dispatch(self):
        R = RuaReasonCode
        cases = (
            (
                "unknown tool",
                "table",
                {"action_type": "teleport", "target_id": TARGET, "parameters": {}},
                R.UNKNOWN_TOOL,
            ),
            (
                "unknown field",
                "table",
                {"action_type": "grasp", "target_id": TARGET, "parameters": {}, "note": "please"},
                R.PROPOSAL_FIELDS_FORBIDDEN,
            ),
            ("non-object", "table", ["grasp", TARGET], R.PROPOSAL_MALFORMED),
            ("missing target", "table", {"action_type": "grasp", "parameters": {}}, R.REGISTRY_DENIED),
            (
                "extra parameter",
                "table",
                {"action_type": "grasp", "target_id": TARGET, "parameters": {"joint_positions": [0, 0, 0]}},
                R.REGISTRY_DENIED,
            ),
            (
                "forged place metadata",
                "gripper",
                {
                    "action_type": "place",
                    "target_id": TARGET,
                    "parameters": {"destination_id": DESTINATION, "policy_version": "spoofed"},
                },
                R.PARAMETERS_NOT_ALLOWED,
            ),
            (
                "destination outside goal",
                "gripper",
                {"action_type": "place", "target_id": TARGET, "parameters": {"destination_id": "kitchen_shelf"}},
                R.DESTINATION_NOT_ALLOWED,
            ),
            ("stop tool", "table", {"action_type": "stop", "parameters": {"reason": "done"}}, R.TOOL_NOT_ALLOWED),
            ("navigate tool", "table", {"action_type": "navigate", "target_id": "kitchen"}, R.TOOL_NOT_ALLOWED),
            (
                "grasp while unseen",
                None,
                {"action_type": "grasp", "target_id": TARGET, "parameters": {}},
                R.PRECONDITION_FAILED,
            ),
            (
                "wrong target",
                "table",
                {"action_type": "grasp", "target_id": "blue_block", "parameters": {}},
                R.PRECONDITION_FAILED,
            ),
            (
                "observe another target",
                "table",
                {"action_type": "observe", "target_id": "blue_block", "parameters": {}},
                R.PRECONDITION_FAILED,
            ),
            (
                "place before grasp",
                "table",
                {"action_type": "place", "target_id": TARGET, "parameters": {"destination_id": DESTINATION}},
                R.PRECONDITION_FAILED,
            ),
            (
                "grasp while already held",
                "gripper",
                {"action_type": "grasp", "target_id": TARGET, "parameters": {}},
                R.PRECONDITION_FAILED,
            ),
        )
        for name, location, proposal, expected in cases:
            with self.subTest(name=name):
                world = FakeWorld(location)
                provider = ScriptedProvider(lambda context, proposal=proposal: proposal)
                report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
                self.assertEqual(report.outcome, RuaOutcome.REJECTED)
                self.assertEqual(report.reason_code, expected)
                self.assertFalse(report.completed)
                self.assertEqual(world.actions, [])
                self.assertEqual((report.tool_calls, report.steps), (0, ()))
                self.assertEqual(len(provider.contexts), 1)

    def test_model_cannot_declare_completion(self):
        cases = (
            {"completed": True, "summary": "all done"},
            {"action_type": "grasp", "target_id": TARGET, "parameters": {}, "completed": True},
            {"action_type": "stop", "parameters": {"reason": "done"}},
            {"action_type": "stop", "parameters": {"reason": "completed"}},
        )
        for proposal in cases:
            with self.subTest(proposal=proposal):
                world = FakeWorld("table")
                report = _agent(ScriptedProvider(lambda context, proposal=proposal: proposal), world).run(
                    goal=GOAL, target_id=TARGET, destination_id=DESTINATION
                )
                self.assertEqual(report.outcome, RuaOutcome.REJECTED)
                self.assertIn(
                    report.reason_code,
                    {RuaReasonCode.MODEL_COMPLETION_CLAIM_REJECTED, RuaReasonCode.TOOL_NOT_ALLOWED},
                )
                self.assertFalse(report.completed)
                self.assertEqual(world.actions, [])

    def test_executor_success_without_a_matching_observation_is_not_completion(self):
        world = FakeWorld("table", moves=False)
        report = _agent(ScriptedProvider(_tabletop_policy), world).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION
        )
        self.assertEqual(report.outcome, RuaOutcome.NO_PROGRESS)
        self.assertEqual(report.reason_code, RuaReasonCode.REPEATED_INEFFECTIVE_ACTION)
        self.assertTrue(report.steps[0].succeeded)
        self.assertFalse(report.completed)
        self.assertEqual(report.observation.location, "table")
        self.assertEqual(report.verification_status, VerificationStatus.REFUTED)
        self.assertEqual(len(world.actions), 1)

    def test_observation_mismatch_and_invalid_observations_fail_closed(self):
        class WrongTargetWorld(FakeWorld):
            def observe(self, target_id):
                return EnvironmentObservation("blue_block", "table", 0.99)

        class BrokenObserver(FakeWorld):
            def observe(self, target_id):
                raise RuntimeError("camera offline")

        world = WrongTargetWorld("table")
        provider = ScriptedProvider(_tabletop_policy)
        report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(
            (report.outcome, report.reason_code), (RuaOutcome.REJECTED, RuaReasonCode.ENVIRONMENT_MISMATCH)
        )
        self.assertEqual((report.decisions, report.tool_calls, world.actions, provider.contexts), (0, 0, [], []))

        invalid = (
            EnvironmentObservation(TARGET, "table", float("nan")),
            EnvironmentObservation(TARGET, "table", 1.5),
            EnvironmentObservation(TARGET, "table", True),
            EnvironmentObservation(TARGET, "   ", 0.99),
            EnvironmentObservation("", "table", 0.99),
            RuntimeError("camera offline"),
        )
        for observation in invalid:
            with self.subTest(observation=observation):

                class InvalidObserver(FakeWorld):
                    def observe(self, target_id, observation=observation):
                        if isinstance(observation, Exception):
                            raise observation
                        return observation

                world = InvalidObserver("table")
                provider = ScriptedProvider(_tabletop_policy)
                report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
                self.assertEqual(report.outcome, RuaOutcome.REJECTED)
                self.assertEqual(report.reason_code, RuaReasonCode.OBSERVATION_INVALID)
                self.assertFalse(report.completed)
                self.assertEqual(
                    (report.decisions, report.tool_calls, world.actions, provider.contexts), (0, 0, [], [])
                )

    def test_low_confidence_observation_blocks_physical_actions(self):
        world = FakeWorld("table", confidence=0.4)
        provider = ScriptedProvider(lambda context: {"action_type": "grasp", "target_id": TARGET, "parameters": {}})
        report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual((report.outcome, report.reason_code), (RuaOutcome.REJECTED, RuaReasonCode.PRECONDITION_FAILED))
        self.assertEqual(world.actions, [])
        self.assertEqual(report.verification_status, VerificationStatus.INSUFFICIENT_EVIDENCE)

    def test_missing_policy_config_denies_before_dispatch(self):
        world = FakeWorld("table")
        report = _agent(ScriptedProvider(_tabletop_policy), world, policy=PolicyValidator(ToolRegistry())).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION
        )
        self.assertEqual((report.outcome, report.reason_code), (RuaOutcome.REJECTED, RuaReasonCode.POLICY_DENIED))
        self.assertEqual((world.actions, report.tool_calls, report.steps), ([], 0, ()))

    def test_provider_failure_is_rejected_before_dispatch(self):
        class BrokenProvider:
            name = "broken"
            model = "none"

            def propose_tool(self, context):
                raise TimeoutError("model timed out")

        world = FakeWorld("table")
        report = _agent(BrokenProvider(), world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual((report.outcome, report.reason_code), (RuaOutcome.REJECTED, RuaReasonCode.PROVIDER_ERROR))
        self.assertIn("TimeoutError", report.detail)
        self.assertEqual((world.actions, report.tool_calls), ([], 0))

    def test_parser_assigns_trusted_action_id_and_defaults_parameters(self):
        action = parse_tool_proposal({"action_type": "grasp", "target_id": TARGET}, action_id="trusted-1")
        self.assertIsInstance(action, SemanticAction)
        self.assertEqual(action.action_id, "trusted-1")
        self.assertEqual((action.action_type, action.target_id, action.parameters), (ActionType.GRASP, TARGET, {}))


class BoundTests(unittest.TestCase):
    def test_repeated_ineffective_action_is_stopped_after_one_dispatch(self):
        world = FakeWorld("table", moves=False)
        provider = ScriptedProvider(lambda context: {"action_type": "grasp", "target_id": TARGET, "parameters": {}})
        report = _agent(provider, world).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
        self.assertEqual(report.outcome, RuaOutcome.NO_PROGRESS)
        self.assertEqual(report.reason_code, RuaReasonCode.REPEATED_INEFFECTIVE_ACTION)
        self.assertEqual(len(world.actions), 1)
        self.assertEqual((report.decisions, report.tool_calls), (2, 1))

    def _alternating_observe(self):
        counter = {"n": 0}

        def policy(context):
            counter["n"] += 1
            attribute = "presence" if counter["n"] % 2 else "identity"
            return {"action_type": "observe", "target_id": TARGET, "parameters": {"attributes": [attribute]}}

        return policy

    def test_tool_call_budget_caps_executions(self):
        world = FakeWorld("table")
        provider = ScriptedProvider(self._alternating_observe())
        report = _agent(provider, world, max_tool_calls=3, max_decisions=10).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION
        )
        self.assertEqual(report.outcome, RuaOutcome.BUDGET_EXHAUSTED)
        self.assertEqual(report.reason_code, RuaReasonCode.TOOL_CALL_BUDGET_EXHAUSTED)
        self.assertEqual((report.decisions, report.tool_calls), (3, 3))
        self.assertEqual(len(world.actions), 3)
        self.assertEqual(len(provider.contexts), 3)

    def test_decision_budget_caps_model_calls(self):
        world = FakeWorld("table")
        provider = ScriptedProvider(self._alternating_observe())
        report = _agent(provider, world, max_tool_calls=10, max_decisions=2).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION
        )
        self.assertEqual(report.outcome, RuaOutcome.BUDGET_EXHAUSTED)
        self.assertEqual(report.reason_code, RuaReasonCode.DECISION_BUDGET_EXHAUSTED)
        self.assertEqual((report.decisions, report.tool_calls), (2, 2))
        self.assertEqual((len(provider.contexts), len(world.actions)), (2, 2))

    def test_constructor_rejects_unbounded_or_unsupported_configuration(self):
        world = FakeWorld("table")
        provider = ScriptedProvider(_tabletop_policy)
        for kwargs in (
            {"max_tool_calls": 0},
            {"max_tool_calls": True},
            {"max_decisions": 0},
            {"min_confidence": float("nan")},
            {"allowed_tools": frozenset({ActionType.STOP})},
            {"allowed_tools": frozenset()},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                _agent(provider, world, **kwargs)

    def test_reusing_one_agent_across_runs_does_not_trigger_duplicate_action(self):
        world = FakeWorld("table", fail_once=["grasp"])
        provider = ScriptedProvider(_tabletop_policy)
        agent = _agent(provider, world)
        first = agent.run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-a")
        self.assertEqual(first.outcome, RuaOutcome.NO_PROGRESS)
        self.assertEqual(len(world.actions), 1)
        self.assertEqual(len(first.steps), 1)
        # Same instance, no trace sink, different run_id: must re-dispatch, not duplicate_action.
        second = agent.run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-b")
        self.assertEqual(second.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertEqual(
            [action.action_type for action in world.actions], [ActionType.GRASP, ActionType.GRASP, ActionType.PLACE]
        )
        self.assertIn("run-a:decision-1", first.steps[0].action.action_id)
        self.assertIn("run-b:decision-1", second.steps[0].action.action_id)
        self.assertNotEqual(first.steps[0].action.action_id, second.steps[0].action.action_id)
        # Within one run, identical reset workloads still execute (identity is per run).
        third = agent.run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-c")
        self.assertEqual(third.outcome, RuaOutcome.VERIFIED_COMPLETE)

    def test_autogenerated_run_ids_keep_action_ids_unique_across_runs(self):
        world = FakeWorld("table", moves=False)
        provider = ScriptedProvider(lambda context: {"action_type": "grasp", "target_id": TARGET, "parameters": {}})
        agent = _agent(provider, world)
        ids = set()
        for _ in range(2):
            report = agent.run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION)
            self.assertEqual(len(report.steps), 1)
            ids.add(report.steps[0].action.action_id)
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(world.actions), 2)


class _ProposalHandler(BaseHTTPRequestHandler):
    proposal: ClassVar[dict[str, object]] = {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
    content_override: ClassVar[str | None] = None
    request_payload: ClassVar[dict[str, object] | None] = None

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        type(self).request_payload = json.loads(self.rfile.read(length))
        content = type(self).content_override
        if content is None:
            content = json.dumps(type(self).proposal)
        body = json.dumps(
            {
                "message": {"content": content},
                "done_reason": "stop",
                "prompt_eval_count": 21,
                "eval_count": 7,
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OllamaProposalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _ProposalHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.endpoint = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        _ProposalHandler.proposal = {"action_type": "grasp", "target_id": TARGET, "parameters": {}}
        _ProposalHandler.content_override = None
        _ProposalHandler.request_payload = None

    def test_schema_is_derived_from_tool_registry(self):
        registry = ToolRegistry()
        schema = tool_proposal_schema(registry)
        variants = {variant["properties"]["action_type"]["const"]: variant for variant in schema["oneOf"]}
        self.assertEqual(set(variants), {action.value for action in registry.list_all()})
        self.assertEqual(variants["place"]["required"], ["action_type", "parameters", "target_id"])
        self.assertEqual(variants["place"]["properties"]["parameters"]["required"], ["destination_id"])
        self.assertNotIn("target_id", variants["observe"]["required"])
        self.assertEqual(
            set(variants["observe"]["properties"]["parameters"]["properties"]),
            {"attributes", "required_confidence"},
        )

    def test_propose_tool_sends_bounded_context_and_returns_untrusted_mapping(self):
        provider = OllamaModelProvider("test-model", endpoint=self.endpoint)
        context = {"goal": GOAL, "target_id": TARGET, "observation": {"location": "table"}, "history": []}
        proposal = provider.propose_tool(context)
        self.assertEqual(proposal, _ProposalHandler.proposal)
        request = _ProposalHandler.request_payload
        self.assertFalse(request["stream"])
        self.assertEqual(request["options"], {"temperature": 0, "seed": 0})
        self.assertEqual(request["format"], tool_proposal_schema(ToolRegistry()))
        self.assertEqual(json.loads(request["messages"][1]["content"]), context)
        self.assertEqual(provider.last_call["provider"], "ollama")
        self.assertEqual(provider.last_call["endpoint_host"], "127.0.0.1")
        self.assertEqual(provider.last_call["input_tokens"], 21)
        self.assertEqual(provider.last_call["output_tokens"], 7)

    def test_propose_tool_narrows_schema_to_context_allowed_tools(self):
        provider = OllamaModelProvider("test-model", endpoint=self.endpoint)
        provider.propose_tool({"goal": GOAL, "allowed_tools": ["grasp", "observe", "place"]})
        variants = {
            variant["properties"]["action_type"]["const"]
            for variant in _ProposalHandler.request_payload["format"]["oneOf"]
        }
        self.assertEqual(variants, {"grasp", "observe", "place"})
        for invalid in ([], ["teleport"], "grasp", [1]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                provider.propose_tool({"goal": GOAL, "allowed_tools": invalid})

    def test_propose_tool_rejects_malformed_content_without_partial_last_call(self):
        provider = OllamaModelProvider("test-model", endpoint=self.endpoint)
        for content in ("not json", json.dumps(["grasp"]), json.dumps("grasp")):
            with self.subTest(content=content):
                _ProposalHandler.content_override = content
                with self.assertRaises(LocalModelError):
                    provider.propose_tool({"goal": GOAL})
                self.assertEqual(provider.last_call, {})

    def test_propose_tool_validates_context_before_any_request(self):
        provider = OllamaModelProvider("test-model", endpoint=self.endpoint)
        for context in (["goal"], {"bad": float("nan")}):
            with self.subTest(context=context), self.assertRaises(ValueError):
                provider.propose_tool(context)
        self.assertIsNone(_ProposalHandler.request_payload)

    def test_verify_at_destination_is_three_valued(self):
        def verdict(location, confidence=0.95, target=TARGET):
            return verify_at_destination(
                EnvironmentObservation(target, location, confidence),
                target_id=TARGET,
                destination_id=DESTINATION,
            )

        self.assertEqual(verdict(DESTINATION), VerificationStatus.CONFIRMED)
        self.assertEqual(verdict("table"), VerificationStatus.REFUTED)
        for observation in (
            verdict(None),
            verdict("table", 0.4),
            verdict(DESTINATION, target="blue_block"),
        ):
            self.assertEqual(observation, VerificationStatus.INSUFFICIENT_EVIDENCE)


class AgentPhaseTraceTests(unittest.TestCase):
    def test_phase_boundaries_follow_real_loop_and_export_ndjson(self):
        trace = AgentTraceRecorder()
        report = _agent(
            ScriptedProvider(_tabletop_policy),
            FakeWorld("table"),
            high_impact={ActionType.PLACE},
            confirm=lambda action: True,
            trace_sink=trace,
        ).run(
            goal=GOAL,
            target_id=TARGET,
            destination_id=DESTINATION,
            run_id="run-trace-1",
        )
        self.assertEqual(report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        phases_by_step: dict[str, list[str]] = {}
        for event in trace.events:
            phases_by_step.setdefault(event["step_id"], []).append(event["phase"])
        self.assertEqual(
            phases_by_step,
            {
                "observe-1": ["observe", "verify"],
                "decision-1": ["plan", "validate", "execute"],
                "observe-2": ["observe", "verify"],
                "decision-2": ["plan", "validate", "execute"],
                "observe-3": ["observe", "verify"],
            },
        )
        self.assertEqual(len(trace.events), 12)
        previous_start = -1
        for event in trace.events:
            self.assertEqual(event["run_id"], "run-trace-1")
            self.assertIn(event["phase"], AGENT_TRACE_PHASES)
            self.assertEqual(type(event["ts_ns"]), int)
            self.assertEqual(type(event["end_ns"]), int)
            self.assertGreaterEqual(event["ts_ns"], previous_start)
            self.assertGreaterEqual(event["end_ns"], event["ts_ns"])
            self.assertEqual(type(event["pid"]), int)
            previous_start = event["ts_ns"]
        for step_id in phases_by_step:
            rows = [event for event in trace.events if event["step_id"] == step_id]
            self.assertEqual(len({row["action_id"] for row in rows}), 1)
            self.assertEqual(len({row["observation_id"] for row in rows}), 1)
        first_decision = next(event for event in trace.events if event["step_id"] == "decision-1")
        first_observation = next(event for event in trace.events if event["step_id"] == "observe-1")
        second_decision = next(event for event in trace.events if event["step_id"] == "decision-2")
        second_observation = next(event for event in trace.events if event["step_id"] == "observe-2")
        self.assertEqual(first_decision["observation_id"], first_observation["observation_id"])
        self.assertEqual(second_decision["observation_id"], second_observation["observation_id"])
        self.assertEqual(first_decision["action_id"], first_decision["action_id"])
        self.assertEqual(
            first_decision["action_id"],
            "rua:red_block->tray:run-trace-1:decision-1",
        )
        self.assertEqual(second_decision["action_id"], "rua:red_block->tray:run-trace-1:decision-2")
        self.assertIn("run-trace-1", first_decision["action_id"])

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "trace.ndjson"
            self.assertEqual(trace.write_ndjson(path), len(trace.events))
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows, trace.events)
        self.assertEqual(
            set(rows[0]),
            {"run_id", "step_id", "action_id", "observation_id", "phase", "ts_ns", "end_ns", "pid"},
        )

    def test_trace_omits_phases_that_did_not_run(self):
        rejected = AgentTraceRecorder()
        report = _agent(
            ScriptedProvider(lambda context: {"action_type": "teleport", "target_id": TARGET, "parameters": {}}),
            FakeWorld("table"),
            trace_sink=rejected,
        ).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-rejected")
        self.assertEqual(report.outcome, RuaOutcome.REJECTED)
        self.assertEqual(
            [(event["step_id"], event["phase"]) for event in rejected.events],
            [("observe-1", "observe"), ("observe-1", "verify"), ("decision-1", "plan"), ("decision-1", "validate")],
        )

        already_done = AgentTraceRecorder()
        report = _agent(ScriptedProvider(_tabletop_policy), FakeWorld(DESTINATION), trace_sink=already_done).run(
            goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-tray"
        )
        self.assertEqual(report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertEqual((report.decisions, report.tool_calls), (0, 0))
        self.assertEqual(
            [(event["step_id"], event["phase"]) for event in already_done.events],
            [("observe-1", "observe"), ("observe-1", "verify")],
        )

    def test_a_raising_trace_sink_never_changes_the_run(self):
        calls = []

        def failing_sink(event):
            calls.append(event["phase"])
            raise RuntimeError("trace sink unavailable")

        report = _agent(
            ScriptedProvider(_tabletop_policy),
            FakeWorld("table"),
            high_impact={ActionType.PLACE},
            confirm=lambda action: True,
            trace_sink=failing_sink,
        ).run(goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="run-sink-down")
        # The sink is optional observability: its failure must not turn a completed
        # run into an exception or change the final outcome.
        self.assertEqual(report.outcome, RuaOutcome.VERIFIED_COMPLETE)
        self.assertEqual(calls[:1], ["observe"])
        self.assertIn("execute", calls)

    def test_trace_validation_rejects_bad_events_and_run_ids(self):
        trace = AgentTraceRecorder()
        good = {
            "run_id": "r",
            "step_id": "s",
            "action_id": "a",
            "observation_id": "o",
            "phase": "plan",
            "ts_ns": 1,
            "end_ns": 2,
            "pid": 1,
        }
        trace(good)
        for mutation in (
            {**good, "phase": "done"},
            {**good, "extra": 1},
            {**good, "end_ns": 0},
            {**good, "run_id": "bad\nid"},
            {**good, "ts_ns": True},
        ):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                trace(mutation)
        self.assertEqual(len(trace.events), 1)
        provider = ScriptedProvider(_tabletop_policy)
        with self.assertRaisesRegex(ValueError, "run_id"):
            _agent(provider, FakeWorld("table"), trace_sink=AgentTraceRecorder()).run(
                goal=GOAL, target_id=TARGET, destination_id=DESTINATION, run_id="bad\nrun"
            )
        self.assertEqual(provider.contexts, [])


if __name__ == "__main__":
    unittest.main()
