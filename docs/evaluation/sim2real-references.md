# sim2real reference binding (Issue #592)

`hardware/validation/sim2real-matrix.csv` compares a simulation reference with
an eventual real measurement for the declared acceptance bands. This page
records how each reference is produced and why the committed matrix currently
contains only `GAP` references.

## Current result: every row is GAP

No household-world Gazebo run exists yet, so no run-bound reference can be
committed. The matrix keeps the bands exactly as declared and replaces the old
illustrative numbers (`50 ms`, `+/-0.5 mm`, `95%`) with explicit `GAP` rows.
Each `GAP` row carries a `gap_reason`, a `gap_producer` and its existing owner:

| Dimension | Gap reason | Producer that would supply it | Owner |
| --- | --- | --- | --- |
| `response_time` | no committed stacked-behaviour-tree run; world and swerve controller required | household-world Gazebo run with synchronized request/response timestamps | Validation Owner |
| `position_accuracy` | no committed Gazebo grasp run; world and swerve controller required | household-world Gazebo grasp with calibrated pose log | Validation Owner |
| `grasp_success` | no serialized grasp trial set exists | serialized household-world Gazebo trial set | Validation Owner |
| `motor_current` | simulation does not model motor/driver current | bench dynamometer current trace | Electrical Owner |
| `collision_response` | no validated contact-force model or force trace | instrumented collision rig force trace and stop record | Safety Owner |
| `CAN latency` | virtual SocketCAN is host software timing, not bus latency | two-node bench CAN capture | Validation Owner |
| `thermal rise` | simulation cannot supply a thermal measurement | thermocouple log through the duty cycle | Quality Owner |
| `power-up sequence` | simulation carries only an idealized sequence | oscilloscope rail ramp and enable capture | Electrical Owner |

`response_time`, `position_accuracy` and `grasp_success` can be derived from a
simulation run once the household world and swerve controller exist. The other
rows are marked `GAP` because no simulation can supply their measurement; a
bench instrument must produce it. No `GAP` row is a pass, and none supplies a
number that could be compared with a hardware reading.

## Matrix columns

The reference is kept in the existing `sim_reference` column. New columns bind
that value or mark it as a gap:

| Column | Meaning |
| --- | --- |
| `sim_reference` | recomputed reference value (for example `42.0 ms`) or literal `GAP` |
| `sim_reference_run` | run identifier under `runs/sim2real/<run>/` |
| `sim_reference_scenario` | registry scenario identity at the bound commit |
| `sim_reference_commit` | 40-character commit hash the artifact was produced at |
| `sim_reference_rule` | aggregation used by the recomputation (`p95`, `max_abs`, `success_rate`) |
| `gap_reason` | why no simulation reference exists (only for `GAP` rows) |
| `gap_producer` | what would produce the missing reference (only for `GAP` rows) |

`real_measurement`, `acceptance_band`, `evidence`, `status` and `owner` keep
their original meaning. The recomputation pins the acceptance bands in code; an
edit to a band is a failure, so a band cannot be widened to make a simulated
result pass.

## Run artifact layout

A run-bound row names an uncommitted artifact at
`runs/sim2real/<run_id>/reference-run.json`. The artifact records the bound
identity and raw samples; the script derives the reference from the samples
rather than trusting a summary:

```json
{
  "schema_version": "sim2real-reference-run-v1",
  "run_id": "gazebo-pick-place-2027-01-15-r1",
  "scenario_identity": "pick-place-red-block@1.0",
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "runner": "gazebo",
  "evidence_boundary": {"scope": "simulation-only", "physical": false, "mcu": false},
  "measurements": {
    "response_time": {"unit": "ms", "samples": [38.0, 39.0, 40.0, 41.0, 42.0]},
    "position_accuracy": {"unit": "mm", "samples": [-0.4, 0.7, -0.2]},
    "grasp_success": {"unit": "%", "samples": [true, true, false, true]}
  }
}
```

The example above is an illustrative template, not a committed run. The
artifact must declare the same `run_id`, scenario identity and commit as the
matrix row, and `evidence_boundary.physical` and `.mcu` must be `false`: a
simulation reference cannot claim hardware evidence.

## Aggregation rules

| Dimension | Rule | Formula | Rounding |
| --- | --- | --- | --- |
| `response_time` | `p95` | nearest-rank 95th percentile of non-negative millisecond samples: `sorted[ceil(0.95*n)-1]` | 0.1 ms |
| `position_accuracy` | `max_abs` | largest absolute signed millimetre error in the samples | 0.01 mm |
| `grasp_success` | `success_rate` | successful trials / all trials × 100, over boolean trial samples | 0.1% |

The recorded `sim_reference` string must equal the canonical formatted
recomputation of its artifact samples. Editing the matrix without changing the
run fails; editing the artifact without updating the matrix also fails.

## Findings versus failures

- **FAIL** — a run-bound row has no backing artifact, the artifact's identity or
  simulation boundary disagrees with the row, a sample is malformed, the
  recorded value differs from the recomputation, a `GAP` row lacks a reason,
  producer or owner, or a declared acceptance band was changed.
- **FINDINGS** — the recorded value matches its artifact, but the computed
  reference exceeds a quantitative declared band. The only such band currently
  checkable without a real measurement is `position_accuracy`'s engineering
  target of ±2 mm. A finding is reported instead of `PASS`; the reference stays
  recorded and the band is not widened.

`response_time`'s `<20% deviation` band compares against a real measurement
that does not exist yet, and the remaining bands are qualitative capture
requirements, so they cannot be evaluated from a simulation artifact alone.

## Commands

```bash
python3 hardware/validation/tools/recompute_sim_reference.py
python3 -m pytest tests/hardware -k sim2real -v
make sim2real-reference-check
```

`make sim2real-reference-check` runs the recomputation and the same hardware
tests, and is part of `make check`; the tests already run in the repository's
hardware test path (`make test`). No new workflow is added.

## Evidence boundary and rollback

The recomputation establishes only that a matrix value agrees with the run
artifact it names and stays on the simulation side of the evidence boundary. It
does not establish that a Gazebo world exists, that a physical unit was built or
that a real measurement was taken. Rollback is reverting the matrix, script,
target and tests; nothing else reads the matrix programmatically.
