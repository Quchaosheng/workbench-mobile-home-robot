# Robot-Use Agent 最小切片（第一条竖切）

> **状态：确定性单元测试 + 本地真实 Ollama smoke（模型真实、执行器/observer 仍为 fake）。**
> `qwen3:0.6b` 的三环境 smoke 与 `qwen2.5:0.5b` 的 fail-closed 对照见
> [真实本地模型 smoke 记录](../experiments/rua-ollama-smoke-2026-12-17.md)。没有 Gazebo/MuJoCo、
> ROS 2、硬件或通用模型成功率证据。

Workbench 的方向是 **Robot-Use Agent（RUA）**：模型不再从固定任务模板里选一个，而是基于当前环境观测
与有界历史结果，提议下一步**一个**受限工具调用；是否合法由现有类型化工具栈决定，是否完成由独立观测和
验证器决定。ACT/VLA 策略仍是可选的底层执行策略，不在这条切片内。

## 数据流

```text
goal / target_id / destination_id
        │
        ▼
observer.observe(target_id) ──► EnvironmentObservation (target_id, location, confidence)
        │
        ▼
verify_at_destination() ──► confirmed？──► 是：VERIFIED_COMPLETE（不调用模型，不派发）
        │ 否
        ▼
provider.propose_tool(context)        context = 目标 + 当前观测 + 历史步骤 + 预算
        │ 不可信 JSON
        ▼
parse_tool_proposal() ──► SemanticAction（action_id 由受信代码分配）
        │
        ▼
循环工具白名单 ─► ToolRegistry.validate ─► 模型参数白名单 ─► 环境前置条件 ─► 无进展重复拦截
        │
        ▼
PolicyValidator.check ──► 高危动作：精确 action 确认；拒绝即停止，不派发
        │ allow
        ▼
ExecutionController.execute ──► ActionAdapter.dispatch(action)
        │
        ▼
observer.observe(target_id)（每次执行后强制重新观测）──► 下一轮验证/决策
```

入口：`RobotUseAgent.run(goal=..., target_id=..., destination_id=..., run_id=None) -> RuaReport`。
只有 `report.outcome == RuaOutcome.VERIFIED_COMPLETE` 且 `report.verification_status == CONFIRMED`
时 `report.completed` 才为真。

## 复用而非另起协议

| 现有组件 | 在本切片中的作用 |
| --- | --- |
| `SemanticAction` / `ActionType` | 模型提议被解析成的唯一动作类型；模型不能自带 `action_id`。`RobotUseAgent` 分配 `action_id = "rua:<target>-><dest>:<run_id>:decision-<n>"`，每次 `run()` 都有独立 `run_id`（未传时自动生成，不依赖是否开启 trace），因此同一实例重复运行不会与 `ExecutionController` 的跨派发去重冲突 |
| `ToolRegistry` / `tool_schemas.py` | 工具存在性、字段集合、类型、约束的唯一 allow-list；`tool_proposal_schema()` 直接由它生成模型输出 schema |
| `PolicyValidator` | 每次派发前独立校验；高危动作进入 `confirmation_required`，确认只针对该次 `action_id` |
| `ExecutionController` + `ActionAdapter` | 真正派发动作；适配器异常、超时、非法结果都只作为执行反馈，不算完成 |
| `local_model.OllamaModelProvider` | 新增 `propose_tool(context)`，沿用原有本地端点校验、重定向拒绝、响应大小与 JSON 限制；请求 schema 按 `context.allowed_tools` 收窄 |
| `EnvironmentObserver`（新增小端口） | 独立观测端口；观测与执行器分离 |

## 失败关闭规则（模型输出不可信）

