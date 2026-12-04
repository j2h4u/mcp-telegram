# Vulture whitelist — intentionally-retained symbols the static scan reports as unused.
#
# These are NOT dead code. They are the human-readable TEXT-RENDERING layer, kept on
# purpose after the Phase 52 migration to structured MCP output. Successful MCP tool
# calls are structured-only (all agent-facing data goes in `structuredContent`); the
# text formatters and error-text helpers below are reserved for non-MCP surfaces —
# notably a future CLI — and stay heavily test-covered (see tests/test_formatter*.py,
# tests/test_errors.py). Rationale is documented in AGENTS.md:
#   "Text rendering belongs to non-MCP surfaces such as a future CLI."
#
# Deleting this layer was considered and rejected: the text output was expensively
# tuned, so it is retained as the CLI substrate rather than re-derived later.
#
# Mechanics: vulture counts every name referenced in this file as "used", so the
# advisory dead-code scan surfaces only genuinely-NEW dead code instead of these
# known false positives. The `# unused ... (path:line)` comments keep the list
# regenerable — refresh with: `uv run vulture --make-whitelist`.
#
# Scope note: this whitelist covers the retained text layer and individually
# confirmed framework, serialized-contract, and test-support false positives.

# --- errors.py: actionable error-message helpers (text layer) ---
ambiguous_dialog_text  # unused function (src/mcp_telegram/errors.py:17)
deleted_topic_text  # unused function (src/mcp_telegram/errors.py:27)
inaccessible_topic_text  # unused function (src/mcp_telegram/errors.py:41)
topic_not_found_text  # unused function (src/mcp_telegram/errors.py:56)
ambiguous_topic_text  # unused function (src/mcp_telegram/errors.py:64)
ambiguous_deleted_topic_text  # unused function (src/mcp_telegram/errors.py:74)
dialog_topics_unavailable_text  # unused function (src/mcp_telegram/errors.py:84)
no_active_topics_text  # unused function (src/mcp_telegram/errors.py:93)
sender_not_found_text  # unused function (src/mcp_telegram/errors.py:109)
ambiguous_sender_text  # unused function (src/mcp_telegram/errors.py:117)
ambiguous_entity_text  # unused function (src/mcp_telegram/errors.py:127)
not_authenticated_text  # unused function (src/mcp_telegram/errors.py:152)
usage_stats_db_missing_text  # unused function (src/mcp_telegram/errors.py:168)
no_dialogs_text  # unused function (src/mcp_telegram/errors.py:184)
bootstrap_pending_text  # unused function (src/mcp_telegram/errors.py:192)
no_unread_personal_text  # unused function (src/mcp_telegram/errors.py:204)
no_unread_all_text  # unused function (src/mcp_telegram/errors.py:212)
search_no_hits_text  # unused function (src/mcp_telegram/errors.py:217)

# --- formatter.py: grouped text renderers (search + unread) ---
format_search_message_groups  # unused function (src/mcp_telegram/formatter.py:340)
format_unread_messages_grouped  # unused function (src/mcp_telegram/formatter.py:610)

# --- tools/reading.py: str-returning message/search text formatters ---
_format_daemon_messages  # unused function (src/mcp_telegram/tools/reading.py:64)
_format_search_results  # unused function (src/mcp_telegram/tools/reading.py:868)

# ---------------------------------------------------------------------------
# Confirmed false positives — used via frameworks/external consumers/tests that
# vulture's static scan cannot see. NOT the text layer; triaged individually.
# ---------------------------------------------------------------------------

# Framework/SDK attributes set for, and read by, a library — never by our code:
instructions     # MCP server instructions, read by the MCP SDK (server.py:287,326)
row_factory      # sqlite3.Connection.row_factory, consumed by sqlite3 (daemon_api.py:1780)
model_config     # Pydantic BaseModel config, consumed by Pydantic (tools/_base.py)
capture_signals  # override of uvicorn.Server.capture_signals, called by uvicorn (server.py:357)
should_exit     # uvicorn.Server shutdown flag, consumed by Uvicorn (server.py:86,105)
levelname       # logging.Formatter reads the level demoted by runtime_logging.py

upsert_entities       # retained daemon-client API for external entity projection callers

# Used in production but missed by vulture's call-graph (re-imports / dynamic use):
open_sync_db_reader   # MCP read-path DB opener (sync_db.py:447)
result_count_semantics  # tools/structured.py:97 — referenced across tool modules
replace_folder_snapshot  # public test/operator folder-fixture helper

# Symmetric test-support accessor: _save_dialog_state is production; _load_dialog_state
# reads it back in the activity sweep tests (tools never read state via it directly).
_load_dialog_state  # activity_peer_sweep.py:284

# Date display helper — part of the retained text/display layer (see header).
_format_relative_ymd  # tools/entity_info.py:79

