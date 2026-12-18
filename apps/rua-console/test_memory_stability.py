#!/usr/bin/env python3
"""Long-run bounded-memory check for the det SkillRuntime runner (stdlib only).

Drives one persistent det_rt_skill_runner subprocess through many
SUBMIT -> TICK -> REPORT cycles (default 2000) and asserts:
- every exchange returns a valid JSON line;
- the retained results never exceed the runtime's HistoryCapacity (16);
- the events log never grows beyond EventCapacity (64) per response;
- RSS stays within a small tolerance of the warm-up baseline.

This checks the *bridge* process, not a real robot backend.  RSS is the child's
peak resident set (resource.getrusage RUSAGE_CHILDREN after it exits), compared
between a short warm-up batch and a long batch; bounded structures mean both
peaks are essentially equal.  Run:
    python3 apps/rua-console/test_memory_stability.py [long_cycles]
"""

from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO = APP_DIR.parent.parent
WORKSPACE = REPO.parent
RUNNER = Path(os.environ.get("DET_SKILL_RUNNER", str(WORKSPACE / "det-embodied-rt" / "build" / "det_rt_skill_runner")))


def _peak_rss_kib(cycles: int) -> tuple[int, int, int]:
    """Run one batch in this process; return (peak_rss_kib, max_results, max_events)."""
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    proc = subprocess.Popen(
        [str(RUNNER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
    )
    assert proc.stdin and proc.stdout
    max_results = 0
    max_events = 0

    def command(line: str) -> dict:
        proc.stdin.write(line + "\n")
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw.strip():
            raise AssertionError("runner closed stdout unexpectedly")
        row = json.loads(raw)
        assert row.get("ok") is True, row
        return row

    try:
        for i in range(1, cycles + 1):
            now = 1000 * i
            command(f"SUBMIT {i} 2 {now + 5_000_000_000} RUA {now}")
            command(f"TICK {now}")
            row = command(f"REPORT {i} COMPLETED 0 {now + 1}")
            max_results = max(max_results, len(row["results"]))
            max_events = max(max_events, len(row["new_events"]))
            assert len(row["results"]) <= 16, len(row["results"])
            assert len(row["new_events"]) <= 64, len(row["new_events"])
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
    after = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak = max(after, before)
    if sys.platform == "darwin":
        peak = round(peak / 1024)  # macOS reports bytes
    return peak, max_results, max_events


def main() -> int:
    long_cycles = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    if not (RUNNER.is_file() and os.access(RUNNER, os.X_OK)):
        print(f"[SKIP] det runner missing: {RUNNER}")
        return 0
    # Warm-up batch (also proves the short run is clean), then the long batch.
    short_peak, _, _ = _peak_rss_kib(500)
    long_peak, long_results, long_events = _peak_rss_kib(long_cycles)
    print(
        json.dumps(
            {
                "short_cycles": 500,
                "short_peak_rss_kib": short_peak,
                "long_cycles": long_cycles,
                "long_peak_rss_kib": long_peak,
                "growth_kib": long_peak - short_peak,
                "max_results": long_results,
                "max_events_per_cmd": long_events,
            }
        )
    )
    assert long_results <= 16 and long_events <= 64, (long_results, long_events)
    # Bounded structures: the long batch must not need materially more peak RSS than the short one.
    assert long_peak - short_peak <= 2048, f"peak RSS grew by {long_peak - short_peak} KiB"
    summary = (
        f"memory stability: {long_cycles} cycles PASS "
        f"(max results {long_results}, max events/cmd {long_events}, peak growth {long_peak - short_peak} KiB)"
    )
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