| 情况 | 结果（`RuaOutcome` / `RuaReasonCode`） | 是否派发 |
| --- | --- | --- |
| 未知工具名 | `REJECTED` / `UNKNOWN_TOOL` | 否 |
| 顶层未知字段 | `REJECTED` / `PROPOSAL_FIELDS_FORBIDDEN` | 否 |
| 模型自带 `done` / `completed` / `success` 等宣告字段 | `REJECTED` / `MODEL_COMPLETION_CLAIM_REJECTED` | 否 |
| `stop`、`navigate` 等不在循环白名单内的工具 | `REJECTED` / `TOOL_NOT_ALLOWED` | 否 |
| 缺参数、多参数、类型或约束不符、raw-control 参数 | `REJECTED` / `REGISTRY_DENIED` | 否 |
| `place` 夹带 `policy_version`、`manifest_guard` 等受信元数据 | `REJECTED` / `PARAMETERS_NOT_ALLOWED` | 否 |
| `place` 的目标不是本次任务的 `destination_id` | `REJECTED` / `DESTINATION_NOT_ALLOWED` | 否 |
| 目标未观测、置信度不足或不是目标实体时提议物理动作 | `REJECTED` / `PRECONDITION_FAILED` | 否 |
| 试探性 `PolicyValidator` 校验失败（如缺少策略配置） | `REJECTED` / `POLICY_DENIED` | 否 |
| 高危动作没有获得 `confirm(action) is True` | `CONFIRMATION_REQUIRED` / `CONFIRMATION_REQUIRED` | 否 |
| 观测返回了别的 `target_id` | `REJECTED` / `ENVIRONMENT_MISMATCH` | 否 |
| 观测类型/字段/置信度非法或 observer 抛错 | `REJECTED` / `OBSERVATION_INVALID` | 否 |
| provider 抛错 | `REJECTED` / `PROVIDER_ERROR` | 否 |
| 上一步没有改变观测，模型又提出完全相同的动作 | `NO_PROGRESS` / `REPEATED_INEFFECTIVE_ACTION` | 否（重复被拦截） |
| 达到 `max_tool_calls` 或 `max_decisions` | `BUDGET_EXHAUSTED` / `TOOL_CALL_BUDGET_EXHAUSTED` 或 `DECISION_BUDGET_EXHAUSTED` | 否 |

默认上限：`max_decisions=8`、`max_tool_calls=6`、`min_confidence=0.8`，循环工具白名单默认只有
`observe`、`grasp`、`place`，且只能进一步收窄。观测指纹由受信代码计算，不读取模型自报结果。

**三点提前说明：**

1. 执行成功（`ActionResult.outcome == completed`）不是完成；只有下一次独立观测让
   `verify_at_destination` 返回 `confirmed` 才是完成。
2. “已在托盘”的环境不调用模型：首轮独立验证直接返回 `VERIFIED_COMPLETE`，0 次派发。
3. “不可见”的环境最多允许一次试探性 `observe`；若观测无变化且模型再次提议同样的 `observe`，
   立即以 `NO_PROGRESS` 停止，不会循环。

## 使用方式

```python
from workbench_contracts import ActionType
from workbench_agent_runtime import OllamaModelProvider, RobotUseAgent
from workbench_agent_runtime.policy_validator import PolicyValidator
from workbench_agent_runtime.tool_registry import ToolRegistry

registry = ToolRegistry()
policy = PolicyValidator(
    registry,
    policy_config={
        "policy_version": "tabletop-v1",
        "high_impact_actions": frozenset({ActionType.PLACE}),
    },
)
agent = RobotUseAgent(
    provider=OllamaModelProvider("your-local-model"),
    observer=your_observer,      # observe(target_id) -> EnvironmentObservation
    adapter=your_executor,       # ActionAdapter.dispatch(action) -> ActionResult
    registry=registry,
    policy_validator=policy,
    confirm=lambda action: ask_operator(action),  # 只有返回 True 才放行该 action_id
)
report = agent.run(goal="Put the red block into the tray", target_id="red_block", destination_id="tray")
assert report.completed  # 仅 VERIFIED_COMPLETE + CONFIRMED 时为真
```

### 可选阶段时间线（本地观测，不代表因果或真实设备）

需要看时间花在哪一段时，可传入 `trace_sink`（如 `AgentTraceRecorder`）和固定 `run_id`：

```python
from workbench_agent_runtime import AgentTraceRecorder

trace = AgentTraceRecorder()
agent = RobotUseAgent(..., trace_sink=trace)
report = agent.run(goal="Put the red block into the tray", target_id="red_block",
                   destination_id="tray", run_id="run-001")
trace.write_ndjson("/tmp/rua-trace.ndjson")
# 每条事件字段：run_id, step_id, action_id, observation_id, phase, ts_ns, end_ns, pid
```

- 时间戳来自 `time.monotonic_ns()`，只在真实阶段边界处记录；`observe-N` 步骤记 `observe`、`verify`，
  `decision-N` 步骤在没有 gate 时记 `plan`、`validate`、`execute`。未执行的阶段不产生事件，不补 0。
