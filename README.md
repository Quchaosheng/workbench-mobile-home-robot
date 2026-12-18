# Workbench — Robot-Use Agent Platform

> **Verify before you say done.**
>
> A Robot-Use Agent platform for mobile domestic robots: a model proposes the
> next bounded tool call from the current observation and history, existing
> typed-tool gates decide whether it may run, and an independent verifier decides
> whether the task is complete. ACT/VLA policies remain optional low-level
> executors.

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/license-Apache--2.0-2ea44f)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Quchaosheng/workbench-mobile-home-robot?display_name=tag)](https://github.com/Quchaosheng/workbench-mobile-home-robot/releases/latest)
[![CI](https://github.com/Quchaosheng/workbench-mobile-home-robot/actions/workflows/ci.yml/badge.svg)](https://github.com/Quchaosheng/workbench-mobile-home-robot/actions)

![VORA Home Robot](docs/assets/workbench-home-robot-market-v18.png)

<p align="center"><img src="docs/assets/vora-logo.svg" alt="VORA" width="360"></p>

**Product name:** VORA Home Robot<br>
**Repository/runtime:** `workbench-mobile-home-robot` (Workbench)

VORA is the product brand; Workbench remains the engineering repository and
evidence-first runtime name. The repository name `workbench-mobile-home-robot` is
unchanged. The VORA mark uses an open angle and off-axis orbit to stay
distinctive without binding the identity to one robot use case.

**Positioning:** Workbench is a **Robot-Use Agent (RUA) platform** — robot-agent
planning, execution and verification. The agent loop asks a model to propose one
bounded tool call for the current situation, keeps `ToolRegistry` and
`PolicyValidator` as the only gate before execution, and lets an independent
observation plus verifier — never the model — decide completion. ACT/VLA
strategies are kept as optional low-level policies.

[简体中文](README.zh-CN.md) · [Interactive 3D view](docs/assets/premium-product-render.html)

**Current software release:** [v2.0.0](https://github.com/Quchaosheng/workbench-mobile-home-robot/releases/tag/v2.0.0),
covering the multi-scenario registry, the consolidated kernel event store,
generated release and readiness gates, and the Revision D mobile bimanual
description. It remains a software-only baseline.

## Why Workbench?

Robot demos often treat “command accepted” as “task complete”. Workbench keeps
the proof in the loop:

```text
goal + observation + history -> model/proposer suggests one bounded tool call
  -> ToolRegistry -> PolicyValidator -> trusted executor -> independent observation
  -> verifier -> confirmed / refuted / insufficient_evidence -> replay/dashboard
```

| Layer | Responsibility |
| --- | --- |
| Intent | Propose one next tool call from the small, typed action vocabulary using observation and history |
| Execution | Dispatch through trusted runtime code |
| Verification | Check independent post-action evidence; never trust the model's completion claim |
| Replay | Rebuild the state from an append-only event stream |

### Two execution planes, one repository

Workbench carries both halves of the loop. They make different claims, and the
repository keeps that difference visible instead of flattening it:

| Plane | Language | Owns | Lives in |
| --- | --- | --- | --- |
| Evidence | Python | Event store, World Model, verifier, replay, dashboard, evaluation | `services/`, `libs/`, `tools/`, `apps/` |
| Execution | C++ / ROS 2 | Bounded task orchestration, device commands, runtime diagnostics, task history | [`integrations/embodied_agent_runtime/`](integrations/embodied_agent_runtime/README.md) |

They meet at exactly one artefact: the terminal `TaskEvent` on
`/runtime/task_events`, which
[`integrations/ros2_runtime/`](integrations/ros2_runtime/README.md) turns into an
`action_result` event. A `TaskEvent` proves an Action terminal status and a
protocol outcome; it never proves an actuator moved. That claim stays with the
World Model verifier and observation evidence. Keeping both planes in one
repository makes the boundary reviewable in a single diff — it does not merge
the two claims.

The evidence plane runs offline with Python 3.12 alone. The execution plane needs
ROS 2 Jazzy and a Linux Docker host, so a Python-only change never builds it.

## Quickstart

Requirements: Python 3.12. No GPU is required for the offline runtime.

```bash
git clone https://github.com/Quchaosheng/workbench-mobile-home-robot.git
cd workbench-mobile-home-robot
python -m pip install -e ".[dev]"
python tools/scripts/sim_cli.py doctor
python tools/scripts/sim_cli.py run normal-001 --runner scripted --output-dir runs/demo
```

Run the full portable checks:

```bash
python -m pytest -q
python -m ruff check .
```

The scripted runner writes a replayable artifact (manifest, scene, events,
logs, metadata, and SHA-256 checksums) labelled `SCRIPTED_FIXTURE`.

## Robot-Use Agent (first slice)

The platform direction is **Robot-Use Agent (RUA)**: the model proposes the next
bounded tool call from the current environment observation and bounded history,
instead of selecting a fixed task template. The existing typed-tool stack stays
in charge of what may run:

```text
observation + history -> model proposes one tool call (untrusted JSON)
  -> ToolRegistry -> PolicyValidator -> ExecutionController -> executor
  -> independent observation -> verifier -> confirmed / refuted / insufficient_evidence
```

This first vertical slice lives in
`services/agent_runtime/workbench_agent_runtime/robot_use_agent.py` and reuses
`SemanticAction`, `ActionType`, `ToolRegistry`, `PolicyValidator`,
`ExecutionController` and `OllamaModelProvider`. See the
[RUA slice note](docs/architecture/robot-use-agent.md) for the data flow,
fail-closed rules and usage snippet.

**Verified scope:** deterministic unit tests in
`tests/unit/test_robot_use_agent.py` with a fake proposal provider, fake executor
and fake observer, plus a local HTTP stub for the Ollama request shape. An
optional `AgentTraceRecorder` captures phase boundaries without changing loop
decisions. A real local Ollama smoke (`qwen3:0.6b` positive three-environment,
`qwen2.5:0.5b` fail-closed control) ran against the fake executor/observer; see
[the smoke record](docs/experiments/rua-ollama-smoke-2026-12-17.md). No simulator,
hardware or general model success rate has been validated.

```bash
python -m pytest tests/unit/test_robot_use_agent.py -q
```

### Interactive entry: RUA / CUA Console

[`apps/rua-console/`](apps/rua-console/README.md) is a local engineering console
that runs the three repositories together: Workbench's Python `RobotUseAgent`
produces a gated, independently verified action record and AgentTrace NDJSON;
the compiled det-embodied-rt C++ `det_rt_skill_runner` handles the dispatched
RUA skills (plus a CUA + RUA queue case with duplicate, cancel-confirmation and
next-dispatch checks); and the compiled RoboTraceOpt `rtopt_cli --agent-events`
parses the real trace into a report and Perfetto JSON. The page shows the
actual responses, commands and raw artifacts, not a JavaScript reimplementation.
The Workbench scenario uses a deterministic scripted provider and tabletop
world, not Ollama or real robot hardware.

```bash
.venv/bin/python apps/rua-console/serve.py --port 4173   # http://127.0.0.1:4173/
.venv/bin/python apps/rua-console/verify.py              # 89 API/artifact/static checks
```

Start with the repo `.venv` (Python 3.12 + pydantic); build det-embodied-rt and
RoboTraceOpt first (`bash build.sh` in each sibling repository). See the console README for the exact
setup and boundaries.

![RUA / CUA Console](apps/rua-console/screenshots/01-desktop-table.png)

## What is included

- First Robot-Use Agent slice: observation- and history-conditioned tool proposals gated by `ToolRegistry`, `PolicyValidator`, and an independent verifier (fake-port unit tests plus a local real-Ollama smoke with fake executor/observer).
- RUA / CUA live console: real Workbench loop + det C++ SkillRuntime runner + RoboTrace CLI report, raw artifacts and archived evidence in `apps/rua-console/`.
- Evidence-first verification with `confirmed`, `refuted`, and `insufficient_evidence`.
- Strict JSON schemas and matching Pydantic contracts.
- Append-only SQLite event storage with integrity-checked replay.
- Fail-closed policy validation for bounded semantic tools.
- Read-only dashboard and deterministic simulation fixtures.
- Software-only foundations for MCU, CAN, Motion, and BSP boundaries.
- The ROS 2 execution runtime: BehaviorTree.CPP orchestration, nested Actions, SocketCAN device control, runtime diagnostics and SQLite task history.

## Assurance track (optional)

The runtime is also described as an assurance surface: a register of invariants,
each naming the code that enforces it and the test that proves it, plus an
acceptance matrix that says which terminal state each injected fault must reach.
Only the nominal case may expect a confirmed goal; every fault must end in
`insufficient_evidence` or `refuted`.

```bash
python3 tools/scripts/check_assurance.py --check-generated
```

The register is at [`docs/assurance/`](docs/assurance/) and the readable page is
[`docs/architecture/assurance-track.md`](docs/architecture/assurance-track.md).
This track is **runtime assurance, not a functional-safety certification**: no
row is a SIL, ASIL or ISO 26262 claim, and every current row is `SIMULATED`.
What that does and does not mean against ISO 12100, ISO 13849-1, ISO 13849-2 and
ISO 13482 is stated line by line, with a sayable / not-sayable table, in
[`docs/security/functional-safety-boundary.md`](docs/security/functional-safety-boundary.md).

Default behaviour is unchanged; the assurance mode is opt-in and reads the
evidence a normal run already writes.

## Optional: OmniLink knowledge layer

[OmniLink AI](https://github.com/vivekmaru/omnilink-ai) is an independent service
for searching maintenance notes, ADRs, issues, and Workbench run summaries. It
is not a planner, executor, verifier, or robot-control dependency.

```bash
git clone https://github.com/vivekmaru/omnilink-ai.git
cd omnilink-ai
npm install
npm run dev                 # normally http://127.0.0.1:3000
```

Workbench uses the standard-library adapter in [`integrations/omnilink/`](integrations/omnilink/):

```python
from integrations.omnilink import OmniLinkClient

client = OmniLinkClient("http://127.0.0.1:3000")
results = client.search("gripper calibration")
answer = client.ask("Which calibration notes mention the gripper?")
```

Only bounded run summaries are exportable. Raw JSONL, `TaskGraph`,
`SemanticAction`, action results, camera data, and safety state stay in
Workbench. Catch `OmniLinkError` so an unavailable knowledge service cannot
block offline operation. See the [integration guide](integrations/omnilink/README.md)
for deployment and security requirements.

## Honest status

The offline runtime and software boundaries are tested. End-to-end Gazebo worlds,
real perception, semantic motion execution, and physical hardware evidence are
not yet release claims. The Robot-Use Agent slice is verified with deterministic
unit tests plus a local real-Ollama smoke whose executor/observer were still
deterministic fakes; no real robot run or general model success rate is claimed. See [`docs/architecture/`](docs/architecture/) and
[`sim/README.md`](sim/README.md) for the current evidence boundary.

## Documentation

- [User guide](docs/user-guide/index.md)
- [Robot-Use Agent slice](docs/architecture/robot-use-agent.md)
- [Product evidence layer](docs/product/README.md)
- [System architecture](docs/architecture/system.md)
- [Simulation boundary](sim/README.md)
- [Motion foundation](robot/control/README.md)
- [Safety MCU](firmware/mcu/README.md)
- [Robot BSP](bsp/README.md)
- [Deployment](docs/deployment/multi-host.md)
- [Security policy](SECURITY.md)

<!-- BEGIN GENERATED: scenario-readiness -->

### Scenario readiness

Generated from [`docs/evaluation/readiness-report-v1.json`](docs/evaluation/readiness-report-v1.json) by `tools/scripts/readiness_report.py`. It states what the committed software is ready for; it grants no release approval and is not physical or Gazebo evidence. See [multi-scenario readiness](docs/evaluation/multi-scenario-readiness.md).

| Scenario | Evidence class | Release eligible | Execution status |
| --- | --- | --- | --- |
| `clear-workspace@0.2` | software, scripted_fixture | no | SCRIPTED_FIXTURE |
| `inspect-workpieces@0.2` | software, scripted_fixture | no | SCRIPTED_FIXTURE |
| `kit-three-parts@0.2` | software, scripted_fixture | no | SCRIPTED_FIXTURE |
| `pick-place-red-block@1.0` | software, scripted_fixture | no | SCRIPTED_FIXTURE |
| `sort-parcels@0.2` | software, scripted_fixture | no | SCRIPTED_FIXTURE |

<!-- END GENERATED: scenario-readiness -->

## License

Apache-2.0. See [LICENSE](LICENSE).

<!-- BEGIN GENERATED: phase-status -->

### Phase gate status

Generated from [`docs/releases/phase-status-v1.json`](docs/releases/phase-status-v1.json) by `tools/scripts/phase_gates.py`. It states which multi-scenario delivery phase proves itself; it grants no release approval and is not physical or Gazebo evidence. See [phase gates](docs/releases/phase-gates.md).

| Phase | Gate status | Completed | Evidence class | Release eligible |
| --- | --- | --- | --- | --- |
| Phase 1 | COMPLETE | yes | scripted_fixture | no |
| Phase 2 | COMPLETE | yes | scripted_fixture | no |
| Phase 3 | BLOCKED | no | none | no |
| Phase 4 | COMPLETE | yes | scripted_fixture | no |

<!-- END GENERATED: phase-status -->
