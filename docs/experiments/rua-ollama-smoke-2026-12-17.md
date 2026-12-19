# 真实本地 Ollama × RobotUseAgent smoke（2026-12-17）

> **范围**：真实本地 Ollama 推理 + 真实 `RobotUseAgent` 决策/门禁/阶段时间线；执行器与独立观测仍是
> 确定性 fake（`FakeWorld`），没有 Gazebo/MuJoCo/ROS 2/硬件。模型结果只表示本次 4 个 smoke 场景，
> 不是成功率、泛化能力或性能结论。

## 环境

- 机器：macOS 27.0 arm64（Apple M5），CPU 推理；临时 Ollama v0.40.23（`/tmp/ollama-local`，不进仓库），
  仅监听 `127.0.0.1:11434`；仓库外临时 Python 3.12.16 venv（pydantic 2.14.4 等，不进仓库）。
- 模型：`qwen3:0.6b`（Q4_K_M）用于正向 smoke；`qwen2.5:0.5b`（Q4_K_M）用于较弱的负向对照。
- 代码：当前工作树 `feat/...` 上的 `RobotUseAgent`（含 state-legal 工具收窄：模型 schema 只收到当前观测下合法的工具）
  与 `AgentTraceRecorder`；模型通过 `OllamaModelProvider.propose_tool` 调用。
- 复现：`ollama serve`，`ollama pull qwen3:0.6b`（或已有本地端点）；用 pydantic 环境执行
  `RobotUseAgent.run(goal="Put the red block from the table into the tray.", target_id="red_block", destination_id="tray", ...)`，
  provider=`OllamaModelProvider("qwen3:0.6b")`、observer/adapter=测试用 `FakeWorld(location)`。
  原始 `results.json` 与 4 份阶段 trace 归档在
  `项目/支撑资料/experiments/rua/ollama_smoke_2026-12-17/`。

## 结果

| 场景 / 模型 | outcome | reason | decisions / tool_calls | 实际派发动作 | completed |
|---|---|---|---|---|---|
| `qwen3:0.6b` · 目标在桌面（table） | `verified_complete` | `goal_verified` | 3 / 3 | `observe → grasp → place` | **True** |
| `qwen3:0.6b` · 目标已经在托盘（tray） | `verified_complete` | `goal_verified` | 0 / 0 | 无（未调用模型，独立验证直接确认） | **True** |
| `qwen3:0.6b` · 目标不可见（hidden） | `no_progress` | `repeated_ineffective_action` | 2 / 1 | 一次 `observe` 后重复无效被拦 | False |
| `qwen2.5:0.5b` · 目标在桌面（table） | `rejected` | `precondition_failed` | 2 / 1 | 先成功 `grasp`；随后提议 `place` 时 target_id 错写为 `destination_id`，**执行前被拒** | False |

- `qwen3:0.6b` 的 table 场景真实模型调用耗时（provider `last_call`）：latency 1173.8 ms，input/output tokens 480/194；
  hidden 场景 879.8 ms，401/138 tokens；tray 场景 0 次调用。数据来自临时本地模型，不代表其他机器/模型。
- 阶段 trace 中 table 场景出现 `observe-1..4` 与 `decision-1..3` 的 `observe/verify`、`plan/validate/execute`；
  未执行的阶段不出现，时间戳为真实 `time.monotonic_ns()`，不是合成延迟。
- 实验中确认的 agent 改进：可信前置条件把当前观测下不合法的工具从模型可选集合中移除（例如桌面上不提供 `place`，
  夹持后不提供 `grasp`）；同时 `_precondition_failure` 独立复核“未夹持不可 place、已夹持不可再 grasp”，不是只靠模型守规矩。
  较弱的 `qwen2.5:0.5b` 仍会输出不合前置条件的提议，但被 fail-closed 拒绝且零派发，说明安全门禁不依赖模型质量。

## 阶段 trace 的离线格式验证（不是联合运行）

把本次 `table.ndjson` 交给已有 RoboTraceOpt CLI 解析：
`RoboTraceOpt-v3/build/rtopt_cli --agent-events <table.ndjson> --trace /tmp/rua_ollama_table_trace.json`。
结果 rc=0：**17 个阶段事件 / 1 个 run / 7 个 step**，Perfetto JSON `json.load` 可解析；decision-1 里真实观测到
`plan` 约 1.56s、`validate` 约 0.15ms、`execute`（fake adapter）约 0.20ms，`dispatch/observe/verify` 如实列为 missing；
整个过程耗时约 4.19s。原始报告与 trace 归档在 `项目/支撑资料/experiments/rua/ollama_smoke_2026-12-17/robottrace/`。
这只证明 Workbench 导出的阶段格式能被 RoboTraceOpt 正确解析并保留缺口；不是两库联合运行时实验、不是因果归因，
也没有进入 RoboTrace 旧 `WindowStats` 门禁或产生 verdict。

## 仍未验证

- 真实 Gazebo/MuJoCo/ROS 2/机械臂/底盘、真实相机与传感器、长时间运行、并发、断电/重启恢复。
- 大模型/多模型成功率、提议质量与拒答率；Ollama/模型仅本地临时安装，不是 Workbench 的部署依赖。
- `AgentTraceRecorder` 未与 RoboTraceOpt 联合运行或自动归因；仅做过一次上述离线格式解析。
