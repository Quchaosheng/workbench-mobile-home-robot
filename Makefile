PYTHON ?= python3

.PHONY: bootstrap lint fmt test contract scenario-check run-identity-check run-provenance-check golden-check evaluation-check evaluation-scripted \
	context-check dashboard-test dashboard demo demo-scripted demo-offline demo-model model-provision \
	performance-test benchmark-startup benchmark-resources performance-regression-test offline-integration \
	uart-spi-test irq-test docs task-check check container-smoke pm-test sim sim-doctor sim-list sim-run \
	container-build container-check container-colcon-build container-colcon-test container-image-verify \
	container-python-test container-sim-check container-mujoco-check container-hardware-doctor dma-test \
	gpio-test container-gpu-matrix-check container-host-doctor container-dashboard-check \
	container-project-check container-description-check property-gate mutation-gate quality-gates ready-gate lock-python lock-python-verify \
	assurance-check sim2real-reference-check \
	branch-protection-check release-commit-check readiness-report-check phase-gates-check description-check

# The root Python environment is installed from the hash-checked lock, not from
# the ranges in pyproject.toml, so every developer, CI job and container resolves
# the same artifacts. pip cannot hash an editable local project, so the project
# is installed as a separate --no-deps step after the locked third-party set.
# See docs/security/reproducible-python-lock.md.
bootstrap:
	$(PYTHON) -m pip install --upgrade pip
	$(PYTHON) -m pip install --require-hashes -r docker/requirements-dev.lock
	$(PYTHON) -m pip install --no-deps -e .

# Resolve the pyproject ranges into the committed lock. This is the only target
# that needs the index; every other target reads the lock offline.
lock-python:
	$(PYTHON) tools/scripts/lock_python_dependencies.py generate

lock-python-verify:
	$(PYTHON) tools/scripts/lock_python_dependencies.py verify

# Both rules and formatting are gated in CI. Run `make fmt` to fix locally.
lint:
	$(PYTHON) -m ruff check .
	$(PYTHON) -m ruff format --check .

fmt:
	$(PYTHON) -m ruff check --fix .
	$(PYTHON) -m ruff format .

test:
	$(PYTHON) -m pytest -v

# Everything CI runs, in one command. Run this before opening a PR.
check: lint test contract scenario-check scenario-conformance assurance-check sim2real-reference-check run-identity-check run-provenance-check golden-check readiness-report-check phase-gates-check context-check property-gate mutation-gate demo-scripted demo-offline

contract:
	$(PYTHON) tools/scripts/validate_contracts.py

scenario-check:
	$(PYTHON) tools/scripts/validate_scenarios.py

# Every registered scenario must prove the shared safety, provenance, replay and
# evidence boundaries with a committed test (Issue #304).
scenario-conformance:
	$(PYTHON) tools/scripts/check_scenario_conformance.py

# Every runtime-assurance invariant must resolve to an enforcement symbol and a
# committed test, every injected fault must name the terminal state it reaches,
# and only the nominal case may expect a confirmed goal verdict. The generated
# page is compared, so a stale or hand-edited claim fails rather than renders.
assurance-check:
	$(PYTHON) tools/scripts/check_assurance.py --check-generated

# Every registered scenario is reported with the evidence class it actually has
# (Issue #307). The report is generated, and the gate regenerates it and compares,
# so a stale, edited or strengthened row fails rather than being rendered as a
# pass. It grants no release approval and is not physical evidence.
readiness-report-check:
	$(PYTHON) tools/scripts/readiness_report.py --output docs/evaluation/readiness-report-v1.json
	$(PYTHON) tools/scripts/check_readiness_report.py

# Issue #592: each sim2real reference is either bound to a recomputable run
# artifact (run, scenario, commit, rule) or an explicit GAP with a reason,
# producer and owner. The matrix cannot drift from the artifacts it names and
# an acceptance band cannot be widened. It runs in the existing hardware test
# path and as part of `make check`; no new workflow is added.
sim2real-reference-check:
	$(PYTHON) hardware/validation/tools/recompute_sim_reference.py
	$(PYTHON) -m pytest tests/hardware -k sim2real -v

# Each multi-scenario delivery phase must prove itself before release notes may
# call it complete (Issue #314). The status is generated, and the gate
# regenerates it and compares, so a stale, edited or overclaimed phase table
# fails rather than being rendered as a finished phase. It grants no release
# approval, no physical capability and no human sign-off.
phase-gates-check:
	$(PYTHON) tools/scripts/phase_gates.py --output docs/releases/phase-status-v1.json
	$(PYTHON) tools/scripts/check_phase_gates.py

