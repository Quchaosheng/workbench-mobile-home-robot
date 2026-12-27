# Scenario registry manifests

This directory is the registry-native manifest root read by
`workbench.kernel.scenario_registry` and by `sim_cli.py list` / `sim_cli.py describe`.

A manifest here is validated against `docs/architecture/scenario-contract-v1.json`
before a run exists. An invalid manifest raises with a stable diagnostic code and
the whole load fails; there is no partial catalog and no skipped file.

```bash
python3 tools/scripts/sim_cli.py list
python3 tools/scripts/sim_cli.py describe pick-place-red-block@1.0
```

## Why this is separate from `sim/scenarios/`

`sim/scenarios/**` is the frozen and expanded **regression** corpus: twelve frozen
fixtures plus six expanded variants per scene task, whose seeds, labels and
distribution are asserted by `make scenario-check`. Those manifests predate the
registry contract and carry simulator-only fields (`seed`, `fault_type`,
`scene_variant`, `oracle_allowed`).

Issue #301 migrated the five existing task families onto this path. Every family
now has a manifest here, and the equivalence is checked rather than asserted:

```bash
python3 tools/scripts/check_scenario_migration.py
python3 tools/scripts/sim_cli.py migration
```

The two roots stay separate on purpose. `sim/scenarios/**` remains the frozen and
expanded regression corpus, and this directory is the editable definition. What
`check_scenario_migration.py` guarantees is that they cannot drift: it pins the
verifier entry point and the digest of each family's legacy corpus (scenario IDs,
seeds and materialized scene parameters), so registering a family cannot quietly
change what its frozen fixtures mean, and adding a manifest here without a legacy
entry point fails.

The `task_id` key is the backward-compatible bridge. It is deprecated in favour
of the scenario identity and resolves through the registry. The registry identity
became authoritative in `v0.3`.

## Deprecation window for the `task_id` bridge (Issue #595)

The removal window is **`v2.1.0`**, the next minor release on the current product
version line (`pyproject.toml` `[project].version` is `2.0.0`). Until then the
bridge resolves exactly as before; this section records a decision, it does not
claim the removal has happened.

### Why the date moved from `v0.4`

The original window named `v0.4`, which never existed as a released version: the
product line went `v0.1.0` .. `v1.1.0` and then `v2.0.0`. The gate therefore kept
printing "deprecated in v0.4" in green while the legacy entry point survived two
major versions past its own deadline.

The removal is not a one-line edit, and doing it silently would break gates that
depend on the corpus:

- `sim/scenarios/frozen/` and `sim/scenarios/expanded/` still hold 36 manifests on
  the legacy shape (`seed`, `fault_type`, `scene_variant`, `oracle_allowed`), and
  `make golden-check` and the nightly regression reference them;
- moving those manifests to the registry shape means preserving every seed, fault
  type and label distribution exactly, with `make scenario-check` proving it, or
  archiving the frozen set with a note naming which gate now serves its coverage;
- the bridge is also read by `sim_cli.py` run identity resolution, the backend read
  model and the migration join, so all of them must stop resolving `task_id` in the
  same reviewed change.

`v2.0.0` shipped with the bridge still present, explicitly past its original
window. `v2.1.0` is the committed removal target; no later date is implied, and
another slip has to be an explicit edit to this section and to
`LEGACY_DEPRECATION_RELEASE`.

### What the gate enforces

`check_scenario_migration.py` reads `[project].version` from `pyproject.toml` and
compares it with `LEGACY_DEPRECATION_RELEASE` in
`libs/kernel/workbench/kernel/scenario_migration.py`. When the announced removal
release is lower than the project version it exits `FAIL` with
`SCENARIO_MIGRATION_DEPRECATION_OVERDUE`; the CLI prints the same finding rather
than a green "removed in ..." line. Bumping the project version past `v2.1.0`
without removing or migrating the entry points turns the gate red.

```bash
python3 tools/scripts/check_scenario_migration.py
python3 tools/scripts/sim_cli.py migration
```

The guard is a failure check, not evidence of removal: it proves the deadline is
still on the real version line and has not been bypassed, and nothing more.

Adding a manifest here does not change any frozen fixture, seed or hash.

## Registry-wide conformance gate

Adding a manifest here adds it to the conformance matrix automatically. There is
no allow-list to edit, and that is deliberate: a hand-maintained list is how a new
scenario quietly skips the shared boundaries.

```bash
python3 tools/scripts/check_scenario_conformance.py
python3 tools/scripts/check_scenario_conformance.py --json
make scenario-conformance
```

The gate joins three sources:

- this registry, loaded through the Issue #300 reader, which supplies the
  identity set;
- `tools/qa/scenario-conformance-v1.json`, the committed case set, which names
  one committed test per identity per required dimension;
- the World Model verifiers, driven by derived probes that mutate a confirmed
  state and require a refusal.

Every registered scenario must prove the same seven dimensions: the actions are
policy valid, stale evidence cannot confirm, conflicting evidence cannot confirm,
missing provenance cannot confirm, replay is deterministic, a raw-control or
bypass field is refused, and a scripted fixture is not release eligible.

A scenario that is registered but has no case set fails with its identity and the
missing dimension, so CI names the scenario and the rule rather than leaving a
reader to guess which manifest is wrong. A case must resolve to a real test
function; prose cannot satisfy a dimension.

The gate is read-only. It starts no simulator, writes no run or event, and its
verdict never claims that a scenario ran or that any evidence is physical.
