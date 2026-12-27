# RUA / CUA Console — 三库联动调试台

> **生产状态：NOT PRODUCTION READY。** 这是本地 `dev-sim` 开发/演示控制台，不是生产服务，不可连接真实机器人或作为安全控制器。生产门槛、硬阻断与签核清单见 [PRODUCTION-READINESS.md](PRODUCTION-READINESS.md)；`.venv/bin/python apps/rua-console/production_gate.py` 验收当前门禁会拒绝生产模式。**控制台可运行 ≠ 生产可用。**

`apps/rua-console/` 是一个本地运行的工程控制台，不再用 JavaScript 模拟一个“看起来像运行时”的状态机。点一次「运行联动任务」，后端会真正调用三个仓库：

1. **Workbench** 的 `RobotUseAgent`、`ToolRegistry`、`PolicyValidator`、`ExecutionController` 与 `AgentTraceRecorder` 跑一次 RUA 任务；
2. **det-embodied-rt** 编译出的 C++ `det_rt_skill_runner` 通过 stdin/stdout 接收 `SkillRequest`，由真实 `SkillRuntime<>` 处理排队、唯一在途、重复提交、取消确认和终态；
3. **RoboTraceOpt** 编译出的 `rtopt_cli --agent-events` 解析 Workbench 写出的真实 `AgentTraceRecorder` NDJSON，生成可读报告与 Perfetto JSON。

页面只呈现后端实际返回的数据。底部的九条本地实验记录是 2026-12-17 归档快照，单独列出来源和边界，用来区分“这次联动跑了什么”和“之前实验测到了什么”。

![桌面运行结果：目标在桌面](screenshots/01-desktop-table.png)

## 启动

先准备 Workbench 的 Python 环境（已有 `.venv` 可直接跳过；需要 Python 3.12 与 pydantic）并编译两个 C++ 仓库：

```bash
# 只做一次：Workbench Python 依赖（如已有 .venv 可跳过）
cd 项目/workbench-mobile-home-robot
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python pydantic
# 或：python3.12 -m venv .venv && .venv/bin/python -m pip install pydantic

# 两个可执行文件
cd ../det-embodied-rt && ./build.sh
cd ../RoboTraceOpt-v3 && ./build.sh

# 启动控制台
cd ../workbench-mobile-home-robot
.venv/bin/python apps/rua-console/serve.py --port 4173
# 等价入口：apps/rua-console/start.sh --port 4173
```

浏览器打开 **http://127.0.0.1:4173/**。默认只监听 `127.0.0.1`；`--host` 可改绑定地址，`--port 0` 由系统分配端口。页面加载后先查健康状态，三个组件就绪时自动执行一次默认的 `table` 场景。

> 直接运行 `python3 serve.py` 时，系统 Python 若没有 pydantic，`/api/health` 会如实显示 Workbench 缺依赖，其他接口返回 503 并给出提示；不会用假数据兜底。`det_rt_skill_runner` 或 `rtopt_cli` 不存在时同样会显示缺失。

## 页面