# Every stored run must resolve to the scenario definition it was produced from
# (Issue #302). A run that cannot be attributed cannot be replayed or verified.
# The runs are produced first, in the workspace's own gitignored run root, so
# the gate never passes vacuously over an empty tree.
run-identity-check:
	$(PYTHON) tools/scripts/sim_cli.py run --all --runner scripted \
		--output-dir runs/identity-check --version ci-identity
	$(PYTHON) tools/scripts/check_run_identity.py --runs-root runs/identity-check

# Every stored run must declare the seed, clock, ordering, adapter versions and
# environment class its determinism depends on (Issue #313), and the class must
# be one the runner that ran could honestly produce.
run-provenance-check:
	$(PYTHON) tools/scripts/sim_cli.py run --all --runner scripted \
		--output-dir runs/provenance-check --version ci-provenance
	$(PYTHON) tools/scripts/check_run_provenance.py --runs-root runs/provenance-check

golden-check:
	$(PYTHON) tools/scripts/validate_golden_set.py

evaluation-check: scenario-check golden-check
	$(PYTHON) -m unittest tests.unit.test_evaluation_tools -v

evaluation-scripted: scenario-check golden-check
	$(PYTHON) tools/scripts/run_evaluation.py --versions v0.2-A,v0.2-B,v0.2-C \
		--scenarios sim/scenarios/frozen/*.json sim/scenarios/expanded/*.json \
		--output-dir runs/nightly-scripted

context-check:
	$(PYTHON) tools/scripts/check_context.py

demo-scripted:
	$(PYTHON) tools/scripts/demo_scripted.py

demo-offline:
	$(PYTHON) tools/scripts/local_runner.py --goal "Place the red block in the tray"

demo: demo-offline

# Simulation control is deliberately truthful: without a configured Gazebo
# adapter, sim-run exits NOT_EXECUTED instead of manufacturing a pass.
sim: sim-run

sim-doctor:
	$(PYTHON) tools/scripts/sim_cli.py doctor

sim-list:
	$(PYTHON) tools/scripts/sim_cli.py list

sim-run:
	$(PYTHON) tools/scripts/sim_cli.py run --all --runner gazebo

demo-model:
	$(PYTHON) tools/scripts/local_runner.py --provider ollama --goal "Sort the parcels already in the intake area"

model-provision:
	docker compose --profile model-bootstrap run --rm model-bootstrap

performance-test:
	$(PYTHON) tools/scripts/demo_scripted.py --iterations 30 --telemetry runs/performance/simulation.jsonl
	$(PYTHON) tools/scripts/analyze_telemetry.py runs/performance/simulation.jsonl --output runs/performance/stages.json

benchmark-startup:
	$(PYTHON) tools/scripts/benchmark_startup.py --output runs/performance/startup.json

benchmark-resources:
	$(PYTHON) tools/scripts/benchmark_resources.py --project workbench-startup-benchmark --output runs/performance/resources.json

performance-regression-test:
	$(PYTHON) -m pytest tests/unit/test_performance_regression.py -v

# Absolute budgets only: needs neither Docker nor a committed baseline, so a
# scheduled run can gate latency and failure rate on its own host. The policy
# covers only the reports this host can produce; anything out of scope is
# declared there rather than silently skipped.
performance-budget-check:
	$(PYTHON) tools/scripts/demo_scripted.py --iterations 30 --telemetry runs/performance/budget/simulation.jsonl
	$(PYTHON) tools/scripts/analyze_telemetry.py runs/performance/budget/simulation.jsonl --output runs/performance/budget/telemetry.json
	$(PYTHON) tools/scripts/performance_regression.py --policy docs/performance/software-budget-policy-scripted-v1.json --budgets-only --current-telemetry runs/performance/budget/telemetry.json --output runs/performance/budget/budgets.json

dashboard-test:
	$(PYTHON) -m unittest tests.unit.test_dashboard_backend -v

offline-integration:
	$(PYTHON) -m pytest tests/integration/test_offline_system.py -v

uart-spi-test:
	$(PYTHON) -m pytest tests/unit/test_uart_spi_contract.py -v

irq-test:
	$(PYTHON) -m pytest tests/unit/test_irq_contract.py -v

pm-test:
	$(PYTHON) -m pytest tests/unit/test_pm_contract.py -v

dma-test:
	$(PYTHON) -m pytest tests/unit/test_dma_contract.py -v

gpio-test:
	$(PYTHON) -m pytest tests/unit/test_gpio_contract.py -v

dashboard:
	$(PYTHON) -m workbench_backend.server --host 127.0.0.1 --port 8080

docs:
	$(PYTHON) tools/scripts/check_doc_references.py
	$(PYTHON) -m mkdocs build --strict

# Seeded, dependency-free property suites over the fail-closed boundaries, plus
# a mutation gate that neuters one rejection at a time inside a throwaway copy
# and requires the named tests to notice. Exit codes are the contract:
# 0 PASS, 1 FAIL, 2 INCOMPLETE. Nothing is retried.
property-gate:
	$(PYTHON) tools/scripts/quality_gates.py property --archive runs/qa/property-gate/summary.json

mutation-gate:
	$(PYTHON) tools/scripts/quality_gates.py mutation --registry tools/qa/mutations-v1.json --quarantine tools/qa/quarantine-v1.json --archive runs/qa/mutation-gate/summary.json

quality-gates: property-gate mutation-gate

# Reports a pull request or issue body as READY, BLOCKED or INCOMPLETE, and
# checks that the committed templates still carry every required field. Exit
# codes are the contract: 0 READY, 1 BLOCKED, 2 INCOMPLETE. The gate only reads
# text; it never runs a command it finds in the body.
ready-gate:
	$(PYTHON) tools/scripts/check_ready_gate.py --check-template
	$(PYTHON) tools/scripts/check_ready_gate.py --body-file tests/fixtures/ready-gate/complete.md
	$(PYTHON) tools/scripts/check_ready_gate.py --kind issue --body-file tests/fixtures/ready-gate/complete-issue.md

container-smoke:
	$(MAKE) container-check

container-build:
	docker compose build dashboard

container-image-verify:
	@tag_id=$$(docker image inspect workbench-1:local --format '{{.Id}}'); \
		test -n "$$tag_id"; \
		running_id=$$(docker inspect workbench-mobile-home-robot-dashboard-1 --format '{{.Image}}' 2>/dev/null || true); \
		if test -n "$$running_id" && test "$$tag_id" != "$$running_id"; then \
			echo "dashboard image $$running_id differs from workbench-1:local $$tag_id" >&2; exit 2; \
		fi; \
		echo "workbench-1:local=$$tag_id"; \
		if test -n "$$running_id"; then echo "dashboard=$$running_id"; fi

container-check:
	docker compose config >/dev/null
	docker compose run --rm dashboard python3 tools/scripts/local_runner.py --goal "Place the red block in the tray"
	$(MAKE) container-dashboard-check
	$(MAKE) container-project-check

container-dashboard-check:
	docker compose up -d --no-build dashboard
	trap 'docker compose down' EXIT; \
	for attempt in $$(seq 1 30); do \
		if curl --fail --silent http://127.0.0.1:8080/healthz >/dev/null \
			&& curl --fail --silent http://127.0.0.1:8080/readyz >/dev/null; then \
			echo "dashboard healthz=200 readyz=200"; exit 0; \
		fi; \
		sleep 1; \
	done; \
	docker compose logs dashboard; exit 2

container-project-check:
	docker compose run --rm dashboard bash -lc 'set -euo pipefail; test_root=$$(mktemp -d /tmp/workbench-project-check.XXXXXX); cp -a /workspace/src/. "$$test_root/"; cd "$$test_root"; PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTEST_ADDOPTS="--ignore=tests/unit/test_multi_host_deployment.py" make test && make contract && make scenario-check && make context-check && make demo-scripted'

# The full-stack image carries ros-jazzy-xacro, so here `description-check` can
# actually run instead of reporting INCOMPLETE. It is the hard half of the pair:
# a hand-edited frames artifact fails this target, and this target runs in the
# container job (issue #579).
container-description-check:
	docker compose run --rm dashboard bash -lc 'set -euo pipefail; test_root=$$(mktemp -d /tmp/workbench-description-check.XXXXXX); cp -a /workspace/src/. "$$test_root/"; cd "$$test_root"; make description-check'

# Issue #541: `robot/mobile_base/hardware` is the second package, and it is the one
# that carries the SocketCAN plugin. Both are built here so one command covers the
# ROS 2 packages this repository ships.
COLCON_PACKAGES = workbench_motion workbench_mobile_base_hardware

container-colcon-build:
	docker compose run --rm dashboard colcon --log-base /workspace/log build --base-paths /workspace/src/robot/control /workspace/src/robot/mobile_base/hardware --build-base /workspace/build --install-base /workspace/install --merge-install --packages-select $(COLCON_PACKAGES)

container-colcon-test:
	docker compose run --rm dashboard bash -lc 'set +u; source /opt/ros/jazzy/setup.bash; source /workspace/install/setup.bash; set -u; colcon --log-base /workspace/log test --base-paths /workspace/src/robot/control /workspace/src/robot/mobile_base/hardware --build-base /workspace/build --install-base /workspace/install --merge-install --packages-select $(COLCON_PACKAGES) && colcon --log-base /workspace/log test-result --test-result-base /workspace/build --verbose'

container-python-test:
	docker compose run --rm dashboard bash -lc 'set -euo pipefail; test_root=$$(mktemp -d /tmp/workbench-python-test.XXXXXX); cp -a /workspace/src/. "$$test_root/"; cd "$$test_root"; PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -v --ignore=tests/unit/test_multi_host_deployment.py'

container-sim-check:
	@status=0; \
		docker compose run --rm ros-sim /usr/local/bin/workbench-gazebo-render-smoke || status=$$?; \
		docker compose run --rm ros-sim /usr/local/bin/workbench-sim-smoke || status=$$?; \
		exit $$status

container-mujoco-check:
	docker compose run --rm mujoco-gpu /opt/workbench-mujoco-venv/bin/python /usr/local/bin/workbench-mujoco-smoke

container-hardware-doctor:
	docker compose run --rm hardware-shell /usr/local/bin/workbench-container-doctor --profile hardware-shell

container-gpu-matrix-check:
	@test "$(WORKBENCH_GPU_TIER)" = rtx30 -o "$(WORKBENCH_GPU_TIER)" = rtx40 -o "$(WORKBENCH_GPU_TIER)" = rtx50 || \
		{ echo "Set WORKBENCH_GPU_TIER to rtx30, rtx40, or rtx50 for the physical card under test" >&2; exit 2; }
	@test "$(WORKBENCH_IMAGE_DIGEST)" != "" -a "$(WORKBENCH_IMAGE_DIGEST)" != "local-unpinned" || \
		{ echo "Set WORKBENCH_IMAGE_DIGEST to the immutable image digest shared by all RTX generations" >&2; exit 2; }
	docker compose run --rm mujoco-gpu /usr/local/bin/workbench-container-doctor --profile gpu-validation --output /workspace/log/gpu-$(WORKBENCH_GPU_TIER).json
	docker compose run --rm mujoco-gpu /opt/workbench-mujoco-venv/bin/python /usr/local/bin/workbench-mujoco-smoke

container-host-doctor:
	python3 docker/host_doctor.py

# Expand, validate against hardware/mechanical/design-spec.json, and confirm the
# generated frame artifact is current (Issue #327). The generator both writes and
# verifies, so a stale or hand-edited artifact fails here instead of being read
# as authoritative.
# Validate first, then check the committed artifact without rewriting it.
# `generate_frames.py` on its own regenerates the file, so a hand-edited frames
# artifact was silently corrected before `--check` ever compared it: the target
# could not fail, which is why Issue #579 could not rely on it. `--check` alone
# compares and refuses a stale file; run the generator by hand when it must move.
#
# Expanding the model needs `xacro`, which is a ROS package (ros-jazzy-xacro) and
# not a pinned Python dependency, so a Python-only job cannot import it. Both
# tools exit 2 (INCOMPLETE) in that case. This target reports that as a named skip
# with the reason, the way `branch-protection-check` reports an unobservable
# protection: "we could not run it" is never printed as a pass, and the container
# job, which has ROS, runs the same target as a hard check.
DESCRIPTION_INCOMPLETE = 2
description-check:
	@status=0; \
	$(PYTHON) robot/description/revision_d/tools/validate_description.py || status=$$?; \
	if [ "$$status" -eq $(DESCRIPTION_INCOMPLETE) ]; then \
	  echo "SKIP description-check: xacro is unavailable here (INCOMPLETE, not a pass)"; \
	  exit 0; \
	fi; \
	[ "$$status" -eq 0 ] || exit "$$status"; \
	$(PYTHON) robot/description/revision_d/tools/generate_frames.py --check

task-check:
	$(PYTHON) tools/scripts/check_task_packet.py $(PACKET)

# The declaration is committed; the live protection is not. Both checks exit
# 2 when they cannot observe their input, so a missing token is INCOMPLETE and
# never a pass. Wire them into a release job with GITHUB_REPOSITORY and
# GITHUB_TOKEN set.
branch-protection-check:
	$(PYTHON) tools/scripts/check_branch_protection.py

release-commit-check:
	$(PYTHON) tools/scripts/check_release_commit.py