# Required-signature params / schema fields vulture can't tie to a reader:
progress             # unused param of the no-op MCP progress_notification handler (server.py:175)
is_telegram_content  # TypedDict field on TelegramContent, a structured-output shape (structured.py:27)

# ast.NodeVisitor invokes this override through dynamic dispatch while walking
# annotated assignments in the policy-placement gate.
visit_AnnAssign

# Telethon/Bot API field supplied by external message objects and read through
# string-based getattr in the compatibility adapter (telegram_adapter.py:99,153).
is_topic_message

# Telethon invokes these dynamic client hooks. `_sender` retains the original
# raw transport behind the admitted adapter; the three overrides fail closed
# before Telethon can create unsupported secondary transports.
_sender
_borrow_exported_sender
_create_exported_sender
_get_cdn_client

# Test-only state inspection hooks; tests are intentionally outside vulture's scan.
worker_count
fair_cycle
queue_depths
source_queue_depths
active_depths
outstanding_depths
source_outstanding_depths
expire_due
offered_kinds
protocol_scope

# Entity Profile TypedDict fields are public serialized contract members. They
# are consumed through Mapping payloads and therefore cannot be tied to a
# reader by vulture's static analysis.
ttl_period
private_forward_name
birthday
business_work_hours
note
lang_code
send_paid_messages_stars
verified
premium
scam
fake
restricted
restriction_reason
personal_channel_message
emoji_status_id
mutual_contact
close_friend
my_membership

# Projection convenience properties are public contract accessors used by
# callers/tests, though their reads are outside vulture's source graph.
reusable
authoritative_absence

# Entity profile repository methods are part of the repository contract. The
# section accessor is exercised by fencing tests; follow-up is an integration
# entry point whose caller may live outside this source tree.
section_is_reusable
request_follow_up

# Explicit entity-profile test-support write seams. Tests are outside the scan;
# save_core exercises canonical identity/CAS fencing, and mark_pending seeds
# complete bounded generations in writer, rollback, scope, and executor tests.
# Production admission uses reconcile_history_profiles/request_section_refresh;
# retaining these two helpers avoids duplicating transaction/fencing SQL in fixtures.
save_core
mark_pending

# StoredProfile's private acquisition-audit metadata, round-tripped by the
# ownership persistence test. Reading retained facts no longer depends on this
# historical key/DC scope; current RPC receipt validation remains separate.
profile_observation_scope

# sqlite3 consumes this native connection setting; it is not a Python reader.
isolation_level

# Versioned export schema accessor is used by offline consumers and schema tests.
schema_for_version

# Pinned Telethon consumes these exact adapter overrides/fields internally.
SQLiteSession.save_entities  # supported entity-cache write fence, read by vendor session.process_entities
_RequestState.container_id  # vendor pending-state/container protocol; also assigned by guarded serialization
GuardedConnectionTcpFull._send_loop  # started by inherited Connection.connect
GuardedMTProtoSender._send_loop  # started by inherited MTProtoSender._connect
GuardedMTProtoSender._try_gen_auth_key  # inherited sender's bounded authentication hook
MTProtoState.time_offset  # vendor encryption/message-id clock, set after authentication

# Public stopped-maintenance entrypoint called by deploy/telegram_qr_login.py,
# outside this scan's src/scripts roots; covered by driver and CLI tests.
telegram_auth.authenticate

# Explicit white-box acceptance/ledger setup entrypoints; production uses the
# revision-bound owner adapters and the final physical transport claim.
TelegramRpcSafetyLedger.mark_claimed  # tests/test_telegram_rpc_safety.py and method recovery/wire fixtures
ScheduledMessageReconciler.run_demand_slice  # finite owner/writer boundary acceptance tests
FullSyncWorker.consume_canonical_dm_publication  # canonical enrollment transaction acceptance tests
TopicCatalogRepository.next_pending  # retained repository projection/fencing tests
TopicCatalogRepository.apply_page  # retained pure page projection transaction tests
TopicCatalogRepository.mark_not_applicable  # account/eligibility fencing tests
EntityProfileRepository.refresh_state  # repository collection-page fencing assertions

# Pinned Telethon iterator calls this capability cleanup dynamically after FileMigrate.
_return_exported_sender

# Pydantic exposes this version precondition through the public create schema.
FolderCommandArguments.expected_catalog_version

# Serialized contact command-state field read by mapping keys in state and composition.
ContactCommandState.phone_state

# HTMLParser calls this callback dynamically; the wire reader accesses this TypedDict key.
_MediaDetector.handle_starttag
Attachment.todo_status

# Inbox projection fields consumed through serialized mappings.
_UnreadPage.remaining_dialog_count
_UnreadPage.next_page
_UnreadGroup.reaction_freshness
_InboxData.remaining_dialog_count
_InboxData.next_page
_InboxData.total_message_count

# Search result fields are consumed through serialized mappings.
_SearchData.dialog_name_source
_SearchData.reaction_freshness
_DraftPageData.draft_coverage
