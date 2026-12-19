# RUA / CUA 三库生产就绪门槛（2026-12-18）

> 结论：**当前 `NOT PRODUCTION READY`。** 当前前端是本地开发/演示控制台（`dev-sim`），不是可控制真实机器人的生产服务。
> 这是上生产前必须满足的验收清单与门禁说明；生产模式在网关与验收脚本里显式阻断，直到所有阻断项被证据关闭。

## 1. 当前状态与硬阻断

| 层 | 当前实现 | 生产缺口（必须收口） | 验证方式 |
|---|---|---|---|
| Workbench 决策 | `RobotUseAgent` + `ToolRegistry`/`PolicyValidator`/`ExecutionController`；控制台用 `ScriptedProvider` 与 `ConsoleWorld` | 接真实/受控模型 provider、真实感知/观测与执行器；模型输出 schema/越权/确认策略经过安全评审；失败关闭策略有可审计记录 | 生产模型候选回归集、越权/无效动作注入、策略审计、权限与操作者确认流程 |
| det 执行运行时 | header-only `SkillRuntime` 确定性状态机；`det_rt_skill_runner` 用 `DeterministicBackend` + 显式 `REPORT` | 多线程/进程安全状态存储、持久化 request_id 去重、崩溃恢复与幂等提交；真实异步后端 + 真实取消确认；与 RTC/安全状态机对接 | 并发/重启/丢消息/时钟回拨/重复请求压力测试；最长 deadline/取消确认/失败隔离 |
| RoboTrace | `rtopt_cli --agent-events` 解析阶段 trace 并导出 Perfetto JSON | 真实 agent/宿主采集链路、时钟域对时、观测缺失策略、生产日志/证据落盘与留存 | 真实请求端到端 trace 复核、采样开销对照、证据保留/可回放审计 |
| Console 服务 | Python stdlib HTTP，默认 `127.0.0.1:4173`，`dev-sim` 模拟模式可见 | 鉴权/CSRF/TLS/多用户隔离/限流/请求审计；生产模式需单独网关与控制面；不得暴露开发模拟接口给真实执行器 | 认证绕过、CSRF、限流、错误输入、跨用户隔离测试；端口暴露最小化 |
| 安全联锁 | 仅 Workbench 软策略与动作有效性检查 | 物理急停/安全 PLC/驱动器级安全转矩关闭；动作前人工确认/工作区校验；安全的停机与恢复流程 | 安全评审 + 现场急停演练 + 漏洞/威胁建模；无安全链路不接真实电机 |
| 可观测与发布 | 本地证据卡与控制台单次响应 | 持久化 run/step/日志、指标与告警、回放、审计留存、发布/回滚、版本兼容与第三方许可 | 部署演练、故障注入、备份恢复、审计导出与发布检查 |

## 2. 生产前必须关闭的 Go/No-Go

1. **安全（阻断）**：硬件级安全联锁与物理急停独立于本控制台可用；真实动作链路有最小权限、操作者确认（高危动作）和不可绕过的失效关闭。任何"模拟/未验证"模式在生产控制面无法到达真实执行器。
2. **真实执行链（阻断）**：模型 → 受限语义动作 → 真实执行器（ROS 2/CAN/浏览器或机器人 SDK）能在受控环境完成端到端测试；Workbench 独立观测/验证覆盖失败、超时、取消、过期、不可见与意外成功。
3. **运行时可靠性（阻断）**：`SkillRuntime` 的状态在并发/进程崩溃/重启后可恢复；去重不依赖固定容量记忆；确认丢失不会导致重复物理动作；重启后旧 run 不会误确认或误派发（包括 Workbench INV-07 语义）。
4. **可观测与审计（阻断）**：每次真实动作有统一 `run_id / request_id / step_id / action_id / observation_id`、真实时间戳、事件/终态与原始证据可回溯；RoboTrace 的真实采集路径已运行且缺失保持 `unknown`。
5. **服务与权限（阻断）**：控制台/API 有认证、授权、TLS、CSRF 防护、限流、审计日志与最小暴露面；默认拒绝生产模式，只有通过本门槛并由负责人显式签核后才允许。
6. **质量与发布（阻断）**：生产相关单测/集成/故障注入/性能回归全过；有明确回滚与运行手册；第三方许可/合规检查（Workbench 侧相关许可证与安全文档）完成。

## 3. 可执行门禁

```bash
# 1) 验证当前严格是原型，并拒绝生产模式
.venv/bin/python apps/rua-console/production_gate.py

# 2) 控制台开发验收（可运行本地模拟）
.venv/bin/python apps/rua-console/verify.py

# 3) 直接尝试启动生产模式，应返回非 0 并列出阻断项
.venv/bin/python apps/rua-console/serve.py --mode production

# 4) 请求生产模式应被 403 PRODUCTION_MODE_BLOCKED 拒绝
curl -s -o - -w '\nHTTP %{http_code}\n' -X POST http://127.0.0.1:4173/api/run \
  -H 'Content-Type: application/json' -d '{"scenario":"table","mode":"production"}'
```

`production_gate.py` 的当前预期结果：所有阻断项为 `BLOCKED`，`status: NOT_PRODUCTION_READY`，退出码 0 表示“门禁正确拦截了生产”；只有当有人把真实证据登记到 `PRODUCTION_EVIDENCE.json` 且所有项通过后，才允许将 `production_ready` 改为 true。在那之前 `run_mode.py` 的 `ProductionModeBlocked` 必须保持生效。

## 4. 已完成的工程资产（可复用，不等于生产完成）

- Workbench：`RobotUseAgent` 的失败关闭门禁、独立观测验证与 24 项相关单测；真实本地 Ollama smoke（执行器/observer 仍是确定性 fake）见 [docs/experiments/rua-ollama-smoke-2026-12-17.md](../../docs/experiments/rua-ollama-smoke-2026-12-17.md)。
- det-embodied-rt：CUA/RUA 统一 `SkillRequest → SkillResult` 状态机、17 组 / 798 CHECK、[`det_rt_skill_runner.cpp`](../../../det-embodied-rt/src/det_rt_skill_runner.cpp) 行协议与测试（当前确定性后端）。
- RoboTraceOpt：Agent 阶段 NDJSON 解析/缺测标记/Perfetto JSON（[`AGENT-TRACE.md`](../../../RoboTraceOpt-v3/docs/AGENT-TRACE.md)）；旧 eBPF/PMU 真实采集仍需 Linux/root 验证。
- RUA / CUA Console：真实三库联动调试台（Workbench + det C++ runner + RoboTrace CLI）与 506 项浏览器验收证据；但其中 Workbench 场景使用确定性 scripted provider / ConsoleWorld，**不是生产模型、真实机器人或安全控制器**。

## 5. 上线前负责人签核清单

- [ ] 安全负责人确认硬件急停/安全 PLC/MCU 独立有效，且软件控制面无法绕过。
- [ ] 真实执行器/观测器与 Workbench 端到端实机（或受控物理测试场）通过，含急停、断连、超时、过期、重复、确认丢失、重启场景证据。
- [ ] `SkillRuntime` 并发/持久化/恢复改造与压力测试通过。
- [ ] 控制台/API 权限、TLS、审计、限流与部署网络边界通过安全复核。
- [ ] RoboTrace 真实采集与证据留存演练通过。
- [ ] 本次改动对应的所有回归测试、发布/回滚演练与合规/许可检查通过。
