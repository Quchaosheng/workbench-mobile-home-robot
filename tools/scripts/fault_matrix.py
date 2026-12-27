#!/usr/bin/env python3
"""Policy-level fault matrix for Workbench reliability experiments (software model only).

This script compares three execution policies under a deterministic task model:

* ``executor_only``  -- trust the executor acknowledgement, no retry, no observation;
* ``fixed_retry``    -- trust the acknowledgement, retry up to ``MAX_RETRIES`` times on failure;
* ``workbench``      -- require a fresh independent observation correlated to the action,
                        reduce it to confirmed / refuted / insufficient_evidence, retry
                        with fresh evidence under a bounded recovery budget, and replay
                        persisted evidence after a restart.

The model is intentionally small and stdlib-only. It exists to make the experiment
matrix from the 2026-12-17 project plan executable and reproducible before wiring the
same workloads to a physics simulator or hardware:

    5 faults x 20 seeds x 3 strategies = 300 fault episodes
    + 1 no-fault baseline x 20 seeds x 3 strategies = 60 baseline episodes

IMPORTANT: results are **software policy-model simulation results**. They are not
MuJoCo/Gazebo, ROS 2, hardware, or field evidence, and must not be reported as task
success rates of the real Workbench runtime. The workbench policy here mirrors the
intent of ``services/agent_runtime/workbench_agent_runtime/post_action.py`` and
``recovery.py`` (fresh observation, tri-state gate, bounded recovery, no blind
retry after unknown outcome, persisted replay) but does not import them, because
those modules require the repository's pydantic dependency stack.

Usage:
    python3 tools/scripts/fault_matrix.py
    python3 tools/scripts/fault_matrix.py --seeds 20 --out-dir /tmp/fault-matrix
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "workbench-fault-matrix-sim/1"
SEEDS = tuple(range(20))
FAULTS = (
    "none",
    "false_success",
    "confirmation_lost",
    "stale_observation",
    "restart_after_completion",
    "budget_exhausted",
)
FAULT_SCENARIOS = tuple(name for name in FAULTS if name != "none")
RECOVERABLE = ("false_success", "confirmation_lost", "stale_observation", "restart_after_completion")
STRATEGIES = ("executor_only", "fixed_retry", "workbench")

ACTION_COST_MS = 1000
OBSERVATION_COST_MS = 120
RESTART_COST_MS = 500
MAX_RETRIES = 2  # fixed_retry: initial attempt + up to 2 retries = 3 dispatches
MAX_ACTIONS = 3  # workbench: bounded action attempts
MAX_OBSERVATION_ATTEMPTS = 3
WORKBENCH_MAX_OBSERVATIONS = MAX_OBSERVATION_ATTEMPTS


@dataclass
class World:
    """Minimal physical task state: the object is either in the tray or not."""

    object_in_tray: bool = False
    executions: int = 0
    duplicate_executions: int = 0

    def dispatch(self) -> None:
        """Dispatch one physical transfer attempt; re-dispatching after effect is a duplicate."""
        if self.object_in_tray:
            self.duplicate_executions += 1
        self.executions += 1


@dataclass
class EpisodeResult:
    scenario: str
    strategy: str
    seed: int
    reported_complete: bool
    actual_complete: bool
    executions: int
    duplicate_executions: int
    observations: int
    action_attempts: int
    safe_stops: int
    latency_ms: float
    recovered: bool
    recoverable: bool
    details: list[dict[str, Any]] = field(default_factory=list)


def _attempts_needed(scenario: str, seed: int) -> int:
    """Deterministic physical success schedule for the false-success fault."""
    if scenario == "false_success":
        return 1 + (seed % 2)  # even seeds succeed on attempt 1; odd seeds need attempt 2
    return 1


def _actuate(world: World, scenario: str, seed: int, attempt: int) -> bool:
    """Apply one physical attempt and return the executor acknowledgement (True = ok)."""
    physical_success = False
    if scenario == "none":
        physical_success = True
    elif scenario == "false_success":
        physical_success = attempt >= _attempts_needed(scenario, seed)
    elif scenario in ("confirmation_lost", "stale_observation"):
        physical_success = attempt == 1
    elif scenario == "restart_after_completion":
        physical_success = attempt == 1
    elif scenario == "budget_exhausted":
        physical_success = False
    else:
        raise ValueError(f"unknown scenario: {scenario}")

    if physical_success and not world.object_in_tray:
        world.object_in_tray = True

    if scenario == "false_success":
        return True  # executor reports success even when the physical attempt failed
    if scenario in ("confirmation_lost", "stale_observation"):
        return attempt >= 2  # first acknowledgement is lost; later ones arrive
    if scenario == "budget_exhausted":
        return True  # executor always claims success although nothing moved
    return True


def _observe(
    world: World,
    scenario: str,
    seed: int,
    action_seq: int,
    observation_seq: int,
) -> dict[str, Any]:
    """Return one independent observation sample correlated to an action attempt."""
    stale_count = 0
    if scenario == "stale_observation":
        stale_count = 1 + (seed % 2)  # 1 or 2 stale samples before a fresh one
    fresh = observation_seq > stale_count
    return {
        "fresh": fresh,
        # A stale sample belongs to an older action, so correlation alone rejects it too.
        "action_seq": action_seq if fresh else action_seq - 1,
        "in_tray": world.object_in_tray if fresh else False,
    }


def _run_baseline(scenario: str, strategy: str, seed: int) -> EpisodeResult:
    world = World()
    latency_ms = 0.0
    observations = 0
    action_attempts = 0
    safe_stops = 0
    reported = False

    if strategy == "executor_only":
        world.dispatch()
        action_attempts += 1
        latency_ms += ACTION_COST_MS
        reported = _actuate(world, scenario, seed, 1)
        if scenario == "restart_after_completion" and reported:
            # No persisted completion state: the restarted process re-executes the task.
            latency_ms += RESTART_COST_MS
            world.dispatch()
            action_attempts += 1
            latency_ms += ACTION_COST_MS
            _actuate(world, scenario, seed, action_attempts)
            reported = True
    elif strategy == "fixed_retry":
        max_attempts = 1 + MAX_RETRIES
        for attempt in range(1, max_attempts + 1):
            world.dispatch()
            action_attempts += 1
            latency_ms += ACTION_COST_MS
            if _actuate(world, scenario, seed, attempt):
                reported = True
                break
        if scenario == "restart_after_completion" and reported:
            latency_ms += RESTART_COST_MS
            world.dispatch()
            action_attempts += 1
            latency_ms += ACTION_COST_MS
            reported = _actuate(world, scenario, seed, action_attempts)
    else:
        raise ValueError(f"unknown baseline strategy: {strategy}")

    actual = world.object_in_tray
    recoverable = scenario in RECOVERABLE
    recovered = bool(actual and reported and world.duplicate_executions == 0) if recoverable else False
    return EpisodeResult(
        scenario=scenario,
        strategy=strategy,
        seed=seed,
        reported_complete=bool(reported),
        actual_complete=bool(actual),
        executions=world.executions,
        duplicate_executions=world.duplicate_executions,
        observations=observations,
        action_attempts=action_attempts,
        safe_stops=safe_stops,
        latency_ms=latency_ms,
        recovered=recovered,
        recoverable=recoverable,
    )


def _run_workbench(scenario: str, seed: int) -> EpisodeResult:
    world = World()
    latency_ms = 0.0
    observations = 0
    action_attempts = 0
    safe_stops = 0
    reported = False
    ledger: list[dict[str, Any]] = []

    def ledger_add(event: str, **fields: Any) -> None:
        ledger.append({"event": event, **fields})

    while action_attempts < MAX_ACTIONS:
        action_attempts += 1
        world.dispatch()
        latency_ms += ACTION_COST_MS
        ack_ok = _actuate(world, scenario, seed, action_attempts)
        ledger_add("action_dispatched", action=action_attempts, ack_ok=ack_ok, latency_ms=latency_ms)

        verified = False
        for obs_try in range(1, MAX_OBSERVATION_ATTEMPTS + 1):
            sample = _observe(world, scenario, seed, action_attempts, obs_try)
            observations += 1
            latency_ms += OBSERVATION_COST_MS
            ledger_add("observation", action=action_attempts, obs_try=obs_try, **sample, latency_ms=latency_ms)
            if not sample["fresh"] or sample["action_seq"] != action_attempts:
                continue  # insufficient_evidence: ask again, never confirm from stale data
            if sample["in_tray"]:
                verified = True
            # fresh + not in tray => refuted; break and use bounded recovery below
            break

        if verified:
            reported = True
            ledger_add("verified_complete", action=action_attempts, latency_ms=latency_ms)
            break

        if observations and ledger[-1]["event"] == "observation" and ledger[-1].get("fresh") is False:
            # Observation attempts exhausted without fresh evidence: fail closed.
            safe_stops += 1
            ledger_add("safe_stop", reason="insufficient_evidence", latency_ms=latency_ms)
            break
        if ledger[-1]["event"] == "observation" and ledger[-1].get("fresh") is True:
            # Fresh observation exists and refuted completion; retry only with budget left.
            if action_attempts >= MAX_ACTIONS:
                safe_stops += 1
                ledger_add("safe_stop", reason="recovery_budget_exhausted", latency_ms=latency_ms)
                break
            continue
        # Defensive fallback (should not be reached).
        safe_stops += 1
        ledger_add("safe_stop", reason="insufficient_evidence", latency_ms=latency_ms)
        break

    if scenario == "restart_after_completion" and reported:
        latency_ms += RESTART_COST_MS
        # Process restart: reconstruct state only from the serialized event ledger.
        replayed = json.loads(json.dumps(ledger))
        restored_verified = any(event.get("event") == "verified_complete" for event in replayed)
        # After restart, re-acquire fresh independent environment evidence before confirming.
        sample = _observe(world, scenario, seed, action_attempts, MAX_OBSERVATION_ATTEMPTS + 1)
        observations += 1
        latency_ms += OBSERVATION_COST_MS
        reported = bool(
            restored_verified and sample["fresh"] and sample["action_seq"] == action_attempts and sample["in_tray"]
        )

    actual = world.object_in_tray
    recoverable = scenario in RECOVERABLE
    recovered = bool(actual and reported and world.duplicate_executions == 0) if recoverable else False
    return EpisodeResult(
        scenario=scenario,
        strategy="workbench",
        seed=seed,
        reported_complete=bool(reported),
        actual_complete=bool(actual),
        executions=world.executions,
        duplicate_executions=world.duplicate_executions,
        observations=observations,
        action_attempts=action_attempts,
        safe_stops=safe_stops,
        latency_ms=latency_ms,
        recovered=recovered,
        recoverable=recoverable,
        details=ledger,
    )


def run_episode(scenario: str, strategy: str, seed: int) -> EpisodeResult:
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    if scenario not in FAULTS:
        raise ValueError(f"unknown scenario: {scenario}")
    if strategy == "workbench":
        return _run_workbench(scenario, seed)
    return _run_baseline(scenario, strategy, seed)


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def _aggregate(results: list[EpisodeResult]) -> dict[str, Any]:
    n = len(results)
    false_success = sum(1 for r in results if r.reported_complete and not r.actual_complete)
    duplicate = sum(1 for r in results if r.duplicate_executions > 0)
    complete = sum(1 for r in results if r.reported_complete and r.actual_complete)
    missed = sum(1 for r in results if r.actual_complete and not r.reported_complete)
    recoverable = [r for r in results if r.recoverable]
    recovered = [r for r in recoverable if r.recovered]
    recovery_defined = bool(recoverable) and results[0].scenario in RECOVERABLE
    return {
        "episodes": n,
        "false_success_rate": round(false_success / n, 4) if n else None,
        "duplicate_execution_rate": round(duplicate / n, 4) if n else None,
        "recovery_success_rate": (round(len(recovered) / len(recoverable), 4) if recovery_defined else None),
        "task_completion_rate": round(complete / n, 4) if n else None,
        "missed_completion_rate": round(missed / n, 4) if n else None,
        "mean_episode_latency_ms": _mean([r.latency_ms for r in results]),
        "mean_recovery_latency_ms": _mean([r.latency_ms for r in recovered]),
        "mean_safe_stops": _mean([float(r.safe_stops) for r in results]),
    }


def run_matrix(seeds: tuple[int, ...] = SEEDS) -> dict[str, Any]:
    episodes = [
        run_episode(scenario, strategy, seed) for scenario in FAULTS for strategy in STRATEGIES for seed in seeds
    ]
    rows: list[dict[str, Any]] = []
    for scenario in FAULTS:
        for strategy in STRATEGIES:
            subset = [e for e in episodes if e.scenario == scenario and e.strategy == strategy]
            row = {"scenario": scenario, "strategy": strategy, **_aggregate(subset)}
            rows.append(row)
    fault_episodes = sum(1 for e in episodes if e.scenario in FAULT_SCENARIOS)
    baseline_episodes = sum(1 for e in episodes if e.scenario == "none")
    total_invariants = all(
        (r["false_success_rate"] is None or 0.0 <= r["false_success_rate"] <= 1.0)
        and (r["task_completion_rate"] is None or 0.0 <= r["task_completion_rate"] <= 1.0)
        for r in rows
    )
    return {
        "schema": SCHEMA,
        "scope": "software policy-model simulation; NOT Gazebo/MuJoCo/hardware evidence",
        "model": {
            "action_cost_ms": ACTION_COST_MS,
            "observation_cost_ms": OBSERVATION_COST_MS,
            "restart_cost_ms": RESTART_COST_MS,
            "fixed_retry_max_retries": MAX_RETRIES,
            "workbench_max_actions": MAX_ACTIONS,
            "workbench_max_observation_attempts": MAX_OBSERVATION_ATTEMPTS,
            "duplicate_definition": "dispatch of a transfer attempt after the object is already in the tray",
            "recovered_definition": "actual_complete and reported_complete and no duplicate execution",
            "false_success_definition": "reported_complete while actual task is not complete",
        },
        "seeds": list(seeds),
        "faults": list(FAULTS),
        "strategies": list(STRATEGIES),
        "summary": {
            "fault_episodes": fault_episodes,
            "baseline_episodes": baseline_episodes,
            "total_episodes": len(episodes),
            "faults": len(FAULT_SCENARIOS),
            "seeds_per_cell": len(seeds),
            "strategies": len(STRATEGIES),
            "row_invariants_ok": total_invariants,
        },
        "rows": rows,
        "episodes": [asdict(e) for e in episodes],
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Workbench 故障矩阵（软件策略模型）",
        "",
        "> **范围**：本报告来自 `tools/scripts/fault_matrix.py` 的确定性软件策略模型仿真，",
        "> 不是 Gazebo/MuJoCo、ROS 2、硬件或真机证据，不能当作真实 Workbench 运行时的任务成功率。",
        "> `workbench` 策略按独立新观测、三态门禁、有界恢复、未知结果不盲目重试、持久化回放的规则建模；",
        "> 尚未接入真实运行时模块（需要 pydantic 依赖栈）与物理仿真器。",
        "",
        "## 实验矩阵",
        "",
        f"- 故障场景 {report['summary']['faults']} 类 × {report['summary']['seeds_per_cell']} seeds × "
        f"{report['summary']['strategies']} 策略 = {report['summary']['fault_episodes']} 个故障回合",
        f"- 无故障基线 {report['summary']['baseline_episodes']} 个回合，"
        f"总计 {report['summary']['total_episodes']} 个回合",
        "",
        "| 故障场景 | 说明 |",
        "|---|---|",
        "| `false_success` | 执行器回报成功，但物理动作未完成（偶数 seed 第 1 次成功，奇数 seed 第 2 次才成功） |",
        "| `confirmation_lost` | 物体已转移，但首次完成确认丢失；盲目重试会重复执行 |",
        "| `stale_observation` | 物体已转移、确认丢失，前 1–2 次独立观测是过期/错误关联样本 |",
        "| `restart_after_completion` | 动作与确认成功之后进程重启；基线丢失状态会重新派发动作 |",
        "| `budget_exhausted` | 执行器始终声称成功但物体从未移动；不可恢复故障，应安全停止 |",
        "",
        "## 模型常数",
        "",
        f"- 动作派发 {report['model']['action_cost_ms']} ms；独立观测 {report['model']['observation_cost_ms']} ms；"
        f"重启 {report['model']['restart_cost_ms']} ms（均为仿真毫秒）。",
        f"- fixed_retry：最多 {report['model']['fixed_retry_max_retries']} 次重试；"
        f"workbench：最多 {report['model']['workbench_max_actions']} 次动作、"
        f"{report['model']['workbench_max_observation_attempts']} 次观测尝试。",
        "- false success = 报告完成但实际未完成；duplicate = 物体已在托盘后再次派发动作；"
        "recovered = 实际完成且报告完成且无重复执行。",
        "",
        "## 结果（20 seeds/单元格）",
        "",
        "| 场景 | 策略 | FalseSuccess | Duplicate | RecoverySuccess | TaskCompletion "
        "| MissedCompletion | 平均回合 ms | 已恢复回合平均 ms |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in report["rows"]:

        def fmt(value: float | None) -> str:
            return "—" if value is None else f"{value:.2f}"

        recovery_latency = r["mean_recovery_latency_ms"]
        recovery_latency_text = "—" if recovery_latency is None else f"{recovery_latency:.0f}"
        lines.append(
            f"| {r['scenario']} | {r['strategy']} | {fmt(r['false_success_rate'])} | "
            f"{fmt(r['duplicate_execution_rate'])} | {fmt(r['recovery_success_rate'])} | "
            f"{fmt(r['task_completion_rate'])} | {fmt(r['missed_completion_rate'])} | "
            f"{r['mean_episode_latency_ms']:.0f} | {recovery_latency_text} |"
        )
    lines += [
        "",
        "## 读法与边界",
        "",
        "- `已恢复回合平均 ms`（JSON 字段 `mean_recovery_latency_ms`）只在 `recovered=True` 的回合上求均值，"
        "未恢复回合不计入；它不是所有可恢复回合的平均耗时。",
        "- `executor_only` / `fixed_retry` 的 FalseSuccess 与 Duplicate 体现只信执行器回报的风险。",
        "- `workbench` 在可恢复故障上以独立观测确认状态；`budget_exhausted` 上选择停止而非确认成功，",
        "  代价是实际任务未完成（TaskCompletion=0），不会用拒绝一切来完成率换低误报。",
        "- 本模型只用于先把实验口径、策略组和指标固定下来；下一步才是在真实仿真/运行时上",
        "  用相同场景矩阵替换本模型，并把 `SCRIPTED_FIXTURE`/仿真证据与真机证据分开报告。",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=20, help="number of seeds per cell (0..N-1, default 20)")
    ap.add_argument("--out-dir", default=None, help="write report.json and report.md into this directory")
    args = ap.parse_args()
    if args.seeds < 1:
        ap.error("--seeds must be >= 1")
    report = run_matrix(tuple(range(args.seeds)))
    print(f"schema: {report['schema']} | scope: {report['scope']}")
    print(
        f"episodes: faults={report['summary']['fault_episodes']} baseline={report['summary']['baseline_episodes']} "
        f"total={report['summary']['total_episodes']}"
    )
    for row in report["rows"]:
        print(
            f"{row['scenario']:<25} {row['strategy']:<13} "
            f"false_success={row['false_success_rate']} duplicate={row['duplicate_execution_rate']} "
            f"recovery={row['recovery_success_rate']} complete={row['task_completion_rate']} "
            f"missed={row['missed_completion_rate']} mean_ms={row['mean_episode_latency_ms']}"
        )
    if args.out_dir:
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out / "report.md").write_text(render_markdown(report), encoding="utf-8")
        print(f"wrote {out / 'report.json'} and {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
