# ADR-0013: Operator actions are out of the MVP; confirmation, cancellation and latch release have separate owners

Status: **proposed** (Issue #596; requires Product / Interaction owner
acceptance — see [Approval register](#approval-register)). Until the named
owner records `approved`, this record fixes the recommendation and the authority
boundaries any later implementation must satisfy; it grants no UI, endpoint,
control-plane or release authority.

Date: 2026-12-27

Supersedes nothing. It records the decision behind
[`docs/architecture/operator-console-scope.md`](../architecture/operator-console-scope.md)
and cuts across the runtime boundaries in
[ADR-0009](ADR-0009-run-resource-lifecycle-boundaries.md) and the authority
matrix in
[`docs/product/design-partner-handoff.md`](../product/design-partner-handoff.md).

## Context

The read-only backend reports state and deliberately changes none. The
household tasks and the recovery policy already *ask* for human input, however:
`ask_confirm` is an allowed recovery action in
`sim/registry/pick-place-red-block.json#recovery_policy.allowed`, and
`ActionType.ASK_CONFIRM` exists in the semantic-action contract. A system that
can ask a human with no route for the answer to enter will grow one informally
the first time it matters.

Three different requests are currently conflated under "operator console". They
are not one feature and must not be decided as one:

| Request | What the system asks today | Why it is a distinct decision |
|---|---|---|
| `ask_confirm` | a human answer to a runtime question, or a policy confirmation of a high-impact action | a confirmation *input*, not a command to the robot |
| cancel a running task | end the current run, prevent further semantic dispatch, request safe-stop when motion may be active | a runtime-owned lifecycle transition |
| release a safety latch | clear a latched E-stop/inhibit so motion can be re-enabled | a physical-safety reset with an independent hardware/safety owner; never ordinary software authority |

`docs/architecture/operator-console-scope.md` already states the concern: a
future console needs a control boundary separate from redirected reads, identity
per action, and replayable audit evidence. It is a scope note, not a decision
record. This ADR is that record.

## Decision

### 1. No operator action surface is in this release

The product ships **no operator action surface**: no console route, no
authenticated control endpoint, no `/api/v1` write method, no operator UI, and
no new schema or event type. The three requests are answered separately:

| Request | Recommended product answer | Authorised actor | Explicitly not authorised |
|---|---|---|---|
| `ask_confirm` — a human answer to a runtime question | **Supported only through the existing in-process policy confirmation port** (`RobotUseAgent(confirm=...)`); not exposed as a console question or inbox in this release | the embedding caller that owns the confirmation port; for a future console, an authenticated Interaction/operator identity bound to the exact `action_id` | the model, the planner, a bystander dashboard, any `/api/v1` read, or an unauthenticated request |
| Cancel a running task | **Not supported by the product in this release**; runtime cancellation remains in-process (`PostActionLoop.cancel(reason)`) and is not reachable from outside the process | Runtime / Integration Owner for the run lifecycle; a future site operator may only *request* cancellation through an authenticated control boundary | scenario code, a model response, the read-only dashboard, or any `/api/v1` read |
| Release a safety latch | **Explicitly not supported — in this release or any release.** Latch/ E-stop reset stays a physical/manual act owned by MCU-Safety and the Safety Owner | physical site operator following the approved manual reset procedure, with MCU-Safety/Safety Owner disposition | Product, Interaction, Runtime, Model, dashboard, `/api/v1`, console, or any software path; software may read a latch state but may not clear it |

The recommended answer to the Issue's question "does an operator action surface
exist in the product at all?" is therefore **no for this release**, with
`ask_confirm` supported only at its existing in-process confirmation boundary and
latch release excluded permanently from software authority.

### 2. What the runtime does today when `ask_confirm` is reached and no answer can arrive

This section describes committed code, not aspiration. One pinned unit test
(`tests/unit/test_operator_actions_adr.py`) fails if the behaviour below drifts
without this record changing.

1. **Policy-level confirmation** (`services/agent_runtime/workbench_agent_runtime/robot_use_agent.py`,
   `policy_validator.py`). An action in `high_impact_actions` requires its exact
   `action_id` in `confirmed_action_ids`. The loop consults the optional
   `confirm(action)` callback. Only the exact boolean `True` is accepted:
   - `confirm is None`, `confirm` returning `False`, `1`, `"yes"` or any other
     non-`True` value, and `confirm` raising all leave the action unconfirmed.
   - The run ends with `RuaOutcome.CONFIRMATION_REQUIRED` /
     `RuaReasonCode.CONFIRMATION_REQUIRED`; the high-impact action is **not**
     dispatched and `confirmed_action_ids` stays empty.
   - **This fail-closed outcome is intended product behaviour.** The absence of
     an answer must deny, never guess.

2. **The `ActionType.ASK_CONFIRM` semantic action** (`tool_schemas.py`,
   `execution_controller.py`, `post_action.py`). The action passes tool-schema
   validation (`question` required; `timeout_s` bounded 1..600) and is then
   dispatched to the adapter like any other semantic action. The post-action
   gate classifies it as perception-free and returns
   `GateOutcome.NOT_APPLICABLE` / `GateReasonCode.NOT_A_STATE_CHANGING_ACTION`;
   when the adapter reports `completed`, the gate does not hold dependents back,
   so the run can advance past it. No component waits for a human or reads
   `timeout_s`; no human answer enters; the action itself has no answer field.
   **This is not intended as a supported way to obtain an answer.** It is
   recorded here as an open gap: a run that emits `ask_confirm` as a semantic
   action cannot treat its dispatch as a human confirmation, and the product
   must not report it as one. Closing the gap would require the control boundary
   and security review in section 3.

3. **Recovery hint `ask_confirm`** (`recovery.py`). `RecoveryLedger` selects
   `RecoveryAction.ASK_CONFIRM` and moves to `RecoveryState.AWAITING_CONFIRMATION`;
   the decision is recorded as a recovery step. The ledger exposes no method
   that accepts a human answer; it advances only on a new observation, a later
   policy-allowed decision, abort/safe-stop, or a confirming verification. **This
   is intended:** an unanswered request never completes a task and never unlocks
   a retry. It is also the concrete reason the product should not expose a
   confirmation prompt until section 3 exists.

4. **Cancellation** (`post_action.py`). `PostActionLoop.cancel(reason=...)`
   marks the in-process loop cancelled; every later step fails closed as
   `GateReasonCode.CANCELLED`. The backend has no route that calls it: write
   methods on `/api/v1/*` return `405 read_only`. **Not supported as an operator
   action in this release.**

5. **Safety latch** (`docs/product/design-partner-handoff.md`,
   `bsp/readiness.yaml` `BSP-GATE-SAFETY`). No code path clears a latched E-stop
   or safe-enable; the Software/console/Design Partner cannot override or reset
   it. **Intended and permanent for the console boundary.**

### 3. Authority model any future operator action surface must satisfy

If a later accepted ADR adds any operator action, it must satisfy all of the
following before merge. These are requirements on that future slice, not an
implementation here:

- **A control boundary separate from `/api/v1` reads.** Operator actions must not
  be added as POST/PUT/PATCH/DELETE methods on the read projection. Reads remain
  read-only; control uses a separately deployed, separately authenticated
  boundary so every bystander read endpoint cannot become an actuator.
- **An identity per action.** Every accepted action is attributed to an
  authenticated principal (role and subject), bound to the exact `run_id` and
  `action_id` it affects. A role or identity that cannot be established denies.
- **An explicit, narrow authority table.** Proposed minimum:
  - cancel: Runtime / Integration Owner (or a site operator role explicitly
    delegated by that owner), scoped to one run, never to a safety latch;
  - approve a re-attempt / confirmation: Interaction / Product Owner designates
    the operator role; the approval binds one exact `action_id` and one attempt,
    and cannot broaden a policy or waive a Safety Owner gate;
  - clear a latch: **nobody through the console** — physical/manual procedure
    with MCU-Safety and the Safety Owner only;
  - never authorised: the model, planner, scenario, read-only dashboard, another
    operator's session, or any `/api/v1` reader.
- **An audit record in the existing event vocabulary.** Each accepted or refused
  operator action emits a bounded record under the run identity using the
  existing event types and fields where they truthfully fit (`task_terminal` for
  a terminal transition, `action_result` with its existing canceled outcome,
  `recovery_started`/`recovery_complete` for recovery decisions). If no existing
  event type can represent an action truthfully, widening the Event Store
  vocabulary is a contract change requiring its own review; the control slice
  stops rather than writing a parallel, unversioned audit log.
- **Fail-closed when the console is unreachable.** A confirmation whose port is
  absent, raises, times out, or returns anything but an explicit acceptance is
  denied and the run ends `confirmation_required` (or stays unadvanced). A
  cancel that cannot be delivered does not report success; the run remains
  bounded by its own timeout/recovery budgets. A latch-release attempt fails and
  is never silently retried. Two operators, or an operator and the recovery
  ledger, must not both decide the next step: the first accepted decision wins
  and the second is refused with the holder named.

### 4. What this record does not add

This is a decision record only. It adds **no endpoint, no JSON schema change, no
Pydantic model change, no event type, no operator UI, no console process, no
authentication stack and no runtime behaviour**. Nothing in the tree becomes
partially built by this record; the current read-only posture and the existing
in-process confirmation port are unchanged. The scope note
[`operator-console-scope.md`](../architecture/operator-console-scope.md) remains
the description of what exists and now links here for the decision.

## Approval register

Per the repository rule that only a named human owner accepts scope, risk,
release or physical-safety decisions, this record is `proposed` until each owner
below records `approved` or an explicit blocking objection. A missing row is not
approval.

| Role | Owner | Status | Decision requested | Blocking objection |
|---|---|---|---|---|
| Product / Interaction | Product Owner (Issue #596 owner) | `REQUIRED` | accept "no operator action surface in this release", and the separate answers for `ask_confirm`, cancel and latch release | — |
| Safety | Safety Owner | `REQUIRED` | confirm latch release is never a console/software action, and that unanswered confirmation denies | — |
| Runtime | Runtime Owner | `REQUIRED` | confirm cancellation stays runtime-owned and in-process until a separate control boundary is accepted | — |

## Revisit trigger

Revisit this record when: a household task or Design Partner run cannot proceed
through the in-process confirmation port; a site operator needs to request
cancellation of a run that is reachable only through the dashboard; an operator
console is proposed; the Event Store vocabulary changes; or an incident shows a
confirmation prompt being answered informally outside the recorded port.

## What this record is not

It is not evidence that an operator console exists, not a security assessment of
such a console, not a safety case, and not authorisation to implement a control
plane. `ask_confirm` remaining unanswered in the semantic-action and recovery
paths is a recorded limitation, not a passed acceptance criterion.
