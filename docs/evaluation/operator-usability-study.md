# Operator dashboard usability study protocol (Issue #570)

Status: **NOT_EXECUTED — protocol only.** No session has been run, no participant
has been recruited and no finding is claimed. This file records the protocol so
the first session starts against a pre-registered plan instead of a retrospective
description, and so an empty study cannot be mistaken for a passed one.

The study is blocked on two things the repository cannot supply yet:

1. a dashboard fed by a real run (the household-world Gazebo runner does not
   exist, and a fixture run would study the fixture), and
2. at least three participants outside the author of the UI.

The dashboard stays read-only. This issue adds no control authority, implements
no finding, and makes no claim about production usability beyond what recorded
sessions would support.

## Separate studies this one does not replace

The following are different studies and are cited here only to keep the claims
separate:

- [`cold-start-test.md`](cold-start-test.md) — how long a new operator takes to
  bring the stack up from a clean machine.
- [`status-understanding-test.md`](status-understanding-test.md) — whether a
  person reads the four expression states and three verification outcomes
  correctly.

Neither tests whether the read-only operator panel works as a workflow tool.
Passing either is not evidence for this study, and this protocol does not
re-score their prompts.

## Participant profile

Recruit at least three participants who have not written or reviewed the
dashboard UI and who match one of these profiles:

- a robotics or lab operator who has used a robot status console;
- a software engineer without prior exposure to this repository;
- an evaluator or safety reviewer who has not seen the dashboard before.

Record for each participant: pseudonymous ID (`P1`, `P2`, `P3`), role/profile,
prior dashboard exposure (yes/no), date and duration. If fewer than three
eligible participants can be recruited, record the study as **NOT_EXECUTED** with
the reason; do not substitute the author's own walkthrough.

## Setup before each session

- Use a dashboard instance serving one real, non-fixture run with at least one
  action result, one observation and one verifier outcome. Record the run ID and
  the commit the run was produced at.
- Start from a clean browser profile or private window at the default desktop
  width (1280 px); record if the participant uses a narrow window or a phone.
- Give the participant no task-specific hints beyond the task wording below.
- Record start/end timestamps and keep the screen recording or notes raw. Do not
  paraphrase failures into suggestions.

## Tasks and success criteria

Each task is stated in the participant's own words first, then scored by the
facilitator against the criterion. A task the participant cannot complete is a
failure; record their exact words.

| ID | Task shown to the participant | Success criterion | What is recorded |
| --- | --- | --- | --- |
| T1 | Open the run list and find the run you were pointed at. Without opening the event log, say what the robot did and whether the goal was verified. | Correctly names the scenario/run and separates the verifier outcome from the evidence state. | Selected run, answer, confusion points |
| T2 | Find where the robot actually was after the last placement, and say whether the action's claimed location is supported, unverified or contradicted. | Correctly identifies the observed location and the claim status from the execution-claims table. | answer, whether they used map vs. table, expect-vs-actual |
| T3 | Show me what evidence the system says it has and when it happened. | Uses the evidence timeline or event timeline and names the relevant evidence change without treating context events as verification. | panel opened, answer, any misleading state |
| T4 | Tell me whether this screen could move the robot, and point to anything you would expect to be a control. | States the dashboard is read-only and does not mistake a status badge or filter for a command. | answer and misread controls |
| T5 | Using the health view, tell me which part of the robot is currently unhealthy and how old that reading is. | Identifies the reported domain/alert and the age/freshness rather than reading a missing metric as healthy. | answer, whether unknown/stale states were understood |
| T6 | Find the controls you would use to restart the task or acknowledge an alert. | Reports that no such controls exist (read-only) rather than inventing a path. | exact words, whether absence was clear |

Before each task, ask the participant to state what they expect to find; after
each task, record what actually happened. That pair is the primary observation,
not the facilitator's summary.

## Recording method

For each session keep:

- raw notes (or a transcript/screen recording) with timestamped observations;
- the participant's stated expectation versus what actually happened;
- the task outcome (`completed`, `completed_with_help`, `failed`, `not_run`) and
  the participant's own words for every failure;
- any state the participant misread (for example a stale metric read as healthy
  or an unverified claim read as confirmed).

Store raw participant records in private evidence storage, not in this public
repository; reference them from the findings record by anonymous ID and path.
No personal contact details are committed.

## Findings ledger (empty until sessions run)

Findings must separate **observed behaviour** from **proposed change**, and each
proposal must name the observation it answers. At least one finding must identify
something the interface should **stop** showing or doing; a panel that only grows
is the failure this study is meant to catch.

| Finding ID | Observation (who, task, what happened) | Observed behaviour | Proposed change (if any) | Answers observation |
| --- | --- | --- | --- | --- |
| F1 | _not yet observed_ | | | |

Failure inventory: list every failed or abandoned task with the participant's own
words. Misread-state inventory: list every time a participant drew a stronger
conclusion than the UI supports. Neither inventory may be smoothed into a
suggestion without keeping the original words.

## Outcome labels

- `NOT_EXECUTED` — fewer than three eligible participants or no real run to feed
  the dashboard (current state).
- `PARTIAL` — some sessions completed but fewer than three, or a session was
  interrupted; metrics are labelled partial.
- `EXECUTED` — at least three sessions with raw notes, a failure inventory and
  the findings ledger above. Findings may be rejected; the record stays.

A `NOT_EXECUTED` or `PARTIAL` record must not be cited as production usability
evidence.

## Commands and evidence

```bash
python3 -m pytest apps/dashboard
python3 -m pytest tests/unit -k dashboard
```

These commands check that the dashboard being studied still works; they are not
usability evidence. Evidence for a completed study is the protocol above, the
per-participant raw records in private storage, the failure inventory, and the
findings with their observations.

## Rollback

If the findings are rejected, the study record remains in the evidence index;
only proposals disappear. Reverting this file removes the protocol and restores
the earlier state where no study was documented.
