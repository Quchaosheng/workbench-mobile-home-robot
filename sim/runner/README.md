# Gazebo runner adapter (`sim/runner`, Issue #543)

This directory holds the reference implementation of the `WORKBENCH_GAZEBO_COMMAND`
hook that `tools/scripts/sim_cli.py` already documents. It exists to turn a
scenario manifest into one bounded simulator invocation and a validated event-log
contract, and to fail closed when the simulator or its driver is not present.

It is **not** simulation evidence on its own. Nothing here claims a physical or
Gazebo result unless a real driver actually ran, produced an event log and the
existing validators accepted it.

## Wiring the hook

```bash
export WORKBENCH_GAZEBO_COMMAND="python3 sim/runner/gazebo_runner.py \
  --manifest {manifest} --output {output} --seed {seed} --version {version} --run-dir {run_dir}"

# The per-scenario simulation driver: launches the pinned world + robot, applies
# the manifest and writes the event log to {output}. See "Simulator command" below.
export WORKBENCH_GZ_SIM_COMMAND="<driver command with {world} {seed} {output} ...>"

python3 tools/scripts/sim_cli.py doctor
python3 tools/scripts/sim_cli.py run normal-001 --runner gazebo --output-dir runs/gazebo
```

`sim_cli.py` substitutes `{manifest}`, `{output}`, `{seed}`, `{version}` and
`{run_dir}` in the hook command. `run` selects scenarios by their manifest
`scenario_id` (`normal-001`, `supply-undervoltage-001`, ...). Registry identities
such as `pick-place-red-block@1.0` are accepted by `describe`/`registry-list`,
not by `run`; this adapter does not change that CLI surface.

## What the adapter enforces before the simulator starts

- The manifest parses strictly (duplicate keys refused) and validates against
  the scenario manifest contract (fields, types, declared `fault_type`, reviewed
  `scene_variant`).
- Committed bounds: `seed` is an integer in `[0, 2**32 - 1]`; `timeout_s` is
  `1..600`; `oracle_allowed` is `false` (an oracle-allowed manifest is not
  eligible for execution evidence); `scenario_id` is filesystem-safe; `task_id`
  has a materialisation profile; `world_version` resolves to a committed world
  file under `sim/worlds/`.
- The effective seed handed over by `sim_cli.py` (manifest seed plus the runner's
  seed base) is an integer, is at least the manifest seed and stays in range.
- `--output` is inside `--run-dir`, and `--run-dir` is an existing directory. A
  previous `events.jsonl` at `--output` is removed before launch, so two
  consecutive runs in one directory cannot pass by re-reading a stale log.
- The materialised scene is recomputed from the manifest seed. If `--run-dir`
  already carries a `scene.json`, it must match exactly; a different scene under
  the same seed is refused.

## Simulator command

Set `WORKBENCH_GZ_SIM_COMMAND` (or pass `--simulator`) to the per-scenario driver
command. The adapter substitutes:

| placeholder | value |
| --- | --- |
| `{manifest}` | absolute path to the source manifest |
| `{output}` | absolute path the driver must write `events.jsonl` to |
| `{run_dir}` | absolute run workspace for this manifest |
| `{world}` | absolute path to the committed world SDF |
| `{world_version}` | manifest `world_version` |
| `{scene}` | absolute path to the materialised `scene.json` |
| `{scene_hash}` | SHA-256 of the canonical materialised scene |
| `{seed}` | effective seed (`sim_cli` seed base + manifest seed) |
| `{manifest_seed}` | seed declared in the manifest |
| `{fault_type}` | manifest `fault_type` |
| `{timeout_s}` | manifest timeout in seconds (also enforced by the adapter) |
| `{version}` | run version label |
| `{scenario_id}` | manifest `scenario_id` |
| `{commit}` | repository commit the run is attributed to |
| `{adapter_record}` | path the adapter writes its resolved invocation record to |

The same names are exported to the child as `WORKBENCH_GZ_*` environment
variables, so a driver does not have to parse argv for them.

There is no complete Gazebo world + robot + scenario driver in this repository
yet (`sim/README.md` says so, and this host has no Gazebo binary, no
`ros_gz_sim`/`ros_gz_bridge` and no Nav2/MoveIt/ros2_control packages). Without a
configured driver the adapter exits `NOT_EXECUTED`; it does not substitute a
fixture for the simulator.

## Exit codes and statuses

| exit | `gazebo-adapter.json` status | meaning |
| --- | --- | --- |
| 0 | `EXECUTED` | the driver exited 0 and its event log passed the existing validator |
| 2 | `NOT_EXECUTED` | manifest refused, world missing, driver not configured or executable missing |
| 3 | `FAILED` | the driver exited non-zero (crashed) |
| 4 | `TIMED_OUT` | the driver exceeded the manifest timeout and was terminated |
| 5 | `INVALID_OUTPUT` | the driver exited 0 but wrote no, partial or invalid event log |

On any non-zero exit, any partial/previous `events.jsonl` is removed so a later
reader cannot mistake it for this run's output. The adapter writes
`<run_dir>/gazebo-adapter.json` with the resolved parameters, the driver argv, its
exit code/timeout, the scene hash and the validation verdict. It never writes
`release_eligible`; that decision belongs to the existing eligibility gates.

`sim_cli.py` maps any started-but-non-zero runner to `FAILED` with
`runner exited with status <n>`; the adapter's own `NOT_EXECUTED: <reason>` line
is retained in `stderr.log` and in `gazebo-adapter.json`. A run with no
`WORKBENCH_GAZEBO_COMMAND` configured is still reported by `sim_cli.py` itself as
`NOT_EXECUTED` with exit code 2. Neither path is a pass.

## Event-log contract and ordering

The driver writes the existing `events.jsonl` contract; the adapter validates it
with `run_evaluation.validate_event_log` (compile-time `run_id`
`<version>--<scenario_id>`, matching `scenario_id`, effective seed and commit).
That is the same validator `sim_cli.py` applies to any external run.
(`tools/scripts/check_scenario_contract.py` validates scenario *manifests*
against the registry contract, not event logs.)

The materialised scene and its hash are seed-deterministic. Physics event order,
timing and sensor noise are not: the run record states
`physics_event_order_may_differ: true`, and `sequence_no` remains the
authoritative order.

## Reset isolation

Each manifest gets one fresh simulator process and its own run directory; the
adapter never reuses another manifest's driver state. A real driver must start a
clean world (or explicitly reset it) per process. If a future driver shares world
state between manifests, that is a stop condition in the Task Packet, not
something this adapter can paper over.

## Test double

`sim/runner/fixtures/fixture_simulator.py` is a **test double** used only by
`tests/unit/test_gazebo_runner.py` to exercise the process, timeout, stale-log
and validation paths. It writes a minimal stand-in event log marked
`"runner": "stand-in-fixture"`. A bundle produced with it exists only to prove
the adapter mechanics and is never simulation evidence; its tests keep those
bundles in temporary directories and delete them.
