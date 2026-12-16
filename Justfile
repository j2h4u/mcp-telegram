set shell := ["bash", "-eu", "-o", "pipefail", "-c"]
export UV_LINK_MODE := "hardlink"

compose_file := "/opt/docker/mcp-telegram/docker-compose.yml"
container := "mcp-telegram"

default:
    @just --list

# Run all local source checks.
gate-static: fmt-check lint radon-threshold lock-check typecheck typecheck-pyright import-contracts module-boundaries semantic-boundaries transaction-boundaries message-boundaries telegram-rpc-boundaries config-imports policy-placement demand-cutover runtime-seams actionlint supply-chain-pins deptry compile deadcode package-smoke gate-suppression-budget

# Existing operator command.
check: gate-static

# Verify uv.lock is synchronized with pyproject.toml.
lock-check:
    uv lock --check

# Run ruff over source, tests, and deploy helpers.
lint:
    uv run ruff check --preview src tests deploy devtools scripts

# Enforce the repository-wide Radon CC limit of 10.
radon-threshold:
    uv run python -m devtools.radon_threshold --src src/mcp_telegram

# Check formatting without writing.
fmt-check:
    uv run ruff format --check src tests deploy devtools scripts

# Run mypy over the package and deploy helpers.
typecheck:
    uv run mypy src/mcp_telegram deploy

# Run basedpyright over the package and deploy helpers.
typecheck-pyright:
    uv run basedpyright src/mcp_telegram deploy scripts tests --warnings

# Enforce named architecture contracts that should remain stable across refactors.
import-contracts:
    uv run lint-imports

# Enforce the explicit current-state module graph and named cleanup frontier.
module-boundaries:
    uv run tach check --dependencies --interfaces --exact

# Keep Telethon and sqlite imports restricted to their explicit current owners.
semantic-boundaries:
    uv run python scripts/check_external_import_boundaries.py

# Keep message-table reads and agent-facing Telegram content at reviewed owners.
message-boundaries:
    uv run python scripts/check_message_boundaries.py

# Keep Telethon flood taxonomy owned by TelegramRpcGate.
telegram-rpc-boundaries:
    uv run python scripts/check_telegram_rpc_boundaries.py

# Keep direct runtime-config reads at the daemon, CLI, and transport entrypoints.
config-imports:
    uv run python scripts/check_config_imports.py

# Emit a local dependency map for architecture cleanup work.
module-map:
    uv run tach map -o tach-module-map.json

# Check that operator-controlled policy remains in typed config and is injected.
policy-placement:
    uv run python scripts/check_policy_placement.py

# Enforce removal of PR1 shadow bridges and all legacy durable launchers.
demand-cutover:
    uv run python scripts/check_demand_cutover.py

# Check the public correlation/bootstrap seams and their stdlib import closure.
runtime-seams:
    uv run python scripts/check_runtime_seams.py

# Check GitHub Actions workflow syntax and expressions.
actionlint:
    uv run actionlint

# Guard obvious supply-chain drift in workflows and container image references.
supply-chain-pins:
    uv run python scripts/check_supply_chain_pins.py

# Check declared dependencies against imports.
deptry:
    uv run deptry src/mcp_telegram deploy tests devtools scripts --known-first-party mcp_telegram --known-first-party devtools --known-first-party tests --known-first-party helpers --known-first-party account_trace_fixtures --per-rule-ignores DEP004=radon

# Compile Python sources for syntax errors.
compile:
    uv run python -m compileall -q src tests deploy devtools scripts

# Build and install the wheel in an isolated environment, then smoke safe CLI help paths.
package-smoke:
    uv run python scripts/check_packaging_smoke.py

# Run an explicit pytest slice. For the full suite use `just crap-threshold`.
test +args:
    uv run pytest {{args}}

# Run a bounded parallel pytest slice. Avoid `-n auto` on this host: execnet can
# hit thread limits during worker teardown.
test-parallel +args:
    uv run pytest -n 2 {{args}}

# Dead-code sieve (advisory — vulture has false positives, read with judgment).
deadcode:
    uv run vulture

