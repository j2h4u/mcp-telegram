# mcp-telegram Agent Notes

## Canon

- Trust source, tests, and live runtime.
- Source describes current behavior; the product contract below defines required
  behavior. A contradiction is tracked implementation debt, not permission to
  reinterpret the product as a cloud proxy.

## Product Contract: Durable Local Mirror

`sync.db` is the durable working source of truth for local search, analytics and
MCP, not a disposable acceleration cache. Telegram ingestion, backfill and
delivered updates populate and update canonical local facts. Ordinary reads
project persisted authorized data; they must not execute or wait for Telegram
acquisition. Missing information is reported alongside useful retained data.

Maintain one current software, schema, and MCP contract for this service and its
single consumer. Normalize old data once in a forward migration; do not retain
runtime branches or tests for removed record origins and obsolete formats.
Preserve current enabled/disabled settings. This rule does not remove actual
Telegram message, profile, or draft history.

Keep fact availability, coverage/completeness, observation age, field access,
known sync gaps and acquisition progress separate. A reuse TTL does not remove
knowledge or authorize read-time network access. Failed acquisition does not
erase last-known facts. Actual clears/deletions, domain validity and account
isolation still apply; age alone is neither deletion nor an account change.

Every Telegram-observed peer reference, including one supplied by a folder rule,
is locally addressable before enrichment. Folder enumeration covers all retained
present membership. Omission from a completed listing is not access denial: it
neither erases facts nor suppresses independent history intent. Denial of one
operation does not globally revoke chat access. MCP returns structured listing,
access and acquisition facts.

Apply supplied updates directly to canonical persistence shared by SQL analytics
and MCP, not a response-only overlay. Obtain missing or invalidated evidence
through the existing bounded ingestion owners and classified RPC gate. Do not
add blanket polling, a competing gateway or invented observation timestamps.

Explicit carve-outs for temporary attachments (`fetch_message_media`):
1. `fetch_message_media` is an explicit on-demand acquisition command (not an
   ordinary read) that queues bounded attachment download through the sole RPC
   gate and waits up to `media.wait_seconds` (max 15 s) before returning `pending`.
2. Downloaded attachment bytes live in a temporary TTL-bound disk buffer under
   `state.dir/message-media` with quota eviction (`media.ttl_seconds`,
   `media.max_total_bytes`). Cleanup is lazy (startup reconciliation, publication,
   and maintenance ticks); `download_expires_at` is an upper bound subject to
   quota eviction. Attachment metadata remains permanently in `sync.db`.

