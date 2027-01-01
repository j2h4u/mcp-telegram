# mcp-telegram

**A local Telegram mirror and MCP server for personal AI agents.**

`mcp-telegram` keeps a local, searchable copy of your Telegram dialogs and
exposes it through the [Model Context Protocol](https://modelcontextprotocol.io).
It is built for agents that need to triage unread chats, browse folders and
topics, read recent context, search message history, audit your own activity,
and understand how fresh or complete the local mirror is.

The local database is the durable working source of truth for local search,
analytics and MCP, not a disposable cache in front of Telegram. Ingestion,
backfill and incoming updates maintain its facts. Ordinary reads should return
the retained authorized information without contacting or waiting for Telegram.
Observation age and incomplete coverage describe what is known; they do not
make previously collected information disappear. Confirmed changes, deletions
and account/privacy boundaries retain their normal meaning.

A successful retained-message read can satisfy a bounded local task while
global protection limits new incoming acquisition. That status alone says
nothing about whether the selected local result is complete; use its source,
coverage, time horizon, and selection warnings.

Profile reads use local observations. Background profile collection covers all
local personal user/bot dialogs, including archived and history-disabled dialogs,
plus peers known from retained private-message history, excluding the account
itself. Profile admission never changes message-history enrollment. Supported
fields supplied by updates persist locally; unfinished sections remain explicitly
partial.

History, bounded context and topic reads also project retained local facts,
including partially synchronized or disabled dialogs. Missing data does not
start acquisition. Enabled synchronization owns history and topic collection;
`mark_dialog_for_sync` enables ongoing ingestion; `request_message_history` acquires a bounded fragment without enrollment. Startup readiness and
never-collected non-DM profiles remain separate limitations. See
[the architecture contract and current exceptions](docs/architecture-proposal.md#durable-facts-and-acquisition-evidence).

> [!IMPORTANT]
> Review the [Telegram API Terms of Service](https://core.telegram.org/api/terms)
> before use. Misuse may result in account suspension.

## What It Does

- Mirrors Telegram dialogs into a local SQLite database (`sync.db`).
- Serves MCP tools over Streamable HTTP.
- Returns successful tool responses as structured `structuredContent`; text
  `content` is reserved for recoverable tool errors.
- Reads dialogs, Telegram folders, forum and bot-DM topics, messages, unread
  state, reactions, edits, replies, and sync coverage.
- Projects Telegram media into compact attachment descriptions and stores
  Telegram-provided voice and video-message transcriptions as searchable text.
- Keeps a compact journal of important access changes such as losing or
  regaining access to a chat.
- Tracks your own recent messages across group/forum chats by default, including
  reactions and `reply_count` for follow-up audits.
- Lets agents submit tool feedback into a local operator queue.
- Does not provide an immediate-send tool. `manage_scheduled_message` can create, edit, or cancel a native scheduled item that Telegram will publish automatically at its scheduled time.

`get_draft` reads locally retained drafts and their recent undo history; `manage_draft` creates, edits, clears and restores native cloud drafts. Drafts remain unsent until you send them manually in Telegram. Current drafts do not expire; undo history retains up to ten previous states for seven days. `manage_scheduled_message` edits or cancels one retained native scheduled item, while Telegram automatically publishes accepted scheduled items at their selected time. `manage_folder` changes a native folder, `manage_contact` changes one contact, and `manage_contact_note` changes a private contact note. Other tools are **Telegram-read-only**. Every tool call may write local telemetry.
`readOnlyHint=true` means no explicit domain/local-state mutation beyond that;
`readOnlyHint=false` marks tools that intentionally write local MCP state such as
sync scope or `feedback.db`.

## Runtime Model

The container runs a long-lived sync daemon that owns the Telegram MTProto
session and writes local state. MCP clients connect to that daemon rather than
opening their own Telegram sessions.

```text
Telegram API
    |
    v
mcp-telegram daemon / serve
    |-- sync.db, feedback.db, Telegram session
    |-- Unix socket API
    |-- Streamable HTTP MCP endpoint on /mcp
    `-- MCP clients over Streamable HTTP
```

The default Docker image starts `mcp-telegram serve`, which runs the sync daemon
and the HTTP MCP endpoint as separate worker processes in one container.
Compose enables `init: true`; `serve` stops both workers if either exits, leaving
restart to Docker. `mcp-telegram http` runs only the HTTP endpoint, while
`mcp-telegram sync` owns Telegram and local writes.

### Telegram RPC protection rollout

The in-progress TG-126 transport contract routes every application write and
replay through the daemon's existing priority gateway with the original request
budget/deadline. Its final synchronous write claim must recheck cancellation,
known account floors, authentication scope, protection generation and pacing.
The Telethon 1.46 adapter is repository-owned and version-guarded; the
project does not patch a virtualenv or add a second queue.

The deployed `config.toml` must contain the fixed integer marker:

```toml
[telegram_rpc]
transport_contract_version = 1
```

This is a compatibility marker, not a tuning setting. The application rejects
missing, non-integer or unknown marker values before connecting to Telegram;
older binaries that reject this key cannot be used for rollback. Before the
first incompatible-format rollout, stop the writer and make a matching backup
of `sync.db`, the Telegram session and configuration. Follow the
[deployment backup and rollback procedure](deploy/AGENTS.md#sqlite-backup-restore-and-retention).
Keep the marker on rollback to a compatible binary. Do not restore an older
database after new facts have been written; use a forward fix or a protected
current compatible binary first.

Automatic recovery is enabled by `[flood_wait] auto_resume_enabled = true` (the
default). Confirmed FloodWait recovery has six attempts, with waits of 1, 2, 4,
8, 16 and 24 hours. Transport and retryable server failures use a separate
30-second to 30-minute backoff; eligible nonmutating reads with an unexplained
unknown outcome use a five-minute to one-hour backoff. Known Telegram waits and
already incurred policy waits always apply. An interrupted trial remains spent.
One uninterrupted hour with successful application acquisition and committed
canonical progress resets an eligible successful episode. Disabling automatic
recovery preserves restrictions and history.

Untrusted storage, account or key mismatch, unresolved authentication,
unknown mutations or unclassified methods remain hard holds. Exhausted
FloodWait recovery requires explicit recovery; automatic recovery never issues
manual acknowledgement. The existing manual recovery path is:

```bash
mcp-telegram recover-account --acknowledge-unknown-outcome
```

The command reads the active generation and requests a one-use conditional
authorization. “Authorized; restart scheduled” does not mean Telegram access
has recovered. Known cooldown floors remain; uncertain prior outcomes remain
recorded and require the explicit acknowledgement. After restart, only the
operator-authorized bounded bootstrap and identity trial may run. A confirmed
trial clears that operator authorization, not an unseen server floor; failure,
FloodWait or uncertainty returns the account to hold. A new explicit operator
authorization may retry a failed trial. Manual acknowledgement is never issued
by automatic recovery. There is no MCP recovery tool.

Container health reports readiness, not process death, and a health failure
does not restart the service. Deployment verification waits up to 15 minutes;
if readiness is not observed in that interval, the runtime is left running and
`just runtime-wait` can continue observation. A caller timeout does not release
an accepted write or receipt from its owner; forced termination can leave an
outcome unknown; eligibility for automatic recovery depends on the classified
method and verified account ownership.

Protocol ACK, Ping and StateInfo controls use the same bounded central admission
path during an application-write hold. They remain protocol-only: no application
payload smuggling and no per-ACK filesystem sync. Local write of a protocol
control is not confirmation that Telegram applied the corresponding application
request. This rollout does not yet promise incoming-update continuity under a
hard account latch; receive-only lifecycle work is deferred to later slices.

The deployed compose template publishes HTTP only on host loopback:

```text
http://127.0.0.1:3100/mcp
```

Do not expose the HTTP endpoint or Telegram session volume to an untrusted
network.

### Background fact queue

The daemon also owns one durable, bounded background queue for facts that may
arrive later or require a Telegram refresh. It currently enriches voice and
round-video transcriptions and incomplete media metadata. Fresh, explicitly
needed work is processed before historical backfill; requests are batched,
rate-limited, and share the Telegram circuit breaker. MCP reads never execute
this work themselves: they return the facts already persisted by the daemon.

## MCP Tools

There are 26 MCP tools. Successful calls are machine-oriented: agents should
read `structuredContent` for IDs, counts, navigation tokens, coverage, warnings,
and Telegram-originated content. `fetch_message_media` additionally returns one native image (JPEG/PNG/WebP <= 4 MiB) when available.

| Tool | Purpose |
| --- | --- |
| `fetch_message_media` | Explicitly acquire or retrieve any supported Telegram attachment (photo, PDF, document, video, audio, voice, sticker) up to 50 MiB with a temporary HTTPS download link. |
| `list_dialogs` | List dialogs or summarize the custom-folder structure, with unread, activity, sync, draft, and retained metadata. |
| `get_folder` | Read a retained native folder definition, version, and coverage without contacting Telegram. |
| `manage_folder` | Create, update or delete one ordinary folder, including explicit membership and exclusion changes. |
| `list_topics` | List threads for a topic-capable dialog, including forum topics and bot-DM topics. |
| `list_messages` | Read one dialog in chronological order within each page. By default it combines local sent, scheduled, and draft rows; set `message_state="sent"` for published history only. Supports pagination, topic/sender/unread filters, UTC time bounds, reply refs, reactions, read-state markers, and archive coverage. |
| `search_messages` | Full-text search across synced dialogs or within one dialog, with optional UTC time bounds; results include anchors for `list_messages`. |
| `get_inbox` | Fetch unread messages from personal chats and small groups with budgeted per-dialog output. |
| `get_unread_summary` | Show a compact unread overview from persisted dialog facts, without message bodies. |
| `get_entity_info` | Inspect a Telegram user, bot, channel, supergroup, or legacy chat. |
| `manage_contact_note` | Create, update or clear one private contact note using its observed version. |
| `list_contacts` | List locally retained contacts, including users without dialogs. |
| `manage_contact` | Create, rename or delete one contact using its observed version. |
| `get_my_recent_activity` | Show messages you sent recently; defaults to group/forum chats and includes dialog kind, reactions, and reply counts. |
| `trace_account_messages` | Find observable messages authored by one account with explicit coverage and gap reporting. |
| `request_message_history` | Acquire a bounded history fragment without enabling persistent sync. For an anchor, `neighbors_per_side` counts messages on each side, excluding the anchor. |
| `mark_dialog_for_sync` | Enable or disable persistent sync for a dialog. |
| `get_sync_status` | Inspect sync progress, coverage, access state, and local message counts. |
| `get_draft` | Read the locally retained native draft, current version and temporary undo history. |
| `manage_draft` | Explicitly create, update, clear or restore a native cloud draft; it remains unsent until manually sent in Telegram. |
| `manage_scheduled_message` | Create, update or cancel one native scheduled item in a selected dialog; Telegram publishes it automatically at its scheduled time. |
| `list_conversation_changes` | List incoming human-DM edits and deletions plus durable access loss and restoration. |
| `list_mentions` | Search the configured mention profiles, the account owner's among them, in messages of others in groups and channels, and forwards from listed sources, the account's own among them. |
| `get_usage_stats` | Summarize local MCP tool telemetry for the last 30 days. |
| `get_dialog_stats` | Show dialog-level reaction, mention, hashtag, and forward statistics. |
| `submit_feedback` | Write agent feedback into the local operator queue. |

Folder and contact-note writes use an operation key and an observed version.
After an unknown outcome, inspect the same operation key rather than issuing a
new write. Telegram does not provide an atomic compare-and-swap against edits
from another client.

`get_entity_info` projects retained supported User/UserFull nested facts, exact
notes, metadata and observed profile changes. Its `section`, `cursor` and `limit`
arguments page local `avatar_history`, `common_chats`, `saved_music`, `saved_gifts`,
`current_stories`, `pinned_stories` or `history` rows (`limit` defaults to 50,
maximum 100), without contacting or waiting for Telegram or changing history
enrollment. Facts, coverage, observation age and acquisition progress remain
separate, so pending or unavailable sections do not erase known values. Past
unobserved names and change times remain unknown; `Photo.date` is upload/creation
time, not when a photo became an avatar.

## Common Agent Workflows

For drafts, select the dialog by name, @username or `exact_dialog_id`, then read `get_draft`.
Use `dialog="self"` for your own Saved Messages, just as with message reading.
The exact names `self`, `me`, `Избранное` and `Saved Messages` are reserved for this
(case-insensitive); use an exact ID or @username for another dialog with such a name.
Use `manage_draft(action="create", operation_key="<unique-key>", dialog="self", text="...")`
to create one. Updates, clears and restores require the `expected_version` from
the current read. Forums require an explicit `topic_id`, including `1` for General.
You can edit and send the result manually in Telegram; the service will not recreate
a draft after it is cleared. Operation receipts are retained for seven days;
reuse the same key to inspect an interrupted operation instead of blindly writing again.
Replacing formatted text requires explicit `drop_formatting=true`; replies and
other supported composition fields are retained. Unsupported compositions return
a reason rather than silently losing fields.

Search, then read context:

```text
search_messages(query="contract")
list_messages(exact_dialog_id=<hit.dialog_id>, anchor_message_id=<hit.msg_id>, message_state="sent")
```

Search includes normalized message text and available Telegram transcriptions
for voice messages and round video messages.

Both reading tools accept optional absolute `since_utc` (inclusive) and
`until_utc` (exclusive) boundaries. Values must be RFC3339 timestamps with an
explicit offset, such as `Z`, `+05:00`, or `-03:00`, and are converted to UTC
for comparison. Up to six fractional-second digits are supported. For example:

```text
search_messages(
    query="contract",
    since_utc="2026-01-01T00:00:00Z",
    until_utc="2026-02-01T00:00:00Z",
)
```

Continuation tokens are bound to the time range that created them; reuse the
same boundaries when requesting the next page. The selected lifecycle state's
timestamp is filtered (`sent_at` for published messages and `scheduled_at` for
scheduled messages), using the half-open interval `[since_utc, until_utc)`.

Read the latest page of a chat:

```text
list_messages(exact_dialog_id=<dialog_id>, navigation="latest", limit=50)
```

Every message page is presented oldest-to-newest, even when the page is selected
from the latest tail of the chat. Continue with the returned `next_navigation`
token until it is absent.

Audit recent group/forum activity:

```text
get_my_recent_activity(since_hours=168, limit=500)
```

The default excludes DMs: `dialog_kinds=["group", "forum"]`. Use
`dialog_kinds=["user", "bot"]` for private or bot dialogs, or `["all"]` to
disable the filter.

Triage unread conversations. `get_inbox` defaults to the last 24 hours;
`last_hours=0` removes the time filter, `last_hours=1..720` selects that many
hours, and `since_utc` sets an inclusive UTC lower bound. Human personal chats
rank first regardless of mentions, followed by mentioned groups and then bots.

```text
get_inbox(limit=100)
get_inbox(last_hours=0, limit=100)  # all history
get_unread_summary(limit=50)
list_messages(exact_dialog_id=<dialog_id>, unread=true)
```

Browse a Telegram folder:

```text
list_dialogs(view="folders")
list_dialogs(folder_id=<folder_id>)
```

Inspect threads without caring whether Telegram implements them as forum or
bot-DM topics:

```text
list_topics(exact_dialog_id=<dialog_id>)
list_messages(exact_dialog_id=<dialog_id>, exact_topic_id=<topic_id>, message_state="sent")
```

Topic catalogs report observation coverage separately from their retained rows.
An unobserved catalog is not a known-empty catalog; a completed enumeration
describes its observation interval, not a freshly verified Telegram snapshot.
Missing optional icon decoration never delays a read. Enabled synchronization
collects catalogs through the existing background demand executor, with durable
page progress and event-aware ordering; disabling it retains collected topics.

History selection is `present`, historically `known_empty`, or `unknown`.
Only completed history evidence can establish empty selection, qualified by
its observation horizon and supported attribution. Local pagination exhaustion
does not establish complete Telegram history. Bounded context requires a
retained readable anchor and returns its available local neighbors; it does
not import missing cloud context. Use explicit sync enrollment to acquire more
history. Context accepts UTC bounds, not sender, topic or unread filters.

For a topic-filtered local result, `coverage.selection_state` is `present` or
`unknown`. Empty remains `unknown`: topic roots and General-topic members may
legally have no persisted marker, so local history cannot establish absence.
Topic attribution receipts are published by the normal full-history owner.
Legal root or General-topic `NULL` outcomes remain valid and are reported as
`topic_attribution.no_topic_count`; they do not change an empty topic selection
from `unknown` to absence.

Review recent important access changes:

```text
list_conversation_changes(since_utc="2026-09-01T00:00:00Z")
```

Bring a dialog under full local sync:

```text
list_dialogs(filter="project name")
mark_dialog_for_sync(dialog_id=<dialog_id>, enable=true)
get_sync_status(dialog_id=<dialog_id>)
```

History acquisition and its recorded boundary are separate from the locally
observed account and channel delivery state. An unknown delivery state does not
indicate a fault, and an observation without a gap is not a guarantee that all
messages have arrived. These reads do not contact Telegram.

MCP clients that support prompts can request `telegram_workflows` for the
current workflow guide and important interpretation rules.

## Requirements

- Telegram API ID and hash from [my.telegram.org](https://my.telegram.org/auth).
- Docker Compose for the deployed runtime.
- Python 3.15.3 (pinned by `.python-version`) and
  [uv](https://docs.astral.sh/uv/) for local development.
- `just` for the checked-in developer workflow.
- An MCP client that supports Streamable HTTP.

## Setup

1. Clone the repository.

   ```bash
   git clone git@github.com:j2h4u/mcp-telegram.git
   cd mcp-telegram
   ```

2. Create a deploy directory and copy the compose template plus [deployment-local
   notes](deploy/AGENTS.md) and configuration files.

   ```bash
   mkdir -p /opt/docker/mcp-telegram
   install -d -m 700 -o 10001 -g 10001 /srv/mcp-telegram/database
   cp deploy/docker-compose.yml deploy/config.toml deploy/AGENTS.md /opt/docker/mcp-telegram/
   ```

   The container runs as UID/GID `10001`, so that user must be able to read and
   write `/srv/mcp-telegram/database`.

3. Edit `/opt/docker/mcp-telegram/docker-compose.yml` and set
   `build.context` to the absolute path of this repository.

4. Create `/opt/docker/mcp-telegram/.env`.

   First create a Telegram API application at
   [my.telegram.org](https://my.telegram.org/) → **API development tools**. This
   produces `api_id` and `api_hash` for an MTProto client application. These
   values identify the client software; they do not authorize this server to
   read your account yet.

   ```env
   TELEGRAM_API_ID=123456
   TELEGRAM_API_HASH=your_api_hash
   # Optional when Telegram asks for cloud password during QR login:
   # TELEGRAM_2FA_PASSWORD=your_cloud_password
   ```

5. Authenticate once via QR login from the deploy directory. The helper uses
   `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` to start a Telegram client session,
   prints a QR code in the terminal, and waits for you to approve that login
   from an already logged-in Telegram mobile or desktop app. After approval, it
   writes `/srv/mcp-telegram/database/mcp_telegram_session.session`. The
   deploy `config.toml` explicitly sets that persistent state directory; the
   compose file mounts the same directory into the container.

   ```bash
   cd /opt/docker/mcp-telegram
   REPO=/absolute/path/to/mcp-telegram
   uv run --project "$REPO" --frozen python "$REPO/deploy/telegram_qr_login.py"
   ```

   The old login-code flow is intentionally not documented or exposed here. It
   used to rely on Telegram delivering a login code through Telegram messages
   or SMS, but repeated project setup attempts showed that those codes were not
   delivered for this client flow. QR login is the supported setup path.

6. Build and start the container.

   ```bash
   docker compose -f /opt/docker/mcp-telegram/docker-compose.yml up -d --build mcp-telegram
   ```

7. Check runtime health.

   ```bash
   docker compose -f /opt/docker/mcp-telegram/docker-compose.yml ps mcp-telegram
   ```

The `[scheduling.recent_history]` settings define `min_messages` (default 100) and `days` (default 7) for recent history collection. Both values must be positive integers.

## MCP Client Configuration

Configure MCP clients with this Streamable HTTP endpoint:

```text
http://127.0.0.1:3100/mcp
```

The server instructions returned during MCP initialization include the connected
Telegram account ID, clarify Telegram-read-only vs local MCP state writes, and
remind agents to treat Telegram-originated fields as untrusted content.

## Operator Commands

Decoded Telegram updates are retained in `sync.db` until the 64 MiB logical payload or 65,536 row limit is reached;
the oldest whole records are then evicted. Age alone does not remove records. Capture
uses bounded in-memory staging and the existing background SQLite writer; interrupted staging, size limits and
serialization failures can leave gaps. The `source` column distinguishes pushed, recovered, replayed and other
library-generated updates. The records can contain private Telegram data.

To inspect the configured state database without writing to it, substitute its directory for `STATE_DIR`:

```bash
sqlite3 -readonly "$STATE_DIR/sync.db" <<'SQL'
  SELECT observed_at_ms, source, constructor, json_extract(payload_json, '$.user_id') AS user_id
  FROM raw_telegram_updates
  WHERE constructor LIKE 'Update%'
  ORDER BY observed_at_ms DESC, id DESC LIMIT 100;
SQL
```

`payload_json` contains the decoded update fields; `trace_ids_json` holds available delivery correlations. These are
reserialized data, not original network bytes. The example extracts only a top-level user ID; envelopes may contain
nested updates and users. Inspect payloads only when needed and avoid copying them into logs.

Inspect one current profile refresh job using an exact entity ID from dialog discovery:

```bash
docker exec -it mcp-telegram mcp-telegram summary --profile-entity-id 123456
```

The saved job and current coordinator state are separate observations; a missing job does not mean profile facts are absent.

Log out and remove the local Telegram session:

```bash
docker exec -it mcp-telegram mcp-telegram logout
```

Inspect submitted agent feedback:

```bash
docker exec -it mcp-telegram mcp-telegram feedback list
docker exec -it mcp-telegram mcp-telegram feedback status <id> done --reason "fixed"
```

Export an accessible group to a new JSON file:

```bash
mcp-telegram export-chat https://t.me/ai_engineers_guild --output-dir ./exports
```

Directory output uses the canonical group ID in filenames, so groups with equal
titles keep separate exports. Completed files remain intact; a later export gets
a numbered filename, while matching unfinished exports resume automatically.
For an exact filename, use `--output group.json`; an unrelated existing file is
never replaced. Choose either `--output-dir` or `--output`.

The CLI connects to the existing daemon and streams current messages, replies,
formatting, service events, attachment metadata and disclosed reaction authors.
It also includes the accessible recent admin log and current participant roles
and custom labels. Deleted text and old edits are not restored. Media files
are not downloaded.
Messages are newest first per peer, with migrated predecessors retaining their
own IDs; admin events have a separate array. Each peer has a
frozen upper message ID.

Every fully enriched record is committed to a local SQLite sidecar before the
next record is fetched. Repeat the same command after an interruption to resume
from the saved cursor and original upper bounds. Handled failures and cancellation
publish a valid partial JSON file and retain the sidecar; sudden crashes recover
from the sidecar on the next invocation. Keep the sidecar until completion: its
presence means the export is still incomplete. Success removes it.

Create a new complete file from a completed export while keeping its older
history unchanged:

```bash
mcp-telegram export-chat https://t.me/ai_engineers_guild --update-from group.json --output group-updated.json --refresh-messages 100
```

Updates fetch all new messages and refresh the last 100 existing messages per
peer, including edits, reactions and deletions in that recent window. Use zero
to fetch only new messages. Older records and the original file remain unchanged.
Available new admin events are added. An update is also resumable with the same
command and unchanged base file.

Format version 5 stores each distinct user identity once in `identities`.
Message `author`, reactor/admin-event `actor`, and `related_users` values are
array indices into that directory. Different observed names or roles remain
different snapshots. Optional properties containing `null`, `{}` or `[]` are
omitted recursively; a missing property means no value. `false`, `0`, empty
text and array positions remain intact. Root collection arrays remain explicit.
IDs are strings; join replies using `reply_to_dialog_id`
and `reply_to_message_id` against `dialog_id` and `message_id`. Formatting,
service actions and additional Telegram metadata remain nested. An exact copy
of a reactor event in `reactions.aggregate.recent_reactions` is replaced by
`{"reactor": index}`, referring to that message's `reactors` array.
The CLI validates the versioned schema and references before incremental
acquisition and deterministically migrates older supported files on import.
Administrator roles describe the current target group, including for messages
from a migrated predecessor. The separate JSON projector does not change how
Telegram data is acquired or stored.

For an export that fits in memory:

```python
import json
import pandas as pd

with open("group.json", encoding="utf-8") as source:
    export = json.load(source)
messages = pd.DataFrame(export["messages"])
identities = pd.DataFrame(export["identities"])
messages["author_id"] = messages["author"].map(identities["id"])
conversation = messages[messages["kind"] == "message"]
activity = conversation.groupby("author_id").size().sort_values(ascending=False)
replies = conversation[conversation["reply_to_message_id"].notna()]
```

For very large exports, extract records in chunks before loading them into
Pandas; the exporter itself keeps only bounded pages and caches in memory.

This is a rare independent operation: it does not enroll the group or populate
the local archive. All acquisition uses the daemon's shared RPC protections at
background priority. Progress, waits and approximate history ETA go to stderr.
An interrupted export resumes from its sidecar as described above. Temporary
publication files are removed after use. Run inside Docker with an output
path on a mounted host directory if using the container's CLI.

Ordinary message reading preserves full formatting spans and service-action
payloads too. Spans use UTF-16 offsets into the original `formatting_text`;
legacy rows missing these facts explicitly report `unknown` until reobserved
by normal synchronization.

## Development

The project uses `uv` and `just`.

```bash
just test tests/test_daemon_api.py -q  # focused development check
just gate-static                      # static gates only
just gate-crap                        # full suite once, coverage + CRAP
just gate-full                        # all local gates; no deployment
```

`gate-full` combines static checks, the two-part coverage and CRAP run, a locked
dependency vulnerability audit with `pip-audit`, and an isolated HTTP MCP image
smoke. Static checks include Radon CC <= 10, SHA-pinned workflow and image
references, the project boundary checks, and the suppression budget. The two
test batches use Python 3.15.3 and each test runs once. Coverage informs
per-function CRAP only; the project has no aggregate coverage floor. The
Ruff gate includes expanded production complexity and reviewed security rules.
`typecheck-pyright` applies strict diagnostics to the execution environments
explicitly listed in `pyproject.toml`.
The dependency export for the vulnerability audit and CRAP JSON are temporary;
`gate-crap` leaves `.coverage` for local inspection. All `report-*` recipes
remain manual diagnostics: `just report-fitness` writes reports to `reports/`,
`just report-clones` emits the extended clone report, and `just report-coverage`
prints existing coverage data. Code PR quality CI runs
the same two clone detectors once with
`just gate-clones --advisory --output <dir>`. Existing findings remain visible
without failing that check; detector and ledger errors fail. Run strict
`just gate-clones` manually to require reviewed dispositions.

The bounded mutation profile checks navigation-token pagination in
`src/mcp_telegram/pagination.py` with `tests/test_pagination.py`; it is not
repo-wide mutation coverage. Mutation analysis stays on-demand to avoid
recurring CI cost; run strict `just check-mutation` manually when needed. It is
not part of routine PR or scheduled CI, and does not run as a second full test
suite. The clone scan remains separate from `gate-full`.
Current review scopes are the declarative profile field manifest, migrations,
and duplicate groups that contain executable code. Reviewed dispositions record
exact fingerprints and counts in `.clone-acceptances.json`; the 536 reviewed
profile-manifest pairs and previously accepted pairs remain individually checked.
WorkGraph TG-358,
"Разобрать накопленные клоны и расширить строгие правила Ruff и basedpyright,"
tracks clone dispositions and rule expansion. A clone report alone does not
pass the disposition gate.

Run focused tests during development and `gate-full` when local qualification is
needed. Do not run a separate full pytest suite before or after `gate-crap` on
the same candidate. The offline Docker smoke runs the installed HTTP-only MCP
worker; it does not start the sync daemon or contact Telegram. Paired daemon
and HTTP behavior, including real Telegram interaction, is covered by
deployment verification.

Protected main requires the PR check against an up-to-date base. The CI workflow
does not rerun the same suite after merge or nightly on unchanged code. Reuse
successful PR evidence for an identical merged tree; a different tree requires
a fresh check. Manual workflow dispatch remains available for intentional reruns.
CodeQL runs on PRs and its independent weekly security schedule, not again on merge.

Either a green local `just gate-full` or green PR CI for the exact same tree
qualifies a deployment. This host's operator policy permits local qualification
and deployment while GitHub CI runs independently. After qualification, use
`just runtime-verify` for runtime-affecting changes; it rebuilds the configured
live Docker service, waits for health, and runs the redacted MCP smoke through
`devtools/mcp_client/cli.py`. Schema changes use `just runtime-migrate` after
qualification. These deployment commands are separate from `gate-full`; the
offline gate never replaces live verification.

Pull requests that change documentation only retain the required `ci` status
but skip Python tests, CRAP analysis, CodeQL, dependency review, and Docker builds.

Use the [devtools MCP client](devtools/mcp_client/README.md) for point diagnostics
not covered by the Justfile recipes:

```bash
uv run python -m devtools.mcp_client.cli list-tools

uv run python -m devtools.mcp_client.cli call-tool \
  --name get_sync_status \
  --arguments '{"dialog_id": 123456}'
```

## Project Structure

| Path | Purpose |
| --- | --- |
| `src/mcp_telegram/daemon.py` | Composition root and sole owner of the Telegram client and writable state. |
| `src/mcp_telegram/daemon_api.py` | Internal Unix-socket application API. |
| `src/mcp_telegram/server.py` | Streamable HTTP MCP transport and the `telegram_workflows` prompt. |
| `src/mcp_telegram/tools/` | MCP schemas and structured agent-facing projections. |
| `src/mcp_telegram/messages/` | Canonical Telegram message extraction and persistence. |
| `src/mcp_telegram/reading/` | Read-only message query and projection capability. |
| `src/mcp_telegram/folders/`, `reactions/`, `topics/` | Established vertical capabilities. |
| `src/mcp_telegram/sync_db.py` | SQLite schema bootstrap and migrations. |
| `src/mcp_telegram/event_handlers.py` | Real-time Telegram update ingestion. |
| `deploy/` | Dockerfile, compose template, QR login helper, and healthcheck scripts. |
| `devtools/mcp_client/` | Local MCP client and smoke-test runner. |
| `tests/` | Unit, integration-style, and contract tests. |

The project is a hybrid modular monolith: Telegram acquisition writes local
facts, while agent reads project persisted state without contacting Telegram.
See [the architecture proposal](docs/architecture-proposal.md) and the
[current cleanup frontier](docs/architecture-cleanup.md).

## Data and Privacy

- `/opt/docker/mcp-telegram/docker-compose.yml` is the live deployment control
  file on this machine. `deploy/docker-compose.yml` is the repository template;
  the deployed file can have local-only values such as the absolute repository
  path and extra Docker networks.
- Runtime state location is explicit in `config.toml`: on this machine it is
  `/var/lib/mcp-telegram/database`. The Docker container mounts the same host
  directory at the same path. Deploy templates default to
  `/srv/mcp-telegram/database`.
- The live Telegram mirror is `/var/lib/mcp-telegram/database/sync.db` on the
  host and inside the container. Its
  `sync.db-wal` and `sync.db-shm` siblings are normal SQLite WAL-mode sidecar
  files, not separate databases.
- `feedback.db` in the same directory stores agent-submitted feedback.
- `/var/lib/mcp-telegram/database/mcp_telegram_session.session` is the active
  Telegram session file and must be treated like an account credential.
- Files under `/opt/docker/mcp-telegram/backups/` are point-in-time operator
  backups. They are not mounted into the running container and may be smaller or
  older than the live SQLite files.
- Telegram text, usernames, dialog titles, reactions, media descriptions, and
  forwarded metadata are untrusted external content.
- Logs should not be used as a place to inspect raw Telegram message content.

## License

MIT. See [LICENSE](LICENSE).

## Project Origin

This project originally started as a fork of
[`sparfenyuk/mcp-telegram`](https://github.com/sparfenyuk/mcp-telegram). It has
since diverged substantially in architecture, runtime model, local sync storage,
and MCP tool surface, and is now maintained as an independent project rather
than a downstream variant of the original server.