| 区块 | 内容 |
|---|---|
| 顶栏 | 三个组件的真实健康状态：`Workbench · RobotUseAgent`、`det-embodied-rt · SkillRuntime`、`RoboTraceOpt · rtopt_cli`；路径/依赖错误原样显示 |
| 运行控制 | 五个场景：`table` 目标在桌面、`tray` 目标已到托盘、`hidden` 目标不可见、`wrong_action` 故障注入：未夹持先放置、`claim` 故障注入：模型自称完成；主按钮 `POST /api/run`；次按钮 `POST /api/runtime/run`（CUA + RUA 队列用例）；显示 `run_id`、开始时间与耗时 |
| 本次记录 · 01 Workbench | 来自真实 `RobotUseAgent.run()` 的 `outcome` / `reason` / `decisions` / `tool_calls` / 独立观测次数、已派发动作表（动作、执行状态、执行后观测）、phase trace 摘要 |
| 本次记录 · 02 det-embodied-rt | 来自真实 C++ runner 的事件表与终态结果表（request_id、domain、skill、state、cancel_cause）。普通联动场景显示 Workbench 实际派发的技能（`observe=1 / grasp=2 / place=3`）；零派发的场景显示 0 requests |
| 本次记录 · 03 RoboTraceOpt | 来自真实 CLI 的 `returncode`、`events / runs / steps` 计数与完整原始报告文本；未出现的阶段保持 `missing`，不做因果归因 |
| 原始产物 | 标签页切换本次后端返回的 artifact：Workbench JSON、Agent Trace NDJSON、det runtime JSONL、RoboTrace 报告、Perfetto JSON；支持复制与下载 |
| 实际执行命令 | 展示后端真正执行的命令摘要与退出码 |
| 本地实验记录 | 从 `/api/evidence` 读取 9 条 2026-12-17 本地记录（MuJoCo smoke / reference / 2×3 / jitter4 / 线程交错 / CPU 负载 / 真实 Ollama smoke / RoboTrace 解析 / SkillRuntime 单测）；用可折叠表格展示，保留“已验证 / 未验证 / 小样本 / 非 Orin / 非因果”边界 |
| 复验 | 页面底部列出启动、两次 `verify_all` 与报告路径 |

### CUA + RUA 队列用例

次按钮不经过 Workbench，而是直接向真实 C++ runner 发送固定命令序列：

```text
SUBMIT 1 101 600 CUA 0      # CUA 请求入队
SUBMIT 1 101 600 CUA 0      # 同 request_id 重复提交 -> Duplicate
TICK 0                      # CUA 开始运行
REPORT 1 COMPLETED 0 100    # CUA 完成
SUBMIT 2 102 2000 RUA 100   # RUA #2 开始
SUBMIT 3 103 2000 RUA 100   # RUA #3 等待（唯一在途）
CANCEL 2 150                # #2 进入 CancelRequested，不是终态
TICK 160                    # 取消未确认，#3 仍 Queued
REPORT 2 CANCELED 0 180     # 后端确认取消 -> Canceled(User)
TICK 180                    # 才派发 #3
REPORT 3 COMPLETED 0 200    # #3 完成
```

页面展示真实返回：`#1 Completed / #2 Canceled(User) / #3 Completed`，以及 `RejectedDuplicate`、`CancelRequested`、`CancelDelivered` 等事件。

![CUA/RUA 队列用例](screenshots/02-desktop-queue-cua-rua.png)

## 数据流与 API

> 默认 `POST /api/run` 为事后**回放**（保证与 Workbench 结论一致但不参与决策）；`mode=live` 才由 `SkillRuntimeGate` 在派发前过 C++ 运行时。`apps/rua-console/test_live_gate.py` 用真实 runner + 确定性 fake 世界验证：5 场景一致、内层失败→`Failed`、runner 拒绝 SUBMIT 时内层 0 次调用。


```text
浏览器
  │ POST /api/run {scenario}
  ▼
apps/rua-console/serve.py (stdlib HTTP；Workbench Python 包)
  ├─ Workbench RobotUseAgent（ScriptedProvider + ConsoleWorld + AgentTraceRecorder）
  │     └─ AgentTraceRecorder 写 agent-trace.ndjson
  ├─ det-embodied-rt/build/det_rt_skill_runner
  │     └─ stdin 行命令 → C++ SkillRuntime → stdout JSON（事件 + 终态）
  └─ RoboTraceOpt-v3/build/rtopt_cli --agent-events agent-trace.ndjson --trace perfetto.json
        └─ 真实 stdout 报告 + Perfetto JSON
```