# Build cumulative coverage in two bounded processes.  The full instrumented
# suite can exhaust memory on GitHub runners even though the uninstrumented
# suite and both halves pass independently.
[private]
coverage-shard shard *args:
    test_files=(tests/test_*.py); \
    split=$(((${#test_files[@]} + 1) / 2)); \
    case "{{shard}}" in \
      0) selected=("${test_files[@]:0:split}") ;; \
      1) selected=("${test_files[@]:split}") ;; \
      *) echo "Invalid coverage shard: {{shard}}" >&2; exit 1 ;; \
    esac; \
    just test "${selected[@]}" --cov=src/mcp_telegram --cov-report= {{args}}

[private]
coverage-data:
    just coverage-shard 0
    just coverage-shard 1 --cov-append

# Enforce the repository-wide CRAP limit of 30 using per-function coverage.
gate-crap:
    coverage_file="$(mktemp /tmp/mcp-telegram-crap-coverage.XXXXXX.json)"; \
    trap 'rm -f "$coverage_file"' EXIT; \
    just coverage-data; \
    uv run coverage json -o "$coverage_file"; \
    uv run python -m devtools.crap_threshold --coverage "$coverage_file" --src src/mcp_telegram

# Existing operator command.
crap-threshold: gate-crap

# Prepare the image without replacing the running container.
runtime-prepare:
    docker compose -f {{compose_file}} build {{container}}

# Start the prepared image without building or pulling.
runtime-start:
    docker compose -f {{compose_file}} up -d --no-build --pull never --timeout -1 {{container}}

runtime-build: runtime-prepare runtime-start

# Offline schema migration: output must not exist; retain printed rollout artifacts.
runtime-migrate state output schema release config:
    #!/usr/bin/env bash
    set -uo pipefail
    old=$(docker inspect --format '{{{{.Id}}' {{container}}) || exit 1
    old_image=$(docker inspect --format '{{{{.Image}}' "$old") || exit 1
    base_image=$(docker compose -f {{compose_file}} config --images {{container}}) || exit 1
    [[ -n "$base_image" && "$base_image" != *$'\n'* ]] || exit 1
    override=$(mktemp "${TMPDIR:-/tmp}/mcp-telegram-migration.XXXXXXXX") || exit 1
    tag="mcp-telegram-migration:$(basename "$override" | tr '[:upper:]' '[:lower:]')"
    old_tag="${tag}-old"
    printf 'services:\n  {{container}}:\n    image: %s\n' "$tag" > "$override" || exit 1
    printf 'Rollout override: %s\nOld image pin: %s\nBackup: %s\n' "$override" "$old_tag" {{quote(output)}}
    docker tag "$old_image" "$old_tag" || exit 1
    docker compose -f {{compose_file}} -f "$override" build {{container}} || exit 1
    candidate=$(docker image inspect --format '{{{{.Id}}' "$tag") || exit 1
    printf 'Prepared candidate image: %s\n' "$candidate"
    SECONDS=0
    docker stop --time -1 "$old" || exit 1
    printf 'Writer stopped after %s seconds\n' "$SECONDS"
    if ! uv run python -m devtools.migration_backup {{quote(state)}} {{quote(output)}} {{quote(schema)}} {{quote(release)}} "$old_image" {{quote(config)}}; then
        docker start "$old" || printf 'Failed to resume old container: %s\n' "$old" >&2
        exit 1
    fi
    printf 'Backup and validation completed %s seconds after stop began\n' "$SECONDS"
    if ! docker tag "$candidate" "$base_image"; then
        docker start "$old" || printf 'Failed to resume old container: %s\n' "$old" >&2
        exit 1
    fi
    docker compose -f {{compose_file}} -f "$override" up -d --no-build --pull never --timeout -1 {{container}} || exit 1
    running=$(docker inspect --format '{{{{.Image}}' {{container}}) || exit 1
    [[ "$running" == "$candidate" ]] || { printf 'Candidate image mismatch\n' >&2; exit 1; }
    just runtime-wait || exit 1
    just runtime-smoke || exit 1

# Wait until the live Docker container reports healthy.
runtime-wait:
    uv run python devtools/runtime_wait.py {{container}}

# Run the redacted MCP integration smoke over the production HTTP transport.
runtime-smoke-http:
    uv run python -m devtools.mcp_client.cli script --redact --file devtools/mcp_client/smoke-integration.json --url http://127.0.0.1:3100/mcp

# Run MCP smoke tests against the live container.
runtime-smoke: runtime-smoke-http

# Rebuild the live container and run the redacted MCP smoke.
runtime-verify: runtime-build runtime-wait runtime-smoke

# Auto-fix ruff findings and formatting.
fix:
    uv run ruff check --preview --fix src tests deploy devtools scripts
    uv run ruff format src tests deploy devtools scripts

# Remove local Python/test/tool artifacts without touching runtime data.
clean:
    find . \
      \( -path "./.venv" -o -path "./.planning" -o -path "./graphify-out" -o -path "./deploy/database" -o -path "./deploy/backups" \) -prune \
      -o \
      \( -type d \( -name "__pycache__" -o -name ".pytest_cache" -o -name ".ruff_cache" -o -name ".mypy_cache" \) \
         -o -name ".coverage" -o -name "htmlcov" \) \
      -exec rm -rf {} +
    rm -rf .coverage htmlcov build dist

# Run local checks, CRAP threshold, rebuild the runtime, and smoke-test live MCP behavior.
verify: check crap-threshold runtime-verify

# Show live Docker container state.
runtime-status:
    docker compose -f {{compose_file}} ps {{container}}

# Enforce ownership of synchronous runtime SQLite write units.
transaction-boundaries:
    uv run python scripts/check_transaction_boundaries.py

# Keep local suppressions explicit and budgeted.
gate-suppression-budget:
    uv run python scripts/check_suppression_budget.py

# Audit the complete locked dependency set.
gate-deps-vuln:
    #!/usr/bin/env bash
    set -euo pipefail
    tmp="$(mktemp)"
    trap 'rm -f "$tmp"' EXIT
    uv export --locked --all-groups --no-emit-project --no-emit-workspace --no-emit-local --no-header --no-annotate --no-editable > "$tmp"
    uv run pip-audit -r "$tmp" --strict --no-deps --disable-pip

# Isolated Docker smoke. An optional build context lets CI fetch the pinned base from a mirror.
gate-runtime-smoke base_context="":
    #!/usr/bin/env bash
    set -euo pipefail
    docker compose --env-file /dev/null -f deploy/docker-compose.yml config --quiet --no-interpolate
    image="mcp-telegram:qa-smoke-$$-$RANDOM"
    trap 'docker image rm "$image" >/dev/null || true' EXIT
    base_context={{quote(base_context)}}
    build_options=()
    if [[ -n "$base_context" ]]; then
        build_options=(--build-context "$base_context")
    fi
    docker build "${build_options[@]}" -f deploy/Dockerfile -t "$image" .
    python3 scripts/check_docker_smoke.py "$image"

# Complete local qualification without deployment.
gate-full: gate-static gate-crap gate-deps-vuln gate-runtime-smoke

# Optional design and maintainability reports.
report-fitness:
    mkdir -p reports
    rm -f -- reports/fitness-pyscn.tmp.json reports/fitness-smellcheck.tmp.json
    uv run --locked pyscn analyze --select complexity,deadcode,cbo,lcom,deps,communities --min-complexity 0 --min-severity info --min-cbo 0 --json --output - src > reports/fitness-pyscn.tmp.json
    uv run --locked --group fitness smellcheck src --ignore SC602,SC701 --min-severity info --no-cache --fail-on error --format json > reports/fitness-smellcheck.tmp.json
    @printf 'Fitness reports: %s\n' reports/fitness-pyscn.tmp.json reports/fitness-smellcheck.tmp.json

# Require reviewed dispositions for production clone findings.
[positional-arguments]
gate-clones *args:
    uv run --locked python -m scripts.check_clones "$@"

# Report the existing coverage data without rerunning tests.
report-coverage:
    uv run coverage report -m

# Extended clone report.
report-clones *args:
    uv run --locked python -m scripts.clone_audit {{args}}

# Bounded pagination/navigation-token mutation checks at idle CPU priority.
check-mutation children="2":
    #!/usr/bin/env bash
    set -euo pipefail
    nice -n 19 uv run mutmut run --max-children {{children}}
    uv run mutmut export-cicd-stats
    uv run python -m scripts.check_mutation_gate mutants/mutmut-cicd-stats.json