This is the required contract, not a claim that all paths already comply. See
[the architecture contract and current exceptions](docs/architecture-proposal.md#durable-facts-and-acquisition-evidence).
Track remaining delivery and completed-slice evidence in WorkGraph `TG-91`.

## Task Tracking

Use WorkGraph (`wgr`), project `TG`, exclusively for task tracking and project
management. Never create GitHub Issues for this repository. GitHub remains the
code, pull-request and CI host, not a task tracker.
Record every bug, request, or actionable finding in WorkGraph when you discover
it, including small fixes. Reuse a matching ticket and add the new evidence.
Capture the observed behavior, its impact, and the next action or verification.
Do not use GSD, `.planning`, or parallel project-management stores for this
repository. Keep permanent checks and supporting code in normal project
directories. Put temporary work in OS temporary directories and remove it when
no longer needed.
Use `wgr list-tickets --project TG --state open` to find current work; do not
infer that the project is absent when automatic Git-context detection is unbound.
On entering or resuming this project, use
`wgr list-tickets --project TG --state waiting_for` to inspect next-review dates
in `resume_condition`. Review due items once per recorded interval using their
stipulated evidence; record the result and next review date in the same ticket.
Dates are not an unattended scheduler; do not resume explicitly deferred work.

Complete the ordinary backlog end to end. Prepare incomplete tasks before
execution; missing preparation is work to do, not permission to skip them.
Respect explicit WorkGraph suspension decisions such as `deferred`. Backlog
membership or wording such as "later" in a title is not a suspension, and agents
must not defer authorized work on their own to avoid completing it.

## Stratified Design

Apply `$stratified-design` to all new code and changed paths in existing code.
Assess the applicable design layers in each task plan and review, at the scope
of the change. Use a clear semantic language and one level of detail in each
operation. Build real abstraction barriers and minimal interfaces from the
problem; do not require a fixed layer count, a wrapper for each helper, or an
unrelated rewrite.

Represent internal DTOs as `@dataclass(frozen=True)` and pass them directly
between layers, not as heterogeneous dict parameters. Decode wire payloads and
rows crossing layers at the adapters that own those representations, and
serialize outbound values at the protocol boundary. Reserve maps for actual
mappings and driver bindings, and keep mutable state with its owner. Internal
DTOs must not expose caller-owned mutable containers.

Distinguish data, pure calculations, and actions. A database or clock callback
does not make a calculation pure: pass observed time values to pure timing
calculations. A higher-level operation may accept a semantic fact such as
`due` when a lower pure boundary owns the timing calculation. Preserve error
handling, conditional read order, stale-data checks, compare-and-swap,
durability, cancellation, and resource ownership when moving behavior.

Test required behavior through stable interfaces and independent expected
results. Use actual storage and protocol boundaries, composition, and end-to-end
paths where they matter; do not test every private helper separately. For
meaningful changed logic, consider one business-rule change and one stored
representation change, and review the affected callers and tests. Apply these
principles incrementally; untouched legacy code needs no unrelated refactor.
For changes to a producer, stored representation, or consumer, test a minimal
current valid producer state before enrichment at the actual consumer. Test
helpers must not fill fields whose absence is under test; see
[profile update replay](tests/test_profile_update_replay.py).

## Architecture

Default Docker runtime is one container with two worker processes:

- **Service** (`mcp-telegram serve`) — under Docker init; coordinates separate sync daemon and
  Streamable HTTP MCP worker processes. If either exits, stops the other; Docker owns restart. The daemon owns the TelegramClient, runs FullSyncWorker and DeltaSyncWorker, handles
  real-time events, and exposes its Unix socket API internally.
- **HTTP-only mode** (`mcp-telegram http`) — serves MCP through the existing daemon Unix socket.
- **Daemon-only mode** (`mcp-telegram sync`) — useful for split-mode debugging, but it is not the
  default Docker command.

State location is explicit in `config.toml`. On this machine, the configured state
is `/var/lib/mcp-telegram/database` on ext4, mounted at the same path inside the container.
The deploy templates retain `/srv/mcp-telegram/database` as their default.
The path change preserves the same durable local facts. The daemon is the only writer;
MCP serving code uses daemon APIs and read-only DB access for lightweight queries.

### Archived integrations

- **dotMD is archived/stopped.** Its source-export daemon API is retained only
  as archived code and its port is deliberately not registered in the active
  daemon dispatch table. It is not a current downstream consumer. See the
  [archive notes](archive/dotmd/README.md).
- Keep the active integration boundary explicit: mcp-telegram owns Telegram
  auth, sync, and local state. Generic Unix-socket and HTTP MCP serving remain
  active; do not remove them for the archived dotMD integration.

## Brownfield Map

### Core
- `daemon.py` — `sync_main()` entry point; owns TelegramClient, heartbeat loop, gap scan scheduling
- `daemon_api.py` — Unix socket server; active MCP and daemon API methods; `_build_list_messages_query()` dynamic SQL builder
- `daemon_client.py` — Unix socket client used by MCP tool runners
- `sync_db.py` — `sync.db` schema + migrations; `open_sync_db()` / `open_sync_db_readonly()`
- `sync_worker.py` — `FullSyncWorker`: batch history fetch, FloodWait handling, checkpoint progress
- `delta_sync.py` — `DeltaSyncWorker`: gap-fill, catch-up, access-loss detection
- `event_handlers.py` — `EventHandlerManager`: real-time NewMessage / Edited / Deleted via Telethon events
- `message_expiry.py` — policy-agnostic expiry of marked messages (the only code that deletes `messages` rows); `message_protection.py` — protected conversations; `non_member_retention.py` — the non-member policy; `conversation_context.py` — background download of unstored conversation context
- `mention_matcher.py` — pure matching of search profiles; `mention_index.py` — check queue and findings; `mention_query.py` — `list_mentions` pages
- `read_state.py` — `apply_read_cursor()`: monotonic inbox/outbox read cursor writes to `synced_dialogs`
- `fts.py` — FTS5 full-text search with Russian snowball stemming
- `telegram.py` — TelegramClient factory and auth flows
- `__init__.py` — CLI entrypoint: `logout`, `sync`, `serve`, `feedback`
- `chat_export_cli.py` — rare `export-chat` command: streamed JSON, progress, atomic publication
- `chat_export_projection.py` — pure Pandas-oriented JSON projector over shared Telegram facts
- `chat_export.py` — finite BACKGROUND export operations through the daemon's RPC client; no archive writes
- `message_composition.py` — shared complete formatting/service facts for sync, ordinary reading and export

### Dialog & Own-Message Substrate
- `dialog_sync.py` — entity and topic reconciliation for the canonical dialog directory
- `activity_sync.py` — global own-message archive worker
- `activity_hot_sweep.py` — Tier A `HotSweep`: hourly incremental per-peer self-search scheduler
- `activity_cold_backfill.py` — Tier B `ColdBackfill`: full-history low-priority per-peer self-search scheduler
- `activity_peer_sweep.py` — shared substrate for per-peer self-search sweeps and working-set enrollment
- `activity_peer_resolve.py` — low-level peer and linked-chat resolution primitives (`GetFullChannelRequest`)
- `flood.py` — shared FloodWait helpers
- `telegram_rpc_consumers.py` — exhaustive immutable RPC consumer registry: admission, acquisition semantics, demand bounds
- `telegram_rpc_recovery.py` — shared typed cause-specific backoff; the gateway ledger owns transitions, durable state and trial admission

### Shared Utilities
- `models.py` — TypedDict schemas, dataclasses (`StoredMessage`, `ReadMessage`)
- `budget.py` — message budget allocation for tool responses
- `resolver.py` — fuzzy name resolution (anyascii + Cyrillic transliteration); single match auto-resolves
- `formatter.py` — `format_messages()` with `[edited HH:mm]`, media, reactions
- `pagination.py` — `NavigationToken`, `HistoryDirection` StrEnum, encode/decode
- `errors.py` — structured error types
- `server.py` — Streamable HTTP MCP server; iterates `TOOL_REGISTRY` for tool listing

### Deploy (`deploy/`)
- `Dockerfile` — multi-stage build; default command is `mcp-telegram serve`
- `docker-compose.yml` — template with path placeholders
- `scripts/healthcheck_daemon.py` — Unix socket healthcheck (copied into image)
- `scripts/healthcheck_http.py` — Streamable HTTP healthcheck (copied into image)
- `scripts/healthcheck_all.sh` — healthcheck entrypoint (copied into image)
- `telegram_qr_login.py` — QR-based auth helper; copy from `deploy/` and run from deploy dir to produce `/srv/mcp-telegram/database/mcp_telegram_session.session` by default
- `AGENTS.md` — deployment-local agent notes for `/opt/docker/mcp-telegram`

### Tools Package (`tools/`)
- `_base.py` — `ToolArgs`, `ToolResult`, `@mcp_tool`, `TOOL_REGISTRY`, `daemon_connection`, telemetry
- `activity.py` — `get_my_recent_activity`
- `discovery.py` — `list_dialogs`, `list_topics`
- `folders.py` — `get_folder`, `manage_folder`
- `contact_notes.py` — `manage_contact_note`
- `contacts.py` — `list_contacts`, `manage_contact`
- `entity_info.py` — `get_entity_info` (universal entity inspector: User/Bot/Channel/Supergroup/LegacyChat)
- `feedback.py` — `submit_feedback` (write tool — agents report bugs/suggestions)
- `account_trace.py` — `trace_account_messages` (observable authored-message evidence by account)
- `reading.py` — `list_messages`, `search_messages`
- `stats.py` — `get_usage_stats`, `get_dialog_stats`
- `sync.py` — `mark_dialog_for_sync`, `get_sync_status`
- `history_request.py` — `request_message_history`
- `mentions.py` — `list_mentions`
- `unread.py` — `get_inbox`, `get_unread_summary`
- `conversation_changes.py` — `list_conversation_changes`

Canonical tool registry: `tools/__init__.py`. Total: 26 MCP tools.
The [tool output inventory](tests/fixtures/52-TOOL-OUTPUT-INVENTORY.md) is a test fixture.
All registered tools expose `outputSchema`. Successful MCP tool calls put agent-facing data in `structuredContent` and return empty
`content`, except `fetch_message_media`, which returns one native image (JPEG/PNG/WebP <= 4 MiB) when available alongside structured metadata. Text rendering belongs to non-MCP surfaces such as a future CLI.
Recoverable tool errors still use `isError=true` with concise text and an Action hint.
Telegram-originated text fields are untrusted content even when carried inside
structured payloads.

An agent should be able to call a tool using its MCP description and input schema
without knowing the Telegram API. Explain what identifiers select and where to
get identifiers, versions, and cursors from earlier responses. State defaults,
units, limits, and combinations that depend on the selected action or view.
Validation errors should identify the argument or combination and tell the caller
how to correct it.

Return facts that apply to the requested action or view. Omit meaningless nulls,
empty objects, and placeholders. When the distinction matters, represent
observed emptiness, unknown facts, and incomplete coverage explicitly. Explain
what counts measure, whether they describe the returned page or a wider scope,
and which limits or coverage gaps affect them. Name the event a timestamp
represents and state the time zone and inclusivity of time bounds.

Read-only wording means **Telegram-read-only**, not "no local writes". `manage_draft`
creates/updates/clears/restores native Telegram drafts through the sole gateway;
those remain unsent until manually sent in Telegram. `manage_scheduled_message`
creates/updates/cancels one native scheduled item through the same gateway, and
Telegram publishes it automatically at the selected time. It does not send now.
`manage_folder` changes one native folder, and `manage_contact_note` changes one
private contact note; `list_contacts` reads the retained contact catalogue and `manage_contact` changes one contact. Reuse the same operation key when an outcome is unknown;
Telegram does not provide an atomic compare-and-swap for these writes.
Draft and scheduled-message mutations require a concrete dialog and version-safe command inputs;
ordinary draft and scheduled-message reads remain local. Every tool call may
write local telemetry. Keep `readOnlyHint=false` for tools that intentionally
mutate explicit local MCP state such as sync enrollment or `feedback.db`.

## Tool Pattern

```python
from ._base import ToolArgs, ToolResult, mcp_tool, structured_result
from mcp.types import ToolAnnotations


class NewTool(ToolArgs):
    """Description shown to the LLM."""

    field: str


@mcp_tool(
    name="new_tool",
    title="New Tool",
    posture="primary",
    annotations=ToolAnnotations(readOnlyHint=True),
)
async def new_tool(args: NewTool) -> ToolResult:
    async with daemon_connection() as conn:
        ...
    return structured_result({"ok": True})
```

- Add to the appropriate domain module (or create a new one).
- Import in `tools/__init__.py` — registration happens at import time; `server.py` discovers via `TOOL_REGISTRY`.
- Use `"primary"` for user-facing tools, `"secondary/helper"` for supporting tools.

## Feedback queue

Agents submit feedback via the `submit_feedback` MCP tool; the daemon
persists rows in `feedback.db` (configured state dir, alongside `sync.db`).
It holds only what actually hindered an agent, so triage it first. The service
never writes its own internal errors there; those belong in the service journal
and `runtime_observations`.
The queue is an intake inbox. Before closing or clearing an entry, transfer its
request or finding and evidence to a new or matching WorkGraph TG ticket.
Operator manages the queue with:

- `mcp-telegram feedback list [--limit N]` — print recent entries (most-recent-first)
- `mcp-telegram feedback status <id> <status> [--reason TEXT]` — move a row through `open`,
  `in_progress`, `done`, or `dismissed`

No MCP read tool exists for feedback by design — agents submit, operator
reviews. Source: `src/mcp_telegram/feedback_db.py`,
`src/mcp_telegram/tools/feedback.py`, `src/mcp_telegram/__init__.py`.

## Testing

Use the Justfile for local tests and CI. Do not invoke `uv run pytest` directly.
See the [README development guide](README.md#development) for the operator-facing
command summary.

```bash
just test tests/test_daemon_api.py -v  # focused development check
just gate-static                      # static gates only
just gate-crap                        # full test suite once, with coverage and CRAP
just gate-full                        # complete local qualification; no deployment
```

`just gate-full` runs `gate-static`, `gate-crap`, the locked dependency audit,
and the isolated HTTP MCP Docker smoke. `gate-crap` runs every test once across
two disjoint file batches to bound memory; both batches use the same Python
3.15.3 environment. Never run another full test suite before or after
`gate-crap` on the same candidate. Coverage feeds per-function CRAP; there is
no aggregate coverage floor. Static checks include Radon CC <= 10 and the
repository-specific import, module, transaction, message, Telegram RPC,
configuration, policy, demand, and runtime boundary checks, plus SHA-pinned
workflow and image references. Ruff also enforces the expanded production
complexity and reviewed security rules across its configured source paths.
`typecheck-pyright` applies strict diagnostics to the execution environments
explicitly listed in `pyproject.toml`. The suppression budget is checked as
part of `gate-static`.

`gate-deps-vuln` exports the locked dependency set and runs `pip-audit`; it is
included in `gate-full`. The dependency export and CRAP JSON are temporary;
`gate-crap` leaves `.coverage` for local inspection. All `report-*` recipes are
manual diagnostics: `just report-fitness` writes design reports under
`reports/`, `just report-clones` emits the extended clone report, and
`just report-coverage` prints existing coverage data. They do not run in CI.
Code PR quality CI runs both clone detectors once via
`just gate-clones --advisory --output <dir>`; existing findings are visible but
do not fail that run, while detector or ledger errors do. Use strict
`just gate-clones` locally to require reviewed dispositions. The bounded
navigation-token mutation profile uses `src/mcp_telegram/pagination.py` and
`tests/test_pagination.py`; it is not repo-wide mutation coverage. Mutation
analysis stays on-demand to avoid recurring CI cost: run strict
`just check-mutation` manually when needed. Do not add it to routine PR or
scheduled CI. Current review scopes are the declarative profile field manifest,
migrations, and duplicate groups that contain executable code. Reviewed
dispositions record exact fingerprints and counts in `.clone-acceptances.json`; the 536 reviewed
profile-manifest pairs and previously accepted pairs remain individually checked.
WorkGraph `TG-358`
("Разобрать накопленные клоны и расширить строгие правила Ruff и basedpyright")
tracks those dispositions and rule expansion. A clone report alone does not
pass the disposition gate.

`gate-runtime-smoke` builds a temporary image and exercises the installed
HTTP-only MCP worker, then removes the image. It does not start the sync daemon
or contact Telegram, so paired daemon/HTTP and Telegram behavior is verified
through deployment checks, not this offline smoke. `just runtime-verify`
rebuilds and checks the configured live service; schema changes use
`just runtime-migrate` after qualification. These deployment commands remain
separate from `gate-full`.

For schema changes, run the complete `tests/test_sync_db.py` module and affected
migration fixture modules against the current schema before final CI. Historical
migration-step tests must upgrade to the current schema before invoking current
runtime consumers.

During development, run affected slices. For new complex logic subject to CRAP,
run the targeted slice with coverage in that same pass and inspect the changed
functions' coverage and CRAP using the existing `devtools.crap_threshold` metric
before CI; keep targeted coverage data in temporary files. Do not first run the
same slice without coverage. CI uses the same two file partitions as
`gate-crap`, with both shards pinned to Python 3.15.3, then combines coverage.
Run `gate-full` locally when it is needed to qualify a deployment before CI
finishes; otherwise,
reuse the full CI result. A failed test or metric is
fixed before a new candidate is checked; never rerun an unchanged failure blindly.

Before opening a release candidate, inventory ordinary ready work and tasks
needing preparation in WorkGraph. Group compatible authorized changes in one
candidate and PR, with parallel workers owning disjoint changes. Respect deferred
and externally waiting work; do not delay an urgent fix for an unbounded batch.
Use targeted checks, including coverage for changed complex logic, during the
work; search related contract fixtures before freezing. Run one full PR CI on
the integrated candidate rather than a full run or separate PR for each ticket.

Before final CI, freeze the candidate scope and integrate completed handoffs.
For public tool registry, schema, or content changes, check the full affected contract
and routing modules before CI: `tests/test_server.py`, `tests/test_strict_tool_arguments.py`,
`tests/test_none_wire_contract.py`, `tests/test_tool_routing.py`, and
`tests/test_mcp_test_client.py`. Check whole affected fixture and routing modules,
not only registry-count cases; reuse passing results when the contract is unchanged.
Check changed contracts, callers and fixtures, including actual integration paths
and producer formats at ownership or persistence boundaries. Run affected static,
type and complexity checks; collect independent findings and fix them together.
Run `just gate-static` once locally before full CI for a frozen cross-module candidate
or one that removes interfaces or changes transaction ownership. Keep small
development loops targeted; full pytest and coverage remain in PR CI.

On CI failure, diagnose the reported check and run it and relevant neighboring
tests after the fix, before submitting the next candidate. Track new nonblocking
work in WorkGraph instead of expanding a frozen release; keep release blockers
in scope.

After a runtime change, follow runtime verification with a product scenario that
exercises the changed behavior. Test long timing boundaries with bounded controlled
clocks; require a production soak only when the behavior needs observation over
time. Report delivered behavior separately from remaining verification or work.

Deploy the exact tested tree from any clean branch on our host. A green local
`just gate-full` qualifies it while PR CI runs independently; alternatively,
reuse green PR CI for that exact tree. For code-only deployment, use
`just runtime-verify` after qualification. For schema changes, use the
documented `just runtime-migrate` path after qualification.

Protected PR CI is required for merging into `main`. Reuse the checked PR result
when the merged tree matches; obtain fresh checks if it differs. Do not dispatch
another full run or redeploy when the checked, installed and merged trees match.

## Observability

For retrospective windows, query `runtime_observations` first, then correlate anomalies in
`journalctl -t mcp-telegram`. Use `docker logs` only for the current container after deploy;
`conversation_history_events` is user history, not operational telemetry.

## Проверка MCP tools

**Штатные MCP smoke/E2E-проверки запускай через Justfile из корня репозитория.**
Не дублируй команды готовых рецептов прямыми вызовами клиента или Docker Compose.

```bash
# Проверка уже работающего сервиса через HTTP
just runtime-smoke

# Полный цикл: сборка, перезапуск, ожидание Healthy и MCP smoke
just runtime-verify
```

Для точечных диагностических запросов, которых нет в готовом рецепте, используй
локальный `devtools/mcp_client/cli.py`; для нескольких запросов в одной MCP-сессии
используй его режим script. Harness или агрегатор используй, когда проверяешь
именно этот внешний маршрут клиента. Не используй `docker exec python3` или
самодельные MCP-клиенты.

```bash
# Список доступных tools
uv run python -m devtools.mcp_client.cli list-tools

# Разовый вызов tool'а
uv run python -m devtools.mcp_client.cli call-tool \
  --name get_sync_status \
  --arguments '{"dialog_id": 228055330}'
```

Smoke и точечные запросы требуют живого daemon (контейнер должен быть Healthy).

## Runtime On This Machine

- Source repo: `/home/j2h4u/repos/j2h4u/mcp-telegram`
- Deploy project: `/opt/docker/mcp-telegram`
- Compose build uses the repo path as Docker build context
- Rebuild after code changes:
  ```bash
  just runtime-verify
  ```
- For schema or incompatible persisted-format changes, follow the enforced
  `just runtime-migrate` procedure in [deployment notes](deploy/AGENTS.md#sqlite-backup-restore-and-retention).

## Ownership

Assign actionable work to an agent with `followup_task`, which activates an idle agent; use `send_message` for informational coordination. Check the agent’s live status before waiting for work it has promised.

The agent owns the full development cycle end to end: writing code, running tests, rebuilding the container, verifying live behavior, and reporting results. Nothing is handed off to the operator for execution. If something requires a command to be run, the agent runs it.

## Runtime Discipline

This shared build host can queue disk I/O for 5–10 minutes before an operation
completes; ten minutes is not a guaranteed upper bound. Account for this normal
operating constraint when assessing startup, shutdown and readiness. Preserve
transaction/request ownership and Telegram safety during long I/O waits.

- After any runtime-affecting change: rebuild the container and verify live behavior — do not hand off to the operator.
- Do not mark work done until the restarted runtime exposes the expected behavior.
- Green tests do not prove the live container is current — stale containers serve stale schemas.

## Lessons Learned

- Forum-topic support is test-covered, but live Telegram semantics require manual validation.
- The archived dotMD source-export API is not a live integration; do not
  re-register its daemon methods without an explicit replacement design.
- Avoid logging Telegram message content or other sensitive data.
- Treat session files and `.env` credentials as secrets.
- Shared `write_transaction` diagnostics use `sqlite_write_slow` and
  `sqlite_write_failure` with safe caller/thread/timing fields plus SQLite
  error classification and exception type only; fast ordinary `SQLITE_BUSY`
  entry failures remain DEBUG.