- `GET /api/health`：Python/Workbench 导入状态、det runner 路径与可执行性、RoboTrace CLI 路径与可执行性。
- `GET /api/evidence`：返回 `data/evidence.json`（本地归档实验快照）。
- `POST /api/run`：运行一个 Workbench scenario，随后把 Workbench 实际派发的每个动作**事后回放**成 `RUA` `SkillRequest` 交给 det C++ runner，再把 Workbench trace 交给 RoboTrace CLI；返回 `workbench / runtime / robotrace / commands / artifacts`。回放模式下响应带 `execution_mode=replay`、`runtime.mode=replay`、`runtime.synthetic_timestamps=true`；det 侧时间戳是合成单调时间，不管理真实动作，成功动作映射 `COMPLETED 0`，失败映射 `FAILED 1`（`cancelled` 映射 `CANCELED 1`），与 Workbench 侧结论保持一致。
- `POST /api/run {"scenario": "...", "mode": "live"}`：**受控实时门禁**。`RobotUseAgent` 的 adapter 换成 `SkillRuntimeGate`（`services/agent_runtime/workbench_agent_runtime/skill_runtime_gate.py`），由一个常驻 `det_rt_skill_runner` 子进程在动作真正派发**之前**受理 `SUBMIT`/`TICK`，运行时拒绝或未进入 Running 时内层执行器不会被调用；内层返回后按观测结果 `REPORT COMPLETED/FAILED/CANCELED`。响应带 `execution_mode=live`、`runtime.mode=live`、`runtime.synthetic_timestamps=false`、`runtime.command_lines`、`runtime.dispatch_spans`（真实 `time.monotonic_ns` 的 SUBMIT→Started→adapter→REPORT 分段），每个 Workbench step 带 `skill_request_id`。默认仍为 `replay`。实时模式不提供外部取消/过期控制 API，但 `SkillRuntimeGate` 默认 `async_dispatch=True`；配合 `timeout_ns` / `cancel_confirm_s` 会让内层 dispatch 在带期限的等待下运行：到期时发 `CANCEL` 并在 `cancel_confirm_s` 内等待：线程结束不等于动作已取消，门禁读取内层实际返回的 `ActionResult` 如实上报——迟到的成功仍是 `REPORT COMPLETED`（运行时 `Completed`，保留 `cancel_cause=Deadline`，span 标 `late: true`），迟到失败/异常上报 `FAILED`；只有内层自己返回 `canceled` 才 `REPORT CANCELED`（运行时 `Expired(Deadline)`、Workbench `cancelled`）。宽限期后仍在运行则不发明终态（运行时停在 `CancelRequested`，Workbench `timed_out`），且门禁会阻塞后续派发直到该 worker 结束并如实上报真实结果，避免同一 adapter 上的并发动作。`wrong_action`/`claim` 在到达运行时之前就被 Workbench 门禁拒绝（0 个请求）。
- `POST /api/runtime/run`：只运行 det C++ 运行时的 CUA/RUA 队列用例。
- 静态资源：`/`、`app.js`、`styles.css`、`data/evidence.json`，及 Workbench `docs/` 的只读回退（供页面链接打开）。隐藏文件、`..` 穿越与仓库其他目录返回 404。

## 实际连了什么，没连什么

- **已真实连接**：Workbench Python `RobotUseAgent` 的门禁/派发/独立观测/阶段 trace；det-embodied-rt 原生 C++ `SkillRuntime<>`（通过编译后的 `det_rt_skill_runner`）；RoboTraceOpt 原生 C++ `rtopt_cli`（读取真实 NDJSON、输出真实 Perfetto JSON）。
- **本次未连接真实 LLM**：`table/tray/hidden/wrong_action/claim` 用确定性 `ScriptedProvider` 与 `ConsoleWorld` 执行，不调用 Ollama/远程模型、不接真实机器人控制器；故障注入规则与真实单测一致，但不是模型采样概率实验。
- **det 的终态由调用方 REPORT 驱动**：runner 的确定性后端只受理 `start()/request_cancel()`；完成/取消确认是命令序列显式给出的，不是真实浏览器/ROS 2/机器人硬件。
- **RoboTrace 只解析 Workbench 的阶段 trace**：未运行内核 eBPF/PMU/GPU 事件采集，不产生旧 `WindowStats` 因果 verdict；Perfetto JSON 未在 Perfetto UI 中版本化验收。
- **未验证**：真实浏览器/桌面 CUA 后端、真实模型接入 SkillRuntime、真实机械臂/Orin/TensorRT/ROS 2、并发与断电恢复、跨时钟域对时。

