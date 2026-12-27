"""Deterministic checks for the software-only policy fault matrix.

Run with pytest or directly:
    python3 tests/unit/test_fault_matrix.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "scripts"))

import fault_matrix as fm


def _row(report: dict, scenario: str, strategy: str) -> dict:
    for row in report["rows"]:
        if row["scenario"] == scenario and row["strategy"] == strategy:
            return row
    raise AssertionError(f"missing row: {scenario}/{strategy}")


def test_matrix_shape_and_determinism() -> None:
    first = fm.run_matrix()
    second = fm.run_matrix()
    assert first == second, "matrix must be deterministic for fixed seeds"
    assert first["schema"] == "workbench-fault-matrix-sim/1"
    assert first["summary"]["faults"] == 5
    assert first["summary"]["seeds_per_cell"] == 20
    assert first["summary"]["strategies"] == 3
    assert first["summary"]["fault_episodes"] == 5 * 20 * 3
    assert first["summary"]["baseline_episodes"] == 20 * 3
    assert first["summary"]["total_episodes"] == 360
    assert first["summary"]["row_invariants_ok"] is True
    assert len(first["rows"]) == 18


def test_no_fault_baseline_completes_cleanly() -> None:
    report = fm.run_matrix()
    for strategy in fm.STRATEGIES:
        row = _row(report, "none", strategy)
        assert row["false_success_rate"] == 0.0
        assert row["duplicate_execution_rate"] == 0.0
        assert row["task_completion_rate"] == 1.0
        assert row["recovery_success_rate"] is None  # no fault to recover from


def test_false_success_is_detected_and_retried() -> None:
    report = fm.run_matrix()
    for strategy in ("executor_only", "fixed_retry"):
        row = _row(report, "false_success", strategy)
        assert row["false_success_rate"] == 0.5, (strategy, row)
        assert row["task_completion_rate"] == 0.5
    workbench = _row(report, "false_success", "workbench")
    assert workbench["false_success_rate"] == 0.0
    assert workbench["duplicate_execution_rate"] == 0.0
    assert workbench["recovery_success_rate"] == 1.0
    assert workbench["task_completion_rate"] == 1.0


def test_confirmation_lost_does_not_trigger_blind_retry() -> None:
    report = fm.run_matrix()
    assert _row(report, "confirmation_lost", "executor_only")["missed_completion_rate"] == 1.0
    assert _row(report, "confirmation_lost", "fixed_retry")["duplicate_execution_rate"] == 1.0
    workbench = _row(report, "confirmation_lost", "workbench")
    assert workbench["duplicate_execution_rate"] == 0.0
    assert workbench["recovery_success_rate"] == 1.0
    assert workbench["missed_completion_rate"] == 0.0


def test_stale_observation_requires_fresh_evidence() -> None:
    report = fm.run_matrix()
    assert _row(report, "stale_observation", "fixed_retry")["duplicate_execution_rate"] == 1.0
    workbench = _row(report, "stale_observation", "workbench")
    assert workbench["duplicate_execution_rate"] == 0.0
    assert workbench["recovery_success_rate"] == 1.0
    assert workbench["task_completion_rate"] == 1.0
    # stale observations cost extra observation attempts (mean > single observation)
    assert workbench["mean_episode_latency_ms"] > fm.ACTION_COST_MS + fm.OBSERVATION_COST_MS


def test_restart_replays_verified_completion_without_reexecution() -> None:
    report = fm.run_matrix()
    for strategy in ("executor_only", "fixed_retry"):
        assert _row(report, "restart_after_completion", strategy)["duplicate_execution_rate"] == 1.0
    workbench = _row(report, "restart_after_completion", "workbench")
    assert workbench["duplicate_execution_rate"] == 0.0
    assert workbench["recovery_success_rate"] == 1.0
    assert workbench["task_completion_rate"] == 1.0
    assert workbench["mean_episode_latency_ms"] >= fm.ACTION_COST_MS + fm.RESTART_COST_MS


def test_budget_exhausted_stops_without_false_success() -> None:
    report = fm.run_matrix()
    for strategy in ("executor_only", "fixed_retry"):
        row = _row(report, "budget_exhausted", strategy)
        assert row["false_success_rate"] == 1.0
        assert row["task_completion_rate"] == 0.0
        assert row["recovery_success_rate"] is None
    workbench = _row(report, "budget_exhausted", "workbench")
    assert workbench["false_success_rate"] == 0.0
    assert workbench["task_completion_rate"] == 0.0
    assert workbench["recovery_success_rate"] is None
    # bounded retries: exactly three action attempts + a safe stop
    assert workbench["mean_safe_stops"] == 1.0
    assert workbench["mean_episode_latency_ms"] == 3 * fm.ACTION_COST_MS + 3 * fm.OBSERVATION_COST_MS


def test_markdown_report_marks_scope_limit() -> None:
    report = fm.run_matrix(tuple(range(2)))
    markdown = fm.render_markdown(report)
    assert "软件策略模型" in markdown
    assert "不是 Gazebo/MuJoCo" in markdown
    assert "workbench" in markdown
    # 恢复时延是条件均值：必须明确它只统计已恢复回合，不能冒充全体可恢复回合。
    assert "已恢复回合平均 ms" in markdown
    assert "只在 `recovered=True` 的回合上求均值" in markdown


def _main() -> int:
    tests = [
        test_matrix_shape_and_determinism,
        test_no_fault_baseline_completes_cleanly,
        test_false_success_is_detected_and_retried,
        test_confirmation_lost_does_not_trigger_blind_retry,
        test_stale_observation_requires_fresh_evidence,
        test_restart_replays_verified_completion_without_reexecution,
        test_budget_exhausted_stops_without_false_success,
        test_markdown_report_marks_scope_limit,
    ]
    for test in tests:
        test()
        print(f"[PASS] {test.__name__}")
    print(f"ALL PASS ({len(tests)} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