- 当 adapter 是 `SkillRuntimeGate`（`skill_runtime_gate.py`）且 det 运行时确实启动了该动作时，`decision-N`
  记 `plan`、`validate`、`dispatch`、`execute`：`dispatch` = `[det Started, 内层 adapter 被调用]`，
  `execute` = `[内层 adapter 被调用, 内层 adapter 返回]`，时间取 gate 记录的真实单调时钟；
  若运行时拒绝/未启动，则不产生 `dispatch`，只保留覆盖 controller 调用的 `execute` 兜底区间。
- `observe-N` 的 `action_id` 固定为 `none`；`decision-N` 的 `observation_id` 指向其规划所依据的前一条观测，
  `action_id` 与 Workbench `SemanticAction.action_id` 相同（`rua:<target>-><dest>:<run_id>:decision-N`），
  可据此把 trace、执行记录与 det `SkillRuntimeGate` 的 `request_id` / `dispatch_spans` 按 id 关联。
- 这是 Workbench 本地的可选观测能力；默认 `trace_sink=None` 不记录、不改变任何执行/验证决策，也不做因果归因。

离线验证命令（临时虚拟环境即可，仓库不提交 `.venv`）：

```bash
python -m pytest tests/unit/test_robot_use_agent.py tests/unit/test_local_model.py -q
```

## 已验证与未验证边界

**已验证（确定性单测，24 项）**

- 三种环境产生不同且受限的下一步：目标在桌面 → `grasp` →反馈后 `place`；已在托盘 → 直接验证完成且 0 次派发；不可见 → 一次 `observe` 后重复被拦截。
- 未知工具、未知字段、缺目标、额外参数、伪造 `place` 元数据、目标外目的地、`stop`/`navigate`、不可见时抓取、错误目标、低置信度均在派发前被拒；executor 调用次数为 0。
- 模型用 `completed`/`done` 字段或 `stop` 工具宣告成功都被拒；executor 回报成功但观测未改变时不完成。
- 反馈改变后续决策：首次 `grasp` 失败 → `observe` → 重新 `grasp` → `place`；provider 收到的历史包含失败状态、执行后观测与目标位置变化。
- 高危 `place` 没有精确确认时不派发；确认回调抛错、返回非 `True` 都不放行。
- 无进展重复在 1 次派发后被拦；交替的无效 `observe` 分别受 `max_tool_calls=3`、`max_decisions=2` 上限约束；构造器拒绝 0、布尔值、NaN 与非法白名单。
- `OllamaModelProvider.propose_tool` 由 `ToolRegistry` 生成严格 schema，并按上下文 `allowed_tools` 收窄可选工具；在本地 HTTP stub 上验证请求形状、上下文 JSON 与 `last_call` 遥测；畸形内容不留下部分遥测。
- 可选阶段时间线：`observe`/`verify` 与 `plan`/`validate`/`execute` 的边界顺序、真实单调查询时间戳、步骤内关联 id 一致、未执行阶段不出现、NDJSON 导出与非法事件/非法 `run_id` 拒绝（3 项测试）。
- 真实本地 Ollama smoke（`qwen3:0.6b` + 假执行器/observer）：table → `observe→grasp→place`、`VERIFIED_COMPLETE`；tray → 0 次模型调用/0 次派发、`VERIFIED_COMPLETE`；hidden → 一次 `observe` 后重复无效被拦、`NO_PROGRESS`。`qwen2.5:0.5b` 在 table 上先合法 `grasp`，随后错误 `place` 提议在派发前被 `PRECONDITION_FAILED` 拒绝（零派发）。

**未验证**

- 更大/更多模型、多轮随机重复下的提议质量或拒答率；本地 Ollama/模型是临时验证安装，不是仓库依赖或部署要求。
- Gazebo、MuJoCo、ROS 2、真实感知、机械臂/底盘执行或任何硬件。
- ACT/VLA 策略接入、真实任务成功率、长时间运行、并发或断电恢复。
- RUA 运行记录的持久化回放：当前 `RuaReport` 只在内存中返回。

相关文件：`services/agent_runtime/workbench_agent_runtime/robot_use_agent.py`、
`services/agent_runtime/workbench_agent_runtime/agent_trace.py`、
`services/agent_runtime/workbench_agent_runtime/local_model.py`、
`tests/unit/test_robot_use_agent.py`、`docs/task_packets/rua-first-slice.json`、
`docs/task_packets/rua-phase-trace.json`、`docs/experiments/rua-ollama-smoke-2026-12-17.md`、
`docs/task_packets/rua-ollama-smoke.json`。
