# Workbench — Robot-Use Agent Platform

> **机器人智能体规划、执行与验证平台。先验证，再说完成。**
>
> 模型依据当前环境观测与历史结果提议下一步受限工具调用，由现有类型化工具门禁决定是否允许执行，
> 再由独立观测与验证器决定是否完成。ACT/VLA 策略继续作为可选的底层执行策略。

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License](https://img.shields.io/badge/license-Apache--2.0-2ea44f)](LICENSE)
[![Release](https://img.shields.io/github/v/release/Quchaosheng/workbench-mobile-home-robot?display_name=tag)](https://github.com/Quchaosheng/workbench-mobile-home-robot/releases/latest)
[![CI](https://github.com/Quchaosheng/workbench-mobile-home-robot/actions/workflows/ci.yml/badge.svg)](https://github.com/Quchaosheng/workbench-mobile-home-robot/actions)

![VORA 家务机器人](docs/assets/workbench-home-robot-market-v18.png)

<p align="center"><img src="docs/assets/vora-logo.svg" alt="VORA" width="360"></p>

**产品名：** VORA Home Robot  ·  **工程仓库 / 运行时：** `workbench-mobile-home-robot`（Workbench）

VORA 是面向用户的产品品牌；Workbench 继续作为工程仓库和证据优先运行时的名称，仓库名
`workbench-mobile-home-robot` 保持不变。标志由开放角度和偏心轨道构成，保持识别度，同时不把品牌
绑定在某一种机器人用途上。

**定位：** Workbench 是 **Robot-Use Agent（RUA）平台**——机器人智能体的规划、执行与验证平台。
智能体循环让模型针对当前观测提议下一步受限工具调用，执行前唯一门禁仍是 `ToolRegistry` 与
`PolicyValidator`，完成与否由独立观测和验证器决定，模型不能自行宣告完成。ACT/VLA 策略保留为可选的
底层策略。

[English](README.md) · [可旋转的 3D 产品视图](docs/assets/premium-product-render.html)

**当前软件版本：** [v2.0.0](https://github.com/Quchaosheng/workbench-mobile-home-robot/releases/tag/v2.0.0)，
覆盖多场景注册表、统一的内核事件存储、生成的发布与就绪门禁，以及 Revision D 移动双臂描述。
它仍是纯软件基线。

## 为什么做 Workbench？

很多机器人 Demo 把“命令已接受”当成“任务已完成”。Workbench 把证据放回主链路：

```text
目标 + 观测 + 历史 -> 模型/提议器给出下一步受限工具调用
  -> ToolRegistry -> PolicyValidator -> 受信执行器 -> 独立观测
  -> 验证器 -> 已确认 / 未满足 / 证据不足 -> 回放/看板
```

| 层 | 职责 |
| --- | --- |
| 意图 | 依据当前观测与历史，从小而严格的动作词表中提议下一步工具调用 |
| 执行 | 由受信运行时下发并记录 |
| 验证 | 检查动作后的独立证据，不信任模型自报成功 |
| 回放 | 从追加式事件流重建状态 |

### 两个执行面，一个仓库

Workbench 同时承担这条闭环的两半。它们各自的主张不同，仓库把这一区别保留在
明面上，而不是抹平：

| 执行面 | 语言 | 负责 | 位置 |
| --- | --- | --- | --- |
| 证据面 | Python | 事件库、世界模型、验证器、回放、dashboard、评估 | `services/`、`libs/`、`tools/`、`apps/` |
| 执行面 | C++ / ROS 2 | 受限任务编排、设备命令、运行时诊断、任务历史 | [`integrations/embodied_agent_runtime/`](integrations/embodied_agent_runtime/README.md) |

两者的唯一交点是 `/runtime/task_events` 上的终态 `TaskEvent`，由
[`integrations/ros2_runtime/`](integrations/ros2_runtime/README.md) 转成一条
`action_result` 事件。`TaskEvent` 只证明 Action 终态与协议结果，从不证明执行器
真的动了；那个主张仍归世界模型验证器与观测证据。两半放在同一个仓库，是为了让
这条边界能在一个 diff 里被审查，而不是为了合并两种主张。

证据面只需要 Python 3.12 即可离线运行；执行面需要 ROS 2 Jazzy 和 Linux Docker
宿主，因此纯 Python 改动不会触发它的构建。

## 3 分钟开始

要求：Python 3.12。离线运行时不需要 GPU。

```bash
git clone https://github.com/Quchaosheng/workbench-mobile-home-robot.git
cd workbench-mobile-home-robot
python -m pip install -e ".[dev]"
python tools/scripts/sim_cli.py doctor
python tools/scripts/sim_cli.py run normal-001 --runner scripted --output-dir runs/demo
```

运行完整的可移植检查：

```bash
python -m pytest -q
python -m ruff check .
```

脚本 runner 会生成包含 manifest、场景、事件、日志、metadata 和 SHA-256 checksum 的可回放 artifact，并明确标记为 `SCRIPTED_FIXTURE`。

## Robot-Use Agent（第一条竖切）

平台方向是 **Robot-Use Agent（RUA）**：模型不再从固定任务模板里选一个，而是基于当前环境观测与
有界历史结果，提议下一步**一个**受限工具调用；能否执行仍由现有类型化工具栈决定：

```text
观测 + 历史 -> 模型提议一个工具调用（不可信 JSON）
  -> ToolRegistry -> PolicyValidator -> ExecutionController -> 执行器
  -> 独立观测 -> 验证器 -> 已确认 / 未满足 / 证据不足
```

第一条最小竖切位于 `services/agent_runtime/workbench_agent_runtime/robot_use_agent.py`，复用
`SemanticAction`、`ActionType`、`ToolRegistry`、`PolicyValidator`、`ExecutionController` 与
`OllamaModelProvider`。数据流、失败关闭规则和使用示例见
[RUA 最小切片说明](docs/architecture/robot-use-agent.md)。

**当前验证范围：** `tests/unit/test_robot_use_agent.py` 中的确定性单元测试——fake provider、
fake executor、fake observer，以及一个只验证 Ollama 请求形状的本地 HTTP stub。可选
`AgentTraceRecorder` 只在真实阶段边界记录时间，不改变循环决策。另完成一次真实本地 Ollama smoke
（`qwen3:0.6b` 三场景正向、`qwen2.5:0.5b` fail-closed 对照），执行器/observer 仍是确定性 fake；
见[真实本地模型 smoke 记录](docs/experiments/rua-ollama-smoke-2026-12-17.md)。未验证仿真器、硬件或通用模型成功率。

```bash
python -m pytest tests/unit/test_robot_use_agent.py -q
```

### 交互入口：RUA / CUA Console（三库联动调试台）

[`apps/rua-console/`](apps/rua-console/README.md) 是本地工程控制台，真实联动三个仓库：
Workbench Python `RobotUseAgent` 完成门禁、派发与独立验证并写出 AgentTrace NDJSON；已编译的
det-embodied-rt C++ `det_rt_skill_runner` 处理派发的 RUA 技能（另有 CUA + RUA 队列用例，验证重复提交、
取消确认与下一条派发）；已编译的 RoboTraceOpt `rtopt_cli --agent-events` 解析真实 NDJSON 并输出报告与
Perfetto JSON。页面直接呈现真实响应、命令与原始产物，不是 JS 重写的状态机。Workbench 场景使用确定性
scripted provider 与桌面世界，不调用真实 Ollama 或机器人硬件。

```bash
.venv/bin/python apps/rua-console/serve.py --port 4173   # 打开 http://127.0.0.1:4173/
.venv/bin/python apps/rua-console/verify.py              # 89 项 API/产物/静态路由验收
```

请使用仓库 `.venv`（Python 3.12 + pydantic），并先在相邻仓库 det-embodied-rt 与 RoboTraceOpt 各运行一次 `bash build.sh`；详见控制台 README。

![RUA / CUA 控制台](apps/rua-console/screenshots/01-desktop-table.png)

## 当前包含

- Robot-Use Agent 第一条竖切：基于观测与历史的工具提议，经 `ToolRegistry`、`PolicyValidator` 与独立验证器约束（fake 端口单测 + 一次本地真实 Ollama smoke，执行器/observer 仍为 fake）。
- RUA / CUA 真实联动控制台：Workbench 执行记录 + det C++ SkillRuntime runner + RoboTrace CLI 报告、原始产物与归档实验记录，位于 `apps/rua-console/`。
- `confirmed`、`refuted`、`insufficient_evidence` 三态验证。
- 严格 JSON schema 与对应的 Pydantic 契约。
- 带完整性校验回放的追加式 SQLite 事件库。
- 受限语义工具的失败关闭式策略校验。
- 只读 dashboard 与确定性仿真 fixture。
- MCU、CAN、Motion、BSP 的软件基础边界。
- ROS 2 执行运行时：BehaviorTree.CPP 编排、嵌套 Action、SocketCAN 设备控制、运行时诊断与 SQLite 任务历史。

## 可选：OmniLink 知识层

[OmniLink AI](https://github.com/vivekmaru/omnilink-ai) 是独立运行的知识服务，用于检索维修笔记、ADR、Issue 和 Workbench 运行摘要。它不参与规划、执行、验证或机器人控制。

```bash
git clone https://github.com/vivekmaru/omnilink-ai.git
cd omnilink-ai
npm install
npm run dev                 # 通常监听 http://127.0.0.1:3000
```

Workbench 通过 [`integrations/omnilink/`](integrations/omnilink/) 中的标准库适配器访问：

```python
from integrations.omnilink import OmniLinkClient

client = OmniLinkClient("http://127.0.0.1:3000")
results = client.search("gripper calibration")
answer = client.ask("Which calibration notes mention the gripper?")
```

只能导出有界的运行摘要。原始 JSONL、`TaskGraph`、`SemanticAction`、动作结果、相机数据和安全状态始终留在 Workbench。捕获 `OmniLinkError` 可保证知识服务不可用时离线流程继续。部署和安全要求见[集成说明](integrations/omnilink/README.md)。

## 诚实状态

离线运行时和软件边界已有测试。端到端 Gazebo 世界、真实感知、语义运动执行和物理硬件证据尚不构成发布承诺。
Robot-Use Agent 切片已有确定性单元测试证据，并额外完成一次本地真实 Ollama smoke；其执行器/observer 仍为确定性 fake，
不代表真实机器人运行或通用模型成功率。
当前证据边界见 [`docs/architecture/`](docs/architecture/) 和 [`sim/README.md`](sim/README.md)。

## 文档

- [用户指南](docs/user-guide/index.md)
- [Robot-Use Agent 最小切片](docs/architecture/robot-use-agent.md)
- [产品证据层](docs/product/README.md)
- [系统架构](docs/architecture/system.md)
- [仿真边界](sim/README.md)
- [Motion 基础](robot/control/README.md)
- [安全 MCU](firmware/mcu/README.md)
- [机器人 BSP](bsp/README.md)
- [多主机部署](docs/deployment/multi-host.md)
- [安全策略](SECURITY.md)

<!-- BEGIN GENERATED: scenario-readiness -->

### 场景就绪状态

由 `tools/scripts/readiness_report.py` 依据 [`docs/evaluation/readiness-report-v1.json`](docs/evaluation/readiness-report-v1.json) 生成。它说明当前提交的软件对每个场景做到什么程度。它不代表发布批准。它也不是物理或 Gazebo 证据。详见 [多场景就绪报告](docs/evaluation/multi-scenario-readiness.md)。

| 场景 | 证据类别 | 可否发布 | 执行状态 |
| --- | --- | --- | --- |
| `clear-workspace@0.2` | software, scripted_fixture | 否 | SCRIPTED_FIXTURE |
| `inspect-workpieces@0.2` | software, scripted_fixture | 否 | SCRIPTED_FIXTURE |
| `kit-three-parts@0.2` | software, scripted_fixture | 否 | SCRIPTED_FIXTURE |
| `pick-place-red-block@1.0` | software, scripted_fixture | 否 | SCRIPTED_FIXTURE |
| `sort-parcels@0.2` | software, scripted_fixture | 否 | SCRIPTED_FIXTURE |

<!-- END GENERATED: scenario-readiness -->

## 许可证

Apache-2.0，详见 [LICENSE](LICENSE)。

<!-- BEGIN GENERATED: phase-status -->

### 阶段门禁状态

由 `tools/scripts/phase_gates.py` 依据 [`docs/releases/phase-status-v1.json`](docs/releases/phase-status-v1.json) 生成。它说明当前提交对每个多场景交付阶段证明了什么。它不代表发布批准。它也不是物理或 Gazebo 证据。详见 [阶段门禁](docs/releases/phase-gates.md)。

| 阶段 | 门禁状态 | 已完成 | 证据类别 | 可否发布 |
| --- | --- | --- | --- | --- |
| Phase 1 | COMPLETE | 是 | scripted_fixture | 否 |
| Phase 2 | COMPLETE | 是 | scripted_fixture | 否 |
| Phase 3 | BLOCKED | 否 | none | 否 |
| Phase 4 | COMPLETE | 是 | scripted_fixture | 否 |

<!-- END GENERATED: phase-status -->