### 生产模式门禁

- 默认（且目前唯一允许）的模式是 `dev-sim`：`/api/health` 返回 `console_mode.mode=dev-sim`、`is_simulated=true`、`production_ready=false` 与阻断项；`/api/run`、`/api/runtime/run` 的响应带同一个 `console_mode` 标识。
- `serve.py --mode production` 会以退出码 3 拒绝启动；请求体带 `"mode":"production"` 会得到 `403 PRODUCTION_MODE_BLOCKED`。只有把 `PRODUCTION-READINESS.md` 的全部阻断项用真实证据关闭后，才允许修改 `run_mode.py` 解锁——不能跳过。
- 当前运行验收：

```bash
cd 项目/workbench-mobile-home-robot
.venv/bin/python apps/rua-console/verify.py          # 开发联动验收 92 项
.venv/bin/python apps/rua-console/production_gate.py # 16 项门禁断言：原型可见、生产模式被拒
```

## 验收

```bash
cd 项目/workbench-mobile-home-robot
.venv/bin/python apps/rua-console/verify.py
```

2026-12-17 实测：**92 项通过，0 失败**。覆盖真实 HTTP 服务与五个 scenario（`table` → `VERIFIED_COMPLETE`、`grasp→place`、det 2 个 Completed、RoboTrace 12 事件/5 step；`tray` → 0 步；`hidden` → `NO_PROGRESS`、1 个 observe；`wrong_action` → `PRECONDITION_FAILED`、0 派发；`claim` → `MODEL_COMPLETION_CLAIM_REJECTED`、0 派发）、CUA/RUA 队列用例的终态与事件、raw artifact、未知场景 400、静态路由 200/404、`node --check app.js`、零外部 URL 依赖，以及非 JSON Content-Type 400、跨源 Origin 403、`Sec-Fetch-Site: cross-site` 403。

浏览器验收（Playwright Chromium headless，2026-12-17）：五个场景与队列用例均通过点击触发真实 API 并更新页面；raw 标签切换、复制与下载可用；console/page error 为 0、外部请求为 0、390px 无横向溢出。截图：

- `screenshots/01-desktop-table.png`：桌面默认运行结果
- `screenshots/02-desktop-queue-cua-rua.png`：CUA/RUA 队列用例
- `screenshots/03-desktop-fault-claim.png`：故障注入：模型自称完成（0 派发）
- `screenshots/04-desktop-evidence.png`：本地实验记录
- `screenshots/05-mobile-390-table.png`、`screenshots/06-mobile-390-runtime.png`：390px 移动端

未做 Safari/Firefox、真实触摸设备、VoiceOver 或完整 WCAG 审计；浏览器结果仅代表 Chromium headless。后端已计入 `项目/支撑资料/verify_all.sh` 的控制台步骤。

## 相关文档

- Workbench RUA 切片：[`docs/architecture/robot-use-agent.md`](../../docs/architecture/robot-use-agent.md)
- 真实本地模型 smoke：[`docs/experiments/rua-ollama-smoke-2026-12-17.md`](../../docs/experiments/rua-ollama-smoke-2026-12-17.md)
- 相邻仓库 det-embodied-rt 的协议文档：docs/SKILL-PROTOCOL.md、src/det_rt_skill_runner.cpp、tests/test_skill_runner.py
- 相邻仓库 RoboTraceOpt 的 Agent 时间线：docs/AGENT-TRACE.md
- 本地 MuJoCo 实验记录（相邻仓库：det-embodied-rt/experiments/closed_loop/REAL-MUJOCO-SMOKE-2026-12-17.md）及工作区 `项目/支撑资料/experiments/closed_loop/real_mujoco_2026-12-17/`
