# Workbench 故障矩阵（软件策略模型）

> **范围**：本报告来自 `tools/scripts/fault_matrix.py` 的确定性软件策略模型仿真，
> 不是 Gazebo/MuJoCo、ROS 2、硬件或真机证据，不能当作真实 Workbench 运行时的任务成功率。
> `workbench` 策略按独立新观测、三态门禁、有界恢复、未知结果不盲目重试、持久化回放的规则建模；
> 它没有接入真实运行时模块（`post_action.py` / `recovery.py`）或物理仿真器。
>
> **与真实运行时 INV-07 的边界**：模型中的 `restart_after_completion` 只是把内存账本 JSON 序列化后
> 重放，并再取一次新观测；它**不是**真实运行时重启语义的证据。真实 `PostActionLoop.note_restart`
> 按 INV-07 使 run correlation 失效，并拒绝为过期 run 做门禁；本表不能用来推断真实运行时在进程重启后
> 会“重放完成”或“重新派发动作”，表内数字仅为该策略模型的输出。

## 实验矩阵

- 故障场景 5 类 × 20 seeds × 3 策略 = 300 个故障回合
- 无故障基线 60 个回合，总计 360 个回合

| 故障场景 | 说明 |
|---|---|
| `false_success` | 执行器回报成功，但物理动作未完成（偶数 seed 第 1 次成功，奇数 seed 第 2 次才成功） |
| `confirmation_lost` | 物体已转移，但首次完成确认丢失；盲目重试会重复执行 |
| `stale_observation` | 物体已转移、确认丢失，前 1–2 次独立观测是过期/错误关联样本 |
| `restart_after_completion` | 动作与确认成功之后进程重启；基线丢失状态会重新派发动作 |
| `budget_exhausted` | 执行器始终声称成功但物体从未移动；不可恢复故障，应安全停止 |

## 模型常数

- 动作派发 1000 ms；独立观测 120 ms；重启 500 ms（均为仿真毫秒）。
- fixed_retry：最多 2 次重试；workbench：最多 3 次动作、3 次观测尝试。
- false success = 报告完成但实际未完成；duplicate = 物体已在托盘后再次派发动作；recovered = 实际完成且报告完成且无重复执行。

## 结果（20 seeds/单元格）

| 场景 | 策略 | FalseSuccess | Duplicate | RecoverySuccess | TaskCompletion | MissedCompletion | 平均回合 ms | 已恢复回合平均 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| none | executor_only | 0.00 | 0.00 | — | 1.00 | 0.00 | 1000 | — |
| none | fixed_retry | 0.00 | 0.00 | — | 1.00 | 0.00 | 1000 | — |
| none | workbench | 0.00 | 0.00 | — | 1.00 | 0.00 | 1120 | — |
| false_success | executor_only | 0.50 | 0.00 | 0.50 | 0.50 | 0.00 | 1000 | 1000 |
| false_success | fixed_retry | 0.50 | 0.00 | 0.50 | 0.50 | 0.00 | 1000 | 1000 |
| false_success | workbench | 0.00 | 0.00 | 1.00 | 1.00 | 0.00 | 1680 | 1680 |
| confirmation_lost | executor_only | 0.00 | 0.00 | 0.00 | 0.00 | 1.00 | 1000 | — |
| confirmation_lost | fixed_retry | 0.00 | 1.00 | 0.00 | 1.00 | 0.00 | 2000 | — |
| confirmation_lost | workbench | 0.00 | 0.00 | 1.00 | 1.00 | 0.00 | 1120 | 1120 |
| stale_observation | executor_only | 0.00 | 0.00 | 0.00 | 0.00 | 1.00 | 1000 | — |
| stale_observation | fixed_retry | 0.00 | 1.00 | 0.00 | 1.00 | 0.00 | 2000 | — |
| stale_observation | workbench | 0.00 | 0.00 | 1.00 | 1.00 | 0.00 | 1300 | 1300 |
| restart_after_completion | executor_only | 0.00 | 1.00 | 0.00 | 1.00 | 0.00 | 2500 | — |
| restart_after_completion | fixed_retry | 0.00 | 1.00 | 0.00 | 1.00 | 0.00 | 2500 | — |
| restart_after_completion | workbench | 0.00 | 0.00 | 1.00 | 1.00 | 0.00 | 1740 | 1740 |
| budget_exhausted | executor_only | 1.00 | 0.00 | — | 0.00 | 0.00 | 1000 | — |
| budget_exhausted | fixed_retry | 1.00 | 0.00 | — | 0.00 | 0.00 | 1000 | — |
| budget_exhausted | workbench | 0.00 | 0.00 | — | 0.00 | 0.00 | 3360 | — |

## 读法与边界

- `已恢复回合平均 ms`（JSON 字段 `mean_recovery_latency_ms`）只在 `recovered=True` 的回合上求均值，未恢复回合不计入；它不是所有可恢复回合的平均耗时。
- `executor_only` / `fixed_retry` 的 FalseSuccess 与 Duplicate 体现只信执行器回报的风险。
- `workbench` 在可恢复故障上以独立观测确认状态；`budget_exhausted` 上选择停止而非确认成功，
  代价是实际任务未完成（TaskCompletion=0），不会用拒绝一切来完成率换低误报。
- 本模型只用于先把实验口径、策略组和指标固定下来；下一步才是在真实仿真/运行时上
  用相同场景矩阵替换本模型，并把 `SCRIPTED_FIXTURE`/仿真证据与真机证据分开报告。尤其注意：
  真实运行时按 INV-07 对重启后的过期 run 关闭门禁，而不是采用模型里的“重放已确认完成”路径。

## 复现与验证

```bash
# Python 3.12+，仅标准库：
python3 tools/scripts/fault_matrix.py --out-dir /tmp/fault-matrix
python3 tests/unit/test_fault_matrix.py
```

- 2026-12-17 本地（macOS arm64，Python 3.12.14）实跑：矩阵 360 回合（300 故障 + 60 无故障基线）；
  `tests/unit/test_fault_matrix.py` → `ALL PASS (8 checks)`。
- 该结果只证明确定性策略模型下的口径与指标可复现；不带任何 GPU/MuJoCo/Gazebo/真机或真实
  Workbench 运行时（`post_action.py` / `recovery.py`）证据。模型里的 `workbench` 策略是按规则建模，
  下一步需要把它替换为真实运行时驱动（需单独的仿真/集成工作），并保持同一故障矩阵；本实验本身
  不导入也不验证真实运行时模块。
