import fcntl
import json
import logging
import math
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import cast

from .alert_policy import incoming_human_dm_sql
from .dialog_classification import (
    SERVICE_DIALOG_TYPE,
    is_bot_dialog_type,
    is_reserved_replies_username,
)
from .hydration_queue import RICH_COMPOSITION_KIND, HydrationOutcome, HydrationPriority
from .models import DialogType
from .observation_order import hydration_observation_current
from .rich_hydration_policy import (
    _RICH_AUTOMATIC_ELIGIBILITY_SQL,
    rich_composition_automatic_eligible,
    rich_composition_hydration_eligible,
)
from .scheduled_receipts_schema import SCHEDULED_OPERATION_RECEIPT_DDL
from .sqlite_schema import schema_version
from .sqlite_values import row_first_int
from .sync_transactions import enable_runtime_writes, write_transaction

_DIALOG_LISTING_EVIDENCE_MIGRATION = 104
_RICH_TERMINAL_REPAIR_MIGRATION = 105
_RICH_ELIGIBILITY_REPAIR_MIGRATION = 106
_RETAINED_PEER_IDENTITY_MIGRATION = 107
_RICH_CLEANUP_MIGRATION = 108
_BOT_VERIFICATION_RICH_TEXT_MIGRATION = 109
_REACTION_PENDING_INDEX_MIGRATION = 110
_DIALOG_DATES_MIGRATION = 111
_REMOVE_PROFILE_STORIES_MIGRATION = 112
_HISTORY_RECEIPTS_MIGRATION = 113
_RECENT_HISTORY_MIGRATION = 114
_MESSAGE_MEDIA_MIGRATION = 115
_DIALOG_MESSAGE_BOUNDS_MIGRATION = 116
_MESSAGE_EXPIRY_MIGRATION = 117
_CONVERSATION_CONTEXT_MIGRATION = 118
_MENTIONS_MIGRATION = 119
_MENTION_SIGNALS_MIGRATION = 120
_MENTION_FORWARDS_MIGRATION = 121
_CURRENT_SCHEMA_VERSION = _MENTION_FORWARDS_MIGRATION
_TODO_MEDIA_MIGRATION = 103
_RICH_COMPOSITION_MIGRATION = 102
_TOPIC_ATTRIBUTION_CORRECTION_MIGRATION = 101
_RAW_TELEGRAM_UPDATES_MIGRATION = 100
_PARTIAL_CANONICAL_INTAKE_MIGRATION = 99
_CONTACT_CATALOGUE_MIGRATION = 98
_NATIVE_MANAGEMENT_MIGRATION = 97
_COMMON_CHAT_NORMALIZATION_MIGRATION = 96
_CHANNEL_ID_MARKER = 1_000_000_000_000
_HISTORY_ENROLLMENT_SIMPLIFICATION_MIGRATION = 94
_SCHEDULED_ACCESS_MIGRATION = 95
_MESSAGE_IMAGE_MIGRATION = 93
_SCHEDULED_COMMAND_MIGRATION = 92
_SCHEDULED_FINITE_COVERAGE_MIGRATION = 91
_DRAFT_HISTORY_MIGRATION = 90
_PROFILE_COLLECTION_MIGRATION = 88
_PROFILE_HISTORY_MIGRATION = 89
_SEMANTIC_PROFILE_MIGRATION = 87
_UPDATE_DELIVERY_MIGRATION = 86
_HISTORICAL_FTS_BACKFILL_MIGRATION = 85
_TOPIC_CATALOG_MIGRATION = 84
_PROFILE_FIELD_OBSERVATIONS_MIGRATION = 83
_REACTION_VISIBILITY_MIGRATION = 82
_HISTORY_PEER_FAIRNESS_MIGRATION = 81
_MESSAGE_OBSERVATION_MIGRATION = 80
_MESSAGE_COMPOSITION_MIGRATION = 79
_LINKED_CHAT_FACT_DEMAND_MIGRATION = 77
_DIALOG_IDENTITY_OWNER_MIGRATION = 78
_SCHEMA_VERSION_WITH_FTS = 3
_EVENT_STORE_MIGRATION_51 = 51
_MESSAGE_ORIGIN_MIGRATION_52 = 52
_MESSAGE_HISTORY_MIGRATION_53 = 53
_EVENT_NAMES_MIGRATION_54 = 54
_ACCESS_CAUSE_MIGRATION_55 = 55
_TOOL_CAPABILITY_MIGRATION_56 = 56
_ENTITY_PROFILE_SECTIONS_MIGRATION_57 = 57
_ACCOUNT_TRACE_INDEXES_MIGRATION_58 = 58
_SCHEDULED_RECONCILIATION_MIGRATION_59 = 59
_DOMAIN_RESUME_STATE_MIGRATION_60 = 60
_ENTITY_PROFILE_ACQUISITION_MIGRATION_61 = 61
_ENTITY_PROFILE_METADATA_MIGRATION_62 = 62
_REALTIME_DM_DIALOG_BACKFILL_MIGRATION_63 = 63
_CANONICAL_DIALOG_DIRECTORY_MIGRATION_64 = 64
_PUBLISHED_DIALOG_READ_CURSORS_MIGRATION_65 = 65
_CANONICAL_DIALOG_FACTS_MIGRATION_66 = 66
_LOCAL_FOLDER_PROJECTION_MIGRATION_67 = 67
_REACTION_DETAIL_LIFECYCLE_MIGRATION_68 = 68
_REACTION_DETAIL_PACING_MIGRATION_69 = 69
_READ_DATE_OUTCOME_MIGRATION_70 = 70
_READ_DATE_EXPIRY_CUTOFF_MIGRATION_71 = 71
_TOPIC_ATTRIBUTION_RECEIPT_MIGRATION_72 = 72
_REMOVE_TOPIC_ATTRIBUTION_CAMPAIGN_MIGRATION_73 = 73
_DRAFT_PROJECTION_CUTOVER_MIGRATION_74 = 74
_DRAFT_RECOVERY_SCHEMA_75 = 75
_DRAFT_SOURCE_ORDER_SCHEMA_76 = 76

_ACCOUNT_COOLDOWN_UNTIL_UTC_KEY = "telegram_account_cooldown_until_utc"
_RPC_SAFETY_RECORD_KEY = "telegram_rpc_safety"
_RPC_SAFETY_RECORD_VERSION = 4
_SELF_PROFILE_LAST_SUCCESS_AT_KEY = "self_profile_last_success_at"
_LEGACY_SCHEDULED_QUIET_DISCOVERY_SECONDS = 86_400

logger = logging.getLogger(__name__)

type SyncDatabaseConnection = sqlite3.Connection

# ---------------------------------------------------------------------------
# DDL constants
# ---------------------------------------------------------------------------

_SYNCED_DIALOGS_DDL = """
CREATE TABLE IF NOT EXISTS synced_dialogs (
    dialog_id       INTEGER PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'not_synced',
    last_synced_at  INTEGER,
    last_event_at   INTEGER,
    sync_progress   INTEGER DEFAULT 0,
    total_messages  INTEGER
)
"""

_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    dialog_id           INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    sent_at             INTEGER NOT NULL,
    text                TEXT,
    sender_id           INTEGER,
    sender_first_name   TEXT,
    media_description   TEXT,
    reply_to_msg_id     INTEGER,
    forum_topic_id      INTEGER,
    reactions           TEXT,
    is_deleted          INTEGER NOT NULL DEFAULT 0,
    deleted_at          INTEGER,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

_MESSAGES_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_dialog_sent
ON messages(dialog_id, sent_at DESC)
"""

_MESSAGES_OWN_ACTIVITY_SENT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_own_activity_sent
ON messages(sent_at DESC, dialog_id DESC, message_id DESC)
WHERE out = 1 AND is_service = 0 AND is_deleted = 0
"""

_MESSAGES_DIALOG_SUMMARY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_dialog_summary
ON messages(dialog_id, is_deleted, is_service, out, message_id)
"""

_MESSAGES_ACCOUNT_TRACE_SENDER_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_account_trace_sender
ON messages(sender_id, sent_at DESC, dialog_id DESC, message_id DESC)
WHERE is_deleted = 0 AND is_service = 0
"""

_MESSAGES_ACCOUNT_TRACE_POST_AUTHOR_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_account_trace_post_author
ON messages(post_author, sent_at DESC, dialog_id DESC, message_id DESC)
WHERE is_deleted = 0 AND is_service = 0 AND post_author IS NOT NULL
"""

_MESSAGE_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS message_versions (
    dialog_id   INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    version     INTEGER NOT NULL,
    old_text    TEXT,
    edit_date   INTEGER,
    origin      TEXT NOT NULL DEFAULT 'legacy_unknown' CHECK (origin IN ('telegram_edit', 'transcription', 'legacy_unknown')),
    PRIMARY KEY (dialog_id, message_id, version)
) WITHOUT ROWID
"""

_MESSAGE_TRANSCRIPTIONS_DDL = """
CREATE TABLE IF NOT EXISTS message_transcriptions (
    dialog_id        INTEGER NOT NULL,
    message_id       INTEGER NOT NULL,
    text             TEXT NOT NULL CHECK (trim(text) <> ''),
    transcription_id INTEGER NOT NULL,
    received_at      INTEGER NOT NULL,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

# ---------------------------------------------------------------------------
# DDL for v4: entity cache tables
# ---------------------------------------------------------------------------

_ENTITY_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS entities (
    id              INTEGER PRIMARY KEY,
    type            TEXT NOT NULL,
    name            TEXT,
    username        TEXT,
    name_normalized TEXT,
    updated_at      INTEGER NOT NULL
)
"""

_ENTITY_UPDATED_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_entities_type_updated
ON entities(type, updated_at)
"""

_ENTITY_USERNAME_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_entities_username
ON entities(username)
"""

_REACTION_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS reaction_metadata (
    message_id INTEGER NOT NULL,
    dialog_id INTEGER NOT NULL,
    emoji TEXT NOT NULL,
    reactor_names TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (message_id, dialog_id, emoji)
)
"""

_REACTION_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_reactions_dialog_message
ON reaction_metadata(dialog_id, message_id)
"""

_TOPIC_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS topic_metadata (
    dialog_id      INTEGER NOT NULL,
    topic_id       INTEGER NOT NULL,
    title          TEXT NOT NULL,
    top_message_id INTEGER,
    is_general     INTEGER NOT NULL,
    is_deleted     INTEGER NOT NULL,
    inaccessible_error TEXT,
    inaccessible_at INTEGER,
    updated_at     INTEGER NOT NULL,
    icon_emoji_id  INTEGER,
    icon_emoji     TEXT,
    icon_color     INTEGER,
    pinned         INTEGER NOT NULL DEFAULT 0,
    hidden         INTEGER NOT NULL DEFAULT 0,
    snapshot_at    INTEGER,
    date           INTEGER,
    PRIMARY KEY (dialog_id, topic_id)
)
"""

_TOPIC_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_topic_metadata_dialog_updated
ON topic_metadata(dialog_id, updated_at)
"""

# ---------------------------------------------------------------------------
# DDL for v5: telemetry_events table
# ---------------------------------------------------------------------------

_TELEMETRY_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name TEXT NOT NULL,
    timestamp REAL NOT NULL,
    duration_ms REAL NOT NULL,
    result_count INTEGER NOT NULL,
    has_cursor BOOLEAN NOT NULL,
    page_depth INTEGER NOT NULL,
    has_filter BOOLEAN NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'success',
    error_code TEXT,
    error_type TEXT
)
"""

# Mid-chain fixture/upgrade databases may have a schema_version row without
# having replayed v5. v47 creates this legacy-compatible base before adding
# its own columns; an actually malformed existing table still fails loudly.
_TELEMETRY_EVENTS_BASE_DDL = """
CREATE TABLE IF NOT EXISTS telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name TEXT NOT NULL,
    timestamp REAL NOT NULL,
    duration_ms REAL NOT NULL,
    result_count INTEGER NOT NULL,
    has_cursor BOOLEAN NOT NULL,
    page_depth INTEGER NOT NULL,
    has_filter BOOLEAN NOT NULL,
    error_type TEXT
)
"""

_TELEMETRY_EVENTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_telemetry_tool_timestamp
ON telemetry_events(tool_name, timestamp)
"""

_DAEMON_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS daemon_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    dialog_id   INTEGER,
    occurred_at INTEGER NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
)
"""

_DAEMON_EVENTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_daemon_events_kind_time
ON daemon_events(kind, occurred_at DESC)
"""

_RUNTIME_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS runtime_events (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at_ms      INTEGER NOT NULL,
    kind                TEXT NOT NULL,
    runtime_instance_id TEXT NOT NULL,
    operation_id        TEXT,
    outcome             TEXT,
    reason_code         TEXT,
    dialog_id           INTEGER,
    duration_ms         REAL,
    tool_name           TEXT,
    result_count        INTEGER,
    has_cursor          INTEGER,
    page_depth          INTEGER,
    has_filter          INTEGER,
    error_type          TEXT,
    payload_json        TEXT NOT NULL DEFAULT '{}'
)
"""

_RUNTIME_EVENTS_INDEXES_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_time ON runtime_events(observed_at_ms DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_kind_time ON runtime_events(kind, observed_at_ms DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_runtime_events_dialog_time ON runtime_events(dialog_id, observed_at_ms DESC, id DESC) WHERE dialog_id IS NOT NULL",
)

_SYNC_ALERT_EVENTS_V51_DDL = """
CREATE TABLE sync_alert_events_v51 (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL CHECK (kind IN ('deleted_message', 'edit', 'access_lost')),
    occurred_at INTEGER NOT NULL,
    dialog_id   INTEGER NOT NULL,
    message_id  INTEGER,
    version     INTEGER,
    CHECK (
        (kind = 'deleted_message' AND message_id IS NOT NULL AND version IS NULL)
        OR (kind = 'edit' AND message_id IS NOT NULL AND version IS NOT NULL)
        OR (kind = 'access_lost' AND message_id IS NULL AND version IS NULL)
    )
)
"""


# Historical alert reconstruction requires positive evidence for every part of
# an incoming human DM.  In particular, a missing entity row is unknown rather
# than proof that a dialog is a user; service messages are never user alerts.
def _strict_human_dm_alert_sql(alias: str) -> str:
    return incoming_human_dm_sql(alias)


_HUMAN_DM_ALERT_PREDICATE = _strict_human_dm_alert_sql("NEW")
_LEGACY_HUMAN_DM_ALERT_PREDICATE = _strict_human_dm_alert_sql("m")


_SYNC_ALERT_V51_TRIGGERS = (
    f"""CREATE TRIGGER sync_alert_events_message_insert_deleted
        AFTER INSERT ON messages
        WHEN NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
         AND {_HUMAN_DM_ALERT_PREDICATE}
        BEGIN
          INSERT OR IGNORE INTO sync_alert_events(kind, occurred_at, dialog_id, message_id)
          VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
        END""",
    f"""CREATE TRIGGER sync_alert_events_message_delete_transition
        AFTER UPDATE OF is_deleted, deleted_at ON messages
        WHEN OLD.is_deleted = 0 AND NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
         AND {_HUMAN_DM_ALERT_PREDICATE}
        BEGIN
          INSERT OR IGNORE INTO sync_alert_events(kind, occurred_at, dialog_id, message_id)
          VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
        END""",
)

_RUNTIME_OBSERVATIONS_V54_DDL = """
CREATE TABLE runtime_observations_v54 (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at_ms      INTEGER NOT NULL,
    kind                TEXT NOT NULL,
    runtime_instance_id TEXT NOT NULL,
    operation_id        TEXT,
    outcome             TEXT,
    reason_code         TEXT,
    dialog_id           INTEGER,
    duration_ms         REAL,
    tool_name           TEXT,
    result_count        INTEGER,
    has_cursor          INTEGER,
    page_depth          INTEGER,
    has_filter          INTEGER,
    error_type          TEXT,
    source_namespace    TEXT,
    source_event_id     INTEGER,
    payload_json        TEXT NOT NULL DEFAULT '{}'
)
"""

_CONVERSATION_HISTORY_EVENTS_V54_DDL = """
CREATE TABLE conversation_history_events_v54 (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind             TEXT NOT NULL CHECK (kind IN ('deleted_message', 'edit', 'access_lost', 'access_restored')),
    occurred_at      INTEGER NOT NULL,
    time_basis       TEXT NOT NULL CHECK (time_basis IN ('telegram', 'observed')),
    dialog_id        INTEGER NOT NULL,
    message_id       INTEGER,
    version          INTEGER,
    reason_code      TEXT,
    previous_status  TEXT,
    source_namespace TEXT,
    source_event_id  INTEGER,
    CHECK (
        (kind = 'deleted_message' AND message_id IS NOT NULL AND version IS NULL)
        OR (kind = 'edit' AND message_id IS NOT NULL AND version IS NOT NULL)
        OR (kind IN ('access_lost', 'access_restored') AND message_id IS NULL AND version IS NULL)
    )
)
"""

_CONVERSATION_HISTORY_INDEXES_V54_DDL = (
    "CREATE UNIQUE INDEX idx_conversation_history_deleted ON conversation_history_events(dialog_id, message_id) WHERE kind = 'deleted_message'",
    "CREATE UNIQUE INDEX idx_conversation_history_edit ON conversation_history_events(dialog_id, message_id, version) WHERE kind = 'edit'",
    "CREATE INDEX idx_conversation_history_lifecycle ON conversation_history_events(dialog_id, seq DESC) WHERE kind IN ('access_lost', 'access_restored')",
    "CREATE UNIQUE INDEX idx_conversation_history_source ON conversation_history_events(source_namespace, source_event_id) WHERE source_namespace IS NOT NULL AND source_event_id IS NOT NULL",
)

_EVENT_RECOVERY_LEDGER_DDL = """
CREATE TABLE event_recovery_ledger (
    source_fingerprint TEXT PRIMARY KEY,
    imported_at INTEGER NOT NULL,
    legacy_observation_count INTEGER NOT NULL,
    enriched_history_count INTEGER NOT NULL
)
"""

_CONVERSATION_HISTORY_TRIGGERS_V54 = (
    f"""CREATE TRIGGER conversation_history_message_insert_deleted
        AFTER INSERT ON messages
        WHEN NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
         AND {_HUMAN_DM_ALERT_PREDICATE}
        BEGIN
          INSERT OR IGNORE INTO conversation_history_events(
              kind, occurred_at, time_basis, dialog_id, message_id
          ) VALUES ('deleted_message', NEW.deleted_at, 'observed', NEW.dialog_id, NEW.message_id);
        END""",
    f"""CREATE TRIGGER conversation_history_message_delete_transition
        AFTER UPDATE OF is_deleted, deleted_at ON messages
        WHEN OLD.is_deleted = 0 AND NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
         AND {_HUMAN_DM_ALERT_PREDICATE}
        BEGIN
          INSERT OR IGNORE INTO conversation_history_events(
              kind, occurred_at, time_basis, dialog_id, message_id
          ) VALUES ('deleted_message', NEW.deleted_at, 'observed', NEW.dialog_id, NEW.message_id);
        END""",
    """CREATE TRIGGER conversation_history_no_update
        BEFORE UPDATE ON conversation_history_events
        BEGIN SELECT RAISE(ABORT, 'conversation history is append-only'); END""",
    """CREATE TRIGGER conversation_history_no_delete
        BEFORE DELETE ON conversation_history_events
        BEGIN SELECT RAISE(ABORT, 'conversation history is append-only'); END""",
)

_SYNC_ALERT_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS sync_alert_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('deleted_message', 'edit', 'access_lost')),
    occurred_at     INTEGER NOT NULL,
    dialog_id       INTEGER NOT NULL,
    message_id      INTEGER,
    version         INTEGER,
    daemon_event_id INTEGER,
    CHECK (
        (kind = 'deleted_message' AND message_id IS NOT NULL AND version IS NULL AND daemon_event_id IS NULL)
        OR (kind = 'edit' AND message_id IS NOT NULL AND version IS NOT NULL AND daemon_event_id IS NULL)
        OR (kind = 'access_lost' AND message_id IS NULL AND version IS NULL AND daemon_event_id IS NOT NULL)
    )
)
"""

_SYNC_ALERT_DELETED_INDEX_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_alert_events_deleted_source
ON sync_alert_events(dialog_id, message_id) WHERE kind = 'deleted_message'
"""

_SYNC_ALERT_EDIT_INDEX_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_alert_events_edit_source
ON sync_alert_events(dialog_id, message_id, version) WHERE kind = 'edit'
"""

_SYNC_ALERT_ACCESS_INDEX_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_alert_events_access_source
ON sync_alert_events(daemon_event_id) WHERE kind = 'access_lost'
"""

_SYNC_ALERT_DELETED_INSERT_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS sync_alert_events_message_insert_deleted
AFTER INSERT ON messages
WHEN NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
BEGIN
    INSERT OR IGNORE INTO sync_alert_events(kind, occurred_at, dialog_id, message_id)
    VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
END
"""

_SYNC_ALERT_DELETED_UPDATE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS sync_alert_events_message_delete_transition
AFTER UPDATE OF is_deleted, deleted_at ON messages
WHEN OLD.is_deleted = 0 AND NEW.is_deleted = 1 AND NEW.deleted_at IS NOT NULL
BEGIN
    INSERT OR IGNORE INTO sync_alert_events(kind, occurred_at, dialog_id, message_id)
    VALUES ('deleted_message', NEW.deleted_at, NEW.dialog_id, NEW.message_id);
END
"""

_SYNC_ALERT_EDIT_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS sync_alert_events_message_edit
AFTER INSERT ON message_versions
WHEN NEW.edit_date IS NOT NULL
BEGIN
    INSERT INTO sync_alert_events(kind, occurred_at, dialog_id, message_id, version)
    VALUES ('edit', NEW.edit_date, NEW.dialog_id, NEW.message_id, NEW.version);
END
"""

_SYNC_ALERT_ACCESS_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS sync_alert_events_access_lost
AFTER INSERT ON daemon_events
WHEN NEW.kind = 'access_lost'
BEGIN
    INSERT INTO sync_alert_events(kind, occurred_at, dialog_id, daemon_event_id)
    VALUES ('access_lost', NEW.occurred_at, NEW.dialog_id, NEW.id);
END
"""

# ---------------------------------------------------------------------------
# DDL for v14: activity_comments and activity_sync_state tables (Phase 999.1)
# ---------------------------------------------------------------------------

# synced_dialogs.status accepted values:
#   'not_synced'  — default; no bulk fetch has been attempted
#   'own_only'    — only outgoing messages (out=1) via activity_sync_loop (Phase 999.1.1)
#   'fragment'    — no full sync; point-fetched snippets only (Phase 999.1)
#   'syncing'     — FullSyncWorker in progress
#   'synced'      — bulk fetch complete, real-time events active
#   'access_lost' — account was removed; read-only metadata

_ACTIVITY_SYNC_STATE_DDL = """
CREATE TABLE IF NOT EXISTS activity_sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
)
"""

_DAEMON_STATE_DDL = """
CREATE TABLE IF NOT EXISTS daemon_state (
    key   TEXT PRIMARY KEY,
    value TEXT
)
"""

_FULL_HISTORY_ENROLLMENT_ENABLED_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_full_history_enrollment_enabled
ON full_history_enrollment(enabled, updated_at)
"""

# ---------------------------------------------------------------------------
# DDL for v17: dialogs snapshot table (Phase 40 — v1.6 Local Mirror)
# ---------------------------------------------------------------------------

_DIALOGS_DDL = """
CREATE TABLE IF NOT EXISTS dialogs (
    dialog_id               INTEGER PRIMARY KEY,
    name                    TEXT,
    type                    TEXT,
    archived                INTEGER NOT NULL DEFAULT 0,
    pinned                  INTEGER NOT NULL DEFAULT 0,
    members                 INTEGER,
    created                 INTEGER,
    last_message_at         INTEGER,
    snapshot_at             INTEGER,
    hidden                  INTEGER NOT NULL DEFAULT 0,
    needs_refresh           INTEGER NOT NULL DEFAULT 0,
    unread_mentions_count   INTEGER NOT NULL DEFAULT 0,
    unread_reactions_count  INTEGER NOT NULL DEFAULT 0,
    unread_count            INTEGER,
    unread_mark             INTEGER,
    unread_count_observed_at INTEGER,
    unread_mark_observed_at INTEGER,
    read_inbox_max_id       INTEGER,
    read_outbox_max_id      INTEGER,
    username                TEXT,
    identity_observed_at    INTEGER,
    identity_complete       INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1)),
    identity_source         TEXT CHECK(identity_source IN ('directory', 'realtime', 'profile', 'mixed', 'legacy') OR identity_source IS NULL),
    identity_revision       INTEGER NOT NULL DEFAULT 0 CHECK(identity_revision >= 0)
)
"""

_DIALOGS_HIDDEN_PINNED_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialogs_hidden_pinned
ON dialogs(hidden, pinned DESC)
"""

_DIALOGS_TYPE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialogs_type
ON dialogs(type)
"""

_DIALOGS_SNAPSHOT_AT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialogs_snapshot_at
ON dialogs(snapshot_at)
"""

_DIALOGS_NEEDS_REFRESH_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialogs_needs_refresh_hidden
ON dialogs(needs_refresh, hidden)
"""

# ---------------------------------------------------------------------------
# v19: extend topic_metadata with v1.6 columns (Phase 42 — Local Mirror)
#
# Rationale: keep the existing schema-v4 topic_metadata table (consumed by
# daemon_api.py:573 LEFT JOIN for `topic_title`); add the v1.6 forum_topics
# spec columns via additive ALTER TABLE so Plan 02 / Phase 45 read paths can
# treat topic_metadata as the canonical forum-topic snapshot.
#
# `snapshot_at` cannot be NOT NULL via ALTER TABLE (no constant default
# available); legacy rows keep snapshot_at=NULL. Phase 45 read path tolerates
# NULL via `WHERE snapshot_at IS NULL OR snapshot_at < ...` checks where
# recency matters.
# ---------------------------------------------------------------------------

_TOPIC_METADATA_V19_ALTERS = [
    "ALTER TABLE topic_metadata ADD COLUMN icon_emoji_id INTEGER",
    "ALTER TABLE topic_metadata ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE topic_metadata ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE topic_metadata ADD COLUMN snapshot_at INTEGER",
    "ALTER TABLE topic_metadata ADD COLUMN date INTEGER",
]

# ---------------------------------------------------------------------------
# v21: account trace target-specific coverage fragments (Phase 51)
# ---------------------------------------------------------------------------

_TRACE_COVERAGE_FRAGMENTS_DDL = """
CREATE TABLE IF NOT EXISTS trace_coverage_fragments (
    target_user_id INTEGER NOT NULL,
    dialog_id      INTEGER NOT NULL,
    topic_id       INTEGER NOT NULL DEFAULT 0,
    coverage_kind  TEXT NOT NULL,
    status         TEXT NOT NULL,
    fetched_at     INTEGER,
    checkpoint     TEXT,
    last_error     TEXT,
    next_retry_at  INTEGER,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (target_user_id, dialog_id, topic_id, coverage_kind)
) WITHOUT ROWID
"""

_TRACE_COVERAGE_TARGET_STATUS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_trace_coverage_target_status
ON trace_coverage_fragments(target_user_id, status, next_retry_at)
"""

# ---------------------------------------------------------------------------
# DDL for v23: per-peer self-search substrate tables (Phase 53)
#
# activity_dialog_state is the durable work/cursor table for Tier A (HotSweep)
# and Tier B (ColdBackfill) per-peer own-message sweeps. It is keyed by the
# resolved supergroup/discussion-group peer id (dialog_id). Retry/error
# bookkeeping is split per tier so a cold full-history FloodWait can NEVER
# suppress Tier-A hot sweeps (concern 5 fix).
#
# activity_channel_resolution is a second tiny table keyed by the broadcast
# channel_id (which IS known at GetFullChannelRequest flood time, before the
# linked discussion peer is resolved). It stores the durable resolver-path
# backoff so FloodWaits longer than the scheduler cadence survive daemon
# restarts (cycle-4 HIGH — concern 5 residual).
# ---------------------------------------------------------------------------

_ACTIVITY_DIALOG_STATE_DDL = """
CREATE TABLE IF NOT EXISTS activity_dialog_state (
    dialog_id           INTEGER PRIMARY KEY,
                        -- the -100… peer id; PK enforces D-03 dedup intrinsically
    source              TEXT NOT NULL,
                        -- enrollment origin: 'supergroup' | 'linked_chat'
    last_activity_at    INTEGER,
                        -- newest authored-activity epoch; drives Tier-A ≤30d eligibility
                        -- (populated by build_working_set from dialogs.last_message_at — plan 02)
    hot_cursor          INTEGER,
                        -- Tier-A newest-side message_id high-water mark
                        -- (NULL = never swept; HotSweep advances forward and persists max(batch_ids))
    hot_last_sync_at    INTEGER,
                        -- epoch of last successful Tier-A pass for this peer
    hot_next_retry_at   INTEGER,
                        -- Tier-A durable backoff (NULL = due now); set ONLY by HotSweep
    hot_last_error      TEXT,
                        -- sanitized Tier-A error class (no content)
    cold_offset_id      INTEGER,
                        -- Tier-B backward-walk message_id cursor
                        -- (NULL = start from newest; ColdBackfill advances downward and persists min(batch_ids))
    cold_status         TEXT NOT NULL DEFAULT 'pending',
                        -- Tier-B state: 'pending' | 'running' | 'complete' | 'covered'
    cold_next_retry_at  INTEGER,
                        -- Tier-B durable backoff (NULL = due now); set ONLY by ColdBackfill —
                        -- this is the single owner of FloodWait retry for full-history walks (concern 5)
    cold_last_error     TEXT,
                        -- sanitized Tier-B error class (no content)
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL
) WITHOUT ROWID
"""

_ACTIVITY_DIALOG_STATE_HOT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_activity_dialog_state_hot
ON activity_dialog_state(last_activity_at, hot_next_retry_at)
"""
# Tier-A selection: recency-bounded due peers
# WHERE last_activity_at >= :cutoff AND (hot_next_retry_at IS NULL OR hot_next_retry_at <= :now)

_ACTIVITY_DIALOG_STATE_COLD_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_activity_dialog_state_cold
ON activity_dialog_state(cold_status, cold_next_retry_at)
"""
# Tier-B selection excludes complete/covered peers and respects retry deadlines.


# ---------------------------------------------------------------------------
# DDL for v60: restart-safe domain cursors used by durable demand adapters.
#
# The tables remain owned by their domains.  They intentionally do not form a
# generic job/lifecycle store.
# ---------------------------------------------------------------------------

_DIALOG_FULL_RECONCILIATION_STATE_DDL = """
CREATE TABLE IF NOT EXISTS dialog_full_reconciliation_state (
    singleton       INTEGER PRIMARY KEY CHECK(singleton = 1),
    generation      INTEGER NOT NULL DEFAULT 0 CHECK(generation >= 0),
    status          TEXT NOT NULL DEFAULT 'idle' CHECK(status IN ('idle', 'in_progress')),
    offset_date     TEXT,
    offset_id       INTEGER NOT NULL DEFAULT 0,
    offset_peer     TEXT,
    started_at      INTEGER,
    observed_count  INTEGER NOT NULL DEFAULT 0 CHECK(observed_count >= 0)
)
"""

_DIALOG_FULL_RECONCILIATION_BASELINE_DDL = """
CREATE TABLE IF NOT EXISTS dialog_full_reconciliation_baseline (
    generation        INTEGER NOT NULL,
    dialog_id         INTEGER NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK(baseline_revision >= 0),
    seen              INTEGER NOT NULL DEFAULT 0 CHECK(seen IN (0, 1)),
    PRIMARY KEY(generation, dialog_id)
) WITHOUT ROWID
"""

_DIALOG_FULL_RECONCILIATION_UNSEEN_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialog_full_reconciliation_unseen
ON dialog_full_reconciliation_baseline(generation, seen, dialog_id)
"""

_DIALOGS_REVISION_TRIGGER_DDL = """
CREATE TRIGGER IF NOT EXISTS dialogs_revision_after_update
AFTER UPDATE OF archived,pinned,members,created,last_message_at,snapshot_at,hidden,needs_refresh,
                unread_mentions_count,unread_reactions_count,unread_count,unread_mark,
                unread_count_observed_at,unread_mark_observed_at,linked_chat_id,linked_chat_resolved_at,
                read_inbox_max_id,read_outbox_max_id ON dialogs
WHEN NEW.revision = OLD.revision
BEGIN
    UPDATE dialogs
       SET revision = OLD.revision + 1
     WHERE dialog_id = NEW.dialog_id;
END
"""

# The directory keeps one restartable acquisition and one small staging area.
# Completed staging is discarded at publication; this is deliberately not a
# snapshot history table.
_DIALOG_DIRECTORY_STATE_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_state (
    singleton                  INTEGER PRIMARY KEY CHECK(singleton = 1),
    account_id                 INTEGER,
    generation                 INTEGER NOT NULL CHECK(generation >= 1),
    status                     TEXT NOT NULL CHECK(status IN ('pending', 'in_progress', 'complete', 'incomplete', 'invalid')),
    ordinary_status            TEXT NOT NULL CHECK(ordinary_status IN ('pending', 'complete', 'incomplete', 'invalid')),
    pinned_main_status         TEXT NOT NULL CHECK(pinned_main_status IN ('pending', 'complete', 'incomplete', 'invalid')),
    pinned_archive_status      TEXT NOT NULL CHECK(pinned_archive_status IN ('pending', 'complete', 'incomplete', 'invalid')),
    offset_date                TEXT,
    offset_id                  INTEGER NOT NULL DEFAULT 0,
    offset_peer                TEXT,
    observation_started_at     INTEGER,
    observation_completed_at   INTEGER,
    observed_count             INTEGER NOT NULL DEFAULT 0 CHECK(observed_count >= 0),
    retry_at                   INTEGER,
    reason                     TEXT
)
"""

_DIALOG_DIRECTORY_STAGING_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_staging (
    generation          INTEGER NOT NULL,
    dialog_id           INTEGER NOT NULL,
    source              TEXT NOT NULL,
    peer_kind           TEXT NOT NULL,
    top_message         INTEGER NOT NULL,
    name                TEXT,
    type                TEXT NOT NULL,
    archived            INTEGER NOT NULL CHECK(archived IN (0, 1)),
    pinned              INTEGER NOT NULL CHECK(pinned IN (0, 1)),
    members             INTEGER,
    created             INTEGER,
    last_message_at     INTEGER,
    read_inbox_max_id   INTEGER,
    read_outbox_max_id  INTEGER,
    unread_mentions_count INTEGER,
    unread_reactions_count INTEGER,
    unread_count        INTEGER,
    unread_mark         INTEGER,
    snapshot_at         INTEGER NOT NULL,
    baseline_revision   INTEGER,
    baseline_identity_revision INTEGER,
    identity_fields_observed INTEGER NOT NULL DEFAULT 0 CHECK(identity_fields_observed BETWEEN 0 AND 7),
    username            TEXT,
    identity_observed_at INTEGER,
    identity_complete   INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1)),
    identity_source     TEXT CHECK(identity_source IN ('directory', 'realtime', 'profile', 'mixed', 'legacy') OR identity_source IS NULL),
    eligibility_category TEXT CHECK(eligibility_category IN ('contact', 'non_contact', 'bot', 'group', 'broadcast') OR eligibility_category IS NULL),
    eligibility_archived INTEGER CHECK(eligibility_archived IN (0, 1) OR eligibility_archived IS NULL),
    eligibility_unread   INTEGER CHECK(eligibility_unread IN (0, 1) OR eligibility_unread IS NULL),
    eligibility_mute_until INTEGER,
    eligibility_observed_at INTEGER,
    observation_order INTEGER,
    name_observation_order INTEGER,
    username_observation_order INTEGER,
    archived_observation_order INTEGER,
    unread_count_observation_order INTEGER,
    unread_mark_observation_order INTEGER,
    mute_until_observation_order INTEGER,
    PRIMARY KEY(generation, dialog_id)
) WITHOUT ROWID
"""

_DIALOG_FACT_OBSERVATIONS_DDL = """
CREATE TABLE IF NOT EXISTS dialog_fact_observations (
    dialog_id INTEGER NOT NULL,
    field TEXT NOT NULL,
    observation_order INTEGER NOT NULL,
    PRIMARY KEY(dialog_id,field)
)
"""

# v74: account-owned current draft projection.  Zero is reserved exclusively
# for the two optional Telegram scope dimensions; dialog and account ids remain
# non-zero canonical ids.  Tombstones retain no composition payload.
_DRAFT_CURRENT_DDL = """
CREATE TABLE IF NOT EXISTS draft_current (
    account_id                INTEGER NOT NULL CHECK(account_id != 0),
    dialog_id                 INTEGER NOT NULL CHECK(dialog_id != 0),
    top_message_id            INTEGER NOT NULL DEFAULT 0,
    subdialog_peer_id         INTEGER NOT NULL DEFAULT 0,
    state                     TEXT NOT NULL CHECK(state IN ('present', 'empty', 'cleared')),
    text                      TEXT,
    entities_json             TEXT,
    reply_to_json             TEXT,
    media_json                TEXT,
    suggested_post_json       TEXT,
    rich_message_json         TEXT,
    effect_id                 INTEGER,
    no_webpage                INTEGER CHECK(no_webpage IN (0, 1) OR no_webpage IS NULL),
    invert_media              INTEGER CHECK(invert_media IN (0, 1) OR invert_media IS NULL),
    composition_complete      INTEGER NOT NULL CHECK(composition_complete IN (0, 1)),
    source_kind               TEXT NOT NULL CHECK(source_kind IN ('realtime_present', 'realtime_empty', 'snapshot_present', 'snapshot_empty', 'snapshot_absence')),
    source_observed_at        INTEGER NOT NULL CHECK(source_observed_at >= 0),
    source_order_at           INTEGER CHECK(source_order_at IS NULL OR source_order_at >= 0),
    observation_started_at    INTEGER NOT NULL CHECK(observation_started_at >= 0),
    observation_completed_at  INTEGER NOT NULL CHECK(observation_completed_at >= 0),
    projection_revision       INTEGER NOT NULL CHECK(projection_revision >= 0),
    normalization_version     INTEGER NOT NULL CHECK(normalization_version >= 1),
    CHECK(text IS NULL OR length(text) <= 65536),
    CHECK(entities_json IS NULL OR (length(entities_json) <= 65536 AND json_valid(entities_json))),
    CHECK(reply_to_json IS NULL OR (length(reply_to_json) <= 4096 AND json_valid(reply_to_json))),
    CHECK(media_json IS NULL OR (length(media_json) <= 4096 AND json_valid(media_json))),
    CHECK(suggested_post_json IS NULL OR (length(suggested_post_json) <= 4096 AND json_valid(suggested_post_json))),
    CHECK(rich_message_json IS NULL OR (length(rich_message_json) <= 4096 AND json_valid(rich_message_json))),
    CHECK(state = 'present' OR (
        text IS NULL AND entities_json IS NULL AND reply_to_json IS NULL AND media_json IS NULL
        AND suggested_post_json IS NULL AND rich_message_json IS NULL AND effect_id IS NULL
        AND no_webpage IS NULL AND invert_media IS NULL
    )),
    PRIMARY KEY(account_id, dialog_id, top_message_id, subdialog_peer_id)
) WITHOUT ROWID
"""

_DRAFT_SYNC_STATE_DDL = """
CREATE TABLE IF NOT EXISTS draft_sync_state (
    account_id                INTEGER PRIMARY KEY CHECK(account_id != 0),
    status                    TEXT NOT NULL CHECK(status IN ('unknown', 'recovery_needed', 'recovering', 'ready', 'failed')),
    coverage_status           TEXT NOT NULL CHECK(coverage_status IN ('unknown', 'incomplete', 'complete')),
    observation_started_at    INTEGER,
    observation_completed_at  INTEGER,
    reason                    TEXT,
    source_order_floor        INTEGER CHECK(source_order_floor IS NULL OR source_order_floor >= 0),
    CHECK(observation_started_at IS NULL OR observation_started_at >= 0),
    CHECK(observation_completed_at IS NULL OR observation_completed_at >= 0),
    CHECK(reason IS NULL OR length(reason) <= 256)
) WITHOUT ROWID
"""

_DRAFT_PROJECTION_RUNTIME_DDL = """
CREATE TABLE IF NOT EXISTS draft_projection_runtime (
    singleton             INTEGER PRIMARY KEY CHECK(singleton = 1),
    account_id            INTEGER CHECK(account_id IS NULL OR account_id != 0),
    projection_revision   INTEGER NOT NULL DEFAULT 0 CHECK(projection_revision >= 0),
    recovery_due_at       INTEGER,
    recovery_claimed_at   INTEGER,
    recovery_failure_count INTEGER NOT NULL DEFAULT 0 CHECK(recovery_failure_count >= 0),
    CHECK(recovery_due_at IS NULL OR recovery_due_at >= 0),
    CHECK(recovery_claimed_at IS NULL OR recovery_claimed_at >= 0)
)
"""

_DRAFT_ORDER_UNCERTAINTY_DDL = """
CREATE TABLE IF NOT EXISTS draft_order_uncertainty (
    account_id          INTEGER NOT NULL CHECK(account_id != 0),
    dialog_id           INTEGER NOT NULL CHECK(dialog_id != 0),
    top_message_id     INTEGER NOT NULL DEFAULT 0,
    subdialog_peer_id  INTEGER NOT NULL DEFAULT 0,
    observed_at        INTEGER NOT NULL CHECK(observed_at >= 0),
    PRIMARY KEY(account_id, dialog_id, top_message_id, subdialog_peer_id)
) WITHOUT ROWID
"""

_DIALOGS_V78_DDL = """
CREATE TABLE dialogs_v78 (
    dialog_id INTEGER PRIMARY KEY, name TEXT, type TEXT,
    archived INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
    members INTEGER, created INTEGER, last_message_at INTEGER, snapshot_at INTEGER,
    hidden INTEGER NOT NULL DEFAULT 0, needs_refresh INTEGER NOT NULL DEFAULT 0,
    unread_mentions_count INTEGER NOT NULL DEFAULT 0, unread_reactions_count INTEGER NOT NULL DEFAULT 0,
    unread_count INTEGER, unread_mark INTEGER, unread_count_observed_at INTEGER,
    unread_mark_observed_at INTEGER, linked_chat_id INTEGER, linked_chat_resolved_at INTEGER,
    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
    read_inbox_max_id INTEGER, read_outbox_max_id INTEGER, username TEXT,
    identity_observed_at INTEGER,
    identity_complete INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1)),
    identity_source TEXT CHECK(identity_source IN ('directory','realtime','profile','mixed','legacy') OR identity_source IS NULL),
    identity_revision INTEGER NOT NULL DEFAULT 0 CHECK(identity_revision >= 0)
)
"""

_DIALOG_DIRECTORY_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_facts (
    dialog_id   INTEGER PRIMARY KEY,
    category    TEXT CHECK(category IN ('contact', 'non_contact', 'bot', 'group', 'broadcast') OR category IS NULL),
    archived    INTEGER CHECK(archived IN (0, 1) OR archived IS NULL),
    unread      INTEGER CHECK(unread IN (0, 1) OR unread IS NULL),
    mute_until  INTEGER,
    observed_at INTEGER
) WITHOUT ROWID
"""

_DIALOG_DIRECTORY_BASELINE_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_baseline (
    generation        INTEGER NOT NULL,
    dialog_id         INTEGER NOT NULL,
    baseline_revision INTEGER NOT NULL CHECK(baseline_revision >= 0),
    baseline_identity_revision INTEGER NOT NULL DEFAULT 0 CHECK(baseline_identity_revision >= 0),
    seen              INTEGER NOT NULL DEFAULT 0 CHECK(seen IN (0, 1)),
    PRIMARY KEY(generation, dialog_id)
) WITHOUT ROWID
"""

_DIALOG_DIRECTORY_PINS_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_pins (
    generation INTEGER NOT NULL,
    folder_id  INTEGER NOT NULL CHECK(folder_id IN (0, 1)),
    dialog_id  INTEGER NOT NULL,
    position   INTEGER NOT NULL CHECK(position >= 0),
    PRIMARY KEY(generation, folder_id, dialog_id)
) WITHOUT ROWID
"""

_DIALOG_DIRECTORY_UNSEEN_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_dialog_directory_unseen
ON dialog_directory_baseline(generation, seen, dialog_id)
"""

_DIALOG_DIRECTORY_PUBLICATION_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_publication (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    account_id INTEGER,
    generation INTEGER,
    observation_started_at INTEGER,
    observation_completed_at INTEGER
)
"""

_DIALOG_DIRECTORY_PUBLISHED_PINS_DDL = """
CREATE TABLE IF NOT EXISTS dialog_directory_published_pins (
    folder_id INTEGER NOT NULL CHECK(folder_id IN (0, 1)),
    dialog_id INTEGER NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    PRIMARY KEY(folder_id, dialog_id)
) WITHOUT ROWID
"""

_TELEGRAM_FOLDER_RULES_DDL = """
CREATE TABLE IF NOT EXISTS telegram_folder_rules (
    namespace       TEXT NOT NULL,
    folder_id       INTEGER NOT NULL,
    title           TEXT NOT NULL,
    rule_kind       TEXT NOT NULL CHECK(rule_kind IN ('filter', 'chatlist', 'default')),
    source_position INTEGER NOT NULL CHECK(source_position >= 0),
    rule_json       TEXT NOT NULL,
    PRIMARY KEY(namespace, folder_id)
) WITHOUT ROWID
"""

_TELEGRAM_FOLDER_MEMBERS_DDL = """
CREATE TABLE IF NOT EXISTS telegram_folder_local_members (
    namespace    TEXT NOT NULL,
    folder_id    INTEGER NOT NULL,
    dialog_id    INTEGER NOT NULL,
    state        TEXT NOT NULL CHECK(state IN ('present', 'unknown')),
    pin_position INTEGER CHECK(pin_position >= 0),
    PRIMARY KEY(namespace, folder_id, dialog_id)
) WITHOUT ROWID
"""

_TELEGRAM_FOLDER_PROJECTION_STATE_DDL = """
CREATE TABLE IF NOT EXISTS telegram_folder_projection_state (
    singleton                    INTEGER PRIMARY KEY CHECK(singleton = 1),
    account_id                   INTEGER,
    canonical_generation         INTEGER,
    accepted_rule_token          TEXT,
    rule_observation_started_at  INTEGER,
    completed_at                 INTEGER,
    canonical_observed_at        INTEGER,
    next_mute_expiry             INTEGER,
    coverage_status              TEXT NOT NULL DEFAULT 'unavailable' CHECK(coverage_status IN ('complete', 'unavailable')),
    last_attempt_at              INTEGER,
    last_outcome                 TEXT,
    next_retry_at                INTEGER,
    consecutive_failures         INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_failures >= 0)
)
"""

_TELEGRAM_FOLDER_PENDING_OBSERVATION_DDL = """
CREATE TABLE IF NOT EXISTS telegram_folder_pending_observation (
    singleton   INTEGER PRIMARY KEY CHECK(singleton = 1),
    token       TEXT NOT NULL,
    started_at  INTEGER NOT NULL,
    rules_json  TEXT NOT NULL
)
"""

_DELTA_ACCESS_RECOVERY_STATE_DDL = """
CREATE TABLE IF NOT EXISTS delta_access_recovery_state (
    dialog_id          INTEGER PRIMARY KEY,
    stage              TEXT NOT NULL CHECK(stage = 'gap_fill'),
    total_messages     INTEGER,
    probe_succeeded_at INTEGER NOT NULL,
    retry_at           INTEGER,
    updated_at         INTEGER NOT NULL
) WITHOUT ROWID
"""

_DELTA_ACCESS_RECOVERY_DUE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_delta_access_recovery_due
ON delta_access_recovery_state(retry_at, probe_succeeded_at, dialog_id)
"""

_DELTA_ACCESS_RECOVERY_CLEAR_TRIGGER_DDL = """
CREATE TRIGGER IF NOT EXISTS synced_dialogs_clear_access_recovery
AFTER UPDATE OF status ON synced_dialogs
WHEN NEW.status = 'access_lost'
BEGIN
    DELETE FROM delta_access_recovery_state WHERE dialog_id = NEW.dialog_id;
END
"""

_ENTITY_PROFILE_REFRESH_STATE_V60_DDL = """
CREATE TABLE entity_profile_refresh_state (
    entity_id          INTEGER PRIMARY KEY,
    status             TEXT NOT NULL CHECK(status IN ('failed', 'pending', 'rejected')),
    retry_at           INTEGER,
    reason             TEXT,
    updated_at         INTEGER NOT NULL,
    next_section       TEXT NOT NULL DEFAULT 'full_profile' CHECK(next_section IN (
        'full_profile', 'common_chats', 'contact_overlap', 'avatar_history', 'personal_channel'
    )),
    acquisition_cursor INTEGER NOT NULL DEFAULT 0 CHECK(acquisition_cursor >= 0)
) WITHOUT ROWID
"""

_ENTITY_PROFILE_REFRESH_STATE_V61_DDL = """
CREATE TABLE entity_profile_refresh_state (
    entity_id          INTEGER PRIMARY KEY,
    status             TEXT NOT NULL CHECK(status IN ('failed', 'pending', 'rejected', 'complete')),
    retry_at           INTEGER,
    reason             TEXT,
    updated_at         INTEGER NOT NULL,
    next_section       TEXT NOT NULL DEFAULT 'full_profile' CHECK(next_section IN (
        'full_profile', 'common_chats', 'contact_overlap', 'avatar_history', 'personal_channel'
    )),
    acquisition_cursor INTEGER NOT NULL DEFAULT 0 CHECK(acquisition_cursor >= 0),
    generation         INTEGER NOT NULL DEFAULT 0 CHECK(generation >= 0),
    started_at         INTEGER,
    pair_eligible      INTEGER NOT NULL DEFAULT 0 CHECK(pair_eligible IN (0, 1)),
    follow_up_required INTEGER NOT NULL DEFAULT 0 CHECK(follow_up_required IN (0, 1)),
    profile_revision   INTEGER NOT NULL DEFAULT 0 CHECK(profile_revision >= 0)
) WITHOUT ROWID
"""

# ---------------------------------------------------------------------------
# DDL for v24: linked-chat columns on dialogs (Phase 54)
#
# Two NULL-able columns are added to dialogs to promote linked-chat resolution
# from the polled entity_details cache to a first-class, event-maintained
# contract:
#
#   linked_chat_id INTEGER NULL
#     The discussion group's -100… peer id.  NULL means "no linked chat exists".
#     A NOT NULL value is the canonical answer; resolver (plan 02) normalises the
#     id to -100… form via Telethon's get_peer_id(PeerChannel(…)) before writing.
#
#   linked_chat_resolved_at INTEGER NULL
#     Unix-seconds timestamp of the last authoritative answer received from
#     GetFullChannelRequest or an UpdateChannel event.
#     NULL = never asked → resolver cold path must fire on next access.
#     NOT NULL = authoritative answer on record; linked_chat_id may still be NULL
#               (meaning: we asked, and the channel has no discussion group).
# ---------------------------------------------------------------------------

_DIALOGS_V24_ADD_LINKED_CHAT_ID = "ALTER TABLE dialogs ADD COLUMN linked_chat_id INTEGER"

_DIALOGS_V24_ADD_LINKED_CHAT_RESOLVED_AT = "ALTER TABLE dialogs ADD COLUMN linked_chat_resolved_at INTEGER"

_DIALOGS_V24_BACKFILL_LINKED_CHAT = """
UPDATE dialogs
SET linked_chat_id = (
        SELECT json_extract(ed.detail_json, '$.linked_chat_id')
        FROM entity_details ed
        JOIN entities e ON e.id = ed.entity_id
        WHERE ed.entity_id = dialogs.dialog_id
          AND e.type = 'channel'
          AND json_type(ed.detail_json, '$.linked_chat_id') IS NOT NULL
    ),
    linked_chat_resolved_at = (
        SELECT ed.fetched_at
        FROM entity_details ed
        JOIN entities e ON e.id = ed.entity_id
        WHERE ed.entity_id = dialogs.dialog_id
          AND e.type = 'channel'
          AND json_type(ed.detail_json, '$.linked_chat_id') IS NOT NULL
    )
WHERE dialogs.type = 'channel'
  AND EXISTS (
        SELECT 1 FROM entity_details ed
        JOIN entities e ON e.id = ed.entity_id
        WHERE ed.entity_id = dialogs.dialog_id
          AND e.type = 'channel'
          AND json_type(ed.detail_json, '$.linked_chat_id') IS NOT NULL
    )
"""

_ENTITY_DETAILS_V24_STRIP_LINKED_CHAT = """
UPDATE entity_details
SET detail_json = json_remove(detail_json, '$.linked_chat_id')
WHERE entity_id IN (SELECT id FROM entities WHERE type = 'channel')
  AND json_type(detail_json, '$.linked_chat_id') IS NOT NULL
"""

_DROP_ACTIVITY_CHANNEL_RESOLUTION = "DROP TABLE IF EXISTS activity_channel_resolution"

# ---------------------------------------------------------------------------
# v25 (Bug #1 orphan own_only fix): one-shot backfill of thin dialogs rows.
#
# Phase 53's enroll_activity_dialog wrote only synced_dialogs(status='own_only')
# + activity_dialog_state, never a dialogs row. Result: ~88 of 192 own_only peers
# have no dialogs row and surface as raw numeric IDs in get_my_recent_activity.
#
# This INSERT...SELECT materialises a thin dialogs row (needs_refresh=1, name NULL)
# for every own_only peer lacking one. INSERT OR IGNORE is belt-and-suspenders: the
# WHERE d.dialog_id IS NULL already excludes resolved peers, and OR IGNORE guarantees
# no clobber of name/type/needs_refresh even under a concurrent enroll. The existing
# DialogReconciler.run_light_pass (WHERE needs_refresh=1 AND hidden=0) fills
# name/type/members/created on its hourly cycle — no new resolution machinery.
# ---------------------------------------------------------------------------

_DIALOGS_V25_BACKFILL_ORPHAN_OWN_ONLY = """
INSERT OR IGNORE INTO dialogs
    (dialog_id, needs_refresh, snapshot_at, archived, pinned, hidden,
     unread_mentions_count, unread_reactions_count)
SELECT s.dialog_id, 1, strftime('%s','now'), 0, 0, 0, 0, 0
FROM synced_dialogs s
LEFT JOIN dialogs d ON d.dialog_id = s.dialog_id
WHERE s.status = 'own_only' AND d.dialog_id IS NULL
"""

_OWN_ONLY_DIALOGS_DDL = """
CREATE TABLE IF NOT EXISTS own_only_dialogs (
    dialog_id       INTEGER PRIMARY KEY,
    inclusion_basis TEXT NOT NULL,
    updated_at      INTEGER NOT NULL
)
"""

# ---------------------------------------------------------------------------
# v27: scheduled-message mirror
#
# Scheduled message IDs belong to a queue-local sequence and must never share
# the sent-history table.  The table intentionally has no FTS, unread, or
# message-version companion.  Rows are retained after leaving the queue as
# evidence; only message_state='scheduled' is visible to explicit scheduled
# read paths.
# ---------------------------------------------------------------------------

_SCHEDULED_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS scheduled_messages (
    dialog_id                   INTEGER NOT NULL,
    message_id                  INTEGER NOT NULL,
    scheduled_at                INTEGER,
    text                        TEXT,
    sender_id                   INTEGER,
    sender_first_name           TEXT,
    media_description           TEXT,
    reply_to_msg_id             INTEGER,
    forum_topic_id              INTEGER,
    edit_date                   INTEGER,
    grouped_id                  INTEGER,
    reply_to_peer_id            INTEGER,
    out                         INTEGER NOT NULL DEFAULT 1,
    is_service                  INTEGER NOT NULL DEFAULT 0,
    post_author                 TEXT,
    schedule_repeat_period     INTEGER,
    message_state               TEXT NOT NULL DEFAULT 'scheduled'
                                CHECK (message_state IN ('scheduled', 'unknown_missing', 'cancelled', 'published')),
    visibility                  TEXT NOT NULL DEFAULT 'author_only'
                                CHECK (visibility IN ('author_only', 'chat_visible', 'unknown')),
    unpublished                 INTEGER NOT NULL DEFAULT 1 CHECK (unpublished IN (0, 1)),
    unseen                      INTEGER NOT NULL DEFAULT 1 CHECK (unseen IN (0, 1)),
    publication_hint_message_id INTEGER,
    published_message_id        INTEGER,
    publication_verified_at     INTEGER,
    published_at                INTEGER,
    deleted_at                  INTEGER,
    first_seen_at               INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

# v28: daemon-owned Telegram event facts. Aggregate reaction counters remain in
# message_reactions; these side tables retain individual reaction observations
# and the checked/available state of outbox read-date probes independently of
# message rows, so legacy/custom read projections remain compatible.
_MESSAGE_REACTION_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS message_reaction_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    dialog_id   INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    reactor_id  INTEGER,
    emoji       TEXT NOT NULL,
    reacted_at  INTEGER,
    fetched_at  INTEGER NOT NULL
)
"""

_MESSAGE_REACTION_EVENTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_message_reaction_events_message
ON message_reaction_events(dialog_id, message_id, fetched_at)
"""

_MESSAGE_REACTION_EVENT_STATUS_DDL = """
CREATE TABLE IF NOT EXISTS message_reaction_event_status (
    dialog_id     INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    checked_at    INTEGER NOT NULL,
    status        TEXT NOT NULL,
    returned_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

_MESSAGE_REACTION_AGGREGATE_STATE_DDL = """
CREATE TABLE IF NOT EXISTS message_reaction_aggregate_state (
    dialog_id             INTEGER NOT NULL,
    message_id            INTEGER NOT NULL,
    generation            INTEGER NOT NULL CHECK (generation >= 1),
    observed_at           INTEGER NOT NULL,
    observation_sequence  INTEGER NOT NULL CHECK (observation_sequence >= 1),
    source                TEXT NOT NULL CHECK (source IN ('legacy', 'background', 'history', 'delta', 'realtime_message', 'message_edit', 'raw_update')),
    source_rank           INTEGER NOT NULL CHECK (source_rank >= 0),
    aggregate_row_count   INTEGER NOT NULL CHECK (aggregate_row_count >= 0),
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

_MESSAGE_REACTION_OBSERVATION_COUNTER_DDL = """
CREATE TABLE IF NOT EXISTS message_reaction_observation_counter (
    singleton     INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_sequence INTEGER NOT NULL CHECK (next_sequence >= 0)
) WITHOUT ROWID
"""

_MESSAGE_REACTION_DETAIL_DUE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_message_reaction_detail_due
ON message_reaction_event_status(status, next_attempt_at, aggregate_generation)
"""

_REACTION_DETAIL_PACING_STATE_DDL = """
CREATE TABLE IF NOT EXISTS reaction_detail_pacing_state (
    singleton         INTEGER PRIMARY KEY CHECK (singleton = 1),
    window_started_at INTEGER NOT NULL CHECK (window_started_at >= 0),
    release_at        INTEGER NOT NULL CHECK (release_at >= 0),
    claimed_pages     INTEGER NOT NULL DEFAULT 0 CHECK (claimed_pages >= 0),
    started_pages     INTEGER NOT NULL DEFAULT 0 CHECK (started_pages >= 0),
    CHECK (started_pages <= claimed_pages)
) WITHOUT ROWID
"""

_MESSAGE_READ_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS message_read_facts (
    dialog_id      INTEGER NOT NULL,
    message_id     INTEGER NOT NULL,
    read_at        INTEGER,
    checked_at     INTEGER NOT NULL,
    status         TEXT NOT NULL,
    reason         TEXT NOT NULL CHECK (reason IN (
        'resolved', 'date_omitted', 'message_not_read_yet', 'flood_wait',
        'transient', 'message_too_old', 'privacy_restricted',
        'not_mutual_contact', 'invalid_target', 'access_lost'
    )),
    next_attempt_at INTEGER,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID
"""

_MESSAGE_READ_FACTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_message_read_facts_checked
ON message_read_facts(dialog_id, checked_at)
"""

_READ_DATE_EXPIRY_STATE_DDL = """
CREATE TABLE IF NOT EXISTS read_date_expiry_state (
    singleton                INTEGER PRIMARY KEY CHECK (singleton = 1),
    expired_through_sent_at  INTEGER,
    observed_at              INTEGER,
    witness_dialog_id        INTEGER,
    witness_message_id       INTEGER
) WITHOUT ROWID
"""

_MESSAGE_READ_FACTS_NEXT_ATTEMPT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_message_read_facts_next_attempt
ON message_read_facts(dialog_id, next_attempt_at)
WHERE next_attempt_at IS NOT NULL
"""

_SCHEDULED_MESSAGES_ACTIVE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_scheduled_messages_active
ON scheduled_messages(dialog_id, scheduled_at)
WHERE message_state = 'scheduled'
"""

_SCHEDULED_MESSAGES_STATE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_scheduled_messages_state_updated
ON scheduled_messages(message_state, updated_at)
"""

_SCHEDULED_MESSAGES_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS scheduled_messages_fts "
    "USING fts5(dialog_id UNINDEXED, message_id UNINDEXED, stemmed_text, "
    "tokenize='unicode61')"
)

_SCHEDULED_SYNC_STATE_DDL = """
CREATE TABLE IF NOT EXISTS scheduled_sync_state (
    key             TEXT PRIMARY KEY,
    next_retry_at   INTEGER,
    last_snapshot_at INTEGER,
    last_error      TEXT
)
"""

_SCHEDULED_SYNC_STATE_SEED = """
INSERT OR IGNORE INTO scheduled_sync_state (key) VALUES ('account')
"""

_SCHEDULED_RECONCILIATION_STATE_DDL = """
CREATE TABLE IF NOT EXISTS scheduled_reconciliation_state (
    dialog_id             INTEGER PRIMARY KEY,
    repair_due_at         INTEGER,
    discovery_due_at      INTEGER NOT NULL,
    dirty_since           INTEGER,
    dirty_generation      INTEGER NOT NULL DEFAULT 0 CHECK(dirty_generation >= 0),
    -- Retained for compatibility with the first unreleased v59 shape.  It is
    -- an audit timestamp, not a scheduling input.
    updated_at            INTEGER NOT NULL,
    CHECK(dirty_since IS NULL OR repair_due_at IS NOT NULL)
) WITHOUT ROWID
"""

_SCHEDULED_RECONCILIATION_REPAIR_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_scheduled_reconciliation_repair_due
ON scheduled_reconciliation_state(repair_due_at, dialog_id)
WHERE repair_due_at IS NOT NULL
"""

_SCHEDULED_RECONCILIATION_DISCOVERY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_scheduled_reconciliation_discovery_due
ON scheduled_reconciliation_state(discovery_due_at, dialog_id)
"""

# v37: durable media-fact hydration scheduling.  The queue identity includes
# the fact kind so future hydration workers can use separate policies without
# introducing another table or a nullable discriminator.
_HYDRATION_JOBS_V37_DDL = """
CREATE TABLE IF NOT EXISTS hydration_jobs (
    kind       TEXT NOT NULL,
    dialog_id  INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    due_at     INTEGER NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, dialog_id, message_id)
) WITHOUT ROWID
"""

_HYDRATION_JOBS_V37_DUE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_hydration_jobs_due
ON hydration_jobs(due_at, kind, dialog_id, message_id)
"""

# v40: exactly two service classes. Newly observed or explicitly requested
# work is foreground; the migration-created historical remainder is backfill.
_HYDRATION_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS hydration_jobs (
    kind       TEXT NOT NULL,
    dialog_id  INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    due_at     INTEGER NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    priority   INTEGER NOT NULL DEFAULT 0 CHECK (priority IN (0, 1)),
    message_sent_at INTEGER NOT NULL DEFAULT 0,
    terminal   INTEGER NOT NULL DEFAULT 0 CHECK (terminal IN (0, 1)),
    PRIMARY KEY (kind, dialog_id, message_id)
) WITHOUT ROWID
"""

_HYDRATION_JOBS_SCHEDULE_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_hydration_jobs_schedule
ON hydration_jobs(kind, terminal, priority DESC, message_sent_at DESC, due_at, dialog_id, message_id)
"""

_VOICE_TRANSCRIPTION_REPAIR_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_voice_undeleted_sent
ON messages(sent_at DESC, dialog_id, message_id)
WHERE media_kind = 'voice' AND is_deleted = 0
"""

_TRANSCRIBABLE_TRANSCRIPTION_REPAIR_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_transcribable_undeleted_sent
ON messages(sent_at DESC, dialog_id, message_id)
WHERE is_deleted = 0 AND json_valid(media_payload)
  AND json_type(CASE WHEN json_valid(media_payload) THEN media_payload ELSE '{}' END) = 'object'
  AND (media_kind = 'voice'
       OR (media_kind = 'video'
           AND json_type(CASE WHEN json_valid(media_payload) THEN media_payload ELSE '{}' END, '$.round_message') = 'true'))
"""

_MEDIA_METADATA_UNRESOLVED_CONTACT_OTHER_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_media_unresolved_contact_other
ON messages(sent_at DESC, dialog_id, message_id)
WHERE is_deleted = 0 AND media_kind IN ('contact', 'other') AND media_payload = '{}'
"""

_MEDIA_METADATA_UNRESOLVED_VIDEO_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_messages_media_unresolved_video
ON messages(sent_at DESC, dialog_id, message_id)
WHERE is_deleted = 0 AND media_kind = 'video' AND json_valid(media_payload)
  AND json_type(media_payload) = 'object'
  AND json_type(media_payload, '$.round_message') IS NULL
"""

_HYDRATION_JOBS_SEED_SQL = """
INSERT OR IGNORE INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts)
SELECT 'media_metadata', m.dialog_id, m.message_id, CAST(strftime('%s', 'now') AS INTEGER), 0
FROM messages m
JOIN synced_dialogs sd ON sd.dialog_id = m.dialog_id
JOIN full_history_enrollment fhe ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1
WHERE sd.status IN ('syncing', 'synced')
  AND m.is_deleted = 0 AND m.media_kind IN ('contact', 'other') AND m.media_payload = '{}'
"""

_TRANSCRIPTION_HYDRATION_JOBS_SEED_SQL = """
INSERT OR IGNORE INTO hydration_jobs(kind, dialog_id, message_id, due_at, attempts, priority, message_sent_at)
SELECT 'transcription', m.dialog_id, m.message_id, CAST(strftime('%s', 'now') AS INTEGER), 0, 0, m.sent_at
FROM messages m
JOIN synced_dialogs sd ON sd.dialog_id = m.dialog_id
JOIN full_history_enrollment fhe ON fhe.dialog_id = sd.dialog_id AND fhe.enabled = 1
LEFT JOIN message_transcriptions mt ON mt.dialog_id = m.dialog_id AND mt.message_id = m.message_id
WHERE sd.status IN ('syncing', 'synced')
  AND m.is_deleted = 0 AND m.media_kind = 'voice' AND mt.message_id IS NULL
"""


# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


def _open_sync_db(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection to sync.db with busy_timeout=10s policy."""
    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    else:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    # Enable FK enforcement on every connection. SQLite defaults foreign_keys
    # to OFF per connection; without this the entity_details ON DELETE CASCADE
    # added in v16 silently does nothing in production.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def open_sync_db_reader(db_path: Path) -> sqlite3.Connection:
    """Open sync.db read-only for MCP server process.

    Returns a connection that can SELECT but raises OperationalError on any write.
    Caller is responsible for closing the connection.
    """
    return _open_sync_db(db_path, read_only=True)


def read_connected_account(db_path: Path) -> tuple[int, str | None, str | None] | None:
    """Return the synced account's id, name and username, or None when they are not stored or readable."""
    try:
        with closing(open_sync_db_reader(db_path)) as conn:
            return cast(
                tuple[int, str | None, str | None] | None,
                conn.execute(
                    "SELECT e.id, e.name, e.username FROM dialog_directory_publication AS p "
                    "JOIN entities AS e ON e.id = p.account_id"
                ).fetchone(),
            )
    except sqlite3.Error as exc:
        logger.warning("could not read the connected account from sync.db: %s", exc)
        return None


def open_runtime_sync_db(db_path: Path) -> sqlite3.Connection:
    """Open an initialized archive with writes restricted to owned units."""
    conn = _open_sync_db(db_path)
    try:
        enable_runtime_writes(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def load_account_cooldown_until_utc(conn: sqlite3.Connection) -> float | None:
    """Load the persisted finite account cooldown as a Unix UTC deadline."""
    row = cast(
        tuple[object | None] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key = ?", (_ACCOUNT_COOLDOWN_UNTIL_UTC_KEY,)).fetchone(),
    )
    if row is None or row[0] is None:
        return None
    try:
        deadline = float(cast(str | bytes | int | float, row[0]))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid persisted Telegram account cooldown deadline") from exc
    if not math.isfinite(deadline) or deadline < 0:
        raise ValueError("invalid persisted Telegram account cooldown deadline")
    return deadline


def load_rpc_safety_record(conn: sqlite3.Connection) -> str | None:
    """Load the exact durable Telegram RPC safety record encoding."""
    row = cast(
        tuple[object] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key = ?", (_RPC_SAFETY_RECORD_KEY,)).fetchone(),
    )
    if row is None:
        return None
    if not isinstance(row[0], str):
        raise ValueError("persisted Telegram RPC safety record is not text")
    return row[0]


def load_rpc_safety_owners(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    """Return canonical directory and update-delivery account owners."""
    directory = cast(
        tuple[int | None] | None,
        conn.execute("SELECT account_id FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    delivery = cast(
        tuple[int | None] | None, conn.execute("SELECT account_id FROM update_delivery WHERE singleton=1").fetchone()
    )
    return (None if directory is None else directory[0], None if delivery is None else delivery[0])


def _validate_rpc_safety_scope_fields(scope: dict[object, object]) -> int | None:
    dc_id = scope.get("dc_id")
    key_id = scope.get("key_id")
    account_id = scope.get("account_id")
    if type(dc_id) is not int or dc_id <= 0:
        raise ValueError("invalid Telegram RPC safety record scope")
    if any(identity is not None and (type(identity) is not int or identity <= 0) for identity in (key_id, account_id)):
        raise ValueError("invalid Telegram RPC safety record scope")
    return cast(int | None, account_id)


def _validate_rpc_safety_transition(record: dict[str, object], account_id: int | None) -> int | None:
    transition = record.get("transition")
    expected_account = transition.get("expected_account") if isinstance(transition, dict) else None
    if expected_account is not None and (type(expected_account) is not int or expected_account <= 0):
        raise ValueError("invalid Telegram RPC safety transition owner")
    if account_id is not None and expected_account is not None and account_id != expected_account:
        raise ValueError("Telegram RPC safety transition owner conflicts with scope")
    return cast(int | None, expected_account)


def _validate_rpc_safety_scope(record: dict[str, object]) -> tuple[int | None, int | None]:
    scope = record.get("scope")
    if not isinstance(scope, dict) or scope.get("stage") not in {"key_pending", "transport_only", "verified"}:
        raise ValueError("invalid Telegram RPC safety record scope")
    account_id = _validate_rpc_safety_scope_fields(cast(dict[object, object], scope))
    return account_id, _validate_rpc_safety_transition(record, account_id)


def _validate_rpc_safety_floor(floor: object) -> float:
    if not isinstance(floor, dict) or not isinstance(floor.get("boot_id"), str):
        raise ValueError("invalid Telegram RPC safety record floor")
    until_utc = floor.get("until_utc")
    for field in ("until_monotonic", "until_utc", "remaining_seconds"):
        number = floor.get(field)
        if (
            isinstance(number, bool)
            or not isinstance(number, (int, float))
            or not math.isfinite(float(number))
            or number < 0
        ):
            raise ValueError("invalid Telegram RPC safety record floor")
    return float(cast(int | float, until_utc))


def _validate_rpc_safety_record(value: str) -> tuple[int | None, float]:
    try:
        record = cast(object, json.loads(value))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid Telegram RPC safety record JSON") from exc
    if (
        not isinstance(record, dict)
        or type(record.get("version")) is not int
        or record["version"] not in {1, 2, 3, _RPC_SAFETY_RECORD_VERSION}
    ):
        raise ValueError("invalid Telegram RPC safety record version")
    account_id, expected_account = _validate_rpc_safety_scope(cast(dict[str, object], record))
    floor_utc = _validate_rpc_safety_floor(record.get("floor"))
    if not record.get("generation") or not isinstance(record.get("generation"), str):
        raise ValueError("invalid Telegram RPC safety record generation")
    if record["version"] in {2, 3, _RPC_SAFETY_RECORD_VERSION}:
        _validate_rpc_method_episodes(record.get("methods"), version=cast(int, record["version"]))
    scope = cast(dict[str, object], record.get("scope"))
    return (account_id if scope["stage"] == "verified" else expected_account, floor_utc)


def _validate_rpc_method_episodes(value: object, *, version: int) -> None:
    if not isinstance(value, dict):
        raise ValueError("invalid Telegram RPC method episodes")
    for method, episode in value.items():
        if not isinstance(method, str) or not method or not isinstance(episode, dict):
            raise ValueError("invalid Telegram RPC method episode")
        _validate_rpc_method_episode(episode, version=version)


def _validate_rpc_method_episode(episode: dict[object, object], *, version: int) -> None:
    fields = {"generation", "consecutive_actual_floods", "floor", "claim"}
    if set(episode) not in (
        fields,
        fields | {"state"},
        fields | {"consecutive_read_budget_failures"},
        fields | {"state", "consecutive_read_budget_failures"},
    ):
        raise ValueError("invalid Telegram RPC method episode fields")
    if ("consecutive_read_budget_failures" in episode) != (version >= _RPC_SAFETY_RECORD_VERSION):
        raise ValueError("invalid Telegram RPC method episode version")
    _validate_rpc_safety_floor(episode.get("floor"))
    _validate_rpc_method_counters(episode)
    _validate_rpc_method_claim(episode["claim"])


def _validate_rpc_method_counters(episode: dict[object, object]) -> None:
    count = episode.get("consecutive_actual_floods")
    read_count = episode.get("consecutive_read_budget_failures", 0)
    if type(count) is not int or type(read_count) is not int or count < 0 or read_count < 0:
        raise ValueError("invalid Telegram RPC method failure counters")
    state = episode.get("state", "live")
    if state not in {"live", "recovered"}:
        raise ValueError("invalid Telegram RPC method episode state")
    _validate_rpc_method_identity(episode, count + read_count, state)
    if state == "recovered" and (count != 0 or read_count != 0 or episode["claim"] is not None):
        raise ValueError("invalid recovered Telegram RPC method episode")


def _validate_rpc_method_identity(episode: dict[object, object], count: object, state: object) -> None:
    if (
        type(count) is not int
        or count < (1 if state == "live" else 0)
        or not isinstance(episode.get("generation"), str)
        or not episode["generation"]
    ):
        raise ValueError("invalid Telegram RPC method episode identity")


def _validate_rpc_method_claim(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {"attempt_id", "run"}:
        raise ValueError("invalid Telegram RPC method recovery claim")
    if any(not isinstance(value[k], str) or not value[k] for k in ("attempt_id", "run")):
        raise ValueError("invalid Telegram RPC method recovery owner")


def save_rpc_safety_record(conn: sqlite3.Connection, expected: str | None, value: str) -> None:
    """CAS-write the encoded safety record and atomically preserve its UTC cooldown floor."""
    if not isinstance(value, str):
        raise ValueError("Telegram RPC safety record must be text")
    account_id, floor_utc = _validate_rpc_safety_record(value)
    with write_transaction(conn):
        current = load_rpc_safety_record(conn)
        if current != expected:
            raise ValueError("stale Telegram RPC safety record")
        if account_id is not None:
            owners = load_rpc_safety_owners(conn)
            if any(owner is not None and owner != account_id for owner in owners):
                raise ValueError("Telegram RPC safety account conflicts with canonical owner")
        legacy_row = cast(
            tuple[object] | None,
            conn.execute("SELECT value FROM daemon_state WHERE key = ?", (_ACCOUNT_COOLDOWN_UNTIL_UTC_KEY,)).fetchone(),
        )
        previous_floor = load_account_cooldown_until_utc(conn) if legacy_row is not None else None
        maximum_floor = max(floor_utc, previous_floor or 0.0)
        conn.execute(
            "INSERT INTO daemon_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_RPC_SAFETY_RECORD_KEY, value),
        )
        conn.execute(
            "INSERT INTO daemon_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_ACCOUNT_COOLDOWN_UNTIL_UTC_KEY, repr(maximum_floor)),
        )


def load_self_profile_last_success_at(conn: sqlite3.Connection) -> float | None:
    """Load the last successful account self-profile refresh epoch."""
    row = cast(
        tuple[object | None] | None,
        conn.execute("SELECT value FROM daemon_state WHERE key = ?", (_SELF_PROFILE_LAST_SUCCESS_AT_KEY,)).fetchone(),
    )
    if row is None or row[0] is None:
        return None
    try:
        completed_at = float(cast(str | bytes | int | float, row[0]))
    except TypeError, ValueError:
        logger.warning("invalid persisted self-profile success timestamp")
        return None
    if not math.isfinite(completed_at) or completed_at < 0:
        logger.warning("invalid persisted self-profile success timestamp")
        return None
    return completed_at


def save_self_profile_last_success_at(conn: sqlite3.Connection, completed_at: float) -> str:
    """Atomically persist a finite account self-profile refresh epoch."""
    if (
        isinstance(completed_at, bool)
        or not isinstance(completed_at, (int, float))
        or not math.isfinite(float(completed_at))
        or completed_at < 0
    ):
        raise ValueError("completed_at must be a finite non-negative Unix timestamp")
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO daemon_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_SELF_PROFILE_LAST_SUCCESS_AT_KEY, repr(float(completed_at))),
        )

        row = cast(
            tuple[str] | None,
            conn.execute("SELECT value FROM daemon_state WHERE key='self_profile_generation'").fetchone(),
        )
        generation = (int(row[0]) if row is not None else 0) + 1
        conn.execute(
            "INSERT INTO daemon_state(key,value) VALUES('self_profile_generation',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(generation),),
        )
        return str(generation)


# ---------------------------------------------------------------------------
# Schema migration helpers
# ---------------------------------------------------------------------------


def _schema_ready(conn: sqlite3.Connection) -> bool:
    """Return True if sync.db schema is at current version and WAL mode is active."""
    version = schema_version(
        conn,
        _CURRENT_SCHEMA_VERSION,
        {
            "synced_dialogs": frozenset({"dialog_id", "status"}),
            "messages": frozenset({"dialog_id", "message_id", "sent_at"}),
            "message_versions": frozenset({"dialog_id", "message_id", "version", "old_text", "edit_date"}),
        },
    )
    row = cast(tuple[object | None, ...] | None, conn.execute("PRAGMA journal_mode").fetchone())
    return bool(version == _CURRENT_SCHEMA_VERSION and row and str(row[0]).lower() == "wal")


def _apply_migration(
    conn: sqlite3.Connection,
    current: int,
    version: int,
    stmts: list[str],
    *,
    ignore_duplicate_column: bool = False,
) -> int:
    """Apply one migration version atomically and record it.

    When `ignore_duplicate_column=True`, each statement is executed
    individually and `OperationalError: duplicate column name` is
    silently swallowed. This is necessary for ALTER TABLE ADD COLUMN
    migrations that may re-run after a manual `DELETE FROM schema_version`
    in tests, or on databases where a partial migration already added the
    column. All other errors still propagate and roll back.
    """
    if current >= version:
        return current
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        for stmt in stmts:
            if ignore_duplicate_column:
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" in str(exc).lower():
                        logger.debug("sync_db v%d: column already exists, skipping: %s", version, exc)
                    else:
                        raise
            else:
                conn.execute(stmt)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (version,),
        )
        conn.commit()
        return version
    except Exception:
        conn.rollback()
        logger.exception("sync_db migration to version %d failed", version)
        raise


def _apply_migrations_1_to_5(conn: sqlite3.Connection, current: int) -> int:
    current = _apply_migration(
        conn,
        current,
        1,
        [
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL, applied_at INTEGER NOT NULL)",
            _SYNCED_DIALOGS_DDL,
            _MESSAGES_DDL,
            _MESSAGES_INDEX_DDL,
            _MESSAGE_VERSIONS_DDL,
        ],
    )
    current = _apply_migration(conn, current, 2, ["ALTER TABLE synced_dialogs ADD COLUMN access_lost_at INTEGER"])

    if current < _SCHEMA_VERSION_WITH_FTS:
        from .fts import MESSAGES_FTS_DDL

        current = _apply_migration(conn, current, 3, [MESSAGES_FTS_DDL])

    current = _apply_migration(
        conn,
        current,
        4,
        [
            _ENTITY_TABLE_DDL,
            _ENTITY_UPDATED_INDEX_DDL,
            _ENTITY_USERNAME_INDEX_DDL,
            _REACTION_TABLE_DDL,
            _REACTION_INDEX_DDL,
            _TOPIC_TABLE_DDL,
            _TOPIC_INDEX_DDL,
            (
                "CREATE TABLE IF NOT EXISTS message_cache ("
                "dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, sent_at INTEGER NOT NULL, "
                "text TEXT, sender_id INTEGER, sender_first_name TEXT, media_description TEXT, "
                "reply_to_msg_id INTEGER, forum_topic_id INTEGER, edit_date INTEGER, "
                "fetched_at INTEGER NOT NULL, PRIMARY KEY (dialog_id, message_id)) WITHOUT ROWID"
            ),
            "CREATE INDEX IF NOT EXISTS idx_message_cache_dialog_sent ON message_cache(dialog_id, sent_at DESC)",
        ],
    )
    return _apply_migration(conn, current, 5, [_TELEMETRY_EVENTS_DDL, _TELEMETRY_EVENTS_INDEX_DDL])


def _apply_migrations_6_to_10(conn: sqlite3.Connection, current: int) -> int:
    current = _apply_migration(
        conn,
        current,
        6,
        [
            # SQLite cannot ALTER COLUMN to drop NOT NULL — recreate with nullable name.
            """CREATE TABLE entities_new (
            id              INTEGER PRIMARY KEY,
            type            TEXT NOT NULL,
            name            TEXT,
            username        TEXT,
            name_normalized TEXT,
            updated_at      INTEGER NOT NULL
        )""",
            "INSERT INTO entities_new SELECT id, type, name, username, name_normalized, updated_at FROM entities",
            "DROP TABLE entities",
            "ALTER TABLE entities_new RENAME TO entities",
            "CREATE INDEX IF NOT EXISTS idx_entities_type_updated ON entities(type, updated_at)",
            "CREATE INDEX IF NOT EXISTS idx_entities_username ON entities(username)",
            # Backfill tombstone rows for enrolled dialogs that have no entity row yet.
            (
                "INSERT OR IGNORE INTO entities (id, type, updated_at) "
                "SELECT dialog_id, 'user', strftime('%s', 'now') "
                "FROM synced_dialogs "
                "WHERE dialog_id NOT IN (SELECT id FROM entities)"
            ),
        ],
    )

    current = _apply_migration(
        conn,
        current,
        7,
        [
            # 1. Drop dead tables
            "DROP TABLE IF EXISTS reaction_metadata",
            "DROP TABLE IF EXISTS message_cache",
            # 2. Add new columns to messages
            "ALTER TABLE messages ADD COLUMN edit_date INTEGER",
            "ALTER TABLE messages ADD COLUMN grouped_id INTEGER",
            "ALTER TABLE messages ADD COLUMN reply_to_peer_id INTEGER",
            # 3. Create message_reactions (WITHOUT ROWID -- composite PK)
            """CREATE TABLE IF NOT EXISTS message_reactions (
    dialog_id   INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    emoji       TEXT NOT NULL,
    count       INTEGER NOT NULL,
    PRIMARY KEY (dialog_id, message_id, emoji)
) WITHOUT ROWID""",
            # 4. Backfill reactions from JSON blob (runs before DROP COLUMN)
            # json_valid() + json_type() guards: skip corrupted/malformed JSON and
            # non-object shapes (arrays, scalars) that would produce bad rows.
            (
                "INSERT OR IGNORE INTO message_reactions "
                "SELECT dialog_id, message_id, j.key, CAST(j.value AS INTEGER) "
                "FROM messages, json_each(reactions) j "
                "WHERE reactions IS NOT NULL AND json_valid(reactions) "
                "AND json_type(reactions) = 'object'"
            ),
            # 5. Drop reactions column (SQLite 3.35+, confirmed 3.46.1)
            "ALTER TABLE messages DROP COLUMN reactions",
            # 6. Create message_entities
            # 5-column PK (dialog_id, message_id, offset, length, type) prevents
            # silent data loss when two entity types share the same byte offset.
            """CREATE TABLE IF NOT EXISTS message_entities (
    dialog_id   INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    offset      INTEGER NOT NULL,
    length      INTEGER NOT NULL,
    type        TEXT NOT NULL,
    value       TEXT,
    PRIMARY KEY (dialog_id, message_id, offset, length, type)
) WITHOUT ROWID""",
            # 7. Create message_forwards
            """CREATE TABLE IF NOT EXISTS message_forwards (
    dialog_id        INTEGER NOT NULL,
    message_id       INTEGER NOT NULL,
    fwd_from_peer_id INTEGER,
    fwd_from_name    TEXT,
    fwd_date         INTEGER,
    fwd_channel_post INTEGER,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID""",
            # 8. Reply-chain index
            "CREATE INDEX IF NOT EXISTS idx_messages_reply ON messages(dialog_id, reply_to_msg_id)",
        ],
    )

    current = _apply_migration(
        conn,
        current,
        8,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN read_inbox_max_id INTEGER",
            (
                "CREATE INDEX IF NOT EXISTS idx_synced_dialogs_status_read_position "
                "ON synced_dialogs(status, read_inbox_max_id)"
            ),
        ],
    )

    # v9: DM sender discriminators — direction (out) and service-flag (is_service).
    # Phase 39's "sender_id IS NULL → System" rule was over-broad for DMs;
    # these columns let the read path distinguish outgoing DMs (out=1) from
    # true service messages (is_service=1). ADD COLUMN with DEFAULT is O(1)
    # metadata in SQLite — no row rewrite on large messages tables.
    current = _apply_migration(
        conn,
        current,
        9,
        [
            "ALTER TABLE messages ADD COLUMN out INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE messages ADD COLUMN is_service INTEGER NOT NULL DEFAULT 0",
        ],
    )

    # v10: backfill out=1 for historical outgoing DM rows. Pre-v9 writes had no
    # 'out' column, so v9 DEFAULT 0 left all historical rows at out=0. In DMs
    # (dialog_id > 0), the original bug shape was "outgoing row arrives with
    # sender_id IS NULL". Incoming DM rows always carry sender_id=peer_id, so
    # NULL sender_id in a DM is a reliable marker for outgoing. Idempotent:
    # subsequent runs find no matching rows (already out=1 or already labelled).
    return _apply_migration(
        conn,
        current,
        10,
        [
            "UPDATE messages SET out = 1 WHERE out = 0 AND dialog_id > 0 AND sender_id IS NULL",
        ],
    )


def _apply_migrations_11_to_15(conn: sqlite3.Connection, current: int) -> int:
    # v11 per CONTEXT.md §Scope#4: per-message freshness side-table chosen
    # over dialog-level timestamp (Codex HIGH: slice-bounded refresh +
    # dialog-level TTL = false freshness) and over column-on-messages
    # (keeps row width stable; separation of concerns). Missing row =
    # "never freshened" — Plan 02 JIT path triggers naturally.
    current = _apply_migration(
        conn,
        current,
        11,
        [
            (
                "CREATE TABLE IF NOT EXISTS message_reactions_freshness ("
                "    dialog_id INTEGER NOT NULL, "
                "    message_id INTEGER NOT NULL, "
                "    checked_at INTEGER NOT NULL, "
                "    PRIMARY KEY (dialog_id, message_id)"
                ") WITHOUT ROWID"
            ),
        ],
    )

    # v12 (Phase 39.3 R1): outbox-side read cursor symmetric to read_inbox_max_id
    # (Phase 38). Nullable; bootstrap (Plan 02) fills existing rows from
    # GetPeerDialogs — the same API call that already populates the inbox
    # cursor, so zero additional Telegram traffic. SQLite's ALTER TABLE ADD
    # COLUMN has no IF NOT EXISTS form; idempotency is enforced by the
    # surrounding _migrate framework checking schema_version first. No
    # companion index — synced_dialogs is small (a few hundred rows); add
    # idx_synced_dialogs_status_outbox_null if it grows past a few thousand.
    current = _apply_migration(
        conn,
        current,
        12,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN read_outbox_max_id INTEGER",
        ],
    )

    # v13: store channel post author signature. Message.post_author is set when
    # a channel allows authors to sign their posts (multiple contributors). NULL
    # for all other message types. ADD COLUMN is O(1) metadata in SQLite.
    current = _apply_migration(
        conn,
        current,
        13,
        [
            "ALTER TABLE messages ADD COLUMN post_author TEXT",
        ],
    )

    # v14: own-message archive for Phase 999.1 (track group messages for replies
    # and reactions). activity_comments stores messages sent by the account owner
    # across all chats (via messages.Search global own-message query). Separate
    # from the main messages table — not FTS-indexed (not a user-searchable corpus).
    # activity_sync_state is a key/value table tracking backfill progress:
    #   backfill_complete — '1' when full history scan is done, '0' otherwise
    #   backfill_offset_id — Telegram message_id pagination anchor (exclusive upper bound)
    #   last_sync_at — Unix timestamp of most recent sync run (NULL = never run)
    current = _apply_migration(
        conn,
        current,
        14,
        [
            (
                "CREATE TABLE IF NOT EXISTS activity_comments ("
                "dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, sent_at INTEGER NOT NULL, "
                "text TEXT, reactions TEXT, reply_count INTEGER NOT NULL DEFAULT 0, "
                "last_synced_at INTEGER, PRIMARY KEY (dialog_id, message_id))"
            ),
            "CREATE INDEX IF NOT EXISTS idx_activity_comments_sent_at ON activity_comments(sent_at DESC)",
            _ACTIVITY_SYNC_STATE_DDL,
            "INSERT OR IGNORE INTO activity_sync_state (key, value) VALUES ('backfill_complete', '0')",
            "INSERT OR IGNORE INTO activity_sync_state (key, value) VALUES ('backfill_offset_id', '0')",
            "INSERT OR IGNORE INTO activity_sync_state (key, value) VALUES ('last_sync_at', NULL)",
        ],
    )

    # v15 (Phase 999.1.1): unify messages table. Merge own-only messages from
    # activity_comments into messages (with out=1), enroll orphan dialogs in
    # synced_dialogs with status='own_only', then drop activity_comments and
    # the message_cache zombie (dropped in v7 but DDL constant survived until
    # this migration removed it).
    #
    # This import leaves FTS filling to migration 85, after stable message keys
    # exist. Bootstrap completes that bounded backfill before serving reads.
    #
    # SPARSE COLUMNS NOTE (review finding, 2026-04-24):
    # activity_comments stored only 7 semantically useful columns
    # (dialog_id, message_id, sent_at, text, reactions, reply_count,
    # last_synced_at). The messages schema has ~17 columns. Migrated rows
    # therefore have NULL for sender_id, sender_first_name,
    # media_description, reply_to_msg_id, forum_topic_id, edit_date,
    # grouped_id, reply_to_peer_id, post_author. This is acceptable because
    # all migrated rows are authored by the account owner (out=1) — the
    # sender IS the user themself, which ListMessages can render as "me"
    # without looking at entities. Reactions and reply_count stored in
    # activity_comments are dropped (no destination column in messages;
    # message_reactions child table is populated only for rows ingested via
    # the canonical pipeline going forward).
    return _apply_migration(
        conn,
        current,
        15,
        [
            # 1. Bring over own-only messages that are not already in messages.
            #    activity_comments has only 4 semantically useful columns for
            #    this migration (dialog_id, message_id, sent_at, text); fill
            #    the remaining NOT NULL / defaulted columns with conservative
            #    values. out=1 is the invariant — every row from
            #    activity_comments was authored by the account owner.
            (
                "INSERT OR IGNORE INTO messages "
                "(dialog_id, message_id, sent_at, text, out, is_service, is_deleted) "
                "SELECT dialog_id, message_id, sent_at, text, 1, 0, 0 "
                "FROM activity_comments "
                "WHERE (dialog_id, message_id) NOT IN "
                "(SELECT dialog_id, message_id FROM messages)"
            ),
            # 2. Enroll own-only dialogs the FullSyncWorker never touched.
            #    INSERT OR IGNORE: never overwrites 'syncing'/'synced'/
            #    'fragment'/'access_lost'. Status only escalates.
            (
                "INSERT OR IGNORE INTO synced_dialogs (dialog_id, status) "
                "SELECT DISTINCT dialog_id, 'own_only' FROM activity_comments "
                "WHERE dialog_id NOT IN (SELECT dialog_id FROM synced_dialogs)"
            ),
            # 3. Drop activity_comments (superseded by messages WHERE out=1).
            "DROP TABLE IF EXISTS activity_comments",
            # 4. Drop message_cache zombie. It was dropped in v7 but its DDL
            #    constant survived in v4's migration stmts, so every fresh DB
            #    recreated the table. v15 makes the drop permanent.
            "DROP TABLE IF EXISTS message_cache",
        ],
    )


def _apply_migrations_16_to_20(conn: sqlite3.Connection, current: int) -> int:
    # v16 (Phase 47): entity_details sibling table for the new GetEntityInfo
    # tool. Per CONTEXT D-01: a JSON-blob cache keyed on entity_id with a
    # FETCHED_AT TTL stamp, foreign-keyed to entities(id) with ON DELETE
    # CASCADE so dropping an entity row also drops the cached detail. Mirrors
    # the message_reactions_freshness sibling-with-fetched_at precedent at v11.
    #
    # SCHEMA DISCRIMINATOR (D-02): the JSON payload itself carries a top-level
    # "schema": 1 field so future Telethon-driven shape changes are detectable
    # in code without another ALTER TABLE. The migration does NOT enforce or
    # validate this; the orchestrator (daemon_api._get_entity_info) writes it.
    #
    # CACHE-MISS SEMANTICS (D-03): entity_details rows are absent for the v6
    # backfill tombstones in entities (rows that exist for FK-target reasons
    # only). The orchestrator treats "entities row exists, entity_details row
    # missing" as a normal cache miss → live fetch + write back, NOT as an
    # error. No backfill is performed by this migration.
    #
    # FETCHED_AT INDEX (D-04): cheap to add at table creation; lets a future
    # phase implement cache eviction sweeps without a schema bump.
    current = _apply_migration(
        conn,
        current,
        16,
        [
            (
                "CREATE TABLE IF NOT EXISTS entity_details ("
                "    entity_id   INTEGER PRIMARY KEY, "
                "    detail_json TEXT NOT NULL, "
                "    fetched_at  INTEGER NOT NULL, "
                "    FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE"
                ") WITHOUT ROWID"
            ),
            "CREATE INDEX IF NOT EXISTS idx_entity_details_fetched_at ON entity_details(fetched_at)",
        ],
    )

    # v17 (Phase 40): dialogs snapshot table for v1.6 Local Mirror milestone.
    # Separate from synced_dialogs (sync machinery) and entities (sender data) — MIRROR-03.
    # Telegram-authoritative unread facts are added by v33; Phase 41 bootstrap
    # and Phase 43 reconciliation populate them, while raw event handlers keep
    # them current. NULL remains the unknown state.
    current = _apply_migration(
        conn,
        current,
        17,
        [
            _DIALOGS_DDL,
            _DIALOGS_HIDDEN_PINNED_INDEX_DDL,
            _DIALOGS_TYPE_INDEX_DDL,
            _DIALOGS_SNAPSHOT_AT_INDEX_DDL,
        ],
    )

    # v18 (Phase 41): generic key/value daemon_state table (D-01).
    # Bootstrap sweep cursor (D-02: offset_date / offset_id / offset_peer) and
    # completion flag (D-03: bootstrap_sweep_status) live here. No seed rows —
    # absence of bootstrap_sweep_status is the canonical "not run yet" state (D-04).
    current = _apply_migration(conn, current, 18, [_DAEMON_STATE_DDL])

    # v19 (Phase 42): augment topic_metadata with v1.6 forum_topics columns.
    # Plan 02 event handlers UPSERT title / icon_emoji_id / hidden here; the
    # dedicated UpdatePinnedForumTopic handler toggles pinned. Phase 45
    # ListTopics reads from this same table.
    current = _apply_migration(conn, current, 19, _TOPIC_METADATA_V19_ALTERS, ignore_duplicate_column=True)

    # v20 (Phase 43 / RECON-02): composite index gating the hourly light pass.
    # Plan 02's _SELECT_DIRTY_DIALOGS_SQL filters
    # `WHERE needs_refresh = 1 AND hidden = 0`. Without this index it is a full
    # table scan every hour; with it, the planner uses the index leftmost-prefix
    # on needs_refresh and drops the dialog count to roughly the dirty set size.
    return _apply_migration(conn, current, 20, [_DIALOGS_NEEDS_REFRESH_INDEX_DDL])


def _apply_migrations_21_to_28(conn: sqlite3.Connection, current: int) -> int:
    # v21 (Phase 51): target-specific trace coverage. synced_dialogs.status
    # describes broad dialog lifecycle; account traces need per-target,
    # per-dialog/topic coverage attempts to avoid false completeness claims.
    # topic_id=0 is reserved as the dialog-level sentinel; real forum topic ids
    # in topic_metadata are >= 1.
    current = _apply_migration(
        conn,
        current,
        21,
        [
            _TRACE_COVERAGE_FRAGMENTS_DDL,
            _TRACE_COVERAGE_TARGET_STATUS_INDEX_DDL,
        ],
    )

    # v22: persist Telegram's aggregate reply/comment counter on message rows.
    # Telethon exposes this as Message.replies.replies. It is a count of replies,
    # not a unique replier count; historical rows default to 0 until refreshed.
    current = _apply_migration(
        conn,
        current,
        22,
        [
            "ALTER TABLE messages ADD COLUMN reply_count INTEGER NOT NULL DEFAULT 0",
        ],
        ignore_duplicate_column=True,
    )

    # v23 (Phase 53): per-peer own-message sweep substrate tables.
    # activity_dialog_state: durable work/cursor table for Tier A (HotSweep) and
    # Tier B (ColdBackfill); per-tier retry/error columns — no shared next_retry_at.
    # NOTE: activity_channel_resolution was originally created here but is dropped
    # by v24. Its DDL constant has been removed; a fresh install on v24 never creates
    # the table, and existing v23 deployments have it removed by the v24 DROP.
    current = _apply_migration(
        conn,
        current,
        23,
        [
            _ACTIVITY_DIALOG_STATE_DDL,
            _ACTIVITY_DIALOG_STATE_HOT_INDEX_DDL,
            _ACTIVITY_DIALOG_STATE_COLD_INDEX_DDL,
        ],
    )

    # v24 (Phase 54): promote linked-chat resolution to first-class dialogs columns.
    #
    # (i)  Pure SQL — entity_details already has 128/128 broadcast-channel coverage
    #      from the Phase-53 resolver passes (99 with linked_chat_id, 29 with the key
    #      explicitly set to JSON null, 0 missing). No Telethon calls during migration.
    #
    # (ii) json_type(detail_json, '$.linked_chat_id') IS NOT NULL is the correct
    #      SQLite predicate for "key present". json_extract returns SQL NULL for both
    #      "key absent" and "key present with JSON null value"; json_type returns the
    #      string 'null' (non-NULL) when the key is present with JSON null, and SQL
    #      NULL only when the key is absent entirely. Using json_type preserves the
    #      29 explicitly-resolved-none channels by setting linked_chat_resolved_at to
    #      a real timestamp while linked_chat_id stays SQL NULL.
    #
    # (iii) The DROP is safe: the new event-driven model in plans 02–04 recreates
    #      resolution state implicitly via dialogs.linked_chat_resolved_at. The backoff
    #      table is moot once resolved_at IS NULL is the retry signal.
    #
    # (iv) Forward-compat: removing _ACTIVITY_CHANNEL_RESOLUTION_DDL from the v23
    #      list means a fresh install on v24 never creates the table; existing v23
    #      deployments have it removed by the DROP below.
    current = _apply_migration(
        conn,
        current,
        24,
        [
            _DIALOGS_V24_ADD_LINKED_CHAT_ID,
            _DIALOGS_V24_ADD_LINKED_CHAT_RESOLVED_AT,
            _DIALOGS_V24_BACKFILL_LINKED_CHAT,
            _ENTITY_DETAILS_V24_STRIP_LINKED_CHAT,
            _DROP_ACTIVITY_CHANNEL_RESOLUTION,
        ],
        ignore_duplicate_column=True,
    )

    # v25 (Bug #1 orphan own_only fix): one-shot backfill of thin dialogs rows for
    # the ~88 pre-existing own_only peers that Phase 53 never wrote to dialogs.
    #
    # (i)  Pure SQL INSERT...SELECT — no Telethon calls. Each materialised row carries
    #      needs_refresh=1, name/type NULL; DialogReconciler.run_light_pass then fills
    #      name/type/members/created on its hourly cycle (the Lazy approach — reuses the
    #      Phase 43 light-reconciliation path, zero new resolution code).
    #
    # (ii) No ignore_duplicate_column: this is an INSERT...SELECT (not ALTER TABLE), so
    #      the default error-propagating path is correct.
    #
    # (iii) FloodWait: ~88 net-new candidates enter the light-pass queue at once. Shipped
    #      un-capped per operator decision — observe the backfill catch-up logs for a
    #      sustained burst. The cap/stagger mitigation (needs_refresh tier) is DEFERRED
    #      to a follow-up only if observation shows it is needed.
    current = _apply_migration(
        conn,
        current,
        25,
        [
            _DIALOGS_V25_BACKFILL_ORPHAN_OWN_ONLY,
        ],
    )

    # v26 (forward-source marked-id normalisation): store message_forwards.fwd_from_peer_id
    # as a MARKED id (-100… channel, -id legacy chat, +id user) — same convention as
    # dialogs.dialog_id / entities.id — so the column is JOINable and unambiguous about peer
    # kind. The write path now emits marked ids; this migrates pre-existing bare rows.
    #
    # Pure SQL, no Telethon calls: a bare positive int alone cannot reveal peer kind, so we
    # only remark rows whose marked form is a peer we already know locally (present in
    # `dialogs`). Known users keep bare == marked (no row touched). Forwards from channels we
    # are NOT a member of stay bare here and are re-derived by a separate one-shot re-scan
    # that reads the message's typed from_id (network, FloodWait-aware) — deliberately kept
    # out of startup migration.
    #
    # Order matters: the channel UPDATE turns matched rows negative; the chat UPDATE then
    # only sees still-positive rows. No row can match both (distinct dialog_ids).
    current = _apply_migration(
        conn,
        current,
        26,
        [
            # Defensive no-op in real DBs (message_forwards exists since v7); guarantees the
            # table is present so the UPDATEs below never hit "no such table" on partial DBs.
            """CREATE TABLE IF NOT EXISTS message_forwards (
    dialog_id        INTEGER NOT NULL,
    message_id       INTEGER NOT NULL,
    fwd_from_peer_id INTEGER,
    fwd_from_name    TEXT,
    fwd_date         INTEGER,
    fwd_channel_post INTEGER,
    PRIMARY KEY (dialog_id, message_id)
) WITHOUT ROWID""",
            # channel/supergroup: bare -> -1000000000000 - bare when that marked id is a known dialog
            (
                "UPDATE message_forwards SET fwd_from_peer_id = -1000000000000 - fwd_from_peer_id "
                "WHERE fwd_from_peer_id > 0 AND EXISTS (SELECT 1 FROM dialogs d "
                "WHERE d.dialog_id = -1000000000000 - message_forwards.fwd_from_peer_id)"
            ),
            # legacy chat: bare -> -bare when -bare is a known dialog
            (
                "UPDATE message_forwards SET fwd_from_peer_id = -fwd_from_peer_id "
                "WHERE fwd_from_peer_id > 0 AND EXISTS (SELECT 1 FROM dialogs d "
                "WHERE d.dialog_id = -message_forwards.fwd_from_peer_id)"
            ),
        ],
    )

    # v27: scheduled-message mirror. Scheduled messages are queue-local,
    # mutable future objects; keeping them out of messages/FTS/unread avoids
    # presenting unpublished content as sent history. The sync-state row stores
    # account-level FloodWait backoff for snapshot reconciliation.
    current = _apply_migration(
        conn,
        current,
        27,
        [
            _SCHEDULED_MESSAGES_DDL,
            _SCHEDULED_MESSAGES_ACTIVE_INDEX_DDL,
            _SCHEDULED_MESSAGES_STATE_INDEX_DDL,
            _SCHEDULED_MESSAGES_FTS_DDL,
            _SCHEDULED_SYNC_STATE_DDL,
            _SCHEDULED_SYNC_STATE_SEED,
        ],
    )

    # v28: individual reaction events and outbox read-date probe cache. Event
    # availability is explicit in companion status/read-fact rows; NULL event
    # timestamps mean Telegram omitted the date, never a local fallback.
    return _apply_migration(
        conn,
        current,
        28,
        [
            _MESSAGE_REACTION_EVENTS_DDL,
            _MESSAGE_REACTION_EVENTS_INDEX_DDL,
            _MESSAGE_REACTION_EVENT_STATUS_DDL,
            _MESSAGE_READ_FACTS_DDL,
            _MESSAGE_READ_FACTS_INDEX_DDL,
        ],
    )


def _apply_migration_29(conn: sqlite3.Connection, current: int) -> int:
    """Create the minimal many-to-many Telegram custom-folder snapshot."""
    return _apply_migration(
        conn,
        current,
        29,
        [
            """CREATE TABLE IF NOT EXISTS telegram_folders (
    folder_id INTEGER PRIMARY KEY,
    title     TEXT NOT NULL
)""",
            """CREATE TABLE IF NOT EXISTS telegram_folder_members (
    folder_id INTEGER NOT NULL,
    dialog_id INTEGER NOT NULL,
    PRIMARY KEY (folder_id, dialog_id),
    FOREIGN KEY (folder_id) REFERENCES telegram_folders(folder_id) ON DELETE CASCADE
) WITHOUT ROWID""",
            """CREATE INDEX IF NOT EXISTS idx_telegram_folder_members_dialog
ON telegram_folder_members(dialog_id, folder_id)""",
        ],
    )


def _apply_migration_30(conn: sqlite3.Connection, current: int) -> int:
    """Track local delta-probe recency and explicit refresh requests.

    These are synchronizer timestamps, not Telegram event timestamps. They are
    used to make bounded catch-up fair and to let mark_dialog_for_sync request a
    refresh for an already-synced dialog without forcing a full re-sync.
    """
    return _apply_migration(
        conn,
        current,
        30,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN last_synced_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN last_event_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN last_delta_checked_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN delta_refresh_requested_at INTEGER",
            (
                "CREATE INDEX IF NOT EXISTS idx_synced_dialogs_delta_fairness "
                "ON synced_dialogs(status, delta_refresh_requested_at, last_delta_checked_at, last_synced_at)"
            ),
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_31(conn: sqlite3.Connection, current: int) -> int:
    """Track cold access-lost revalidation pacing and daemon event journal.

    These timestamps are synchronizer metadata, not Telegram event facts. They
    prevent access-lost archives from becoming a one-way latch while keeping
    recovery probes out of hot sync paths. ``daemon_events`` is an append-only
    local journal for important daemon-observed lifecycle events; it is not a
    Telegram update log.
    """
    return _apply_migration(
        conn,
        current,
        31,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN access_lost_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN access_last_revalidated_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN access_next_revalidate_at INTEGER",
            (
                "CREATE INDEX IF NOT EXISTS idx_synced_dialogs_access_revalidate "
                "ON synced_dialogs(status, access_next_revalidate_at, access_lost_at)"
            ),
            _DAEMON_EVENTS_DDL,
            _DAEMON_EVENTS_INDEX_DDL,
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_32(conn: sqlite3.Connection, current: int) -> int:
    """Persist agent-readable topic icon facts from Telegram."""
    return _apply_migration(
        conn,
        current,
        32,
        [
            _TOPIC_TABLE_DDL,
            "ALTER TABLE topic_metadata ADD COLUMN icon_emoji TEXT",
            "ALTER TABLE topic_metadata ADD COLUMN icon_color INTEGER",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_33(conn: sqlite3.Connection, current: int) -> int:
    """Persist nullable, Telegram-authoritative unread facts on dialog snapshots."""
    return _apply_migration(
        conn,
        current,
        33,
        [
            "ALTER TABLE dialogs ADD COLUMN unread_count INTEGER",
            "ALTER TABLE dialogs ADD COLUMN unread_mark INTEGER",
            "ALTER TABLE dialogs ADD COLUMN unread_count_observed_at INTEGER",
            "ALTER TABLE dialogs ADD COLUMN unread_mark_observed_at INTEGER",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_34(conn: sqlite3.Connection, current: int) -> int:
    """Separate durable full-history intent from observed coverage status."""
    return _apply_migration(
        conn,
        current,
        34,
        [
            """CREATE TABLE IF NOT EXISTS full_history_enrollment (
                   dialog_id INTEGER PRIMARY KEY,
                   enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                   source TEXT NOT NULL CHECK (source IN ('explicit', 'automatic', 'migration')),
                   updated_at INTEGER NOT NULL
               ) WITHOUT ROWID""",
            _FULL_HISTORY_ENROLLMENT_ENABLED_INDEX_DDL,
            """INSERT INTO full_history_enrollment(dialog_id, enabled, source, updated_at)
               SELECT dialog_id,
                      CASE WHEN status IN ('syncing', 'synced') THEN 1 ELSE 0 END,
                      'migration',
                      strftime('%s', 'now')
               FROM synced_dialogs
               WHERE status IN ('not_synced', 'own_only', 'fragment', 'syncing', 'synced', 'access_lost')
               ON CONFLICT(dialog_id) DO NOTHING""",
        ],
    )


def _apply_migration_35(conn: sqlite3.Connection, current: int) -> int:
    """Persist fair, durable read-position retry pacing metadata.

    These are synchronizer timestamps, not Telegram event times. A due
    timestamp lets bounded reconciliation defer an unresolved peer or a
    Telegram response with NULL cursors without starving later dialogs.
    """
    return _apply_migration(
        conn,
        current,
        35,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN read_position_next_attempt_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN read_position_attempt_count INTEGER NOT NULL DEFAULT 0",
            (
                "CREATE INDEX IF NOT EXISTS idx_synced_dialogs_read_position_retry "
                "ON synced_dialogs(status, read_position_next_attempt_at, read_position_attempt_count, dialog_id)"
            ),
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_36(conn: sqlite3.Connection, current: int) -> int:
    """Store the generic media discriminator separately from its description."""
    return _apply_migration(
        conn,
        current,
        36,
        [
            "ALTER TABLE messages ADD COLUMN media_kind TEXT CHECK (media_kind IN ('contact', 'other'))",
            "ALTER TABLE scheduled_messages ADD COLUMN media_kind TEXT CHECK (media_kind IN ('contact', 'other'))",
        ],
        ignore_duplicate_column=True,
    )


_MEDIA_KIND_CHECK = "'photo', 'video', 'audio', 'voice', 'document', 'animation', 'sticker', 'custom_emoji', 'poll', 'location', 'venue', 'contact', 'link_preview', 'game', 'invoice', 'dice', 'story', 'other'"


def _apply_migration_37(conn: sqlite3.Connection, current: int) -> int:
    """Replace presentation descriptions with normalized media facts.

    SQLite cannot drop/reorder columns in place.  Rebuilding both composite
    ``WITHOUT ROWID`` tables in this one migration keeps the operation atomic,
    preserves every non-FTS row, and leaves FTS tables untouched.  Historical
    descriptions are deliberately not parsed: only the v36 discriminator is
    trusted, and all other legacy media becomes ``other/{}``.
    """
    # Capture every ordinary index definition before the source tables are
    # dropped.  This includes operator-created indexes in addition to the
    # project's canonical indexes; FTS virtual-table indexes are excluded.
    index_rows = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'index' AND sql IS NOT NULL "
            "AND tbl_name IN ('messages', 'scheduled_messages')"
        ).fetchall(),
    )

    # Indexes whose key used the removed presentation column cannot survive
    # the new physical schema.  Keep all unrelated (including custom) indexes
    # and intentionally discard only those obsolete definitions.
    index_stmts = [sql for _name, sql in index_rows if "media_description" not in sql.lower()]
    return _apply_migration(
        conn,
        current,
        37,
        [
            "ALTER TABLE messages RENAME TO messages_v36",
            f"""CREATE TABLE messages_v37 (
    dialog_id           INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    sent_at             INTEGER NOT NULL,
    text                TEXT,
    sender_id           INTEGER,
    sender_first_name   TEXT,
    media_kind          TEXT CHECK (media_kind IN ({_MEDIA_KIND_CHECK})),
    media_payload       TEXT CHECK (media_payload IS NULL OR (json_valid(media_payload) AND json_type(media_payload) = 'object')),
    reply_to_msg_id     INTEGER,
    forum_topic_id      INTEGER,
    edit_date           INTEGER,
    grouped_id          INTEGER,
    reply_to_peer_id    INTEGER,
    out                 INTEGER NOT NULL DEFAULT 0,
    is_service          INTEGER NOT NULL DEFAULT 0,
    post_author         TEXT,
    reply_count         INTEGER NOT NULL DEFAULT 0,
    is_deleted          INTEGER NOT NULL DEFAULT 0,
    deleted_at          INTEGER,
    PRIMARY KEY (dialog_id, message_id),
    CHECK ((media_kind IS NULL AND media_payload IS NULL) OR (media_kind IS NOT NULL AND media_payload IS NOT NULL))
) WITHOUT ROWID""",
            """INSERT INTO messages_v37 (
    dialog_id, message_id, sent_at, text, sender_id, sender_first_name,
    media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
    grouped_id, reply_to_peer_id, out, is_service, post_author, reply_count,
    is_deleted, deleted_at
)
SELECT dialog_id, message_id, sent_at, text, sender_id, sender_first_name,
       CASE
         WHEN media_kind = 'contact' THEN 'contact'
         WHEN media_kind IS NULL AND media_description IS NULL THEN NULL
         ELSE 'other'
       END,
       CASE
         WHEN media_kind IS NULL AND media_description IS NULL THEN NULL
         ELSE '{}'
       END,
       reply_to_msg_id, forum_topic_id, edit_date, grouped_id, reply_to_peer_id,
       out, is_service, post_author, reply_count, is_deleted, deleted_at
FROM messages_v36""",
            "DROP TABLE messages_v36",
            "ALTER TABLE messages_v37 RENAME TO messages",
            "ALTER TABLE scheduled_messages RENAME TO scheduled_messages_v36",
            f"""CREATE TABLE scheduled_messages_v37 (
    dialog_id                   INTEGER NOT NULL,
    message_id                  INTEGER NOT NULL,
    scheduled_at                INTEGER,
    text                        TEXT,
    sender_id                   INTEGER,
    sender_first_name           TEXT,
    media_kind                  TEXT CHECK (media_kind IN ({_MEDIA_KIND_CHECK})),
    media_payload               TEXT CHECK (media_payload IS NULL OR (json_valid(media_payload) AND json_type(media_payload) = 'object')),
    reply_to_msg_id             INTEGER,
    forum_topic_id              INTEGER,
    edit_date                   INTEGER,
    grouped_id                  INTEGER,
    reply_to_peer_id            INTEGER,
    out                         INTEGER NOT NULL DEFAULT 1,
    is_service                  INTEGER NOT NULL DEFAULT 0,
    post_author                 TEXT,
    schedule_repeat_period     INTEGER,
    message_state               TEXT NOT NULL DEFAULT 'scheduled' CHECK (message_state IN ('scheduled', 'unknown_missing', 'cancelled', 'published')),
    visibility                  TEXT NOT NULL DEFAULT 'author_only' CHECK (visibility IN ('author_only', 'chat_visible', 'unknown')),
    unpublished                 INTEGER NOT NULL DEFAULT 1 CHECK (unpublished IN (0, 1)),
    unseen                      INTEGER NOT NULL DEFAULT 1 CHECK (unseen IN (0, 1)),
    publication_hint_message_id INTEGER,
    published_message_id        INTEGER,
    publication_verified_at     INTEGER,
    published_at                INTEGER,
    deleted_at                  INTEGER,
    first_seen_at               INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL,
    PRIMARY KEY (dialog_id, message_id),
    CHECK ((media_kind IS NULL AND media_payload IS NULL) OR (media_kind IS NOT NULL AND media_payload IS NOT NULL))
) WITHOUT ROWID""",
            """INSERT INTO scheduled_messages_v37 (
    dialog_id, message_id, scheduled_at, text, sender_id, sender_first_name,
    media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
    grouped_id, reply_to_peer_id, out, is_service, post_author,
    schedule_repeat_period, message_state, visibility, unpublished, unseen,
    publication_hint_message_id, published_message_id, publication_verified_at,
    published_at, deleted_at, first_seen_at, updated_at
)
SELECT dialog_id, message_id, scheduled_at, text, sender_id, sender_first_name,
       CASE
         WHEN media_kind = 'contact' THEN 'contact'
         WHEN media_kind IS NULL AND media_description IS NULL THEN NULL
         ELSE 'other'
       END,
       CASE
         WHEN media_kind IS NULL AND media_description IS NULL THEN NULL
         ELSE '{}'
       END,
       reply_to_msg_id, forum_topic_id, edit_date, grouped_id, reply_to_peer_id,
       out, is_service, post_author, schedule_repeat_period, message_state,
       visibility, unpublished, unseen, publication_hint_message_id,
       published_message_id, publication_verified_at, published_at, deleted_at,
       first_seen_at, updated_at
FROM scheduled_messages_v36""",
            "DROP TABLE scheduled_messages_v36",
            "ALTER TABLE scheduled_messages_v37 RENAME TO scheduled_messages",
            *index_stmts,
            _HYDRATION_JOBS_V37_DDL,
            _HYDRATION_JOBS_V37_DUE_INDEX_DDL,
            _HYDRATION_JOBS_SEED_SQL,
        ],
    )


def _apply_migration_38(conn: sqlite3.Connection, current: int) -> int:
    """Persist final Telegram transcription facts without historical backfill."""
    return _apply_migration(conn, current, 38, [_MESSAGE_TRANSCRIPTIONS_DDL])


def _apply_migration_39(conn: sqlite3.Connection, current: int) -> int:
    """Add durable adaptive HotSweep cadence state."""
    return _apply_migration(
        conn,
        current,
        39,
        [
            "ALTER TABLE activity_dialog_state ADD COLUMN hot_next_due_at INTEGER",
            "ALTER TABLE activity_dialog_state ADD COLUMN hot_empty_streak INTEGER NOT NULL DEFAULT 0 CHECK (hot_empty_streak >= 0)",
            (
                "CREATE INDEX IF NOT EXISTS idx_activity_dialog_state_hot_due "
                "ON activity_dialog_state(hot_next_due_at, dialog_id, hot_next_retry_at)"
            ),
        ],
    )


def _apply_migration_40(conn: sqlite3.Connection, current: int) -> int:
    """Prioritize foreground hydration ahead of historical backfill."""
    return _apply_migration(
        conn,
        current,
        40,
        [
            "DROP INDEX IF EXISTS idx_hydration_jobs_due",
            ("ALTER TABLE hydration_jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0 CHECK (priority IN (0, 1))"),
            "ALTER TABLE hydration_jobs ADD COLUMN message_sent_at INTEGER NOT NULL DEFAULT 0",
            (
                "UPDATE hydration_jobs SET message_sent_at = COALESCE(("
                "SELECT sent_at FROM messages WHERE messages.dialog_id = hydration_jobs.dialog_id "
                "AND messages.message_id = hydration_jobs.message_id), 0)"
            ),
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_41(conn: sqlite3.Connection, current: int) -> int:
    """Seed low-priority transcription hydration for existing voice messages."""
    return _apply_migration(conn, current, 41, [_TRANSCRIPTION_HYDRATION_JOBS_SEED_SQL])


def _apply_migration_42(conn: sqlite3.Connection, current: int) -> int:
    """Make failed transcription work terminal and index voice repair scans."""
    return _apply_migration(
        conn,
        current,
        42,
        [
            "ALTER TABLE hydration_jobs ADD COLUMN terminal INTEGER NOT NULL DEFAULT 0 CHECK (terminal IN (0, 1))",
            "DROP INDEX IF EXISTS idx_hydration_jobs_due",
            _VOICE_TRANSCRIPTION_REPAIR_INDEX_DDL,
            _HYDRATION_JOBS_SCHEDULE_INDEX_DDL,
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_43(conn: sqlite3.Connection, current: int) -> int:
    """Index bounded repair candidates for unresolved media metadata."""
    return _apply_migration(
        conn,
        current,
        43,
        [
            _MEDIA_METADATA_UNRESOLVED_CONTACT_OTHER_INDEX_DDL,
            _MEDIA_METADATA_UNRESOLVED_VIDEO_INDEX_DDL,
        ],
    )


def _apply_migration_44(conn: sqlite3.Connection, current: int) -> int:
    """Allow custom-emoji facts in the canonical message tables.

    SQLite cannot alter a CHECK constraint in place. Rebuild only the two
    media-bearing tables, carrying every row across and recreating all
    ordinary indexes captured before the swap. FTS tables and hydration jobs
    are separate tables and are intentionally left untouched.
    """
    index_rows = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'index' AND sql IS NOT NULL "
            "AND tbl_name IN ('messages', 'scheduled_messages')"
        ).fetchall(),
    )
    index_stmts = [sql for _name, sql in index_rows]
    return _apply_migration(
        conn,
        current,
        44,
        [
            "ALTER TABLE messages RENAME TO messages_v43",
            f"""CREATE TABLE messages_v44 (
    dialog_id           INTEGER NOT NULL,
    message_id          INTEGER NOT NULL,
    sent_at             INTEGER NOT NULL,
    text                TEXT,
    sender_id           INTEGER,
    sender_first_name   TEXT,
    media_kind          TEXT CHECK (media_kind IN ({_MEDIA_KIND_CHECK})),
    media_payload       TEXT CHECK (media_payload IS NULL OR (json_valid(media_payload) AND json_type(media_payload) = 'object')),
    reply_to_msg_id     INTEGER,
    forum_topic_id      INTEGER,
    edit_date           INTEGER,
    grouped_id          INTEGER,
    reply_to_peer_id    INTEGER,
    out                 INTEGER NOT NULL DEFAULT 0,
    is_service          INTEGER NOT NULL DEFAULT 0,
    post_author         TEXT,
    reply_count         INTEGER NOT NULL DEFAULT 0,
    is_deleted          INTEGER NOT NULL DEFAULT 0,
    deleted_at          INTEGER,
    PRIMARY KEY (dialog_id, message_id),
    CHECK ((media_kind IS NULL AND media_payload IS NULL) OR (media_kind IS NOT NULL AND media_payload IS NOT NULL))
) WITHOUT ROWID""",
            """INSERT INTO messages_v44 (
    dialog_id, message_id, sent_at, text, sender_id, sender_first_name,
    media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
    grouped_id, reply_to_peer_id, out, is_service, post_author, reply_count,
    is_deleted, deleted_at
)
SELECT dialog_id, message_id, sent_at, text, sender_id, sender_first_name,
       media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
       grouped_id, reply_to_peer_id, out, is_service, post_author, reply_count,
       is_deleted, deleted_at
FROM messages_v43""",
            "DROP TABLE messages_v43",
            "ALTER TABLE messages_v44 RENAME TO messages",
            "ALTER TABLE scheduled_messages RENAME TO scheduled_messages_v43",
            f"""CREATE TABLE scheduled_messages_v44 (
    dialog_id                   INTEGER NOT NULL,
    message_id                  INTEGER NOT NULL,
    scheduled_at                INTEGER,
    text                        TEXT,
    sender_id                   INTEGER,
    sender_first_name           TEXT,
    media_kind                  TEXT CHECK (media_kind IN ({_MEDIA_KIND_CHECK})),
    media_payload               TEXT CHECK (media_payload IS NULL OR (json_valid(media_payload) AND json_type(media_payload) = 'object')),
    reply_to_msg_id             INTEGER,
    forum_topic_id              INTEGER,
    edit_date                   INTEGER,
    grouped_id                  INTEGER,
    reply_to_peer_id            INTEGER,
    out                         INTEGER NOT NULL DEFAULT 1,
    is_service                  INTEGER NOT NULL DEFAULT 0,
    post_author                 TEXT,
    schedule_repeat_period     INTEGER,
    message_state               TEXT NOT NULL DEFAULT 'scheduled' CHECK (message_state IN ('scheduled', 'unknown_missing', 'cancelled', 'published')),
    visibility                  TEXT NOT NULL DEFAULT 'author_only' CHECK (visibility IN ('author_only', 'chat_visible', 'unknown')),
    unpublished                 INTEGER NOT NULL DEFAULT 1 CHECK (unpublished IN (0, 1)),
    unseen                      INTEGER NOT NULL DEFAULT 1 CHECK (unseen IN (0, 1)),
    publication_hint_message_id INTEGER,
    published_message_id        INTEGER,
    publication_verified_at    INTEGER,
    published_at                INTEGER,
    deleted_at                  INTEGER,
    first_seen_at               INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL,
    PRIMARY KEY (dialog_id, message_id),
    CHECK ((media_kind IS NULL AND media_payload IS NULL) OR (media_kind IS NOT NULL AND media_payload IS NOT NULL))
) WITHOUT ROWID""",
            """INSERT INTO scheduled_messages_v44 (
    dialog_id, message_id, scheduled_at, text, sender_id, sender_first_name,
    media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
    grouped_id, reply_to_peer_id, out, is_service, post_author,
    schedule_repeat_period, message_state, visibility, unpublished, unseen,
    publication_hint_message_id, published_message_id, publication_verified_at,
    published_at, deleted_at, first_seen_at, updated_at
)
SELECT dialog_id, message_id, scheduled_at, text, sender_id, sender_first_name,
       media_kind, media_payload, reply_to_msg_id, forum_topic_id, edit_date,
       grouped_id, reply_to_peer_id, out, is_service, post_author,
       schedule_repeat_period, message_state, visibility, unpublished, unseen,
       publication_hint_message_id, published_message_id, publication_verified_at,
       published_at, deleted_at, first_seen_at, updated_at
FROM scheduled_messages_v43""",
            "DROP TABLE scheduled_messages_v43",
            "ALTER TABLE scheduled_messages_v44 RENAME TO scheduled_messages",
            *index_stmts,
        ],
    )


def _apply_migration_45(conn: sqlite3.Connection, current: int) -> int:
    """Index all canonical undeleted media eligible for transcription."""
    return _apply_migration(
        conn,
        current,
        45,
        [
            _TRANSCRIBABLE_TRANSCRIPTION_REPAIR_INDEX_DDL,
            "DROP INDEX IF EXISTS idx_messages_voice_undeleted_sent",
        ],
    )


def _apply_migration_46(conn: sqlite3.Connection, current: int) -> int:
    """Persist the last privacy-safe hydration outcome for operations."""
    return _apply_migration(
        conn,
        current,
        46,
        [
            "ALTER TABLE hydration_jobs ADD COLUMN last_outcome TEXT NOT NULL DEFAULT 'queued'",
            "ALTER TABLE hydration_jobs ADD COLUMN last_error_code TEXT",
            (
                "UPDATE hydration_jobs SET last_outcome = CASE "
                "WHEN terminal = 1 THEN 'terminal_unknown' "
                "WHEN attempts > 0 THEN 'deferred_unknown' ELSE 'queued' END"
            ),
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_47(conn: sqlite3.Connection, current: int) -> int:
    """Add the boundary outcome and safe machine error code fields."""
    existing_table = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'telemetry_events'").fetchone()
        is not None
    )
    existing_columns = (
        {
            str(row[1])
            for row in cast(
                list[tuple[object, ...]],
                conn.execute("PRAGMA table_info(telemetry_events)").fetchall(),
            )
        }
        if existing_table
        else set()
    )
    outcome_added = "outcome" not in existing_columns
    error_code_added = "error_code" not in existing_columns
    statements = []
    if not existing_table:
        statements.extend([_TELEMETRY_EVENTS_BASE_DDL, _TELEMETRY_EVENTS_INDEX_DDL])
    else:
        statements.append(_TELEMETRY_EVENTS_INDEX_DDL)
    if outcome_added:
        statements.append("ALTER TABLE telemetry_events ADD COLUMN outcome TEXT NOT NULL DEFAULT 'success'")
    if error_code_added:
        statements.append("ALTER TABLE telemetry_events ADD COLUMN error_code TEXT")
    # Keep these updates on every v47 retry. A process can crash after either
    # ALTER and before the backfill while schema_version is still 46.
    statements.extend(
        [
            ("UPDATE telemetry_events SET outcome = 'exception' WHERE outcome = 'success' AND error_type IS NOT NULL"),
            (
                "UPDATE telemetry_events SET error_code = 'exception' "
                "WHERE error_code IS NULL AND error_type IS NOT NULL"
            ),
        ]
    )
    return _apply_migration(
        conn,
        current,
        47,
        statements,
        ignore_duplicate_column=True,
    )


def _apply_migration_48(conn: sqlite3.Connection, current: int) -> int:
    """Create the immutable observed-order alert projection and its writers."""
    alert_column_rows = cast(list[tuple[object, ...]], conn.execute("PRAGMA table_info(sync_alert_events)").fetchall())
    alert_columns = {str(row[1]) for row in alert_column_rows}
    runtime_exists = cast(
        tuple[int] | None,
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runtime_events'").fetchone(),
    )
    if runtime_exists is not None and alert_columns and "daemon_event_id" not in alert_columns:
        return _apply_migration(conn, current, 48, [])
    return _apply_migration(
        conn,
        current,
        48,
        [
            _DAEMON_EVENTS_DDL,
            _MESSAGE_VERSIONS_DDL,
            _SYNC_ALERT_EVENTS_DDL,
            _SYNC_ALERT_DELETED_INDEX_DDL,
            _SYNC_ALERT_EDIT_INDEX_DDL,
            _SYNC_ALERT_ACCESS_INDEX_DDL,
            """INSERT INTO daemon_events(kind, dialog_id, occurred_at, payload_json)
               SELECT 'access_lost', sd.dialog_id, sd.access_lost_at, '{}'
                 FROM synced_dialogs sd
                WHERE sd.status = 'access_lost'
                  AND sd.access_lost_at IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM daemon_events de
                       WHERE de.kind = 'access_lost'
                         AND de.dialog_id = sd.dialog_id
                         AND de.occurred_at = sd.access_lost_at
                  )""",
            """INSERT INTO sync_alert_events(kind, occurred_at, dialog_id, message_id, version, daemon_event_id)
               SELECT c.kind, c.occurred_at, c.dialog_id, c.message_id, c.version, c.daemon_event_id
                 FROM (
                       SELECT 'deleted_message' AS kind, m.deleted_at AS occurred_at,
                              m.dialog_id, m.message_id, NULL AS version, NULL AS daemon_event_id,
                              1 AS kind_rank
                         FROM messages m
                        WHERE m.is_deleted = 1 AND m.deleted_at IS NOT NULL
                       UNION ALL
                       SELECT 'edit', mv.edit_date, mv.dialog_id, mv.message_id, mv.version, NULL, 2
                         FROM message_versions mv
                        WHERE mv.edit_date IS NOT NULL
                       UNION ALL
                       SELECT 'access_lost', de.occurred_at, de.dialog_id, NULL, NULL, de.id, 3
                         FROM daemon_events de
                        WHERE de.kind = 'access_lost' AND de.dialog_id IS NOT NULL
                 ) c
                WHERE NOT EXISTS (
                      SELECT 1 FROM sync_alert_events sae
                       WHERE (c.kind = 'deleted_message' AND sae.kind = c.kind
                              AND sae.dialog_id = c.dialog_id AND sae.message_id = c.message_id)
                          OR (c.kind = 'edit' AND sae.kind = c.kind
                              AND sae.dialog_id = c.dialog_id AND sae.message_id = c.message_id
                              AND sae.version = c.version)
                          OR (c.kind = 'access_lost' AND sae.kind = c.kind
                              AND sae.daemon_event_id = c.daemon_event_id)
                  )
                ORDER BY c.occurred_at, c.kind_rank, c.dialog_id,
                         COALESCE(c.message_id, 0), COALESCE(c.version, 0), COALESCE(c.daemon_event_id, 0)""",
            _SYNC_ALERT_DELETED_INSERT_TRIGGER,
            _SYNC_ALERT_DELETED_UPDATE_TRIGGER,
            _SYNC_ALERT_EDIT_TRIGGER,
            _SYNC_ALERT_ACCESS_TRIGGER,
        ],
    )


def _apply_migration_49(conn: sqlite3.Connection, current: int) -> int:
    """Index the bounded authored-message activity feed."""
    return _apply_migration(conn, current, 49, [_MESSAGES_OWN_ACTIVITY_SENT_INDEX_DDL])


def _apply_migration_50(conn: sqlite3.Connection, current: int) -> int:
    """Keep list-dialog aggregate reads inside a compact covering index."""
    return _apply_migration(conn, current, 50, [_MESSAGES_DIALOG_SUMMARY_INDEX_DDL])


def _sequence_high_water(conn: sqlite3.Connection, table: str, id_column: str) -> int:
    row = cast(
        tuple[int | None] | None,
        conn.execute(
            f"SELECT MAX(value) FROM (SELECT COALESCE(MAX({id_column}), 0) AS value FROM {table} "
            "UNION ALL SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = ?), 0))",
            (table,),
        ).fetchone(),
    )
    return int(row[0]) if row and row[0] is not None else 0


def _rebuild_message_versions(conn: sqlite3.Connection, origin_expression: str) -> None:
    """Rebuild the version table when its origin CHECK/default is unsafe."""
    conn.execute("ALTER TABLE message_versions RENAME TO message_versions_origin_migration")
    conn.execute(_MESSAGE_VERSIONS_DDL)
    conn.execute(
        f"""INSERT INTO message_versions
           (dialog_id, message_id, version, old_text, edit_date, origin)
           SELECT dialog_id, message_id, version, old_text, edit_date, {origin_expression}
             FROM message_versions_origin_migration"""
    )
    conn.execute("DROP TABLE message_versions_origin_migration")


def _message_versions_has_safe_origin_contract(conn: sqlite3.Connection) -> bool:
    row = cast(
        tuple[str | None] | None,
        conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'message_versions'").fetchone(),
    )
    sql = (row[0] or "").lower() if row is not None else ""
    return "legacy_unknown" in sql


def _legacy_alert_projection_v51(conn: sqlite3.Connection) -> None:
    """Copy only defensible v50 alerts into the replacement projection."""
    tables = {
        str(row[0])
        for row in cast(
            list[tuple[object]], conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        )
    }
    if {"entities", "dialogs", "messages", "message_versions"} <= tables:
        transcription_filter = ""
        if "message_transcriptions" in tables:
            transcription_filter = """AND NOT EXISTS (
                       SELECT 1 FROM message_transcriptions mt
                        WHERE mt.dialog_id = a.dialog_id
                          AND mt.message_id = a.message_id
                          AND mt.received_at = a.occurred_at
                   )"""
        conn.execute(
            f"""WITH candidates(source_seq, kind, occurred_at, dialog_id, message_id, version) AS (
                    SELECT MIN(a.seq), 'deleted_message', MIN(a.occurred_at), a.dialog_id, a.message_id, NULL
                      FROM sync_alert_events a
                      JOIN messages m ON m.dialog_id = a.dialog_id AND m.message_id = a.message_id
                     WHERE a.kind = 'deleted_message'
                       AND {_LEGACY_HUMAN_DM_ALERT_PREDICATE}
                     GROUP BY a.dialog_id, a.message_id
                    UNION ALL
                    SELECT MIN(a.seq), 'edit', MIN(a.occurred_at), a.dialog_id, a.message_id, a.version
                      FROM sync_alert_events a
                      JOIN messages m ON m.dialog_id = a.dialog_id AND m.message_id = a.message_id
                      JOIN message_versions mv
                        ON mv.dialog_id = a.dialog_id AND mv.message_id = a.message_id AND mv.version = a.version
                     WHERE a.kind = 'edit'
                       AND {_LEGACY_HUMAN_DM_ALERT_PREDICATE}
                       {transcription_filter}
                     GROUP BY a.dialog_id, a.message_id, a.version
                    UNION ALL
                    SELECT a.seq, 'access_lost', a.occurred_at, a.dialog_id, NULL, NULL
                      FROM sync_alert_events a
                     WHERE a.kind = 'access_lost' AND a.dialog_id IS NOT NULL
                )
                INSERT INTO sync_alert_events_v51(kind, occurred_at, dialog_id, message_id, version)
                SELECT kind, occurred_at, dialog_id, message_id, version
                  FROM candidates
                 ORDER BY source_seq"""
        )
    else:
        conn.execute(
            """INSERT INTO sync_alert_events_v51(kind, occurred_at, dialog_id, message_id, version)
               SELECT 'access_lost', occurred_at, dialog_id, NULL, NULL
                 FROM sync_alert_events
                WHERE kind = 'access_lost' AND dialog_id IS NOT NULL
                ORDER BY seq"""
        )
    # Carry daemon lifecycle rows that never received a durable projection.
    conn.execute(
        """INSERT INTO sync_alert_events_v51(kind, occurred_at, dialog_id, message_id, version)
           SELECT 'access_lost', d.occurred_at, d.dialog_id, NULL, NULL
             FROM daemon_events d
            WHERE d.kind = 'access_lost' AND d.dialog_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM sync_alert_events a
                   WHERE a.kind = 'access_lost'
                     AND a.daemon_event_id = d.id
              )"""
    )


def _complete_replayed_migration_51(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS telemetry_events")
    conn.execute("DROP TABLE IF EXISTS daemon_events")
    conn.execute("INSERT INTO schema_version VALUES (51, strftime('%s', 'now'))")


def _prepare_migration_51_schema(conn: sqlite3.Connection) -> int:
    source_high_water = max(
        _sequence_high_water(conn, "sync_alert_events", "seq"),
        _sequence_high_water(conn, "daemon_events", "id"),
    )
    version_column_rows = cast(list[tuple[object, ...]], conn.execute("PRAGMA table_info(message_versions)").fetchall())
    version_columns = {str(row[1]) for row in version_column_rows}
    if "origin" not in version_columns:
        _rebuild_message_versions(conn, "'legacy_unknown'")
    elif not _message_versions_has_safe_origin_contract(conn):
        _rebuild_message_versions(
            conn,
            "CASE WHEN origin IN ('telegram_edit', 'transcription') THEN origin ELSE 'legacy_unknown' END",
        )
    for trigger in (
        "sync_alert_events_message_insert_deleted",
        "sync_alert_events_message_delete_transition",
        "sync_alert_events_message_edit",
        "sync_alert_events_access_lost",
    ):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    conn.execute(_RUNTIME_EVENTS_DDL)
    for stmt in _RUNTIME_EVENTS_INDEXES_DDL:
        conn.execute(stmt)
    return source_high_water


def _replace_alert_projection_v51(conn: sqlite3.Connection, source_high_water: int) -> None:
    conn.execute(_SYNC_ALERT_EVENTS_V51_DDL)
    # Seed the replacement AUTOINCREMENT before copying rows so every
    # migration-created alert is strictly above both old sequence domains.
    conn.execute(
        "INSERT INTO sqlite_sequence(name, seq) VALUES ('sync_alert_events_v51', ?)",
        (source_high_water,),
    )
    _legacy_alert_projection_v51(conn)
    conn.execute("DROP TABLE sync_alert_events")
    conn.execute("ALTER TABLE sync_alert_events_v51 RENAME TO sync_alert_events")
    max_seq_row = cast(tuple[int | None] | None, conn.execute("SELECT MAX(seq) FROM sync_alert_events").fetchone())
    max_seq = int(max_seq_row[0]) if max_seq_row and max_seq_row[0] is not None else 0
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'sync_alert_events'")
    conn.execute(
        "INSERT INTO sqlite_sequence(name, seq) VALUES ('sync_alert_events', ?)",
        (max(source_high_water, max_seq),),
    )
    conn.execute(_SYNC_ALERT_DELETED_INDEX_DDL)
    conn.execute(_SYNC_ALERT_EDIT_INDEX_DDL)
    for stmt in _SYNC_ALERT_V51_TRIGGERS:
        conn.execute(stmt)


def _finish_migration_51(conn: sqlite3.Connection) -> None:
    conn.execute(_DAEMON_STATE_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO daemon_state(key, value) VALUES "
        "('runtime_events_history_started_at_ms', CAST(strftime('%s', 'now') AS INTEGER) * 1000)"
    )
    conn.execute("DROP TABLE telemetry_events")
    conn.execute("DROP TABLE daemon_events")
    conn.execute("INSERT INTO schema_version VALUES (51, strftime('%s', 'now'))")


def _apply_migration_51(conn: sqlite3.Connection, current: int) -> int:
    """Atomically cut over runtime observations and the focused alert policy."""
    if current >= _EVENT_STORE_MIGRATION_51:
        return current
    table_rows = cast(
        list[tuple[object]], conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    )
    alert_column_rows = cast(list[tuple[object, ...]], conn.execute("PRAGMA table_info(sync_alert_events)").fetchall())
    tables = {str(row[0]) for row in table_rows}
    alert_columns = {str(row[1]) for row in alert_column_rows}
    if "runtime_events" in tables and alert_columns and "daemon_event_id" not in alert_columns:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _complete_replayed_migration_51(conn)
            conn.commit()
            return 51
        except BaseException:
            conn.rollback()
            raise
    conn.execute("BEGIN IMMEDIATE")
    try:
        source_high_water = _prepare_migration_51_schema(conn)
        _replace_alert_projection_v51(conn, source_high_water)
        _finish_migration_51(conn)
        conn.commit()
        return 51
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_52(conn: sqlite3.Connection, current: int) -> int:
    """Allow honest legacy origins without guessing existing row provenance."""
    if current >= _MESSAGE_ORIGIN_MIGRATION_52:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        version_columns = {
            str(row[1])
            for row in cast(list[tuple[object, ...]], conn.execute("PRAGMA table_info(message_versions)").fetchall())
        }
        if "origin" not in version_columns:
            _rebuild_message_versions(conn, "'legacy_unknown'")
        elif not _message_versions_has_safe_origin_contract(conn):
            # The deployed v51 did not persist insertion time.  edit_date is
            # Telegram source time and can predate cutover for a later
            # backfill, so it cannot safely identify legacy rows.
            _rebuild_message_versions(conn, "origin")
        conn.execute("INSERT INTO schema_version VALUES (52, strftime('%s', 'now'))")
        conn.commit()
        return 52
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_53(conn: sqlite3.Connection, current: int) -> int:
    """Retain old message text only when it backs a durable human-DM edit alert."""
    if current >= _MESSAGE_HISTORY_MIGRATION_53:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """DELETE FROM message_versions AS mv
                WHERE NOT EXISTS (
                    SELECT 1
                      FROM sync_alert_events AS alert
                     WHERE alert.kind = 'edit'
                       AND alert.dialog_id = mv.dialog_id
                       AND alert.message_id = mv.message_id
                       AND alert.version = mv.version
                )"""
        )
        conn.execute("INSERT INTO schema_version VALUES (53, strftime('%s', 'now'))")
        conn.commit()
        return 53
    except BaseException:
        conn.rollback()
        raise


def _migrate_runtime_lifecycle_events_v54(conn: sqlite3.Connection) -> int:
    conn.execute(
        """UPDATE conversation_history_events_v54 AS h
              SET reason_code = (
                      SELECT r.reason_code FROM runtime_events r
                       WHERE r.kind = 'sync.' || h.kind AND r.dialog_id = h.dialog_id
                         AND CAST(r.observed_at_ms / 1000 AS INTEGER) = h.occurred_at
                       ORDER BY r.id DESC LIMIT 1
                  ),
                  previous_status = (
                      SELECT json_extract(r.payload_json, '$.previous_status') FROM runtime_events r
                       WHERE r.kind = 'sync.' || h.kind AND r.dialog_id = h.dialog_id
                         AND CAST(r.observed_at_ms / 1000 AS INTEGER) = h.occurred_at
                       ORDER BY r.id DESC LIMIT 1
                  )
            WHERE h.kind IN ('access_lost', 'access_restored')
              AND EXISTS (
                  SELECT 1 FROM runtime_events r
                   WHERE r.kind = 'sync.' || h.kind AND r.dialog_id = h.dialog_id
                     AND CAST(r.observed_at_ms / 1000 AS INTEGER) = h.occurred_at
              )"""
    )
    predicate = """r.kind IN ('sync.access_lost', 'sync.access_restored')
                  AND r.dialog_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM sync_alert_events h
                       WHERE h.kind = substr(r.kind, 6)
                         AND h.dialog_id = r.dialog_id
                         AND h.occurred_at = CAST(r.observed_at_ms / 1000 AS INTEGER)
                  )"""
    conn.execute(
        f"""INSERT INTO conversation_history_events_v54(
               kind, occurred_at, time_basis, dialog_id, reason_code, previous_status
           )
           SELECT substr(r.kind, 6), CAST(r.observed_at_ms / 1000 AS INTEGER), 'observed',
                  r.dialog_id, r.reason_code, json_extract(r.payload_json, '$.previous_status')
             FROM runtime_events r
            WHERE {predicate}
            ORDER BY r.observed_at_ms, r.id"""
    )
    return cast(int, conn.execute(f"SELECT COUNT(*) FROM runtime_events r WHERE {predicate}").fetchone()[0])


def _apply_migration_54(conn: sqlite3.Connection, current: int) -> int:
    """Name event stores by durability and make conversation history append-only."""
    if current >= _EVENT_NAMES_MIGRATION_54:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        runtime_high_water = _sequence_high_water(conn, "runtime_events", "id")
        history_high_water = _sequence_high_water(conn, "sync_alert_events", "seq")
        for trigger in (
            "sync_alert_events_message_insert_deleted",
            "sync_alert_events_message_delete_transition",
            "sync_alert_events_message_edit",
            "sync_alert_events_access_lost",
        ):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute(_RUNTIME_OBSERVATIONS_V54_DDL)
        conn.execute(
            """INSERT INTO runtime_observations_v54
               SELECT id, observed_at_ms, kind, runtime_instance_id, operation_id, outcome,
                      reason_code, dialog_id, duration_ms, tool_name, result_count,
                      has_cursor, page_depth, has_filter, error_type, NULL, NULL, payload_json
                 FROM runtime_events
                WHERE kind NOT IN ('sync.access_lost', 'sync.access_restored')"""
        )
        conn.execute(_CONVERSATION_HISTORY_EVENTS_V54_DDL)
        conn.execute(
            """INSERT INTO conversation_history_events_v54(
                   seq, kind, occurred_at, time_basis, dialog_id, message_id, version
               )
               SELECT seq, kind, occurred_at,
                      CASE WHEN kind = 'edit' THEN 'telegram' ELSE 'observed' END,
                      dialog_id, message_id, version
                 FROM sync_alert_events"""
        )
        runtime_lifecycle_count = _migrate_runtime_lifecycle_events_v54(conn)
        runtime_count = cast(
            int,
            conn.execute(
                "SELECT COUNT(*) FROM runtime_events WHERE kind NOT IN ('sync.access_lost', 'sync.access_restored')"
            ).fetchone()[0],
        )
        copied_runtime_count = cast(int, conn.execute("SELECT COUNT(*) FROM runtime_observations_v54").fetchone()[0])
        history_count = cast(int, conn.execute("SELECT COUNT(*) FROM sync_alert_events").fetchone()[0])
        copied_history_count = cast(
            int, conn.execute("SELECT COUNT(*) FROM conversation_history_events_v54").fetchone()[0]
        )
        if runtime_count != copied_runtime_count or history_count + runtime_lifecycle_count != copied_history_count:
            raise RuntimeError("event store migration count mismatch")
        conn.execute("DROP TABLE runtime_events")
        conn.execute("ALTER TABLE runtime_observations_v54 RENAME TO runtime_observations")
        conn.execute("DROP TABLE sync_alert_events")
        conn.execute("ALTER TABLE conversation_history_events_v54 RENAME TO conversation_history_events")
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN ('runtime_observations', 'conversation_history_events')"
        )
        conn.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('runtime_observations', ?)",
            (runtime_high_water,),
        )
        migrated_history_max = cast(
            int, conn.execute("SELECT COALESCE(MAX(seq), 0) FROM conversation_history_events").fetchone()[0]
        )
        conn.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('conversation_history_events', ?)",
            (max(history_high_water, migrated_history_max),),
        )
        conn.execute("CREATE INDEX idx_runtime_observations_time ON runtime_observations(observed_at_ms DESC, id DESC)")
        conn.execute(
            "CREATE INDEX idx_runtime_observations_kind_time ON runtime_observations(kind, observed_at_ms DESC, id DESC)"
        )
        conn.execute(
            "CREATE INDEX idx_runtime_observations_dialog_time ON runtime_observations(dialog_id, observed_at_ms DESC, id DESC) WHERE dialog_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX idx_runtime_observations_source ON runtime_observations(source_namespace, source_event_id) WHERE source_namespace IS NOT NULL AND source_event_id IS NOT NULL"
        )
        for statement in _CONVERSATION_HISTORY_INDEXES_V54_DDL:
            conn.execute(statement)
        conn.execute(_EVENT_RECOVERY_LEDGER_DDL)
        conn.execute(
            """INSERT OR REPLACE INTO daemon_state(key, value)
               SELECT 'runtime_observations_history_started_at_ms', value
                 FROM daemon_state WHERE key = 'runtime_events_history_started_at_ms'"""
        )
        conn.execute(
            """INSERT OR REPLACE INTO daemon_state(key, value)
               SELECT 'runtime_observations_last_cap_truncation_ms', value
                 FROM daemon_state WHERE key = 'runtime_events_last_cap_truncation_ms'"""
        )
        conn.execute(
            "DELETE FROM daemon_state WHERE key IN ('runtime_events_history_started_at_ms', 'runtime_events_last_cap_truncation_ms')"
        )
        conn.execute(
            """CREATE TABLE schema_version_v54 (
                   version INTEGER PRIMARY KEY,
                   applied_at INTEGER NOT NULL
               )"""
        )
        conn.execute(
            """INSERT INTO schema_version_v54(version, applied_at)
               SELECT version, MIN(applied_at) FROM schema_version GROUP BY version"""
        )
        conn.execute("INSERT INTO schema_version_v54 VALUES (54, strftime('%s', 'now'))")
        conn.execute("DROP TABLE schema_version")
        conn.execute("ALTER TABLE schema_version_v54 RENAME TO schema_version")
        for statement in _CONVERSATION_HISTORY_TRIGGERS_V54:
            conn.execute(statement)
        conn.commit()
        return 54
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_55(conn: sqlite3.Connection, current: int) -> int:
    """Persist Telegram's explanation for future access-loss transitions."""
    if current >= _ACCESS_CAUSE_MIGRATION_55:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        column_rows = cast(
            list[tuple[object, ...]],
            conn.execute("PRAGMA table_info(conversation_history_events)").fetchall(),
        )
        columns = {str(row[1]) for row in column_rows}
        if "access_change_cause" not in columns:
            conn.execute(
                "ALTER TABLE conversation_history_events ADD COLUMN access_change_cause TEXT "
                "CHECK(access_change_cause IN ('self_left','removed_by_admin','banned_by_admin','unknown'))"
            )
        if "actor_id" not in columns:
            conn.execute("ALTER TABLE conversation_history_events ADD COLUMN actor_id INTEGER")
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (55, strftime('%s', 'now'))")
        conn.commit()
        return 55
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_56(conn: sqlite3.Connection, current: int) -> int:
    """Separate exact tool names from stable capability and contract identity."""
    if current >= _TOOL_CAPABILITY_MIGRATION_56:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        column_rows = cast(list[tuple[object, ...]], conn.execute("PRAGMA table_info(runtime_observations)").fetchall())
        columns = {str(row[1]) for row in column_rows}
        if "tool_capability" not in columns:
            conn.execute("ALTER TABLE runtime_observations ADD COLUMN tool_capability TEXT")
        if "contract_version" not in columns:
            conn.execute("ALTER TABLE runtime_observations ADD COLUMN contract_version INTEGER")
        conn.execute(
            """UPDATE runtime_observations
                  SET tool_capability=CASE
                        WHEN tool_name IN ('get_sync_alerts','list_important_events','list_conversation_changes')
                          THEN 'conversation_changes'
                        ELSE tool_name
                      END,
                      contract_version=CASE
                        WHEN tool_name IN ('get_sync_alerts','list_important_events') THEN 0
                        ELSE 1
                      END
                WHERE kind='mcp.call'
                  AND (tool_capability IS NULL OR contract_version IS NULL)"""
        )
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (56, strftime('%s', 'now'))")
        conn.commit()
        return 56
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_57(conn: sqlite3.Connection, current: int) -> int:
    """Persist independent progressive entity-profile section outcomes."""
    return _apply_migration(
        conn,
        current,
        _ENTITY_PROFILE_SECTIONS_MIGRATION_57,
        [
            """CREATE TABLE IF NOT EXISTS entity_detail_sections (
                entity_id INTEGER NOT NULL,
                section TEXT NOT NULL CHECK(section IN (
                    'full_profile', 'common_chats', 'contact_overlap',
                    'avatar_history', 'personal_channel'
                )),
                status TEXT NOT NULL CHECK(status IN (
                    'fresh', 'stale', 'pending', 'unavailable', 'not_applicable'
                )),
                observed_at INTEGER,
                reason TEXT,
                payload_json TEXT,
                retry_at INTEGER,
                PRIMARY KEY(entity_id, section),
                FOREIGN KEY(entity_id) REFERENCES entities(id) ON DELETE CASCADE
            ) WITHOUT ROWID""",
            (
                "CREATE INDEX IF NOT EXISTS idx_entity_detail_sections_status "
                "ON entity_detail_sections(status, retry_at, observed_at)"
            ),
            """CREATE TABLE IF NOT EXISTS entity_profile_refresh_state (
                entity_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL CHECK(status IN ('failed', 'pending')),
                retry_at INTEGER,
                reason TEXT,
                updated_at INTEGER NOT NULL
            ) WITHOUT ROWID""",
        ],
    )


def _apply_migration_58(conn: sqlite3.Connection, current: int) -> int:
    """Add ordered author lookup paths used by Account Trace."""
    return _apply_migration(
        conn,
        current,
        _ACCOUNT_TRACE_INDEXES_MIGRATION_58,
        [
            _MESSAGES_ACCOUNT_TRACE_SENDER_INDEX_DDL,
            _MESSAGES_ACCOUNT_TRACE_POST_AUTHOR_INDEX_DDL,
        ],
    )


def _apply_migration_59(conn: sqlite3.Connection, current: int) -> int:
    """Add durable per-dialog scheduling for scheduled-message reconciliation."""
    if current >= _SCHEDULED_RECONCILIATION_MIGRATION_59:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_SCHEDULED_RECONCILIATION_STATE_DDL)
        conn.execute(_SCHEDULED_RECONCILIATION_REPAIR_INDEX_DDL)
        conn.execute(_SCHEDULED_RECONCILIATION_DISCOVERY_INDEX_DDL)
        conn.execute(_OWN_ONLY_DIALOGS_DDL)
        now = row_first_int(cast(tuple[object] | None, conn.execute("SELECT unixepoch()").fetchone()))
        conn.execute(
            """
            INSERT OR IGNORE INTO scheduled_reconciliation_state (
                dialog_id, repair_due_at, discovery_due_at, updated_at
            )
            SELECT candidate.dialog_id,
                   CASE WHEN active.dialog_id IS NULL THEN NULL ELSE :now END,
                   :now + (((candidate.dialog_id % :quiet_seconds) + :quiet_seconds) % :quiet_seconds),
                   :now
            FROM (
                SELECT dialog_id FROM dialogs
                 WHERE hidden = 0 AND type IN ('user', 'bot', 'channel')
                UNION
                SELECT dialog_id FROM own_only_dialogs
                UNION
                SELECT dialog_id FROM scheduled_messages WHERE message_state = 'scheduled'
            ) AS candidate
            LEFT JOIN (
                SELECT DISTINCT dialog_id FROM scheduled_messages WHERE message_state = 'scheduled'
            ) AS active ON active.dialog_id = candidate.dialog_id
            """,
            {"now": now, "quiet_seconds": _LEGACY_SCHEDULED_QUIET_DISCOVERY_SECONDS},
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_SCHEDULED_RECONCILIATION_MIGRATION_59,),
        )
        conn.commit()
        return _SCHEDULED_RECONCILIATION_MIGRATION_59
    except BaseException:
        conn.rollback()
        raise


def _table_column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in cast(list[tuple[object, ...]], conn.execute(f"PRAGMA table_info({table})"))}


def _migrate_activity_resume_state_v60(conn: sqlite3.Connection) -> None:
    activity_columns = _table_column_names(conn, "activity_dialog_state")
    if "hot_page_offset_id" not in activity_columns:
        conn.execute("ALTER TABLE activity_dialog_state ADD COLUMN hot_page_offset_id INTEGER")
    if "hot_window_max_id" not in activity_columns:
        conn.execute("ALTER TABLE activity_dialog_state ADD COLUMN hot_window_max_id INTEGER")
    if "hot_window_had_new" not in activity_columns:
        conn.execute(
            "ALTER TABLE activity_dialog_state ADD COLUMN hot_window_had_new "
            "INTEGER NOT NULL DEFAULT 0 CHECK(hot_window_had_new IN (0, 1))"
        )


def _migrate_dialog_reconciliation_state_v60(conn: sqlite3.Connection) -> None:
    if "revision" not in _table_column_names(conn, "dialogs"):
        conn.execute("ALTER TABLE dialogs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0)")
    conn.execute(_DIALOG_FULL_RECONCILIATION_STATE_DDL)
    conn.execute(_DIALOG_FULL_RECONCILIATION_BASELINE_DDL)
    conn.execute(_DIALOG_FULL_RECONCILIATION_UNSEEN_INDEX_DDL)
    conn.execute(_DIALOGS_REVISION_TRIGGER_DDL)
    conn.execute(
        "INSERT OR IGNORE INTO dialog_full_reconciliation_state(singleton, generation, status) VALUES (1, 0, 'idle')"
    )


def _migrate_delta_access_recovery_state_v60(conn: sqlite3.Connection) -> None:
    conn.execute(_DELTA_ACCESS_RECOVERY_STATE_DDL)
    conn.execute(_DELTA_ACCESS_RECOVERY_DUE_INDEX_DDL)
    conn.execute(_DELTA_ACCESS_RECOVERY_CLEAR_TRIGGER_DDL)


def _rebuild_entity_profile_refresh_state_v60(
    conn: sqlite3.Connection,
    refresh_columns: set[str],
) -> None:
    next_section_expr = "next_section" if "next_section" in refresh_columns else "'full_profile'"
    cursor_expr = "acquisition_cursor" if "acquisition_cursor" in refresh_columns else "0"
    # Copy through TEMP instead of renaming the old table.  ALTER TABLE
    # RENAME makes SQLite reparse every trigger in sqlite_schema.  Some
    # supported historical databases contain trigger definitions whose
    # referenced tables are introduced later in the migration chain;
    # reparsing those otherwise inert definitions aborts this upgrade.
    conn.execute(
        "CREATE TEMP TABLE entity_profile_refresh_state_v59_copy AS "
        "SELECT entity_id, status, retry_at, reason, updated_at, "
        f"{next_section_expr} AS next_section, {cursor_expr} AS acquisition_cursor "
        "FROM entity_profile_refresh_state"
    )
    conn.execute("DROP TABLE entity_profile_refresh_state")
    conn.execute(_ENTITY_PROFILE_REFRESH_STATE_V60_DDL)
    conn.execute(
        "INSERT INTO entity_profile_refresh_state("
        "entity_id, status, retry_at, reason, updated_at, next_section, acquisition_cursor) "
        "SELECT entity_id, status, retry_at, reason, updated_at, "
        "next_section, acquisition_cursor FROM entity_profile_refresh_state_v59_copy"
    )
    conn.execute("DROP TABLE entity_profile_refresh_state_v59_copy")


def _migrate_entity_profile_resume_state_v60(conn: sqlite3.Connection) -> None:
    refresh_columns = _table_column_names(conn, "entity_profile_refresh_state")
    refresh_schema_row = cast(
        tuple[str] | None,
        conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='entity_profile_refresh_state'"
        ).fetchone(),
    )
    refresh_schema = refresh_schema_row[0] if refresh_schema_row is not None else ""
    if {"next_section", "acquisition_cursor"} - refresh_columns or "'rejected'" not in refresh_schema:
        _rebuild_entity_profile_refresh_state_v60(conn, refresh_columns)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_profile_refresh_due "
        "ON entity_profile_refresh_state(status, retry_at, updated_at, entity_id)"
    )


def _apply_migration_60(conn: sqlite3.Connection, current: int) -> int:
    """Add restart-safe cursors for domain-owned durable demand slices."""
    if current >= _DOMAIN_RESUME_STATE_MIGRATION_60:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        _migrate_activity_resume_state_v60(conn)
        _migrate_dialog_reconciliation_state_v60(conn)
        _migrate_delta_access_recovery_state_v60(conn)
        _migrate_entity_profile_resume_state_v60(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_DOMAIN_RESUME_STATE_MIGRATION_60,),
        )
        conn.commit()
        return _DOMAIN_RESUME_STATE_MIGRATION_60
    except BaseException:
        conn.rollback()
        raise


def _entity_profile_refresh_state_v61_columns_and_schema(
    conn: sqlite3.Connection,
) -> tuple[set[str], str]:
    columns = _table_column_names(conn, "entity_profile_refresh_state")
    schema_row = cast(
        tuple[str] | None,
        conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='entity_profile_refresh_state'"
        ).fetchone(),
    )
    return columns, schema_row[0] if schema_row is not None else ""


def _entity_profile_refresh_state_v61_expressions(columns: set[str]) -> dict[str, str]:
    defaults = {
        "next_section": "'full_profile'",
        "acquisition_cursor": "0",
        "generation": "0",
        "started_at": "NULL",
        "pair_eligible": "0",
        "follow_up_required": "0",
        "profile_revision": "0",
    }
    return {name: name if name in columns else default for name, default in defaults.items()}


def _copy_entity_profile_refresh_state_v61(conn: sqlite3.Connection, columns: set[str]) -> None:
    expressions = _entity_profile_refresh_state_v61_expressions(columns)
    # Copy through TEMP instead of renaming the old table.  ALTER TABLE
    # RENAME makes SQLite reparse every trigger in sqlite_schema.  Some
    # supported historical databases contain trigger definitions whose
    # referenced tables are introduced later in the migration chain;
    # reparsing those otherwise inert definitions aborts this upgrade.
    conn.execute(
        "CREATE TEMP TABLE entity_profile_refresh_state_v60_copy AS SELECT "
        "entity_id, status, retry_at, reason, updated_at, "
        f"{expressions['next_section']} AS next_section, "
        f"{expressions['acquisition_cursor']} AS acquisition_cursor, "
        f"{expressions['generation']} AS generation, "
        f"{expressions['started_at']} AS started_at, "
        f"{expressions['pair_eligible']} AS pair_eligible, "
        f"{expressions['follow_up_required']} AS follow_up_required, "
        f"{expressions['profile_revision']} AS profile_revision "
        "FROM entity_profile_refresh_state"
    )
    conn.execute("DROP TABLE entity_profile_refresh_state")
    conn.execute(_ENTITY_PROFILE_REFRESH_STATE_V61_DDL)
    conn.execute(
        """INSERT INTO entity_profile_refresh_state(
            entity_id, status, retry_at, reason, updated_at, next_section,
            acquisition_cursor, generation, started_at, pair_eligible,
            follow_up_required, profile_revision
        ) SELECT entity_id, status, retry_at, reason, updated_at, next_section,
            acquisition_cursor, generation, started_at, pair_eligible,
            follow_up_required, profile_revision
        FROM entity_profile_refresh_state_v60_copy"""
    )
    conn.execute("DROP TABLE entity_profile_refresh_state_v60_copy")


def _rebuild_entity_profile_refresh_state_v61(conn: sqlite3.Connection) -> None:
    columns, schema = _entity_profile_refresh_state_v61_columns_and_schema(conn)
    required = {"generation", "started_at", "pair_eligible", "follow_up_required", "profile_revision"}
    if required <= columns and "'complete'" in schema:
        return
    if not columns:
        conn.execute(_ENTITY_PROFILE_REFRESH_STATE_V61_DDL)
        return
    _copy_entity_profile_refresh_state_v61(conn, columns)


def _apply_migration_61(conn: sqlite3.Connection, current: int) -> int:
    """Add fenced Entity Profile progress and bounded acquisition evidence."""
    if current >= _ENTITY_PROFILE_ACQUISITION_MIGRATION_61:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS entity_details (
                entity_id INTEGER PRIMARY KEY,
                detail_json TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                profile_revision INTEGER NOT NULL DEFAULT 0 CHECK(profile_revision >= 0),
                FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE CASCADE
            ) WITHOUT ROWID"""
        )
        detail_columns = _table_column_names(conn, "entity_details")
        if "profile_revision" not in detail_columns:
            conn.execute(
                "ALTER TABLE entity_details ADD COLUMN profile_revision INTEGER NOT NULL DEFAULT 0 "
                "CHECK(profile_revision >= 0)"
            )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS entity_detail_sections (
                entity_id INTEGER NOT NULL,
                section TEXT NOT NULL,
                status TEXT NOT NULL,
                observed_at INTEGER,
                reason TEXT,
                payload_json TEXT,
                retry_at INTEGER,
                PRIMARY KEY(entity_id, section),
                FOREIGN KEY(entity_id) REFERENCES entities(id) ON DELETE CASCADE
            ) WITHOUT ROWID"""
        )
        section_columns = _table_column_names(conn, "entity_detail_sections")
        section_alters = {
            "acquisition_generation": "ALTER TABLE entity_detail_sections ADD COLUMN acquisition_generation INTEGER",
            "acquisition_outcome": "ALTER TABLE entity_detail_sections ADD COLUMN acquisition_outcome TEXT",
            "provenance_json": "ALTER TABLE entity_detail_sections ADD COLUMN provenance_json TEXT",
            "normalization_version": "ALTER TABLE entity_detail_sections ADD COLUMN normalization_version TEXT",
            "observation_started_at": "ALTER TABLE entity_detail_sections ADD COLUMN observation_started_at INTEGER",
            "observation_completed_at": "ALTER TABLE entity_detail_sections ADD COLUMN observation_completed_at INTEGER",
            "acquisition_identity_json": "ALTER TABLE entity_detail_sections ADD COLUMN acquisition_identity_json TEXT",
        }
        for column, statement in section_alters.items():
            if column not in section_columns:
                conn.execute(statement)
        _rebuild_entity_profile_refresh_state_v61(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_profile_refresh_generation "
            "ON entity_profile_refresh_state(entity_id, generation, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_profile_refresh_due "
            "ON entity_profile_refresh_state(status, retry_at, updated_at, entity_id)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_ENTITY_PROFILE_ACQUISITION_MIGRATION_61,),
        )
        conn.commit()
        return _ENTITY_PROFILE_ACQUISITION_MIGRATION_61
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_62(conn: sqlite3.Connection, current: int) -> int:
    """Add ownership and paired-acquisition measurements after released v61."""
    if current >= _ENTITY_PROFILE_METADATA_MIGRATION_62:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        detail_columns = _table_column_names(conn, "entity_details")
        if detail_columns:
            if "profile_owner_account_id" not in detail_columns:
                conn.execute("ALTER TABLE entity_details ADD COLUMN profile_owner_account_id INTEGER")
            if "profile_observation_scope_json" not in detail_columns:
                conn.execute("ALTER TABLE entity_details ADD COLUMN profile_observation_scope_json TEXT")

        refresh_columns = _table_column_names(conn, "entity_profile_refresh_state")
        measurement_alters = {
            "pair_mode": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_mode TEXT CHECK(pair_mode IN ('enabled', 'disabled') OR pair_mode IS NULL)",
            "pair_full_profile_outcome": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_full_profile_outcome TEXT",
            "pair_personal_channel_outcome": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_personal_channel_outcome TEXT",
            "pair_full_profile_attempts": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_full_profile_attempts INTEGER NOT NULL DEFAULT 0 CHECK(pair_full_profile_attempts >= 0)",
            "pair_personal_channel_attempts": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_personal_channel_attempts INTEGER NOT NULL DEFAULT 0 CHECK(pair_personal_channel_attempts >= 0)",
            "pair_full_profile_retries": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_full_profile_retries INTEGER NOT NULL DEFAULT 0 CHECK(pair_full_profile_retries >= 0)",
            "pair_personal_channel_retries": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_personal_channel_retries INTEGER NOT NULL DEFAULT 0 CHECK(pair_personal_channel_retries >= 0)",
            "pair_attempts": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_attempts INTEGER NOT NULL DEFAULT 0 CHECK(pair_attempts >= 0)",
            "pair_retries": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_retries INTEGER NOT NULL DEFAULT 0 CHECK(pair_retries >= 0)",
            "pair_ready_at": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_ready_at INTEGER",
            "pair_readiness_latency_ms": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_readiness_latency_ms REAL",
            "pair_measurement_complete": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_measurement_complete INTEGER NOT NULL DEFAULT 0 CHECK(pair_measurement_complete IN (0, 1))",
            "pair_summary_watermark": "ALTER TABLE entity_profile_refresh_state ADD COLUMN pair_summary_watermark INTEGER",
        }
        for column, statement in measurement_alters.items():
            if column not in refresh_columns:
                conn.execute(statement)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_ENTITY_PROFILE_METADATA_MIGRATION_62,),
        )
        conn.commit()
        return _ENTITY_PROFILE_METADATA_MIGRATION_62
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_63(conn: sqlite3.Connection, current: int) -> int:
    """Materialise visible dialog rows for previously enrolled local peers."""
    if current >= _REALTIME_DM_DIALOG_BACKFILL_MIGRATION_63:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        has_entities = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'entities'").fetchone()
            is not None
        )
        entity_name = "e.name" if has_entities else "NULL"
        entity_type = "e.type" if has_entities else "NULL"
        entity_join = "LEFT JOIN entities e ON e.id = sd.dialog_id" if has_entities else ""
        conn.execute(
            f"""INSERT OR IGNORE INTO dialogs (
                    dialog_id, name, type, last_message_at, snapshot_at,
                    hidden, needs_refresh, archived, pinned,
                    unread_mentions_count, unread_reactions_count
                )
                SELECT sd.dialog_id,
                       {entity_name},
                       {entity_type},
                       COALESCE(
                           (SELECT MAX(m.sent_at) FROM messages m
                            WHERE m.dialog_id = sd.dialog_id),
                           sd.last_event_at,
                           sd.last_synced_at
                       ),
                       COALESCE(sd.last_event_at, sd.last_synced_at, unixepoch()),
                       0,
                       1,
                       0,
                       0,
                       0,
                       0
                  FROM synced_dialogs sd
                  LEFT JOIN dialogs d ON d.dialog_id = sd.dialog_id
                  {entity_join}
                 WHERE d.dialog_id IS NULL
                   AND sd.dialog_id > 0
                   AND sd.status != 'access_lost'
                   AND NOT EXISTS (
                       SELECT 1
                         FROM full_history_enrollment fhe
                        WHERE fhe.dialog_id = sd.dialog_id
                          AND fhe.enabled = 0
                          AND fhe.source = 'explicit'
                   )"""
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_REALTIME_DM_DIALOG_BACKFILL_MIGRATION_63,),
        )
        conn.commit()
        return _REALTIME_DM_DIALOG_BACKFILL_MIGRATION_63
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_64(conn: sqlite3.Connection, current: int) -> int:
    """Install the single-generation canonical dialog-directory lifecycle.

    The old full-reconciliation state is evidence of an attempted wrapper
    traversal, not a raw-directory receipt. Its unverifiable cursor is
    deliberately discarded and safely restarted during this one-time cutover;
    never promote it to complete or send it to semantic-invalid recovery.
    """
    if current >= _CANONICAL_DIALOG_DIRECTORY_MIGRATION_64:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_DIALOG_DIRECTORY_STATE_DDL)
        conn.execute(_DIALOG_DIRECTORY_STAGING_DDL)
        conn.execute(_DIALOG_DIRECTORY_BASELINE_DDL)
        conn.execute(_DIALOG_DIRECTORY_PINS_DDL)
        conn.execute(_DIALOG_DIRECTORY_UNSEEN_INDEX_DDL)
        conn.execute(_DIALOG_DIRECTORY_PUBLICATION_DDL)
        conn.execute(_DIALOG_DIRECTORY_PUBLISHED_PINS_DDL)
        conn.execute("INSERT OR IGNORE INTO dialog_directory_publication(singleton) VALUES (1)")
        legacy = cast(
            tuple[int, str, str | None, int, str | None, int] | None,
            conn.execute(
                "SELECT generation, status, offset_date, offset_id, offset_peer, observed_count "
                "FROM dialog_full_reconciliation_state WHERE singleton=1"
            ).fetchone(),
        )
        generation = 1
        status = "pending"
        offset_date: str | None = None
        offset_id = 0
        offset_peer: str | None = None
        observed_count = 0
        reason: str | None = None
        if legacy is not None:
            generation = max(1, legacy[0])
            if legacy[1] == "in_progress":
                # The identity is preserved, but a wrapper cursor is never
                # decoded as raw state. The owner restarts generation 1.
                status = "pending"
                offset_date, offset_id, offset_peer, observed_count = legacy[2:]
                reason = "legacy_wrapper_cursor_unverified"
        conn.execute(
            "INSERT OR IGNORE INTO dialog_directory_state("
            "singleton,generation,status,ordinary_status,pinned_main_status,pinned_archive_status,"
            "offset_date,offset_id,offset_peer,observed_count,reason) "
            "VALUES (1,?,?,?,?,?,?,?,?,?,?)",
            (
                generation,
                status,
                "pending",
                "pending",
                "pending",
                offset_date,
                offset_id,
                offset_peer,
                observed_count,
                reason,
            ),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_CANONICAL_DIALOG_DIRECTORY_MIGRATION_64,),
        )
        conn.commit()
        return _CANONICAL_DIALOG_DIRECTORY_MIGRATION_64
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_65(conn: sqlite3.Connection, current: int) -> int:
    """Retain canonical read cursors on the published local dialog snapshot."""
    if current >= _PUBLISHED_DIALOG_READ_CURSORS_MIGRATION_65:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = _table_column_names(conn, "dialogs")
        if "read_inbox_max_id" not in columns:
            conn.execute("ALTER TABLE dialogs ADD COLUMN read_inbox_max_id INTEGER")
        if "read_outbox_max_id" not in columns:
            conn.execute("ALTER TABLE dialogs ADD COLUMN read_outbox_max_id INTEGER")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_PUBLISHED_DIALOG_READ_CURSORS_MIGRATION_65,),
        )
        conn.commit()
        return _PUBLISHED_DIALOG_READ_CURSORS_MIGRATION_65
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_66(conn: sqlite3.Connection, current: int) -> int:
    """Add canonical identity and current eligibility facts without inventing provenance."""
    if current >= _CANONICAL_DIALOG_FACTS_MIGRATION_66:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        dialog_columns = _table_column_names(conn, "dialogs")
        dialog_alters = {
            "username": "ALTER TABLE dialogs ADD COLUMN username TEXT",
            "identity_observed_at": "ALTER TABLE dialogs ADD COLUMN identity_observed_at INTEGER",
            "identity_complete": "ALTER TABLE dialogs ADD COLUMN identity_complete INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1))",
            "identity_source": "ALTER TABLE dialogs ADD COLUMN identity_source TEXT",
        }
        for column, statement in dialog_alters.items():
            if column not in dialog_columns:
                conn.execute(statement)

        staging_columns = _table_column_names(conn, "dialog_directory_staging")
        staging_alters = {
            "username": "ALTER TABLE dialog_directory_staging ADD COLUMN username TEXT",
            "identity_observed_at": "ALTER TABLE dialog_directory_staging ADD COLUMN identity_observed_at INTEGER",
            "identity_complete": "ALTER TABLE dialog_directory_staging ADD COLUMN identity_complete INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1))",
            "identity_source": "ALTER TABLE dialog_directory_staging ADD COLUMN identity_source TEXT",
            "eligibility_category": "ALTER TABLE dialog_directory_staging ADD COLUMN eligibility_category TEXT",
            "eligibility_archived": "ALTER TABLE dialog_directory_staging ADD COLUMN eligibility_archived INTEGER",
            "eligibility_unread": "ALTER TABLE dialog_directory_staging ADD COLUMN eligibility_unread INTEGER",
            "eligibility_mute_until": "ALTER TABLE dialog_directory_staging ADD COLUMN eligibility_mute_until INTEGER",
            "eligibility_observed_at": "ALTER TABLE dialog_directory_staging ADD COLUMN eligibility_observed_at INTEGER",
        }
        for column, statement in staging_alters.items():
            if column not in staging_columns:
                conn.execute(statement)
        conn.execute(_DIALOG_DIRECTORY_FACTS_DDL)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_CANONICAL_DIALOG_FACTS_MIGRATION_66,),
        )
        conn.commit()
        return _CANONICAL_DIALOG_FACTS_MIGRATION_66
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_67(conn: sqlite3.Connection, current: int) -> int:
    """Cut folder projection over to local canonical directory facts.

    The old folder tables are retained under explicit legacy names.  They are
    historical projections without canonical provenance and must never be
    promoted into the new receipt.
    """
    if current >= _LOCAL_FOLDER_PROJECTION_MIGRATION_67:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_TELEGRAM_FOLDER_RULES_DDL)
        conn.execute(_TELEGRAM_FOLDER_MEMBERS_DDL)
        conn.execute(_TELEGRAM_FOLDER_PROJECTION_STATE_DDL)
        conn.execute(_TELEGRAM_FOLDER_PENDING_OBSERVATION_DDL)
        conn.execute("INSERT OR IGNORE INTO telegram_folder_projection_state(singleton) VALUES (1)")
        conn.execute("DELETE FROM daemon_state WHERE key LIKE 'folder_snapshot_staging_%'")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_LOCAL_FOLDER_PROJECTION_MIGRATION_67,),
        )
        conn.commit()
        return _LOCAL_FOLDER_PROJECTION_MIGRATION_67
    except BaseException:
        conn.rollback()
        raise


def _add_reaction_lifecycle_columns(conn: sqlite3.Connection) -> None:
    event_columns = _table_column_names(conn, "message_reaction_events")
    event_alters = {
        "detail_generation": "ALTER TABLE message_reaction_events ADD COLUMN detail_generation INTEGER NOT NULL DEFAULT 0",
        "page_ordinal": "ALTER TABLE message_reaction_events ADD COLUMN page_ordinal INTEGER NOT NULL DEFAULT 0",
        "display_generation": "ALTER TABLE message_reaction_events ADD COLUMN display_generation INTEGER NOT NULL DEFAULT 0",
    }
    for column, statement in event_alters.items():
        if event_columns and column not in event_columns:
            conn.execute(statement)

    status_columns = _table_column_names(conn, "message_reaction_event_status")
    status_alters = {
        "aggregate_generation": "ALTER TABLE message_reaction_event_status ADD COLUMN aggregate_generation INTEGER NOT NULL DEFAULT 1",
        "detail_generation": "ALTER TABLE message_reaction_event_status ADD COLUMN detail_generation INTEGER NOT NULL DEFAULT 0",
        "display_generation": "ALTER TABLE message_reaction_event_status ADD COLUMN display_generation INTEGER NOT NULL DEFAULT 0",
        "published_generation": "ALTER TABLE message_reaction_event_status ADD COLUMN published_generation INTEGER NOT NULL DEFAULT 0",
        "staged_count": "ALTER TABLE message_reaction_event_status ADD COLUMN staged_count INTEGER NOT NULL DEFAULT 0",
        "next_offset": "ALTER TABLE message_reaction_event_status ADD COLUMN next_offset TEXT",
        "next_attempt_at": "ALTER TABLE message_reaction_event_status ADD COLUMN next_attempt_at INTEGER",
        "failure_kind": "ALTER TABLE message_reaction_event_status ADD COLUMN failure_kind TEXT",
    }
    for column, statement in status_alters.items():
        if status_columns and column not in status_columns:
            conn.execute(statement)


def _legacy_reaction_tables(conn: sqlite3.Connection) -> set[str]:
    rows = cast(
        list[tuple[object, ...]],
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('messages','message_reactions_freshness','message_reaction_event_status','message_reaction_events','message_reactions')"
        ).fetchall(),
    )
    return {str(row[0]) for row in rows}


def _legacy_reaction_observation_queries(existing_tables: set[str]) -> list[str]:
    """Return legacy aggregate evidence queries in migration order."""
    sources = (
        (
            "SELECT dialog_id, message_id, checked_at FROM message_reactions_freshness",
            "message_reactions_freshness",
        ),
        (
            "SELECT dialog_id, message_id, checked_at FROM message_reaction_event_status",
            "message_reaction_event_status",
        ),
        (
            "SELECT dialog_id, message_id, fetched_at FROM message_reaction_events",
            "message_reaction_events",
        ),
        ("SELECT dialog_id, message_id, 0 FROM message_reactions", "message_reactions"),
    )
    return [query for query, table in sources if table in existing_tables]


def _backfill_legacy_reaction_aggregates(
    conn: sqlite3.Connection,
    existing_tables: set[str],
) -> None:
    """Create one aggregate receipt for each legacy source row key."""
    observation_queries = _legacy_reaction_observation_queries(existing_tables)
    keys = cast(
        list[tuple[int, int, int]],
        conn.execute(" UNION ALL ".join(observation_queries)).fetchall() if observation_queries else [],
    )
    seen: set[tuple[int, int]] = set()
    sequence = 0
    for dialog_id, message_id, observed_at in keys:
        key = (int(dialog_id), int(message_id))
        if key in seen:
            continue
        seen.add(key)
        sequence += 1
        row_count = 0
        if "message_reactions" in existing_tables:
            row_count = int(
                cast(
                    int,
                    conn.execute(
                        "SELECT COUNT(*) FROM message_reactions WHERE dialog_id = ? AND message_id = ?",
                        key,
                    ).fetchone()[0],
                )
            )
        conn.execute(
            "INSERT OR IGNORE INTO message_reaction_aggregate_state "
            "(dialog_id, message_id, generation, observed_at, observation_sequence, source, source_rank, aggregate_row_count) "
            "VALUES (?, ?, 1, ?, ?, 'legacy', 0, ?)",
            (*key, int(observed_at or 0), sequence, row_count),
        )

    conn.execute("INSERT OR IGNORE INTO message_reaction_observation_counter(singleton, next_sequence) VALUES (1, 0)")
    conn.execute(
        "UPDATE message_reaction_observation_counter SET next_sequence=MAX(next_sequence, "
        "COALESCE((SELECT MAX(observation_sequence) FROM message_reaction_aggregate_state), 0)) "
        "WHERE singleton=1"
    )


def _initialize_reaction_event_status(conn: sqlite3.Connection, now: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO message_reaction_event_status "
        "(dialog_id, message_id, aggregate_generation, detail_generation, display_generation, "
        "published_generation, checked_at, status, returned_count, staged_count, next_offset, next_attempt_at, failure_kind) "
        "SELECT dialog_id, message_id, generation, 0, 0, 0, ?, 'stale', 0, 0, NULL, ?, NULL "
        "FROM message_reaction_aggregate_state "
        "WHERE NOT EXISTS (SELECT 1 FROM message_reaction_event_status s "
        "WHERE s.dialog_id=message_reaction_aggregate_state.dialog_id "
        "AND s.message_id=message_reaction_aggregate_state.message_id)",
        (now, now),
    )
    conn.execute(
        "UPDATE message_reaction_event_status SET "
        "aggregate_generation=COALESCE(aggregate_generation, 1), "
        "staged_count=0, "
        "display_generation=CASE WHEN status IN ('complete','partial','unavailable') "
        "OR EXISTS (SELECT 1 FROM message_reaction_events e "
        "WHERE e.dialog_id=message_reaction_event_status.dialog_id "
        "AND e.message_id=message_reaction_event_status.message_id) THEN 1 ELSE 0 END, "
        "detail_generation=CASE WHEN status='complete' THEN aggregate_generation ELSE 0 END, "
        "published_generation=CASE WHEN status='complete' THEN aggregate_generation ELSE 0 END, "
        "next_attempt_at=CASE WHEN status IN ('partial','unavailable') THEN COALESCE(next_attempt_at, ?) ELSE next_attempt_at END",
        (now,),
    )
    conn.execute(
        "UPDATE message_reaction_events SET detail_generation=CASE WHEN EXISTS ("
        "SELECT 1 FROM message_reaction_event_status s WHERE s.dialog_id=message_reaction_events.dialog_id "
        "AND s.message_id=message_reaction_events.message_id AND s.status='complete') "
        "THEN 1 ELSE 0 END, display_generation=1"
    )


def _prune_orphaned_reaction_rows(conn: sqlite3.Connection, existing_tables: set[str]) -> None:
    if "messages" not in existing_tables:
        return
    for table in (
        "message_reactions",
        "message_reaction_events",
        "message_reaction_event_status",
        "message_reaction_aggregate_state",
    ):
        if table not in existing_tables and table != "message_reaction_aggregate_state":
            continue
        conn.execute(
            f"DELETE FROM {table} WHERE NOT EXISTS ("
            f"SELECT 1 FROM messages m WHERE m.dialog_id={table}.dialog_id "
            f"AND m.message_id={table}.message_id)"
        )


def _apply_migration_68(conn: sqlite3.Connection, current: int) -> int:
    """Split reaction aggregate observations from reactor-detail lifecycle."""
    if current >= _REACTION_DETAIL_LIFECYCLE_MIGRATION_68:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_MESSAGE_REACTION_AGGREGATE_STATE_DDL)
        conn.execute(_MESSAGE_REACTION_OBSERVATION_COUNTER_DDL)
        conn.execute(_MESSAGE_REACTION_EVENTS_DDL)
        conn.execute(_MESSAGE_REACTION_EVENT_STATUS_DDL)
        _add_reaction_lifecycle_columns(conn)
        existing_tables = _legacy_reaction_tables(conn)
        _backfill_legacy_reaction_aggregates(conn, existing_tables)
        now = int(time.time())
        _initialize_reaction_event_status(conn, now)
        _prune_orphaned_reaction_rows(conn, existing_tables)
        conn.execute(_MESSAGE_REACTION_DETAIL_DUE_INDEX_DDL)
        conn.execute("DROP TABLE IF EXISTS message_reactions_freshness")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_REACTION_DETAIL_LIFECYCLE_MIGRATION_68,),
        )
        conn.commit()
        return _REACTION_DETAIL_LIFECYCLE_MIGRATION_68
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_69(conn: sqlite3.Connection, current: int) -> int:
    """Add the singleton reaction-detail pacing window.

    The window is independent of per-message detail receipts.  Its counters
    reserve logical pages before any Telegram work starts, so a process
    restart or cancelled/failing request cannot make the same window eligible
    again.
    """
    if current >= _REACTION_DETAIL_PACING_MIGRATION_69:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_REACTION_DETAIL_PACING_STATE_DDL)
        conn.execute(
            "INSERT OR IGNORE INTO reaction_detail_pacing_state "
            "(singleton, window_started_at, release_at, claimed_pages, started_pages) "
            "VALUES (1, 0, 0, 0, 0)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_REACTION_DETAIL_PACING_MIGRATION_69,),
        )
        conn.commit()
        return _REACTION_DETAIL_PACING_MIGRATION_69
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_70(conn: sqlite3.Connection, current: int) -> int:
    """Persist normalized read-date outcomes and durable retry deadlines."""
    if current >= _READ_DATE_OUTCOME_MIGRATION_70:
        return current
    statements = [
        "ALTER TABLE message_read_facts ADD COLUMN reason TEXT NOT NULL DEFAULT 'legacy'",
        "ALTER TABLE message_read_facts ADD COLUMN next_attempt_at INTEGER",
        "UPDATE message_read_facts SET reason='resolved', next_attempt_at=NULL WHERE status='complete' AND read_at IS NOT NULL",
        (
            # One bounded retry is only for legacy rows that predate normalized reasons;
            # current probes compute deadlines from the active TTL and RPC retry-after.
            "UPDATE message_read_facts SET status='unavailable', read_at=NULL, reason='legacy', "
            "next_attempt_at=checked_at + 600 "
            "WHERE reason='legacy' AND NOT (status='complete' AND read_at IS NOT NULL)"
        ),
        _MESSAGE_READ_FACTS_NEXT_ATTEMPT_INDEX_DDL,
    ]
    return _apply_migration(conn, current, _READ_DATE_OUTCOME_MIGRATION_70, statements, ignore_duplicate_column=True)


def _read_date_expiry_witness(conn: sqlite3.Connection) -> tuple[object, ...] | None:
    return cast(
        tuple[object, ...] | None,
        conn.execute(
            "SELECT m.sent_at, m.dialog_id, m.message_id FROM messages m "
            "JOIN synced_dialogs sd ON sd.dialog_id=m.dialog_id "
            "JOIN full_history_enrollment fhe ON fhe.dialog_id=sd.dialog_id AND fhe.enabled=1 "
            "JOIN entities e ON e.id=m.dialog_id "
            "JOIN message_read_facts f ON f.dialog_id=m.dialog_id AND f.message_id=m.message_id "
            "WHERE sd.status='synced' AND lower(e.type)='user' AND m.out=1 AND m.is_deleted=0 "
            "AND sd.read_outbox_max_id IS NOT NULL AND m.message_id <= sd.read_outbox_max_id "
            "AND f.reason='message_too_old' AND m.sent_at > 0 AND m.sent_at <= f.checked_at "
            "ORDER BY m.sent_at DESC, m.dialog_id DESC, m.message_id DESC LIMIT 1"
        ).fetchone(),
    )


def _seed_read_date_expiry_witness(conn: sqlite3.Connection, witness: tuple[object, ...] | None) -> None:
    if witness is None:
        return
    state = cast(
        tuple[object, ...],
        conn.execute("SELECT expired_through_sent_at FROM read_date_expiry_state WHERE singleton=1").fetchone(),
    )
    current_cutoff = None if state[0] is None else int(cast(int | str, state[0]))
    witness_sent_at = int(cast(int | str, witness[0]))
    if current_cutoff is None or witness_sent_at > current_cutoff:
        conn.execute(
            "UPDATE read_date_expiry_state SET expired_through_sent_at=?, observed_at=?, "
            "witness_dialog_id=?, witness_message_id=? WHERE singleton=1",
            (witness_sent_at, int(time.time()), int(cast(int | str, witness[1])), int(cast(int | str, witness[2]))),
        )


def _classify_read_date_expiry_tail(conn: sqlite3.Connection) -> None:
    cutoff_row = cast(
        tuple[object, ...],
        conn.execute(
            "SELECT expired_through_sent_at, observed_at FROM read_date_expiry_state WHERE singleton=1"
        ).fetchone(),
    )
    if cutoff_row[0] is None:
        return
    cutoff = int(cast(int | str, cutoff_row[0]))
    observed_at = int(cast(int | str, cutoff_row[1] or int(time.time())))
    eligibility = (
        "JOIN synced_dialogs sd ON sd.dialog_id=m.dialog_id "
        "JOIN full_history_enrollment fhe ON fhe.dialog_id=sd.dialog_id AND fhe.enabled=1 "
        "JOIN entities e ON e.id=m.dialog_id "
        "WHERE sd.status='synced' AND lower(e.type)='user' AND m.out=1 AND m.is_deleted=0 "
        "AND sd.read_outbox_max_id IS NOT NULL AND m.message_id <= sd.read_outbox_max_id "
        "AND m.sent_at <= ?"
    )
    conn.execute(
        "INSERT INTO message_read_facts "
        "(dialog_id, message_id, read_at, checked_at, status, reason, next_attempt_at) "
        "SELECT m.dialog_id, m.message_id, NULL, ?, 'unavailable', 'message_too_old', NULL "
        "FROM messages m " + eligibility + " AND NOT EXISTS (SELECT 1 FROM message_read_facts f "
        "WHERE f.dialog_id=m.dialog_id AND f.message_id=m.message_id)",
        (observed_at, cutoff),
    )
    # The fact table stores current exact-date availability, so retryable and
    # legacy "not read yet" rows below the proven cutoff are converted here.
    conn.execute(
        "UPDATE message_read_facts SET read_at=NULL, checked_at=?, status='unavailable', "
        "reason='message_too_old', next_attempt_at=NULL "
        "WHERE reason IN ('legacy', 'date_omitted', 'message_not_read_yet', 'flood_wait', 'transient') "
        "AND EXISTS (SELECT 1 FROM messages m " + eligibility + " AND m.dialog_id=message_read_facts.dialog_id "
        "AND m.message_id=message_read_facts.message_id)",
        (observed_at, cutoff),
    )


def _apply_migration_71(conn: sqlite3.Connection, current: int) -> int:
    """Seed the durable Telegram read-date expiry cutoff from old witnesses."""
    if current >= _READ_DATE_EXPIRY_CUTOFF_MIGRATION_71:
        return current
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_READ_DATE_EXPIRY_STATE_DDL)
        conn.execute("INSERT OR IGNORE INTO read_date_expiry_state(singleton) VALUES (1)")
        _seed_read_date_expiry_witness(conn, _read_date_expiry_witness(conn))
        _classify_read_date_expiry_tail(conn)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_READ_DATE_EXPIRY_CUTOFF_MIGRATION_71,),
        )
        conn.commit()
        return _READ_DATE_EXPIRY_CUTOFF_MIGRATION_71
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_72(conn: sqlite3.Connection, current: int) -> int:
    """Add per-dialog receipts for persisted message topic attribution.

    These fields describe only the quality of the local message projection.
    Existing history is deliberately left ``unknown``: a schema upgrade did
    not observe Telegram and therefore cannot establish topic absence.
    """
    return _apply_migration(
        conn,
        current,
        _TOPIC_ATTRIBUTION_RECEIPT_MIGRATION_72,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN topic_attribution_version INTEGER NOT NULL DEFAULT 0",
            (
                "ALTER TABLE synced_dialogs ADD COLUMN topic_attribution_state TEXT NOT NULL DEFAULT 'unknown' "
                "CHECK (topic_attribution_state IN ('unknown', 'partial', 'complete'))"
            ),
            "ALTER TABLE synced_dialogs ADD COLUMN topic_attribution_observed_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN topic_attribution_completed_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN topic_attribution_no_topic_count INTEGER NOT NULL DEFAULT 0",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_73(conn: sqlite3.Connection, current: int) -> int:
    """Remove the durable state key left by the completed repair campaign."""
    return _apply_migration(
        conn,
        current,
        _REMOVE_TOPIC_ATTRIBUTION_CAMPAIGN_MIGRATION_73,
        ["DELETE FROM daemon_state WHERE key = 'topic_attribution_campaign_v1'"],
    )


_DIALOGS_V74_DDL = """
CREATE TABLE dialogs_v74 (
    dialog_id               INTEGER PRIMARY KEY,
    name                    TEXT,
    type                    TEXT,
    archived                INTEGER NOT NULL DEFAULT 0,
    pinned                  INTEGER NOT NULL DEFAULT 0,
    members                 INTEGER,
    created                 INTEGER,
    last_message_at         INTEGER,
    snapshot_at             INTEGER,
    hidden                  INTEGER NOT NULL DEFAULT 0,
    needs_refresh           INTEGER NOT NULL DEFAULT 0,
    unread_mentions_count   INTEGER NOT NULL DEFAULT 0,
    unread_reactions_count  INTEGER NOT NULL DEFAULT 0,
    unread_count            INTEGER,
    unread_mark             INTEGER,
    unread_count_observed_at INTEGER,
    unread_mark_observed_at INTEGER,
    linked_chat_id          INTEGER,
    linked_chat_resolved_at INTEGER,
    revision                INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
    read_inbox_max_id       INTEGER,
    read_outbox_max_id      INTEGER,
    username                TEXT,
    identity_observed_at    INTEGER,
    identity_complete       INTEGER NOT NULL DEFAULT 0 CHECK(identity_complete IN (0, 1)),
    identity_source         TEXT CHECK(identity_source IN ('directory', 'realtime', 'mixed', 'legacy') OR identity_source IS NULL)
)
"""


def _apply_migration_74(conn: sqlite3.Connection, current: int) -> int:
    """Cut drafts over to their account-owned current projection.

    Existing dialog previews were a lossy, directory-owned side effect.  They
    are deliberately discarded instead of being promoted into draft authority.
    Rebuilding the two finite directory tables removes the column from both
    fresh and upgraded databases and restarts any interrupted directory pass.
    """
    if current >= _DRAFT_PROJECTION_CUTOVER_MIGRATION_74:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        dialog_columns = _table_column_names(conn, "dialogs")
        staging_columns = _table_column_names(conn, "dialog_directory_staging")
        if "draft_text" in dialog_columns:
            triggers = cast(
                list[tuple[str, str]],
                conn.execute(
                    "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='dialogs' AND sql IS NOT NULL"
                ).fetchall(),
            )
            for name, _ in triggers:
                conn.execute(f"DROP TRIGGER {name}")
            conn.execute(_DIALOGS_V74_DDL)
            conn.execute(
                "INSERT INTO dialogs_v74("
                "dialog_id,name,type,archived,pinned,members,created,last_message_at,snapshot_at,hidden,needs_refresh,"
                "unread_mentions_count,unread_reactions_count,unread_count,unread_mark,unread_count_observed_at,"
                "unread_mark_observed_at,linked_chat_id,linked_chat_resolved_at,revision,read_inbox_max_id,"
                "read_outbox_max_id,username,identity_observed_at,identity_complete,identity_source) "
                "SELECT dialog_id,name,type,archived,pinned,members,created,last_message_at,snapshot_at,hidden,needs_refresh,"
                "unread_mentions_count,unread_reactions_count,unread_count,unread_mark,unread_count_observed_at,"
                "unread_mark_observed_at,linked_chat_id,linked_chat_resolved_at,revision,read_inbox_max_id,"
                "read_outbox_max_id,username,identity_observed_at,identity_complete,identity_source FROM dialogs"
            )
            # Triggers on other tables may read ``dialogs`` in their body.  Do
            # not collect and recreate those unrelated triggers: legacy rename
            # mode keeps their SQL valid while the replacement is installed.
            conn.execute("PRAGMA legacy_alter_table=ON")
            conn.execute("DROP TABLE dialogs")
            conn.execute("ALTER TABLE dialogs_v74 RENAME TO dialogs")
            conn.execute("PRAGMA legacy_alter_table=OFF")
            for _, statement in triggers:
                conn.execute(statement)
            conn.execute(_DIALOGS_HIDDEN_PINNED_INDEX_DDL)
            conn.execute(_DIALOGS_TYPE_INDEX_DDL)
            conn.execute(_DIALOGS_SNAPSHOT_AT_INDEX_DDL)
            conn.execute(_DIALOGS_NEEDS_REFRESH_INDEX_DDL)
            conn.execute(_DIALOGS_REVISION_TRIGGER_DDL)
        if "draft_text" in staging_columns:
            conn.execute("DROP TABLE dialog_directory_staging")
            conn.execute(_DIALOG_DIRECTORY_STAGING_DDL)
            conn.execute("DELETE FROM dialog_directory_baseline")
            conn.execute("DELETE FROM dialog_directory_pins")
            conn.execute(
                "UPDATE dialog_directory_state SET status='pending',ordinary_status='pending',"
                "pinned_main_status='pending',pinned_archive_status='pending',offset_date=NULL,offset_id=0,"
                "offset_peer=NULL,observation_started_at=NULL,observation_completed_at=NULL,observed_count=0,"
                "reason='draft_projection_cutover',retry_at=NULL WHERE singleton=1"
            )
        conn.execute(_DRAFT_CURRENT_DDL)
        conn.execute(_DRAFT_SYNC_STATE_DDL)
        conn.execute(_DRAFT_PROJECTION_RUNTIME_DDL)
        conn.execute("INSERT OR IGNORE INTO draft_projection_runtime(singleton) VALUES (1)")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
            (_DRAFT_PROJECTION_CUTOVER_MIGRATION_74,),
        )
        conn.commit()
        return _DRAFT_PROJECTION_CUTOVER_MIGRATION_74
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_75(conn: sqlite3.Connection, current: int) -> int:
    """Add durable draft recovery backoff and remove the redundant key-prefix index."""
    return _apply_migration(
        conn,
        current,
        _DRAFT_RECOVERY_SCHEMA_75,
        [
            (
                "ALTER TABLE draft_projection_runtime ADD COLUMN recovery_failure_count INTEGER NOT NULL DEFAULT 0 "
                "CHECK(recovery_failure_count >= 0)"
            ),
            "DROP INDEX IF EXISTS idx_draft_current_account_dialog",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_76(conn: sqlite3.Connection, current: int) -> int:
    """Persist Telegram source ordering and remove revision baselines."""
    return _apply_migration(
        conn,
        current,
        _DRAFT_SOURCE_ORDER_SCHEMA_76,
        [
            (
                "ALTER TABLE draft_current ADD COLUMN source_order_at INTEGER "
                "CHECK(source_order_at IS NULL OR source_order_at >= 0)"
            ),
            (
                "ALTER TABLE draft_sync_state ADD COLUMN source_order_floor INTEGER "
                "CHECK(source_order_floor IS NULL OR source_order_floor >= 0)"
            ),
            _DRAFT_ORDER_UNCERTAINTY_DDL,
            "DROP TABLE IF EXISTS draft_snapshot_baseline",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_77(conn: sqlite3.Connection, current: int) -> int:
    """Retain per-channel linked-chat generations and retry state."""
    if current >= _LINKED_CHAT_FACT_DEMAND_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _LINKED_CHAT_FACT_DEMAND_MIGRATION,
        [
            """CREATE TABLE IF NOT EXISTS linked_chat_fact_state (
                channel_id INTEGER PRIMARY KEY,
                generation INTEGER NOT NULL DEFAULT 0 CHECK(generation >= 0),
                pending_generation INTEGER,
                requested_at INTEGER,
                retry_at INTEGER,
                failure_count INTEGER NOT NULL DEFAULT 0 CHECK(failure_count >= 0),
                CHECK(pending_generation IS NULL OR pending_generation = generation)
            ) WITHOUT ROWID""",
            (
                "CREATE INDEX IF NOT EXISTS idx_linked_chat_fact_state_due "
                "ON linked_chat_fact_state(retry_at, channel_id) WHERE pending_generation IS NOT NULL"
            ),
        ],
    )


def _reset_pre78_directory_generation(conn: sqlite3.Connection) -> None:
    state = cast(
        tuple[int, str] | None,
        conn.execute("SELECT generation,status FROM dialog_directory_state WHERE singleton=1").fetchone(),
    )
    if state is None or state[1] not in {"in_progress", "incomplete"}:
        return
    generation = state[0]
    conn.execute("DELETE FROM dialog_directory_staging WHERE generation=?", (generation,))
    conn.execute("DELETE FROM dialog_directory_baseline WHERE generation=?", (generation,))
    conn.execute("DELETE FROM dialog_directory_pins WHERE generation=?", (generation,))
    conn.execute(
        "UPDATE dialog_directory_state SET status='pending',ordinary_status='pending',"
        "pinned_main_status='pending',pinned_archive_status='pending',offset_date=NULL,offset_id=0,"
        "offset_peer=NULL,observation_started_at=NULL,observation_completed_at=NULL,observed_count=0,"
        "reason='identity_baseline_cutover',retry_at=NULL WHERE singleton=1"
    )


def _dialog_needs_v78_rebuild(conn: sqlite3.Connection) -> bool:
    columns = _table_column_names(conn, "dialogs")
    schema_row = cast(
        tuple[str | None] | None,
        conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='dialogs'").fetchone(),
    )
    schema_sql = "" if schema_row is None or schema_row[0] is None else schema_row[0]
    return "identity_revision" not in columns or "profile" not in schema_sql


def _seed_v78_dialog_facts(conn: sqlite3.Connection, columns: set[str]) -> None:
    names = [
        "dialog_id",
        "name",
        "type",
        "archived",
        "pinned",
        "members",
        "created",
        "last_message_at",
        "snapshot_at",
        "hidden",
        "needs_refresh",
        "unread_mentions_count",
        "unread_reactions_count",
        "unread_count",
        "unread_mark",
        "unread_count_observed_at",
        "unread_mark_observed_at",
        "linked_chat_id",
        "linked_chat_resolved_at",
        "revision",
        "read_inbox_max_id",
        "read_outbox_max_id",
        "username",
        "identity_observed_at",
        "identity_complete",
        "identity_source",
    ]
    present = [name for name in names if name in columns]
    conn.execute(f"INSERT INTO dialogs_v78({','.join(present)}) SELECT {','.join(present)} FROM dialogs")
    conn.execute(
        "UPDATE dialogs_v78 SET identity_source='legacy',identity_complete=0,identity_observed_at=NULL "
        "WHERE identity_source IS NULL AND (length(trim(COALESCE(name,'')))>0 "
        "OR length(trim(COALESCE(username,'')))>0 OR (type IS NOT NULL AND lower(trim(type)) NOT IN ('','unknown'))) "
    )


def _rebuild_dialogs_for_v78(conn: sqlite3.Connection) -> None:
    if not _dialog_needs_v78_rebuild(conn):
        return
    triggers = cast(
        list[tuple[str, str]],
        conn.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='dialogs' AND sql IS NOT NULL"
        ).fetchall(),
    )
    for name, _ in triggers:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute(_DIALOGS_V78_DDL)
    _seed_v78_dialog_facts(conn, _table_column_names(conn, "dialogs"))
    conn.execute("PRAGMA legacy_alter_table=ON")
    conn.execute("DROP TABLE dialogs")
    conn.execute("ALTER TABLE dialogs_v78 RENAME TO dialogs")
    conn.execute("PRAGMA legacy_alter_table=OFF")
    for _, statement in triggers:
        conn.execute(statement)
    for statement in (
        _DIALOGS_HIDDEN_PINNED_INDEX_DDL,
        _DIALOGS_TYPE_INDEX_DDL,
        _DIALOGS_SNAPSHOT_AT_INDEX_DDL,
        _DIALOGS_NEEDS_REFRESH_INDEX_DDL,
    ):
        conn.execute(statement)


def _install_v78_directory_schema(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TRIGGER IF EXISTS dialogs_revision_after_update")
    conn.execute(_DIALOGS_REVISION_TRIGGER_DDL)
    baseline_columns = _table_column_names(conn, "dialog_directory_baseline")
    if "baseline_identity_revision" not in baseline_columns:
        conn.execute(
            "ALTER TABLE dialog_directory_baseline ADD COLUMN baseline_identity_revision INTEGER NOT NULL DEFAULT 0 CHECK(baseline_identity_revision >= 0)"
        )
    conn.execute("DROP TABLE IF EXISTS dialog_directory_staging")
    conn.execute(_DIALOG_DIRECTORY_STAGING_DDL)


def _apply_migration_78(conn: sqlite3.Connection, current: int) -> int:
    """Separate directory presence and dialog identity fences."""
    if current >= _DIALOG_IDENTITY_OWNER_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        _reset_pre78_directory_generation(conn)
        _rebuild_dialogs_for_v78(conn)
        _install_v78_directory_schema(conn)
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (78, strftime('%s','now'))")
        conn.commit()
        return 78
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_79(conn: sqlite3.Connection, current: int) -> int:
    """Preserve newly observed formatting and service facts; old rows stay unknown."""
    if current >= _MESSAGE_COMPOSITION_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("messages", "scheduled_messages"):
            columns = _table_column_names(conn, table)
            for column in ("formatting_entities", "service_action"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (79, strftime('%s','now'))")
        conn.commit()
        return 79
    except BaseException:
        conn.rollback()
        raise


def _apply_migrations_64_to_67(conn: sqlite3.Connection, current: int) -> int:
    """Apply the ordered canonical-directory and folder migrations."""
    if _CURRENT_SCHEMA_VERSION >= _CANONICAL_DIALOG_DIRECTORY_MIGRATION_64:
        current = _apply_migration_64(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _PUBLISHED_DIALOG_READ_CURSORS_MIGRATION_65:
        current = _apply_migration_65(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _CANONICAL_DIALOG_FACTS_MIGRATION_66:
        current = _apply_migration_66(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _LOCAL_FOLDER_PROJECTION_MIGRATION_67:
        current = _apply_migration_67(conn, current)
    return current


def _repair_v54_schema_ledger(conn: sqlite3.Connection, current: int) -> int:
    """Repair the v54 migration ledger when its physical tables already exist."""
    v54_tables = {
        str(item[0])
        for item in cast(
            list[tuple[object]], conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )
    }
    if {"runtime_observations", "conversation_history_events", "event_recovery_ledger"} <= v54_tables:
        for version in range(51, 55):
            conn.execute(
                "INSERT OR IGNORE INTO schema_version VALUES (?, strftime('%s', 'now'))",
                (version,),
            )
        conn.commit()
        return max(current, 54)
    return current


def _apply_migration_80(conn: sqlite3.Connection, current: int) -> int:
    fts_exists = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'").fetchone() is not None
    )
    return _apply_migration(
        conn,
        current,
        80,
        [
            "CREATE TABLE nonchannel_message_deletions(message_id INTEGER PRIMARY KEY,deleted_at INTEGER NOT NULL)",
            "CREATE INDEX idx_messages_nonchannel_message_id ON messages(message_id,dialog_id) WHERE dialog_id >= -1000000000000",
            "ALTER TABLE synced_dialogs ADD COLUMN delta_message_id INTEGER",
            "ALTER TABLE topic_metadata ADD COLUMN observation_order INTEGER NOT NULL DEFAULT 0",
            "CREATE TABLE message_observations (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, observation_order INTEGER NOT NULL, is_deleted INTEGER NOT NULL DEFAULT 0, source_rank INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID",
            "INSERT INTO message_observations(dialog_id,message_id,observation_order,is_deleted) SELECT dialog_id,message_id,0,is_deleted FROM messages",
            "CREATE TABLE scheduled_publication_evidence (dialog_id INTEGER NOT NULL,published_message_id INTEGER NOT NULL,published_at INTEGER,verified_at INTEGER NOT NULL,PRIMARY KEY(dialog_id,published_message_id)) WITHOUT ROWID",
            "CREATE TABLE message_fts_keys (id INTEGER PRIMARY KEY,dialog_id INTEGER NOT NULL,message_id INTEGER NOT NULL,UNIQUE(dialog_id,message_id))",
            *(
                [
                    "INSERT INTO message_fts_keys(id,dialog_id,message_id) SELECT MIN(rowid),dialog_id,message_id FROM messages_fts GROUP BY dialog_id,message_id"
                ]
                if fts_exists
                else []
            ),
            "INSERT OR IGNORE INTO message_fts_keys(dialog_id,message_id) SELECT dialog_id,message_id FROM messages",
            "CREATE TRIGGER message_fts_key_insert AFTER INSERT ON messages BEGIN INSERT INTO message_fts_keys(dialog_id,message_id) VALUES(NEW.dialog_id,NEW.message_id) ON CONFLICT(dialog_id,message_id) DO NOTHING; END",
        ],
    )


def _apply_migration_81(conn: sqlite3.Connection, current: int) -> int:
    """Fence refresh completion and retain peer-local history retry state."""
    return _apply_migration(
        conn,
        current,
        81,
        [
            "ALTER TABLE synced_dialogs ADD COLUMN delta_refresh_generation INTEGER NOT NULL DEFAULT 0 CHECK(delta_refresh_generation >= 0)",
            "UPDATE synced_dialogs SET delta_refresh_generation=1 WHERE delta_refresh_requested_at IS NOT NULL",
            "ALTER TABLE synced_dialogs ADD COLUMN full_sync_retry_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN delta_retry_at INTEGER",
        ],
    )


def _apply_migration_82(conn: sqlite3.Connection, current: int) -> int:
    """Retain per-message reaction list capability; old observations stay unknown."""
    if current >= _REACTION_VISIBILITY_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        if "can_see_list" not in _table_column_names(conn, "message_reaction_aggregate_state"):
            conn.execute(
                "ALTER TABLE message_reaction_aggregate_state "
                "ADD COLUMN can_see_list INTEGER CHECK (can_see_list IN (0, 1))"
            )
        conn.execute("INSERT OR IGNORE INTO schema_version VALUES (82, strftime('%s','now'))")
        conn.commit()
        return 82
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_83(conn: sqlite3.Connection, current: int) -> int:
    """Order profile field updates without duplicating canonical values."""
    return _apply_migration(
        conn,
        current,
        _PROFILE_FIELD_OBSERVATIONS_MIGRATION,
        [
            (
                "CREATE TABLE IF NOT EXISTS entity_profile_field_observations ("
                "entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE, "
                "field TEXT NOT NULL, owner_account_id INTEGER NOT NULL, "
                "observation_order INTEGER NOT NULL CHECK (observation_order > 0), "
                "observed_at INTEGER NOT NULL, "
                "source TEXT NOT NULL CHECK (source IN ('rpc', 'update', 'min')), "
                "PRIMARY KEY (entity_id, field)) WITHOUT ROWID"
            )
        ],
    )


def _apply_migration_84(conn: sqlite3.Connection, current: int) -> int:
    """Separate catalog membership and complete enumeration from topic facts."""
    return _apply_migration(
        conn,
        current,
        _TOPIC_CATALOG_MIGRATION,
        [
            "ALTER TABLE topic_metadata ADD COLUMN catalog_present INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE topic_metadata ADD COLUMN seen_generation INTEGER NOT NULL DEFAULT 0",
            """CREATE TABLE topic_catalog_state (
                dialog_id INTEGER PRIMARY KEY,
                revision INTEGER NOT NULL DEFAULT 1,
                scan_revision INTEGER,
                generation INTEGER,
                completed_at INTEGER,
                pending INTEGER NOT NULL DEFAULT 1,
                applicable INTEGER,
                capability_observation_order INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                retry_at INTEGER,
                offset_date INTEGER,
                offset_id INTEGER NOT NULL DEFAULT 0,
                offset_topic INTEGER NOT NULL DEFAULT 0,
                expected_count INTEGER,
                order_by_create_date INTEGER,
                cursors TEXT NOT NULL DEFAULT '[]'
            )""",
            """CREATE TRIGGER topic_catalog_identity_changed AFTER UPDATE OF type ON dialogs
            WHEN OLD.type IS NOT NEW.type AND EXISTS (
                SELECT 1 FROM full_history_enrollment WHERE dialog_id=NEW.dialog_id AND enabled=1
            ) BEGIN
                INSERT INTO topic_catalog_state(dialog_id,reason) VALUES (NEW.dialog_id,'identity_changed')
                ON CONFLICT(dialog_id) DO UPDATE SET revision=revision+1,pending=1,
                reason=excluded.reason,retry_at=NULL;
            END""",
        ],
    )


def _apply_late_migrations(conn: sqlite3.Connection, current: int) -> int:
    """Apply the conditional current-schema migration tail."""
    if _CURRENT_SCHEMA_VERSION >= _ENTITY_PROFILE_ACQUISITION_MIGRATION_61:
        current = _apply_migration_61(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _ENTITY_PROFILE_METADATA_MIGRATION_62:
        current = _apply_migration_62(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _REALTIME_DM_DIALOG_BACKFILL_MIGRATION_63:
        current = _apply_migration_63(conn, current)
    current = _apply_migrations_64_to_67(conn, current)
    current = _apply_migrations_68_to_71(conn, current)
    current = _apply_migrations_72_to_76(conn, current)
    return _apply_migrations_77_to_83(conn, current)


def _apply_migrations_77_to_83(conn: sqlite3.Connection, current: int) -> int:
    """Apply durable observation and lifecycle metadata migrations."""
    if _CURRENT_SCHEMA_VERSION >= _LINKED_CHAT_FACT_DEMAND_MIGRATION:
        current = _apply_migration_77(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DIALOG_IDENTITY_OWNER_MIGRATION:
        current = _apply_migration_78(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _MESSAGE_COMPOSITION_MIGRATION:
        current = _apply_migration_79(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _MESSAGE_OBSERVATION_MIGRATION:
        current = _apply_migration_80(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _HISTORY_PEER_FAIRNESS_MIGRATION:
        current = _apply_migration_81(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _REACTION_VISIBILITY_MIGRATION:
        current = _apply_migration_82(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _PROFILE_FIELD_OBSERVATIONS_MIGRATION:
        current = _apply_migration_83(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _TOPIC_CATALOG_MIGRATION:
        current = _apply_migration_84(conn, current)
    return current


def _apply_migrations_68_to_71(conn: sqlite3.Connection, current: int) -> int:
    """Apply reaction and read-date migrations after the directory cutover."""
    if _CURRENT_SCHEMA_VERSION >= _REACTION_DETAIL_LIFECYCLE_MIGRATION_68:
        current = _apply_migration_68(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _REACTION_DETAIL_PACING_MIGRATION_69:
        current = _apply_migration_69(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _READ_DATE_OUTCOME_MIGRATION_70:
        current = _apply_migration_70(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _READ_DATE_EXPIRY_CUTOFF_MIGRATION_71:
        current = _apply_migration_71(conn, current)
    return current


def _apply_migrations_72_to_76(conn: sqlite3.Connection, current: int) -> int:
    """Apply topic-receipt cleanup and the finite draft ownership cutover."""
    if _CURRENT_SCHEMA_VERSION >= _TOPIC_ATTRIBUTION_RECEIPT_MIGRATION_72:
        current = _apply_migration_72(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _REMOVE_TOPIC_ATTRIBUTION_CAMPAIGN_MIGRATION_73:
        current = _apply_migration_73(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DRAFT_PROJECTION_CUTOVER_MIGRATION_74:
        current = _apply_migration_74(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DRAFT_RECOVERY_SCHEMA_75:
        current = _apply_migration_75(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DRAFT_SOURCE_ORDER_SCHEMA_76:
        current = _apply_migration_76(conn, current)
    return current


def _apply_migrations(conn: sqlite3.Connection) -> None:  # noqa: PLR0915
    """Apply WAL mode and all pending schema migrations in version order."""
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc).lower():
            raise
        logger.debug("sync_db WAL pragma skipped (DB locked), will retry next open")

    has_ledger = cast(
        tuple[object, ...] | None,
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone(),
    )
    row = (
        cast(tuple[object | None, ...] | None, conn.execute("SELECT MAX(version) FROM schema_version").fetchone())
        if has_ledger
        else None
    )
    current = row_first_int(row)
    current = _apply_migrations_1_to_5(conn, current)
    current = _apply_migrations_6_to_10(conn, current)
    current = _apply_migrations_11_to_15(conn, current)
    current = _apply_migrations_16_to_20(conn, current)
    current = _apply_migrations_21_to_28(conn, current)
    current = _apply_migration_29(conn, current)
    current = _apply_migration_30(conn, current)
    current = _apply_migration_31(conn, current)
    current = _apply_migration_32(conn, current)
    current = _apply_migration_33(conn, current)
    current = _apply_migration_34(conn, current)
    current = _apply_migration_35(conn, current)
    current = _apply_migration_36(conn, current)
    current = _apply_migration_37(conn, current)
    current = _apply_migration_38(conn, current)
    current = _apply_migration_39(conn, current)
    current = _apply_migration_40(conn, current)
    current = _apply_migration_41(conn, current)
    current = _apply_migration_42(conn, current)
    current = _apply_migration_43(conn, current)
    current = _apply_migration_44(conn, current)
    current = _apply_migration_45(conn, current)
    current = _apply_migration_46(conn, current)
    current = _apply_migration_47(conn, current)
    current = _apply_migration_48(conn, current)
    current = _apply_migration_49(conn, current)
    current = _apply_migration_50(conn, current)
    # A schema-version ledger can be manually damaged while the v54 tables
    # remain intact. Never replay the destructive event-store migrations over
    # that already-current physical schema; repair only the ledger.
    current = _repair_v54_schema_ledger(conn, current)
    current = _apply_migration_51(conn, current)
    current = _apply_migration_52(conn, current)
    current = _apply_migration_53(conn, current)
    current = _apply_migration_54(conn, current)
    current = _apply_migration_55(conn, current)
    current = _apply_migration_56(conn, current)
    current = _apply_migration_57(conn, current)
    current = _apply_migration_58(conn, current)
    current = _apply_migration_59(conn, current)
    current = _apply_migration_60(conn, current)
    current = _apply_late_migrations(conn, current)
    current = _apply_migrations_85_to_92(conn, current)
    current = _apply_migrations_93_to_100(conn, current)
    current = _apply_migrations_101_to_102(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _TODO_MEDIA_MIGRATION:
        current = _apply_migration_103(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DIALOG_LISTING_EVIDENCE_MIGRATION:
        current = _apply_migration_104(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _RICH_TERMINAL_REPAIR_MIGRATION:
        current = _apply_migration_105(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _RICH_ELIGIBILITY_REPAIR_MIGRATION:
        current = _apply_migration_106(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _RETAINED_PEER_IDENTITY_MIGRATION:
        current = _apply_migration(
            conn,
            current,
            _RETAINED_PEER_IDENTITY_MIGRATION,
            [
                (
                    "CREATE TABLE retained_peer_identity (owner_account_id INTEGER NOT NULL CHECK(owner_account_id>0), "
                    "entity_id INTEGER NOT NULL CHECK(entity_id>0), field TEXT NOT NULL CHECK(field IN ('name','username')), "
                    "value TEXT NOT NULL CHECK(length(value)>0), observed_at INTEGER NOT NULL CHECK(observed_at>=0), "
                    "source TEXT NOT NULL, observation_order INTEGER NOT NULL CHECK(observation_order>0), "
                    "PRIMARY KEY(owner_account_id,entity_id,field)) WITHOUT ROWID"
                ),
            ],
        )
    if _CURRENT_SCHEMA_VERSION >= _RICH_CLEANUP_MIGRATION:
        current = _apply_migration_108(conn, current)
    current = _apply_migration_109(conn, current)
    current = _apply_migration_110(conn, current)
    current = _apply_migration_111(conn, current)
    current = _apply_migration_112(conn, current)
    current = _apply_migration_113(conn, current)
    current = _apply_migration_114(conn, current)
    current = _apply_migration_115(conn, current)
    current = _apply_migration_116(conn, current)
    current = _apply_migration_117(conn, current)
    current = _apply_migration_118(conn, current)
    current = _apply_migration_119(conn, current)
    current = _apply_migration_120(conn, current)
    current = _apply_migration_121(conn, current)
    logger.info("sync_db migrations applied through version %d", _CURRENT_SCHEMA_VERSION)


_DIALOG_MESSAGE_BOUNDS_REFRESH_SQL = (
    "INSERT INTO dialog_message_bounds(dialog_id,first_message_at,latest_message_id,latest_sent_at,latest_out) "
    "SELECT {dialog_id},"
    "(SELECT f.sent_at FROM messages f WHERE f.dialog_id={dialog_id} AND f.is_deleted=0 ORDER BY f.sent_at ASC LIMIT 1),"
    'l.message_id,l.sent_at,l."out" '
    'FROM (SELECT message_id,sent_at,"out" FROM messages WHERE dialog_id={dialog_id} AND is_deleted=0 '
    "ORDER BY message_id DESC LIMIT 1) l"
)


def _dialog_message_bounds_recompute_trigger(name: str, event: str, row: str) -> str:
    refresh = _DIALOG_MESSAGE_BOUNDS_REFRESH_SQL.format(dialog_id=f"{row}.dialog_id")
    return (
        f"CREATE TRIGGER {name} {event} BEGIN "
        f"DELETE FROM dialog_message_bounds WHERE dialog_id={row}.dialog_id; {refresh}; END"
    )


_MENTION_IN_SCOPE_SQL = '{row}.dialog_id<0 AND {row}."out"=0 AND {row}.is_service=0'
_QUEUE_MENTION_CHECK_SQL = (
    "INSERT INTO mention_checks(dialog_id,message_id) VALUES({row}.dialog_id,{row}.message_id) "
    "ON CONFLICT(dialog_id,message_id) DO NOTHING"
)


def _mention_entity_trigger(name: str, event: str, row: str) -> str:
    """Only these entity types carry what the text does not show."""
    return (
        f"CREATE TRIGGER {name} AFTER {event} ON message_entities "
        f"WHEN {row}.dialog_id<0 AND {row}.type IN ('text_url','mention_name') AND EXISTS ("
        f"SELECT 1 FROM messages m WHERE m.dialog_id={row}.dialog_id AND m.message_id={row}.message_id "
        f'AND m."out"=0 AND m.is_service=0) BEGIN {_QUEUE_MENTION_CHECK_SQL.format(row=row)}; END'
    )


def _apply_migration_119(conn: sqlite3.Connection, current: int) -> int:
    """Queue changed group and channel messages for a check for mentions of the account."""
    if _CURRENT_SCHEMA_VERSION < _MENTIONS_MIGRATION:
        return current
    queue_new = _QUEUE_MENTION_CHECK_SQL.format(row="NEW")
    return _apply_migration(
        conn,
        current,
        _MENTIONS_MIGRATION,
        [
            (
                "CREATE TABLE message_mentions (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "profile_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('exact','possible')), "
                "term TEXT NOT NULL, found_at INTEGER NOT NULL, "
                "PRIMARY KEY(dialog_id,message_id,profile_id)) WITHOUT ROWID"
            ),
            (
                "CREATE TABLE mention_checks (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID"
            ),
            (
                "CREATE TABLE mention_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                "fingerprint TEXT NOT NULL, fill_dialog_id INTEGER, fill_after_message INTEGER)"
            ),
            # The canonical writer is INSERT OR REPLACE, so only before the insert is the old row visible.
            (
                "CREATE TRIGGER mention_check_message_insert BEFORE INSERT ON messages "
                f"WHEN {_MENTION_IN_SCOPE_SQL.format(row='NEW')} AND NOT EXISTS ("
                "SELECT 1 FROM messages m WHERE m.dialog_id=NEW.dialog_id AND m.message_id=NEW.message_id "
                f'AND m.text IS NEW.text AND m."out"=0 AND m.is_service=0) BEGIN {queue_new}; END'
            ),
            (
                "CREATE TRIGGER mention_check_message_text AFTER UPDATE OF text ON messages "
                f"WHEN {_MENTION_IN_SCOPE_SQL.format(row='NEW')} AND OLD.text IS NOT NEW.text BEGIN {queue_new}; END"
            ),
            _mention_entity_trigger("mention_check_entity_insert", "INSERT", "NEW"),
            _mention_entity_trigger("mention_check_entity_update", "UPDATE", "NEW"),
            _mention_entity_trigger("mention_check_entity_delete", "DELETE", "OLD"),
        ],
    )


def _apply_migration_120(conn: sqlite3.Connection, current: int) -> int:
    """Record findings per signal, and check the history again to restore them."""
    if _CURRENT_SCHEMA_VERSION < _MENTION_SIGNALS_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _MENTION_SIGNALS_MIGRATION,
        [
            "DROP TABLE message_mentions",
            (
                "CREATE TABLE message_mentions (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "profile_id TEXT NOT NULL, signal TEXT NOT NULL, "
                "kind TEXT NOT NULL CHECK(kind IN ('exact','possible')), term TEXT NOT NULL, "
                "found_at INTEGER NOT NULL, PRIMARY KEY(dialog_id,message_id,profile_id,signal)) WITHOUT ROWID"
            ),
            # Without a recorded vocabulary the history counts as unchecked, so nothing is pruned meanwhile.
            "DELETE FROM mention_state",
            # A profile can exclude a sender, so a changed sender is a changed message.
            "DROP TRIGGER mention_check_message_insert",
            (
                "CREATE TRIGGER mention_check_message_insert BEFORE INSERT ON messages "
                f"WHEN {_MENTION_IN_SCOPE_SQL.format(row='NEW')} AND NOT EXISTS ("
                "SELECT 1 FROM messages m WHERE m.dialog_id=NEW.dialog_id AND m.message_id=NEW.message_id "
                'AND m.text IS NEW.text AND m.sender_id IS NEW.sender_id AND m."out"=0 AND m.is_service=0) '
                f"BEGIN {_QUEUE_MENTION_CHECK_SQL.format(row='NEW')}; END"
            ),
        ],
    )


def _mention_forward_trigger(name: str, event: str, row: str, condition: str) -> str:
    """The account's own messages count here too, so ``out`` is not part of the scope."""
    return (
        f"CREATE TRIGGER {name} AFTER {event} ON message_forwards "
        f"WHEN {row}.dialog_id<0 AND {condition} AND EXISTS ("
        f"SELECT 1 FROM messages m WHERE m.dialog_id={row}.dialog_id AND m.message_id={row}.message_id "
        f"AND m.is_service=0) BEGIN {_QUEUE_MENTION_CHECK_SQL.format(row=row)}; END"
    )


def _apply_migration_121(conn: sqlite3.Connection, current: int) -> int:
    """Queue a message whose forward source is new, changed or gone."""
    if _CURRENT_SCHEMA_VERSION < _MENTION_FORWARDS_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _MENTION_FORWARDS_MIGRATION,
        [
            _mention_forward_trigger(
                "mention_check_forward_insert", "INSERT", "NEW", "NEW.fwd_from_peer_id IS NOT NULL"
            ),
            _mention_forward_trigger(
                "mention_check_forward_update",
                "UPDATE OF fwd_from_peer_id",
                "NEW",
                "OLD.fwd_from_peer_id IS NOT NEW.fwd_from_peer_id",
            ),
            _mention_forward_trigger(
                "mention_check_forward_delete", "DELETE", "OLD", "OLD.fwd_from_peer_id IS NOT NULL"
            ),
        ],
    )


def _apply_migration_118(conn: sqlite3.Connection, current: int) -> int:
    """Remember which conversation anchors have their context, and when to look again."""
    if _CURRENT_SCHEMA_VERSION < _CONVERSATION_CONTEXT_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _CONVERSATION_CONTEXT_MIGRATION,
        [
            (
                "CREATE TABLE conversation_context_settled (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "settled_at INTEGER NOT NULL, PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID"
            ),
            (
                "CREATE TABLE conversation_context_state (dialog_id INTEGER PRIMARY KEY, "
                "next_check_at INTEGER NOT NULL, revision INTEGER NOT NULL, "
                "pending INTEGER NOT NULL DEFAULT 0, probe_message_id INTEGER, "
                "probe_pages INTEGER NOT NULL DEFAULT 0, probe_sides INTEGER NOT NULL DEFAULT 0)"
            ),
        ],
    )


def _apply_migration_117(conn: sqlite3.Connection, current: int) -> int:
    """Mark the only messages that a retention policy may delete."""
    if _CURRENT_SCHEMA_VERSION < _MESSAGE_EXPIRY_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _MESSAGE_EXPIRY_MIGRATION,
        [
            (
                "CREATE TABLE message_expiry_marks (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "policy TEXT NOT NULL, marked_at INTEGER NOT NULL, PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID"
            ),
            "CREATE INDEX idx_message_expiry_marks_oldest ON message_expiry_marks(policy,marked_at)",
        ],
    )


def _apply_migration_116(conn: sqlite3.Connection, current: int) -> int:
    """Maintain first/latest retained message bounds per dialog for list_dialogs."""
    if _CURRENT_SCHEMA_VERSION < _DIALOG_MESSAGE_BOUNDS_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _DIALOG_MESSAGE_BOUNDS_MIGRATION,
        [
            (
                "CREATE TABLE dialog_message_bounds ("
                "dialog_id INTEGER PRIMARY KEY, "
                "first_message_at INTEGER NOT NULL, "
                "latest_message_id INTEGER NOT NULL, "
                "latest_sent_at INTEGER NOT NULL, "
                "latest_out INTEGER NOT NULL CHECK(latest_out IN (0,1))"
                ") WITHOUT ROWID"
            ),
            (
                "INSERT INTO dialog_message_bounds(dialog_id,first_message_at,latest_message_id,latest_sent_at,latest_out) "
                "WITH all_dialogs AS (SELECT dialog_id FROM dialogs UNION SELECT dialog_id FROM synced_dialogs), "
                "bounds AS (SELECT d.dialog_id AS dialog_id, "
                "(SELECT m.sent_at FROM messages m WHERE m.dialog_id=d.dialog_id AND m.is_deleted=0 "
                "ORDER BY m.sent_at ASC LIMIT 1) AS first_message_at, "
                "(SELECT m.message_id FROM messages m WHERE m.dialog_id=d.dialog_id AND m.is_deleted=0 "
                "ORDER BY m.message_id DESC LIMIT 1) AS latest_message_id FROM all_dialogs d) "
                'SELECT b.dialog_id,b.first_message_at,b.latest_message_id,m.sent_at,m."out" '
                "FROM bounds b JOIN messages m ON m.dialog_id=b.dialog_id AND m.message_id=b.latest_message_id "
                "WHERE b.first_message_at IS NOT NULL"
            ),
            (
                "CREATE TRIGGER dialog_message_bounds_insert AFTER INSERT ON messages WHEN NEW.is_deleted=0 BEGIN "
                "INSERT INTO dialog_message_bounds(dialog_id,first_message_at,latest_message_id,latest_sent_at,latest_out) "
                'VALUES(NEW.dialog_id,NEW.sent_at,NEW.message_id,NEW.sent_at,NEW."out") '
                "ON CONFLICT(dialog_id) DO UPDATE SET "
                "first_message_at=MIN(first_message_at,excluded.first_message_at), "
                "latest_sent_at=CASE WHEN excluded.latest_message_id>=latest_message_id "
                "THEN excluded.latest_sent_at ELSE latest_sent_at END, "
                "latest_out=CASE WHEN excluded.latest_message_id>=latest_message_id "
                "THEN excluded.latest_out ELSE latest_out END, "
                "latest_message_id=MAX(latest_message_id,excluded.latest_message_id); END"
            ),
            _dialog_message_bounds_recompute_trigger(
                "dialog_message_bounds_update",
                'AFTER UPDATE OF is_deleted,sent_at,"out" ON messages WHEN OLD.is_deleted IS NOT NEW.is_deleted '
                'OR OLD.sent_at IS NOT NEW.sent_at OR OLD."out" IS NOT NEW."out"',
                "NEW",
            ),
            _dialog_message_bounds_recompute_trigger(
                "dialog_message_bounds_delete", "AFTER DELETE ON messages WHEN OLD.is_deleted=0", "OLD"
            ),
        ],
    )


def _apply_migration_115(conn: sqlite3.Connection, current: int) -> int:
    """Generalize message image tables into TTL-bound message media tables."""
    if _CURRENT_SCHEMA_VERSION < _MESSAGE_MEDIA_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _MESSAGE_MEDIA_MIGRATION,
        [
            (
                "CREATE TABLE message_media_sources ("
                "dialog_id INTEGER NOT NULL, "
                "message_id INTEGER NOT NULL, "
                "media_object_kind TEXT CHECK(media_object_kind IS NULL OR media_object_kind IN ('photo','document')), "
                "media_object_id INTEGER, "
                "observation_order INTEGER NOT NULL, "
                "eligible INTEGER NOT NULL CHECK(eligible IN (0,1)), "
                "mime_type TEXT, "
                "original_filename TEXT, "
                "byte_size INTEGER, "
                "PRIMARY KEY(dialog_id,message_id)"
                ") WITHOUT ROWID"
            ),
            (
                "INSERT INTO message_media_sources("
                "dialog_id,message_id,media_object_kind,media_object_id,observation_order,eligible) "
                "SELECT dialog_id,message_id,"
                "CASE WHEN photo_id IS NOT NULL THEN 'photo' END,"
                "photo_id,observation_order,eligible "
                "FROM message_image_sources"
            ),
            "DROP TABLE message_image_sources",
            "DROP TABLE message_image_jobs",
            "DROP TABLE message_image_artifacts",
            (
                "CREATE TABLE message_media_jobs ("
                "account_id INTEGER NOT NULL, "
                "dialog_id INTEGER NOT NULL, "
                "message_id INTEGER NOT NULL, "
                "state TEXT NOT NULL, "
                "attempt_generation INTEGER NOT NULL, "
                "source_generation INTEGER NOT NULL, "
                "media_object_kind TEXT CHECK(media_object_kind IS NULL OR media_object_kind IN ('photo','document')), "
                "media_object_id INTEGER, "
                "remaining INTEGER NOT NULL, "
                "setup_remaining INTEGER NOT NULL, "
                "budget_sized INTEGER NOT NULL DEFAULT 0 CHECK(budget_sized IN (0,1)), "
                "partial_resets INTEGER NOT NULL DEFAULT 0, "
                "offset INTEGER NOT NULL DEFAULT 0, "
                "expected_byte_size INTEGER, "
                "rendition TEXT, "
                "partial_filename TEXT, "
                "partial_prefix_sha256 TEXT, "
                "retry_count INTEGER NOT NULL DEFAULT 0, "
                "preemption_count INTEGER NOT NULL DEFAULT 0, "
                "cooldown_until INTEGER, "
                "updated_at INTEGER NOT NULL DEFAULT 0, "
                "reference_refreshes INTEGER NOT NULL DEFAULT 0, "
                "redirect_dc INTEGER, "
                "reason TEXT, "
                "PRIMARY KEY(account_id,dialog_id,message_id)"
                ") WITHOUT ROWID"
            ),
            (
                "CREATE TABLE message_media_artifacts ("
                "account_id INTEGER NOT NULL, "
                "dialog_id INTEGER NOT NULL, "
                "message_id INTEGER NOT NULL, "
                "media_object_kind TEXT NOT NULL CHECK(media_object_kind IN ('photo','document')), "
                "media_object_id INTEGER NOT NULL, "
                "source_generation INTEGER NOT NULL, "
                "filename TEXT NOT NULL, "
                "sha256 TEXT NOT NULL, "
                "byte_size INTEGER NOT NULL, "
                "mime_type TEXT, "
                "original_filename TEXT, "
                "width INTEGER, "
                "height INTEGER, "
                "expires_at INTEGER NOT NULL, "
                "PRIMARY KEY(account_id,dialog_id,message_id)"
                ") WITHOUT ROWID"
            ),
        ],
    )


def _apply_migration_114(conn: sqlite3.Connection, current: int) -> int:
    if _CURRENT_SCHEMA_VERSION < _RECENT_HISTORY_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _RECENT_HISTORY_MIGRATION,
        [
            "ALTER TABLE dialogs ADD COLUMN top_message_id INTEGER",
            "DROP TRIGGER dialogs_revision_after_update",
            _DIALOGS_REVISION_TRIGGER_DDL.replace(
                "snapshot_at,hidden,needs_refresh", "snapshot_at,needs_refresh"
            ).replace("last_message_at,snapshot_at", "last_message_at,top_message_id,snapshot_at"),
            "CREATE TABLE recent_history_windows (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, last_message_at INTEGER, min_messages INTEGER NOT NULL, days INTEGER NOT NULL, cutoff INTEGER NOT NULL, cursor INTEGER NOT NULL, message_count INTEGER NOT NULL, oldest_at INTEGER, complete INTEGER NOT NULL, retry_at INTEGER NOT NULL, served INTEGER NOT NULL, revision INTEGER NOT NULL, head INTEGER, stop_at INTEGER, resume_cursor INTEGER, resume_complete INTEGER, failure_stage INTEGER NOT NULL DEFAULT 0, checked_top_id INTEGER, PRIMARY KEY(account_id,dialog_id)) WITHOUT ROWID",
        ],
    )


def _apply_migration_113(conn: sqlite3.Connection, current: int) -> int:
    if _CURRENT_SCHEMA_VERSION < _HISTORY_RECEIPTS_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _HISTORY_RECEIPTS_MIGRATION,
        [
            "CREATE TABLE history_receipts (dialog_id INTEGER NOT NULL, request_key TEXT NOT NULL, count INTEGER NOT NULL, next_before_message_id INTEGER, depends_on_last_message INTEGER NOT NULL, last_message_at INTEGER, PRIMARY KEY(dialog_id, request_key)) WITHOUT ROWID",
            "CREATE TRIGGER history_receipts_message_delete AFTER DELETE ON messages BEGIN DELETE FROM history_receipts WHERE dialog_id=OLD.dialog_id; END",
            "CREATE TRIGGER history_receipts_message_deleted AFTER UPDATE OF is_deleted ON messages WHEN OLD.is_deleted IS NOT NEW.is_deleted BEGIN DELETE FROM history_receipts WHERE dialog_id=OLD.dialog_id; END",
            "CREATE TRIGGER history_receipts_dialog_delete AFTER DELETE ON dialogs BEGIN DELETE FROM history_receipts WHERE dialog_id=OLD.dialog_id; END",
            "CREATE TRIGGER history_receipts_dialog_update AFTER UPDATE OF last_message_at ON dialogs WHEN OLD.last_message_at IS NOT NEW.last_message_at BEGIN DELETE FROM history_receipts WHERE dialog_id=OLD.dialog_id AND depends_on_last_message=1; END",
        ],
    )


def _apply_migration_112(conn: sqlite3.Connection, current: int) -> int:
    """Remove third-party profile story collections and finish obsolete cursors."""
    if _CURRENT_SCHEMA_VERSION < _REMOVE_PROFILE_STORIES_MIGRATION:
        return current
    users = "SELECT id FROM entities WHERE id>0 AND lower(type) IN ('user','bot','unknown','')"
    account = "(SELECT account_id FROM dialog_directory_state WHERE singleton=1)"
    third_party = (
        f"entity_id IN ({users}) AND entity_id != owner_account_id AND ({account} IS NULL OR entity_id != {account})"
    )
    bound_peer = f"entity_id IN ({users}) AND entity_id != {account}"
    statements = [
        f"DELETE FROM entity_profile_collection_membership WHERE {third_party} AND section IN ('current_stories','pinned_stories')",
        f"DELETE FROM entity_profile_collection_facts WHERE {third_party} AND section IN ('current_stories','pinned_stories')",
        f"DELETE FROM entity_detail_sections WHERE {bound_peer} AND section IN ('current_stories','pinned_stories')",
        f"DELETE FROM entity_profile_change_events WHERE {third_party} AND (change_key GLOB 'collection.current_stories.*' OR change_key GLOB 'collection.pinned_stories.*' OR change_key='full_user.stories' OR change_key GLOB 'full_user.stories.*' OR change_key GLOB 'full_user.stories[[]*')",
        f"DELETE FROM entity_profile_field_observations WHERE {third_party} AND (field='full_user.stories' OR field GLOB 'full_user.stories.*' OR field GLOB 'full_user.stories[[]*')",
        f"UPDATE entity_details SET detail_json=json_remove(detail_json, '$.\"full_user.stories\"', '$.full_user.stories') WHERE {bound_peer} AND json_valid(detail_json) AND detail_json LIKE '%stories%'",
        f"UPDATE entity_detail_sections SET payload_json=json_remove(payload_json, '$.\"full_user.stories\"', '$.full_user.stories') WHERE {bound_peer} AND section='full_profile' AND json_valid(payload_json) AND payload_json LIKE '%stories%'",
        f"UPDATE entity_profile_semantic_snapshots SET fields_json=json_remove(fields_json, '$.\"full_user.stories\"') WHERE {third_party} AND json_valid(fields_json) AND fields_json LIKE '%full_user.stories%'",
        f"UPDATE entity_profile_refresh_state SET next_section='full_profile', page_cursor_json=NULL, acquisition_cursor=0, status=CASE WHEN status='rejected' THEN status WHEN follow_up_required=1 THEN 'pending' ELSE 'complete' END, retry_at=NULL, reason=CASE WHEN status='rejected' THEN reason WHEN follow_up_required=1 THEN 'refresh_queued' ELSE 'refresh_complete' END WHERE {bound_peer} AND next_section IN ('current_stories','pinned_stories')",
    ]
    statements.append(
        f"UPDATE entity_profile_semantic_snapshots SET coverage_json=(SELECT json_group_object(key,json(CASE type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' WHEN 'object' THEN value WHEN 'array' THEN value ELSE json_quote(value) END)) FROM json_each(coverage_json) "
        "WHERE key!='full_user.stories' AND key NOT GLOB 'full_user.stories.*' AND key NOT GLOB 'full_user.stories[[]*') "
        f"WHERE {third_party} AND coverage_json LIKE '%full_user.stories%' AND json_valid(coverage_json) AND json_type(coverage_json)='object'"
    )
    # Remove per-leaf provenance without touching unrelated profile evidence.
    statements.append(
        f"UPDATE entity_profile_semantic_snapshots SET provenance_json=json_set(provenance_json, '$.fields', "
        "json(COALESCE((SELECT json_group_object(key,json(CASE type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' WHEN 'object' THEN value WHEN 'array' THEN value ELSE json_quote(value) END)) FROM json_each(provenance_json,'$.fields') "
        "WHERE key!='full_user.stories' AND key NOT GLOB 'full_user.stories.*' AND key NOT GLOB 'full_user.stories[[]*'), '{}'))) "
        f"WHERE {third_party} AND provenance_json LIKE '%full_user.stories%' AND json_valid(provenance_json) AND json_type(provenance_json,'$.fields')='object'"
    )
    return _apply_migration(conn, current, _REMOVE_PROFILE_STORIES_MIGRATION, statements)


def _apply_migration_111(conn: sqlite3.Connection, current: int) -> int:
    """Add distinct dialog creation and membership dates."""
    if _CURRENT_SCHEMA_VERSION < _DIALOG_DATES_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _DIALOG_DATES_MIGRATION,
        [
            "ALTER TABLE dialogs ADD COLUMN joined_at INTEGER",
            "ALTER TABLE dialogs ADD COLUMN created_at INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN joined_at INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN created_at INTEGER",
        ],
    )


def _apply_migration_110(conn: sqlite3.Connection, current: int) -> int:
    """Reconcile reaction receipts before indexing the pending detail queue."""
    if _CURRENT_SCHEMA_VERSION < _REACTION_PENDING_INDEX_MIGRATION:
        return current
    return _apply_migration(
        conn,
        current,
        _REACTION_PENDING_INDEX_MIGRATION,
        [
            """DELETE FROM message_reaction_events AS e
            WHERE EXISTS (
                SELECT 1 FROM message_reaction_aggregate_state a
                LEFT JOIN message_reaction_event_status s USING (dialog_id, message_id)
                WHERE a.dialog_id=e.dialog_id AND a.message_id=e.message_id
                  AND (s.dialog_id IS NULL OR s.aggregate_generation != a.generation)
                  AND (a.can_see_list=0 OR (a.aggregate_row_count=0 AND
                       (s.status IS NULL OR s.status NOT IN ('partial','unavailable')))
                       OR e.display_generation=0)
            )""",
            """UPDATE message_reaction_event_status AS s SET
                aggregate_generation=a.generation,
                detail_generation=CASE WHEN a.can_see_list=0 OR
                    (a.aggregate_row_count=0 AND s.status NOT IN ('partial','unavailable'))
                    THEN a.generation ELSE 0 END,
                display_generation=CASE WHEN a.can_see_list=0 OR
                    (a.aggregate_row_count=0 AND s.status NOT IN ('partial','unavailable'))
                    THEN a.generation ELSE s.display_generation END,
                published_generation=CASE WHEN a.can_see_list=0 OR
                    (a.aggregate_row_count=0 AND s.status NOT IN ('partial','unavailable'))
                    THEN a.generation ELSE s.published_generation END,
                checked_at=a.observed_at,
                status=CASE WHEN a.can_see_list=0 AND a.aggregate_row_count>0 THEN 'unavailable'
                    WHEN a.aggregate_row_count=0 AND a.can_see_list=0 THEN 'complete'
                    WHEN s.status IN ('partial','unavailable') THEN 'unavailable'
                    WHEN a.aggregate_row_count=0 THEN 'complete' ELSE 'stale' END,
                returned_count=0, staged_count=0, next_offset=NULL,
                next_attempt_at=CASE WHEN a.can_see_list=0 THEN NULL
                    WHEN s.status IN ('partial','unavailable') THEN s.next_attempt_at
                    WHEN a.aggregate_row_count=0 THEN NULL ELSE a.observed_at END,
                failure_kind=CASE WHEN a.can_see_list=0 AND a.aggregate_row_count>0 THEN 'visibility_unavailable'
                    WHEN a.can_see_list=0 THEN NULL
                    WHEN s.status IN ('partial','unavailable') THEN s.failure_kind
                    ELSE NULL END
            FROM message_reaction_aggregate_state a
            WHERE a.dialog_id=s.dialog_id AND a.message_id=s.message_id
              AND s.aggregate_generation != a.generation""",
            """INSERT INTO message_reaction_event_status
                (dialog_id,message_id,aggregate_generation,detail_generation,display_generation,
                 published_generation,checked_at,status,returned_count,staged_count,next_offset,next_attempt_at,failure_kind)
            SELECT a.dialog_id,a.message_id,a.generation,
                CASE WHEN a.can_see_list=0 OR a.aggregate_row_count=0 THEN a.generation ELSE 0 END,
                CASE WHEN a.can_see_list=0 OR a.aggregate_row_count=0 THEN a.generation ELSE
                    COALESCE((SELECT MAX(e.display_generation) FROM message_reaction_events e
                              WHERE e.dialog_id=a.dialog_id AND e.message_id=a.message_id),0) END,
                CASE WHEN a.can_see_list=0 OR a.aggregate_row_count=0 THEN a.generation ELSE
                    COALESCE((SELECT MAX(e.display_generation) FROM message_reaction_events e
                              WHERE e.dialog_id=a.dialog_id AND e.message_id=a.message_id),0) END,
                a.observed_at, CASE WHEN a.can_see_list=0 AND a.aggregate_row_count>0 THEN 'unavailable'
                    WHEN a.aggregate_row_count=0 THEN 'complete' ELSE 'stale' END,
                0,0,NULL,CASE WHEN a.can_see_list=0 OR a.aggregate_row_count=0 THEN NULL ELSE a.observed_at END,
                CASE WHEN a.can_see_list=0 AND a.aggregate_row_count>0 THEN 'visibility_unavailable' ELSE NULL END
            FROM message_reaction_aggregate_state a
            WHERE NOT EXISTS (SELECT 1 FROM message_reaction_event_status s
                              WHERE s.dialog_id=a.dialog_id AND s.message_id=a.message_id)""",
            """CREATE INDEX IF NOT EXISTS idx_reaction_detail_pending_due ON message_reaction_event_status
            (dialog_id, COALESCE(next_attempt_at, 0), message_id)
            WHERE status='stale' OR (status IN ('partial','unavailable') AND next_attempt_at IS NOT NULL)""",
        ],
    )


def _apply_migration_109(conn: sqlite3.Connection, current: int) -> int:
    """Preserve retained bot verification text in the current TL representation."""
    if (
        _CURRENT_SCHEMA_VERSION < _BOT_VERIFICATION_RICH_TEXT_MIGRATION
        or current >= _BOT_VERIFICATION_RICH_TEXT_MIGRATION
    ):
        return current
    statements: list[str] = []
    for table, column, path, predicate in (
        ("entity_profile_semantic_snapshots", "fields_json", '$."full_user.bot_verification".description', "1"),
        (
            "entity_profile_semantic_snapshots",
            "fields_json",
            '$."full_user.bot_info".verifier_settings.custom_description',
            "1",
        ),
        *(
            ("entity_profile_change_events", column, path, f"change_key='{key}'")
            for column in ("before_json", "after_json")
            for key, path in (
                ("full_user.bot_verification", "$.description"),
                ("full_user.bot_info", "$.verifier_settings.custom_description"),
            )
        ),
    ):
        statements.append(
            f"UPDATE {table} SET {column}=json_set({column},'{path}', "
            f"json_object('constructor','TextWithEntities','text',json_extract({column},'{path}'),'entities',json_array())) "
            f"WHERE {predicate} AND CASE WHEN json_valid({column}) THEN json_type({column},'{path}') END='text'"
        )
    return _apply_migration(conn, current, _BOT_VERIFICATION_RICH_TEXT_MIGRATION, statements)


def _apply_migration_108(conn: sqlite3.Connection, current: int) -> int:
    """Finish the obsolete rich queue cleanup before opening runtime writers."""
    if current >= _RICH_CLEANUP_MIGRATION:
        return current
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        completed = cast(
            tuple[int] | None,
            conn.execute(
                "SELECT 1 FROM daemon_state WHERE key='rich_composition_hydration_cursor' "
                "AND json_extract(value,'$.cleanup_done') IS 1"
            ).fetchone(),
        )
        statements = []
        if completed is None:
            statements.append(
                "DELETE FROM hydration_jobs WHERE kind='rich_composition' AND priority=0 "
                "AND EXISTS (SELECT 1 FROM messages m WHERE m.dialog_id=hydration_jobs.dialog_id "
                "AND m.message_id=hydration_jobs.message_id AND m.rich_message IS NULL "
                "AND m.sent_at < 1777593600 AND COALESCE(m.edit_date,0) < 1777593600)"
            )
        statements.append(
            "UPDATE daemon_state SET value=json_remove(value,'$.cleanup_done','$.cleanup_cursor') "
            "WHERE key='rich_composition_hydration_cursor'"
        )
        current = _apply_migration(conn, current, _RICH_CLEANUP_MIGRATION, statements)
    except Exception:
        conn.rollback()
        raise
    return current


def _apply_migrations_93_to_100(conn: sqlite3.Connection, current: int) -> int:
    """Apply the current message, contact and diagnostic schema revisions."""
    if _CURRENT_SCHEMA_VERSION >= _MESSAGE_IMAGE_MIGRATION:
        current = _apply_migration_93(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _HISTORY_ENROLLMENT_SIMPLIFICATION_MIGRATION:
        current = _apply_migration_94(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _SCHEDULED_ACCESS_MIGRATION:
        current = _apply_migration(
            conn,
            current,
            _SCHEDULED_ACCESS_MIGRATION,
            [
                "ALTER TABLE scheduled_reconciliation_state ADD COLUMN acquisition_block TEXT",
                "ALTER TABLE scheduled_reconciliation_state ADD COLUMN permission_signature TEXT",
                "ALTER TABLE scheduled_reconciliation_state ADD COLUMN authorization_pending INTEGER NOT NULL DEFAULT 0",
                (
                    "UPDATE scheduled_reconciliation_state SET authorization_pending=1,dirty_generation=dirty_generation+1, "
                    "discovery_due_at=COALESCE(discovery_due_at,0) WHERE EXISTS "
                    "(SELECT 1 FROM synced_dialogs d WHERE d.dialog_id=scheduled_reconciliation_state.dialog_id AND d.status='access_lost')"
                ),
                "ALTER TABLE dialog_directory_staging ADD COLUMN scheduled_permission_signature TEXT",
                "ALTER TABLE dialog_directory_staging ADD COLUMN scheduled_permission_generation INTEGER",
                "CREATE TABLE dialog_directory_scheduled_baseline (generation INTEGER NOT NULL, dialog_id INTEGER NOT NULL, dirty_generation INTEGER NOT NULL, PRIMARY KEY(generation,dialog_id)) WITHOUT ROWID",
            ],
        )

    if _CURRENT_SCHEMA_VERSION >= _COMMON_CHAT_NORMALIZATION_MIGRATION:
        current = _apply_migration_96(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _NATIVE_MANAGEMENT_MIGRATION:
        current = _apply_migration_97(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _CONTACT_CATALOGUE_MIGRATION:
        current = _apply_migration_98(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _PARTIAL_CANONICAL_INTAKE_MIGRATION:
        current = _apply_migration_99(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _RAW_TELEGRAM_UPDATES_MIGRATION:
        current = _apply_migration_100(conn, current)
    return current


def _apply_migrations_101_to_102(conn: sqlite3.Connection, current: int) -> int:
    """Apply current topic and rich composition migrations."""
    if _CURRENT_SCHEMA_VERSION >= _TOPIC_ATTRIBUTION_CORRECTION_MIGRATION:
        current = _apply_migration(
            conn,
            current,
            _TOPIC_ATTRIBUTION_CORRECTION_MIGRATION,
            [
                "ALTER TABLE synced_dialogs ADD COLUMN history_depth_complete INTEGER NOT NULL DEFAULT 0 CHECK(history_depth_complete IN (0,1))",
                "UPDATE synced_dialogs SET history_depth_complete=1 WHERE status='synced'",
                (
                    "UPDATE synced_dialogs SET topic_attribution_version=0, topic_attribution_state='unknown', "
                    "topic_attribution_observed_at=NULL, topic_attribution_completed_at=NULL"
                ),
                "ALTER TABLE synced_dialogs DROP COLUMN topic_attribution_no_topic_count",
            ],
        )
    if _CURRENT_SCHEMA_VERSION >= _RICH_COMPOSITION_MIGRATION:
        current = _apply_migration_102(conn, current)
    return current


_FOLDER_PEER_REFERENCES_DDL = (
    "CREATE TABLE IF NOT EXISTS folder_peer_references ("
    "account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, kind TEXT NOT NULL, "
    "access_hash INTEGER, auth_scope TEXT, observation_order INTEGER NOT NULL, "
    "metadata_state TEXT NOT NULL DEFAULT 'pending', capability_revision INTEGER NOT NULL DEFAULT 0, "
    "metadata_observed_at INTEGER, metadata_source TEXT, metadata_error_code TEXT, "
    "metadata_candidate TEXT NOT NULL DEFAULT 'native', PRIMARY KEY(account_id,dialog_id)) WITHOUT ROWID"
)


def _apply_migration_106(conn: sqlite3.Connection, current: int) -> int:
    """Seed existing orphaned facts and schedule bounded per-dialog eligibility repairs."""
    request = (
        "INSERT INTO rich_dialog_repairs(dialog_id,cursor,generation) VALUES (NEW.dialog_id,0,1) "
        "ON CONFLICT(dialog_id) DO UPDATE SET cursor=0,generation=generation+1; "
    )
    return _apply_migration(
        conn,
        current,
        _RICH_ELIGIBILITY_REPAIR_MIGRATION,
        [
            "CREATE TABLE rich_dialog_repairs (dialog_id INTEGER PRIMARY KEY, cursor INTEGER NOT NULL, generation INTEGER NOT NULL)",
            "CREATE TRIGGER rich_repair_enrollment_insert AFTER INSERT ON full_history_enrollment "
            "WHEN NEW.enabled=1 AND EXISTS (SELECT 1 FROM synced_dialogs s WHERE s.dialog_id=NEW.dialog_id AND s.status IN ('syncing','synced')) BEGIN "
            + request
            + "END",
            "CREATE TRIGGER rich_repair_enrollment_update AFTER UPDATE OF enabled ON full_history_enrollment "
            "WHEN OLD.enabled<>1 AND NEW.enabled=1 AND EXISTS (SELECT 1 FROM synced_dialogs s WHERE s.dialog_id=NEW.dialog_id AND s.status IN ('syncing','synced')) BEGIN "
            + request
            + "END",
            "CREATE TRIGGER rich_repair_status_insert AFTER INSERT ON synced_dialogs "
            "WHEN NEW.status IN ('syncing','synced') AND EXISTS (SELECT 1 FROM full_history_enrollment e WHERE e.dialog_id=NEW.dialog_id AND e.enabled=1) BEGIN "
            + request
            + "END",
            "CREATE TRIGGER rich_repair_status_update AFTER UPDATE OF status ON synced_dialogs "
            "WHEN OLD.status NOT IN ('syncing','synced') AND NEW.status IN ('syncing','synced') AND EXISTS (SELECT 1 FROM full_history_enrollment e WHERE e.dialog_id=NEW.dialog_id AND e.enabled=1) BEGIN "
            + request
            + "END",
            "INSERT OR IGNORE INTO hydration_jobs(kind,dialog_id,message_id,due_at,attempts,priority,message_sent_at,terminal) "
            "SELECT 'rich_composition',m.dialog_id,m.message_id,CAST(strftime('%s','now') AS INTEGER),0,0,m.sent_at,0 "
            "FROM messages m INDEXED BY idx_messages_rich_unknown "
            "JOIN synced_dialogs s ON s.dialog_id=m.dialog_id AND s.status IN ('syncing','synced') "
            "JOIN full_history_enrollment e ON e.dialog_id=m.dialog_id AND e.enabled=1 "
            "WHERE m.rich_message IS NULL AND m.is_deleted=0 AND "
            + _RICH_AUTOMATIC_ELIGIBILITY_SQL
            + " AND NOT EXISTS (SELECT 1 FROM hydration_jobs h WHERE h.kind='rich_composition' "
            "AND h.dialog_id=m.dialog_id AND h.message_id=m.message_id)",
        ],
    )


def _apply_migration_105(conn: sqlite3.Connection, current: int) -> int:
    """Reopen legacy unclassified terminal rich-fact jobs once."""
    if current >= _RICH_TERMINAL_REPAIR_MIGRATION:
        return current
    try:
        conn.execute("BEGIN IMMEDIATE")
        candidates = cast(
            list[tuple[int, int]],
            conn.execute(
                "SELECT dialog_id,message_id FROM hydration_jobs INDEXED BY idx_hydration_jobs_schedule "
                "WHERE kind=? AND terminal=1 AND priority=? AND last_outcome=? AND last_error_code IS NULL",
                (RICH_COMPOSITION_KIND, HydrationPriority.BACKFILL, HydrationOutcome.TERMINAL_ERROR),
            ).fetchall(),
        )
        now = int(time.time())
        for dialog_id, message_id in candidates:
            if (
                rich_composition_hydration_eligible(conn, dialog_id, message_id)
                and rich_composition_automatic_eligible(conn, dialog_id, message_id)
                and conn.execute(
                    "SELECT 1 FROM messages WHERE dialog_id=? AND message_id=? AND rich_message IS NULL",
                    (dialog_id, message_id),
                ).fetchone()
                and hydration_observation_current(conn, dialog_id, message_id, None)
            ):
                conn.execute(
                    "UPDATE hydration_jobs SET terminal=0,due_at=? WHERE kind=? AND dialog_id=? AND message_id=?",
                    (now, RICH_COMPOSITION_KIND, dialog_id, message_id),
                )
        return _apply_migration(conn, current, _RICH_TERMINAL_REPAIR_MIGRATION, [])
    except BaseException:
        conn.rollback()
        raise


def _apply_migration_104(conn: sqlite3.Connection, current: int) -> int:
    """Separate completed directory observations from retained dialog facts."""
    if current >= _DIALOG_LISTING_EVIDENCE_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(_FOLDER_PEER_REFERENCES_DDL)
        for field in ("include", "pins", "exclude"):
            conn.execute(
                "INSERT OR IGNORE INTO folder_peer_references(account_id,dialog_id,kind,observation_order) "
                "SELECT r.account_id,CAST(p.value AS INTEGER),'unknown',r.observation_order "
                "FROM telegram_folder_rules r, json_each(r.rule_json,?) p "
                "WHERE r.account_id IS NOT NULL AND r.deleted=0 AND r.catalog_member IS NOT 0 AND p.type='integer'",
                (f"$.{field}",),
            )
        conn.execute(
            "UPDATE folder_peer_references SET metadata_state='retained' WHERE metadata_state='pending' "
            "AND EXISTS (SELECT 1 FROM dialogs d LEFT JOIN entities e ON e.id=d.dialog_id "
            "WHERE d.dialog_id=folder_peer_references.dialog_id AND "
            "(d.identity_complete=1 OR (e.name IS NOT NULL AND e.type IN ('user','bot','group','supergroup','channel'))))"
        )
    except BaseException:
        conn.rollback()
        raise
    return _apply_migration(
        conn,
        current,
        104,
        [
            "DROP INDEX IF EXISTS idx_dialogs_hidden_pinned",
            "DROP INDEX IF EXISTS idx_dialogs_needs_refresh_hidden",
            "DROP TRIGGER IF EXISTS dialogs_revision_after_update",
            "ALTER TABLE synced_dialogs ADD COLUMN access_loss_scope TEXT CHECK(access_loss_scope IN ('history','membership') OR access_loss_scope IS NULL)",
            "ALTER TABLE synced_dialogs ADD COLUMN access_scope_observed_at INTEGER",
            "ALTER TABLE synced_dialogs ADD COLUMN access_loss_event_seq INTEGER",
            (
                "UPDATE synced_dialogs SET access_loss_event_seq=(SELECT e.seq FROM conversation_history_events e "
                "WHERE e.dialog_id=synced_dialogs.dialog_id AND e.kind='access_lost' "
                "AND e.seq>COALESCE((SELECT MAX(r.seq) FROM conversation_history_events r "
                "WHERE r.dialog_id=e.dialog_id AND r.kind='access_restored'),0) "
                "ORDER BY e.seq DESC LIMIT 1) WHERE status='access_lost'"
            ),
            (
                "UPDATE synced_dialogs SET access_loss_scope='membership' WHERE status='access_lost' AND EXISTS ("
                "SELECT 1 FROM conversation_history_events e WHERE e.seq=synced_dialogs.access_loss_event_seq "
                "AND e.access_change_cause IN ('self_left','removed_by_admin','banned_by_admin'))"
            ),
            (
                "UPDATE synced_dialogs SET access_next_revalidate_at=CAST(strftime('%s','now') AS INTEGER) "
                "WHERE status='access_lost' AND access_loss_scope IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM dialog_fact_observations state JOIN dialog_fact_observations witness "
                "ON witness.dialog_id=state.dialog_id AND witness.observation_order=state.observation_order "
                "WHERE state.dialog_id=synced_dialogs.dialog_id AND state.field='access_state' "
                "AND witness.field='access_recovery_witness')"
            ),
            "ALTER TABLE dialogs DROP COLUMN hidden",
            _DIALOGS_REVISION_TRIGGER_DDL.replace("snapshot_at,hidden,needs_refresh", "snapshot_at,needs_refresh"),
            "CREATE INDEX idx_dialogs_pinned ON dialogs(pinned DESC)",
            "CREATE INDEX idx_dialogs_needs_refresh ON dialogs(needs_refresh)",
            "CREATE TABLE dialog_listing_observations (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('returned','not_returned')), source TEXT NOT NULL CHECK(source='completed_directory'), observed_at INTEGER NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY(account_id,dialog_id)) WITHOUT ROWID",
            "DELETE FROM dialog_directory_baseline",
            "ALTER TABLE dialog_directory_baseline ADD COLUMN baseline_exists INTEGER NOT NULL DEFAULT 1 CHECK(baseline_exists IN (0,1))",
            "DELETE FROM dialog_directory_staging",
            "UPDATE dialog_directory_state SET status='pending',ordinary_status='pending',pinned_main_status='pending',pinned_archive_status='pending',offset_date=NULL,offset_id=0,offset_peer=NULL,observation_started_at=NULL,observation_completed_at=NULL,observed_count=0,reason='listing_evidence_cutover',retry_at=NULL WHERE status IN ('in_progress','incomplete')",
        ],
    )


def _apply_migration_103(conn: sqlite3.Connection, current: int) -> int:
    """Add ToDo media while retaining all table facts and dependent objects."""
    if current >= _TODO_MEDIA_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("messages", "scheduled_messages"):
            schema = cast(
                tuple[str],
                conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone(),
            )[0]
            objects = cast(
                list[tuple[str]],
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
                    (table,),
                ).fetchall(),
            )
            replacement = schema.replace(f'CREATE TABLE "{table}"', f"CREATE TABLE {table}_v103", 1)
            replacement = replacement.replace("'story', 'other'", "'story', 'todo', 'other'")
            if replacement == schema or "'todo'" not in replacement:
                raise RuntimeError(f"unexpected media schema for {table}")
            conn.execute(replacement)
            conn.execute(f"INSERT INTO {table}_v103 SELECT * FROM {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}_v103 RENAME TO {table}")
            for (sql,) in objects:
                if "idx_messages_media_unresolved_contact_other" in sql:
                    sql = sql.replace("'contact', 'other'", "'contact', 'other', 'todo'")
                conn.execute(sql)
            conn.execute(
                f"UPDATE {table} SET media_kind='todo', media_payload='{{}}' "
                "WHERE media_kind='other' AND json_extract(media_payload,'$.type')='MessageMediaToDo'"
            )
        conn.execute("INSERT INTO schema_version VALUES (103, strftime('%s', 'now'))")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return 103


def _apply_migration_102(conn: sqlite3.Connection, current: int) -> int:
    """Retain rich composition and expand the existing bounded draft fact."""
    if current >= _RICH_COMPOSITION_MIGRATION:
        return current
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in ("messages", "scheduled_messages"):
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN rich_message TEXT CHECK(rich_message IS NULL OR json_valid(rich_message))"
            )
            conn.execute(f"ALTER TABLE {table} ADD COLUMN formatting_text TEXT")
        conn.execute(
            "UPDATE messages SET formatting_text=text WHERE json_valid(formatting_entities) AND json_array_length(formatting_entities)>0 AND NOT EXISTS "
            "(SELECT 1 FROM message_transcriptions t WHERE t.dialog_id=messages.dialog_id AND t.message_id=messages.message_id)"
        )
        conn.execute(
            "UPDATE scheduled_messages SET formatting_text=text WHERE json_valid(formatting_entities) AND json_array_length(formatting_entities)>0"
        )
        conn.execute(
            "CREATE INDEX idx_messages_rich_unknown ON messages(sent_at,dialog_id,message_id) "
            "WHERE rich_message IS NULL AND is_deleted=0"
        )
        conn.execute(
            "ALTER TABLE draft_versions ADD COLUMN rich_message_json TEXT CHECK(rich_message_json IS NULL OR json_valid(rich_message_json))"
        )
        for column in ("old_rich_message", "old_formatting_text", "old_formatting_entities"):
            conn.execute(f"ALTER TABLE message_versions ADD COLUMN {column} TEXT")
        schema = cast(
            tuple[str],
            conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='draft_current'").fetchone(),
        )[0]
        indexes = cast(
            list[tuple[str]],
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='draft_current' AND sql IS NOT NULL"
            ).fetchall(),
        )
        replacement = schema.replace("CREATE TABLE draft_current", "CREATE TABLE draft_current_v102", 1).replace(
            "length(rich_message_json) <= 4096 AND ", ""
        )
        conn.execute(replacement)
        conn.execute("INSERT INTO draft_current_v102 SELECT * FROM draft_current")
        conn.execute("DROP TABLE draft_current")
        conn.execute("ALTER TABLE draft_current_v102 RENAME TO draft_current")
        for (sql,) in indexes:
            conn.execute(sql)
        conn.execute("UPDATE draft_current SET rich_message_json=NULL")
        from .drafts.contracts import RestoreSnapshot
        from .drafts.snapshot_codec import snapshot_rich_message

        for table in ("draft_current", "draft_versions"):
            if table == "draft_current":
                current_rows = cast(
                    list[tuple[int, int, int, int, bytes, str, str | None]],
                    conn.execute(
                        "SELECT account_id,dialog_id,top_message_id,subdialog_peer_id,restore_payload,semantic_fingerprint,restore_reason FROM draft_current WHERE state='present' AND restore_payload IS NOT NULL AND semantic_fingerprint IS NOT NULL"
                    ).fetchall(),
                )
                for account, dialog, top, peer, payload, fingerprint, reason in current_rows:
                    rich = snapshot_rich_message(RestoreSnapshot(payload, fingerprint, reason))
                    conn.execute(
                        "UPDATE draft_current SET rich_message_json=? WHERE account_id=? AND dialog_id=? AND top_message_id=? AND subdialog_peer_id=?",
                        (rich, account, dialog, top, peer),
                    )
            else:
                history_rows = cast(
                    list[tuple[int, bytes, str, str | None]],
                    conn.execute(
                        "SELECT history_id,restore_payload,semantic_fingerprint,restore_reason FROM draft_versions WHERE state='present' AND restore_payload IS NOT NULL AND semantic_fingerprint IS NOT NULL"
                    ).fetchall(),
                )
                for history_id, payload, fingerprint, reason in history_rows:
                    rich = snapshot_rich_message(RestoreSnapshot(payload, fingerprint, reason))
                    conn.execute("UPDATE draft_versions SET rich_message_json=? WHERE history_id=?", (rich, history_id))
        conn.execute("INSERT INTO schema_version VALUES (102, strftime('%s', 'now'))")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return _RICH_COMPOSITION_MIGRATION


def _apply_migration_100(conn: sqlite3.Connection, current: int) -> int:
    """Retain bounded raw Telegram updates in the existing state database."""
    return _apply_migration(
        conn,
        current,
        _RAW_TELEGRAM_UPDATES_MIGRATION,
        [
            """CREATE TABLE raw_telegram_updates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                runtime_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                observed_at_ms INTEGER NOT NULL,
                source TEXT NOT NULL,
                constructor TEXT NOT NULL,
                payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
                payload_bytes INTEGER NOT NULL CHECK(payload_bytes BETWEEN 0 AND 4194304 AND payload_bytes=length(CAST(payload_json AS BLOB))),
                trace_ids_json TEXT NOT NULL CHECK(json_valid(trace_ids_json)),
                UNIQUE(runtime_id, sequence)
            )""",
            "CREATE INDEX raw_telegram_updates_time ON raw_telegram_updates(observed_at_ms,id)",
        ],
    )


def _apply_migration_99(conn: sqlite3.Connection, current: int) -> int:
    """Separate partial topic fields and individual folder rules from catalog coverage."""
    return _apply_migration(
        conn,
        current,
        _PARTIAL_CANONICAL_INTAKE_MIGRATION,
        [
            """CREATE TABLE topic_metadata_new (
                dialog_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, title TEXT,
                top_message_id INTEGER, is_general INTEGER NOT NULL, is_deleted INTEGER NOT NULL,
                inaccessible_error TEXT, inaccessible_at INTEGER, updated_at INTEGER NOT NULL,
                icon_emoji_id INTEGER, icon_emoji TEXT, icon_color INTEGER, pinned INTEGER, hidden INTEGER,
                snapshot_at INTEGER, date INTEGER, observation_order INTEGER NOT NULL DEFAULT 0,
                catalog_present INTEGER NOT NULL DEFAULT 1, seen_generation INTEGER NOT NULL DEFAULT 0,
                title_order INTEGER NOT NULL DEFAULT 0, icon_order INTEGER NOT NULL DEFAULT 0,
                color_order INTEGER NOT NULL DEFAULT 0, pinned_order INTEGER NOT NULL DEFAULT 0,
                hidden_order INTEGER NOT NULL DEFAULT 0, date_order INTEGER NOT NULL DEFAULT 0,
                membership_order INTEGER NOT NULL DEFAULT 0, known_fields INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(dialog_id, topic_id)
            )""",
            """INSERT INTO topic_metadata_new (
                dialog_id,topic_id,title,top_message_id,is_general,is_deleted,inaccessible_error,inaccessible_at,
                updated_at,icon_emoji_id,icon_emoji,icon_color,pinned,hidden,snapshot_at,date,observation_order,
                catalog_present,seen_generation,title_order,icon_order,color_order,pinned_order,hidden_order,
                date_order,membership_order,known_fields
            ) SELECT dialog_id,topic_id,title,top_message_id,is_general,is_deleted,inaccessible_error,inaccessible_at,
                updated_at,icon_emoji_id,icon_emoji,icon_color,pinned,hidden,snapshot_at,date,observation_order,
                catalog_present,seen_generation,0,0,0,0,0,0,0,
                (CASE WHEN title <> '' AND title <> 'Topic' THEN 1 ELSE 0 END |
                 CASE WHEN icon_emoji_id IS NOT NULL THEN 2 ELSE 0 END |
                 CASE WHEN icon_color IS NOT NULL THEN 4 ELSE 0 END |
                 CASE WHEN pinned = 1 THEN 8 ELSE 0 END |
                 CASE WHEN hidden = 1 THEN 16 ELSE 0 END |
                 CASE WHEN date IS NOT NULL THEN 32 ELSE 0 END)
                FROM topic_metadata""",
            "DROP TABLE topic_metadata",
            "ALTER TABLE topic_metadata_new RENAME TO topic_metadata",
            _TOPIC_INDEX_DDL,
            """CREATE TABLE telegram_folder_rules_new (
                namespace TEXT NOT NULL, folder_id INTEGER NOT NULL, title TEXT,
                rule_kind TEXT CHECK(rule_kind IN ('filter', 'chatlist', 'default')),
                source_position INTEGER CHECK(source_position >= 0), rule_json TEXT,
                account_id INTEGER NOT NULL, observation_order INTEGER NOT NULL DEFAULT 0 CHECK(observation_order >= 0),
                deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1)),
                catalog_member INTEGER CHECK(catalog_member IN (0,1)),
                membership_order INTEGER NOT NULL DEFAULT 0 CHECK(membership_order >= 0),
                CHECK(deleted = 1 OR (title IS NOT NULL AND rule_kind IS NOT NULL AND rule_json IS NOT NULL)),
                UNIQUE(account_id, namespace, folder_id)
            )""",
            """INSERT INTO telegram_folder_rules_new(namespace,folder_id,title,rule_kind,source_position,rule_json,
                account_id,catalog_member) SELECT namespace,folder_id,title,rule_kind,source_position,rule_json,
                (SELECT account_id FROM telegram_folder_projection_state WHERE singleton=1),
                (SELECT CASE WHEN coverage_status='complete' AND accepted_rule_token IS NOT NULL
                    AND rule_observation_started_at IS NOT NULL AND account_id IS NOT NULL THEN 1 ELSE NULL END
                    FROM telegram_folder_projection_state WHERE singleton=1)
                FROM telegram_folder_rules""",
            "DROP TABLE telegram_folder_rules",
            "ALTER TABLE telegram_folder_rules_new RENAME TO telegram_folder_rules",
            "ALTER TABLE telegram_folder_projection_state ADD COLUMN membership_revision INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE telegram_folder_projection_state ADD COLUMN filter_order_json TEXT",
            "ALTER TABLE telegram_folder_projection_state ADD COLUMN filter_order_observation_order INTEGER NOT NULL DEFAULT 0 CHECK(filter_order_observation_order >= 0)",
            "ALTER TABLE telegram_folder_projection_state ADD COLUMN rule_enumeration_complete INTEGER NOT NULL DEFAULT 0 CHECK(rule_enumeration_complete IN (0,1))",
            """UPDATE telegram_folder_projection_state SET rule_enumeration_complete=1
                WHERE coverage_status='complete' AND accepted_rule_token IS NOT NULL
                AND rule_observation_started_at IS NOT NULL AND account_id IS NOT NULL""",
            # Unresolved image jobs used the body revision; rebind only an exact current source.
            """UPDATE message_image_jobs AS j SET source_generation=COALESCE((
                SELECT s.observation_order FROM message_image_sources s
                WHERE s.dialog_id=j.dialog_id AND s.message_id=j.message_id),0)
                WHERE j.state IN ('queued','running','blocked','failed') AND j.photo_id IS NULL
                AND j.account_id=(SELECT account_id FROM dialog_directory_state WHERE singleton=1 AND account_id>0)
                AND EXISTS (
                    SELECT 1 FROM messages m
                    LEFT JOIN message_observations o USING(dialog_id,message_id)
                    LEFT JOIN message_image_sources s USING(dialog_id,message_id)
                    WHERE m.dialog_id=j.dialog_id AND m.message_id=j.message_id
                    AND m.is_deleted=0 AND COALESCE(o.is_deleted,0)=0
                    AND (m.dialog_id < -1000000000000 OR NOT EXISTS (
                        SELECT 1 FROM nonchannel_message_deletions d WHERE d.message_id=m.message_id))
                    AND s.photo_id IS NULL AND COALESCE(s.eligible,1)=1
                    AND j.source_generation=COALESCE(o.observation_order,0)
                    AND j.source_generation<>COALESCE(s.observation_order,0)
                    AND ((m.media_kind='other' AND NOT EXISTS (SELECT 1 FROM json_each(m.media_payload)))
                        OR (m.media_kind='photo' AND NOT EXISTS (
                            SELECT 1 FROM json_each(m.media_payload) v
                            WHERE v.key IN ('ttl_seconds','live_photo') AND NOT (
                                v.type IN ('null','false') OR (v.type IN ('integer','real') AND v.value=0)
                                OR (v.type='text' AND v.value='')
                                OR CASE WHEN v.type IN ('array','object') THEN NOT EXISTS (SELECT 1 FROM json_each(v.value)) ELSE 0 END
                            )
                        )))
                )""",
        ],
    )


def _apply_migration_98(conn: sqlite3.Connection, current: int) -> int:
    from .contacts.schema import CONTACT_RECEIPT_DDL

    return _apply_migration(
        conn,
        current,
        _CONTACT_CATALOGUE_MIGRATION,
        [
            CONTACT_RECEIPT_DDL,
            """UPDATE entity_profile_semantic_snapshots SET
            fields_json=json_remove(fields_json, '$."user.first_name"', '$."user.last_name"'),
            coverage_json=json_remove(coverage_json, '$."user.first_name"', '$."user.last_name"'),
            provenance_json=json_remove(provenance_json, '$.fields."user.first_name"', '$.fields."user.last_name"')
            WHERE json_type(fields_json, '$."user.contact"')='true'
            AND json_extract(coverage_json, '$."user.contact".authoritative')=1""",
            "CREATE TABLE contact_catalogue_state (account_id INTEGER PRIMARY KEY, requested_revision INTEGER NOT NULL DEFAULT 1, accepted_revision INTEGER NOT NULL DEFAULT 0, observed_at INTEGER, observation_order INTEGER)",
        ],
    )


def _apply_migration_97(conn: sqlite3.Connection, current: int) -> int:
    """Normalize retained folder facts and create native command receipts."""
    if current >= _NATIVE_MANAGEMENT_MIGRATION:
        return current
    from .contact_notes.schema import CONTACT_NOTE_RECEIPT_DDL
    from .folders.command_schema import FOLDER_COMMAND_SCHEMA

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "ALTER TABLE telegram_folder_projection_state ADD COLUMN catalog_revision INTEGER NOT NULL DEFAULT 0"
        )
        rows = cast(
            list[tuple[str, int, str]],
            conn.execute("SELECT namespace,folder_id,rule_json FROM telegram_folder_rules").fetchall(),
        )
        for namespace, folder_id, raw in rows:
            conn.execute(
                "UPDATE telegram_folder_rules SET rule_json=? WHERE namespace=? AND folder_id=?",
                (_normalize_folder_rule_json(raw), namespace, folder_id),
            )
        conn.execute(
            "UPDATE telegram_folder_projection_state SET coverage_status='unavailable',catalog_revision=catalog_revision+1 "
            "WHERE singleton=1 AND EXISTS (SELECT 1 FROM telegram_folder_pending_observation)"
        )
        conn.execute("DROP TABLE telegram_folder_pending_observation")
        conn.execute(
            "UPDATE update_delivery SET pending=CAST(json_set(CAST(pending AS TEXT),'$.auth_scope',NULL) AS BLOB) "
            "WHERE pending IS NOT NULL AND CASE WHEN json_valid(CAST(pending AS TEXT)) "
            "THEN json_type(CAST(pending AS TEXT),'$.auth_scope') IS NULL ELSE 0 END"
        )
        conn.execute(CONTACT_NOTE_RECEIPT_DDL)
        conn.execute(FOLDER_COMMAND_SCHEMA)
        conn.execute("INSERT INTO schema_version VALUES (97, strftime('%s', 'now'))")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return 97


def _normalize_folder_rule_json(raw: str) -> str:
    value = cast(dict[str, object], json.loads(raw))
    value.update(
        title_entities=[], title_noanimate=False, emoticon=None, color=None, has_my_invites=False, complete=False
    )
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _apply_migration_96(conn: sqlite3.Connection, current: int) -> int:
    """Normalize account-bound retained common chats without inventing observation time."""
    if current >= _COMMON_CHAT_NORMALIZATION_MIGRATION:
        return current
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE entity_profile_collection_facts_v96 (
            owner_account_id INTEGER NOT NULL CHECK(owner_account_id>0),
            entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            section TEXT NOT NULL, item_key TEXT NOT NULL, fields_json TEXT NOT NULL,
            coverage_json TEXT NOT NULL, provenance_json TEXT NOT NULL DEFAULT '{}',
            observation_order INTEGER NOT NULL CHECK(observation_order>=0), observed_at INTEGER,
            PRIMARY KEY(owner_account_id,entity_id,section,item_key)) WITHOUT ROWID""")
        conn.execute("INSERT INTO entity_profile_collection_facts_v96 SELECT * FROM entity_profile_collection_facts")
        conn.execute("""CREATE TABLE entity_profile_collection_membership_v96 (
            owner_account_id INTEGER NOT NULL, entity_id INTEGER NOT NULL, section TEXT NOT NULL,
            generation INTEGER NOT NULL, scan INTEGER NOT NULL DEFAULT 0, item_key TEXT NOT NULL,
            identity_kind TEXT NOT NULL CHECK(identity_kind IN ('remote','observation')),
            page_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
            detail_complete INTEGER NOT NULL CHECK(detail_complete IN (0,1)),
            PRIMARY KEY(owner_account_id,entity_id,section,generation,scan,item_key),
            FOREIGN KEY(owner_account_id,entity_id,section,item_key)
              REFERENCES entity_profile_collection_facts_v96(owner_account_id,entity_id,section,item_key) ON DELETE CASCADE
        ) WITHOUT ROWID""")
        conn.execute(
            "INSERT INTO entity_profile_collection_membership_v96 SELECT * FROM entity_profile_collection_membership"
        )
        conn.execute("DROP TABLE entity_profile_collection_membership")
        conn.execute("DROP TABLE entity_profile_collection_facts")
        conn.execute("ALTER TABLE entity_profile_collection_facts_v96 RENAME TO entity_profile_collection_facts")
        conn.execute(
            "ALTER TABLE entity_profile_collection_membership_v96 RENAME TO entity_profile_collection_membership"
        )
        conn.execute(
            "CREATE INDEX idx_profile_membership_lookup ON entity_profile_collection_membership(owner_account_id,section,item_key,entity_id,generation,scan)"
        )
        _normalize_published_collection_receipts(conn)
        _normalize_retained_common_chats(conn)
        _normalize_access_recovery_witnesses(conn)
        conn.execute("INSERT INTO schema_version VALUES (96, strftime('%s', 'now'))")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("profile collection migration foreign key check failed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return _COMMON_CHAT_NORMALIZATION_MIGRATION


def _normalize_access_recovery_witnesses(conn: sqlite3.Connection) -> None:
    """Discard recovery work without a matching observed access fence."""
    invalid = (
        "NOT EXISTS (SELECT 1 FROM dialog_fact_observations access "
        "JOIN dialog_fact_observations witness ON witness.dialog_id=access.dialog_id "
        "WHERE access.dialog_id=recovery.dialog_id AND access.field='access_state' "
        "AND witness.field='access_recovery_witness' AND access.observation_order>0 "
        "AND witness.observation_order=access.observation_order)"
    )
    conn.execute(
        "UPDATE synced_dialogs SET access_next_revalidate_at=(SELECT recovery.retry_at "
        "FROM delta_access_recovery_state recovery WHERE recovery.dialog_id=synced_dialogs.dialog_id) "
        "WHERE status='access_lost' AND EXISTS (SELECT 1 FROM delta_access_recovery_state recovery "
        "WHERE recovery.dialog_id=synced_dialogs.dialog_id AND recovery.retry_at IS NOT NULL "
        "AND (synced_dialogs.access_next_revalidate_at IS NULL "
        "OR recovery.retry_at>synced_dialogs.access_next_revalidate_at) AND " + invalid + ")"
    )
    conn.execute("DELETE FROM delta_access_recovery_state AS recovery WHERE " + invalid)


def _normalize_published_collection_receipts(conn: sqlite3.Connection) -> None:
    _retain_published_collection_bounds(conn)
    for key in ("published", "previous_published"):
        conn.execute(
            f"UPDATE entity_detail_sections SET payload_json=json_set(payload_json,'$.{key}.complete',json('true')) "
            f"WHERE section IN ('avatar_history','common_chats','saved_music','saved_gifts','current_stories','pinned_stories') AND json_valid(payload_json) AND json_type(payload_json,'$.{key}')='object' "
            f"AND json_type(payload_json,'$.{key}.complete') IS NULL"
        )
    conn.execute(
        "UPDATE entity_profile_refresh_state SET page_cursor_json=json_set(page_cursor_json,'$.baseline.complete',json('true')) "
        "WHERE next_section IN ('avatar_history','common_chats','saved_music','saved_gifts','current_stories','pinned_stories') AND json_valid(page_cursor_json) AND json_type(page_cursor_json,'$.baseline')='object' "
        "AND json_type(page_cursor_json,'$.baseline.complete') IS NULL"
    )


def _retain_published_collection_bounds(conn: sqlite3.Connection) -> None:
    for field in ("observation_started_at", "observation_completed_at", "reported_count", "retained_unique_count"):
        conn.execute(
            f"UPDATE entity_detail_sections SET payload_json=json_set(payload_json,'$.published.{field}',json_extract(payload_json,'$.{field}')) "
            "WHERE section IN ('avatar_history','common_chats','saved_music','saved_gifts','current_stories','pinned_stories') AND json_valid(payload_json) AND json_type(payload_json,'$.published')='object' "
            f"AND json_type(payload_json,'$.published.{field}') IS NULL AND json_type(payload_json,'$.{field}') IS NOT NULL "
            "AND json_extract(payload_json,'$.owner_account_id')=json_extract(payload_json,'$.published.owner_account_id') "
            "AND json_extract(payload_json,'$.generation')=json_extract(payload_json,'$.published.generation') "
            "AND json_extract(payload_json,'$.scan')=json_extract(payload_json,'$.published.scan')"
        )
        conn.execute(
            f"UPDATE entity_detail_sections SET payload_json=json_set(payload_json,'$.previous_published.{field}',json_extract(payload_json,'$.published.{field}')) "
            "WHERE section IN ('avatar_history','common_chats','saved_music','saved_gifts','current_stories','pinned_stories') AND json_valid(payload_json) AND json_type(payload_json,'$.previous_published')='object' "
            f"AND json_type(payload_json,'$.previous_published.{field}') IS NULL AND json_type(payload_json,'$.published.{field}') IS NOT NULL "
            "AND json_extract(payload_json,'$.previous_published.owner_account_id')=json_extract(payload_json,'$.published.owner_account_id') "
            "AND json_extract(payload_json,'$.previous_published.generation')=json_extract(payload_json,'$.published.generation') "
            "AND json_extract(payload_json,'$.previous_published.scan')=json_extract(payload_json,'$.published.scan')"
        )
        _retain_inflight_collection_bound(conn, field)


def _retain_inflight_collection_bound(conn: sqlite3.Connection, field: str) -> None:
    source = "(SELECT payload_json FROM entity_detail_sections s WHERE s.entity_id=entity_profile_refresh_state.entity_id AND s.section=entity_profile_refresh_state.next_section)"
    conn.execute(
        f"UPDATE entity_profile_refresh_state SET page_cursor_json=json_set(page_cursor_json,'$.baseline.{field}',json_extract({source},'$.published.{field}')) "
        "WHERE next_section IN ('avatar_history','common_chats','saved_music','saved_gifts','current_stories','pinned_stories') AND json_valid(page_cursor_json) AND json_type(page_cursor_json,'$.baseline')='object' "
        f"AND json_type(page_cursor_json,'$.baseline.{field}') IS NULL AND json_valid({source}) "
        f"AND json_type({source},'$.published.{field}') IS NOT NULL "
        f"AND json_extract(page_cursor_json,'$.baseline.owner_account_id')=json_extract({source},'$.published.owner_account_id') "
        f"AND json_extract(page_cursor_json,'$.baseline.generation')=json_extract({source},'$.published.generation') "
        f"AND json_extract(page_cursor_json,'$.baseline.scan')=json_extract({source},'$.published.scan')"
    )


def _retained_common_chat(value: object) -> tuple[str, dict[str, object]] | None:
    if not isinstance(value, dict) or type(value.get("id")) is not int:
        return None
    dialog_id = value["id"]
    kind = value.get("type")
    if not isinstance(kind, str):
        return None
    if kind == "group" and -_CHANNEL_ID_MARKER < dialog_id < 0:
        family, raw = "chat", -dialog_id
    elif kind in {DialogType.CHANNEL, DialogType.SUPERGROUP} and dialog_id < -_CHANNEL_ID_MARKER:
        family, raw = "channel", -dialog_id - _CHANNEL_ID_MARKER
    else:
        return None
    fields: dict[str, object] = {"peer_kind": family, "id": raw}
    if isinstance(value.get("name"), str):
        fields["title"] = value["name"]
    if kind == DialogType.SUPERGROUP:
        fields["megagroup"] = True
    return f"{family}:{raw}", fields


def _normalize_retained_common_chats(conn: sqlite3.Connection) -> None:
    rows = cast(
        Iterator[tuple[int, object, object]],
        conn.execute("SELECT entity_id,profile_owner_account_id,detail_json FROM entity_details"),
    )
    unresolved = sum(_normalize_common_chat_profile(conn, entity, owner, encoded) for entity, owner, encoded in rows)
    if unresolved:
        logger.warning("common chat normalization retained %d unresolved profile blobs", unresolved)


def _normalize_common_chat_profile(conn: sqlite3.Connection, entity: int, owner: object, encoded: object) -> int:
    detail = _common_chat_detail(encoded)
    if detail is None:
        return 0
    items = [_retained_common_chat(value) for value in cast(list[object], detail["common_chats"])]
    incomplete = any(item is None for item in items)
    if not isinstance(owner, int) or owner <= 0:
        return 1
    payload = _common_chat_section_payload(conn, entity)
    if payload.get("published"):
        return 0
    if not _can_retain_common_chat_baseline(items, payload):
        return 1
    _store_retained_common_chats(conn, entity, owner, items, payload)
    if not incomplete:
        del detail["common_chats"]
        conn.execute("UPDATE entity_details SET detail_json=? WHERE entity_id=?", (json.dumps(detail), entity))
    return int(incomplete)


def _can_retain_common_chat_baseline(
    items: list[tuple[str, dict[str, object]] | None], payload: dict[str, object]
) -> bool:
    return not (items and not any(items)) and not (payload.get("generation") == 0 and payload.get("scan", 0) == 0)


def _common_chat_detail(encoded: object) -> dict[str, object] | None:
    try:
        detail = cast(object, json.loads(cast(str, encoded)))
    except TypeError, json.JSONDecodeError:
        return None
    if not isinstance(detail, dict) or not isinstance(detail.get("common_chats"), list):
        return None
    return cast(dict[str, object], detail)


def _common_chat_section_payload(conn: sqlite3.Connection, entity: int) -> dict[str, object]:
    section = cast(
        tuple[str | None] | None,
        conn.execute(
            "SELECT payload_json FROM entity_detail_sections WHERE entity_id=? AND section='common_chats'", (entity,)
        ).fetchone(),
    )
    try:
        payload: object = json.loads(section[0]) if section and section[0] else {}
    except TypeError, json.JSONDecodeError:
        return {}
    return cast(dict[str, object], payload) if isinstance(payload, dict) else {}


def _store_retained_common_chats(
    conn: sqlite3.Connection,
    entity: int,
    owner: int,
    items: list[tuple[str, dict[str, object]] | None],
    payload: dict[str, object],
) -> None:
    for ordinal, item in enumerate(items):
        if item is None:
            continue
        key, fields = item
        conn.execute(
            "INSERT OR IGNORE INTO entity_profile_collection_facts VALUES (?,?, 'common_chats', ?, ?, '{}', '{}', 0, NULL)",
            (owner, entity, key, json.dumps(fields)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO entity_profile_collection_membership VALUES (?,?,'common_chats',0,0,?,'remote','retained',?,0)",
            (owner, entity, key, ordinal),
        )
    count = cast(
        tuple[int],
        conn.execute(
            "SELECT count(*) FROM entity_profile_collection_membership WHERE owner_account_id=? AND entity_id=? AND section='common_chats' AND generation=0 AND scan=0",
            (owner, entity),
        ).fetchone(),
    )[0]
    baseline = {
        "owner_account_id": owner,
        "generation": 0,
        "scan": 0,
        "complete": False,
        "retained_unique_count": count,
    }
    payload["published"] = baseline
    conn.execute(
        "INSERT INTO entity_detail_sections(entity_id,section,status,payload_json) VALUES (?,'common_chats','stale',?) ON CONFLICT(entity_id,section) DO UPDATE SET payload_json=excluded.payload_json",
        (entity, json.dumps(payload)),
    )
    conn.execute(
        "UPDATE entity_profile_refresh_state SET page_cursor_json=json_set(page_cursor_json,'$.baseline',json(?)) "
        "WHERE entity_id=? AND next_section='common_chats' AND json_valid(page_cursor_json) "
        "AND json_type(page_cursor_json,'$.baseline') IN ('null')",
        (json.dumps(baseline), entity),
    )


def _apply_migration_94(conn: sqlite3.Connection, current: int) -> int:
    """Remove inferred disabled rows and retain the remaining enrollment decisions."""
    return _apply_migration(
        conn,
        current,
        _HISTORY_ENROLLMENT_SIMPLIFICATION_MIGRATION,
        [
            "DELETE FROM full_history_enrollment WHERE enabled=0 AND source='migration'",
            "ALTER TABLE full_history_enrollment DROP COLUMN source",
        ],
    )


def _apply_migration_93(conn: sqlite3.Connection, current: int) -> int:
    """Create private image identity, finite jobs, and durable associations."""
    return _apply_migration(
        conn,
        current,
        _MESSAGE_IMAGE_MIGRATION,
        [
            "CREATE TABLE IF NOT EXISTS message_image_sources (dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, photo_id INTEGER, observation_order INTEGER NOT NULL, eligible INTEGER NOT NULL CHECK(eligible IN (0,1)), PRIMARY KEY(dialog_id,message_id)) WITHOUT ROWID",
            "CREATE TABLE IF NOT EXISTS message_image_jobs (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, state TEXT NOT NULL, attempt_generation INTEGER NOT NULL, source_generation INTEGER NOT NULL, photo_id INTEGER, remaining INTEGER NOT NULL, setup_remaining INTEGER NOT NULL, offset INTEGER NOT NULL DEFAULT 0, reference_refreshes INTEGER NOT NULL DEFAULT 0, redirect_dc INTEGER, reason TEXT, PRIMARY KEY(account_id,dialog_id,message_id)) WITHOUT ROWID",
            "CREATE TABLE IF NOT EXISTS message_image_artifacts (account_id INTEGER NOT NULL, dialog_id INTEGER NOT NULL, message_id INTEGER NOT NULL, photo_id INTEGER NOT NULL, source_generation INTEGER NOT NULL, filename TEXT NOT NULL, sha256 TEXT NOT NULL, byte_size INTEGER NOT NULL, width INTEGER, height INTEGER, PRIMARY KEY(account_id,dialog_id,message_id)) WITHOUT ROWID",
        ],
    )


def _apply_migrations_85_to_92(conn: sqlite3.Connection, current: int) -> int:
    """Apply optional history, update-delivery, and command metadata in order."""
    if _CURRENT_SCHEMA_VERSION >= _HISTORICAL_FTS_BACKFILL_MIGRATION:
        current = _apply_migration_85(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _UPDATE_DELIVERY_MIGRATION:
        current = _apply_migration_86(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _SEMANTIC_PROFILE_MIGRATION:
        current = _apply_migration_87(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _PROFILE_COLLECTION_MIGRATION:
        current = _apply_migration_88(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _PROFILE_HISTORY_MIGRATION:
        current = _apply_migration_89(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _DRAFT_HISTORY_MIGRATION:
        current = _apply_migration_90(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _SCHEDULED_FINITE_COVERAGE_MIGRATION:
        current = _apply_migration_91(conn, current)
    if _CURRENT_SCHEMA_VERSION >= _SCHEDULED_COMMAND_MIGRATION:
        current = _apply_migration_92(conn, current)

    return current


def _apply_migration_92(conn: sqlite3.Connection, current: int) -> int:
    """Retain native mutation receipts and known scheduled composition flags."""
    return _apply_migration(
        conn,
        current,
        _SCHEDULED_COMMAND_MIGRATION,
        [
            SCHEDULED_OPERATION_RECEIPT_DDL,
            "ALTER TABLE scheduled_messages ADD COLUMN has_rich_message INTEGER CHECK(has_rich_message IN (0,1))",
            "ALTER TABLE scheduled_messages ADD COLUMN invert_media INTEGER CHECK(invert_media IN (0,1))",
            "ALTER TABLE scheduled_messages ADD COLUMN video_processing_pending INTEGER CHECK(video_processing_pending IN (0,1))",
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_90(conn: sqlite3.Connection, current: int) -> int:
    """Retain complete draft preimages without promoting legacy projections."""
    return _apply_migration(
        conn,
        current,
        _DRAFT_HISTORY_MIGRATION,
        [
            "ALTER TABLE draft_current ADD COLUMN restore_payload BLOB CHECK(restore_payload IS NULL OR length(restore_payload)<=1048576)",
            "ALTER TABLE draft_current ADD COLUMN semantic_fingerprint TEXT CHECK(semantic_fingerprint IS NULL OR length(semantic_fingerprint)<=128)",
            "ALTER TABLE draft_current ADD COLUMN restore_reason TEXT CHECK(restore_reason IS NULL OR length(restore_reason)<=256)",
            """CREATE TABLE draft_versions (
                history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL CHECK(account_id>0),
                dialog_id INTEGER NOT NULL CHECK(dialog_id!=0),
                top_message_id INTEGER NOT NULL DEFAULT 0,
                subdialog_peer_id INTEGER NOT NULL DEFAULT 0,
                source_revision INTEGER NOT NULL CHECK(source_revision>=0),
                state TEXT NOT NULL CHECK(state IN ('present','empty','cleared')),
                text TEXT,
                restore_payload BLOB CHECK(restore_payload IS NULL OR length(restore_payload)<=1048576),
                semantic_fingerprint TEXT,
                restore_reason TEXT,
                source_observed_at INTEGER NOT NULL,
                source_order_at INTEGER,
                archived_at INTEGER NOT NULL CHECK(archived_at>=0),
                UNIQUE(account_id,dialog_id,top_message_id,subdialog_peer_id,source_revision)
            )""",
            "CREATE INDEX draft_versions_expiry ON draft_versions(archived_at,history_id)",
            """CREATE TABLE draft_operation_receipts (
                account_id INTEGER NOT NULL CHECK(account_id>0),
                operation_key TEXT NOT NULL CHECK(length(operation_key) BETWEEN 1 AND 128),
                dialog_id INTEGER NOT NULL CHECK(dialog_id!=0),
                top_message_id INTEGER NOT NULL DEFAULT 0,
                subdialog_peer_id INTEGER NOT NULL DEFAULT 0,
                request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint) BETWEEN 1 AND 256),
                outcome TEXT NOT NULL CHECK(length(outcome) BETWEEN 1 AND 64),
                backup_history_id INTEGER,
                result_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(result_json) AND length(result_json)<=524288),
                created_at INTEGER NOT NULL CHECK(created_at>=0),
                updated_at INTEGER NOT NULL CHECK(updated_at>=0),
                PRIMARY KEY(account_id,operation_key)
            ) WITHOUT ROWID""",
            "CREATE INDEX draft_operation_receipts_expiry ON draft_operation_receipts(updated_at) WHERE outcome!='pending'",
        ],
    )


def _apply_migration_91(conn: sqlite3.Connection, current: int) -> int:
    """Make scheduled reconciliation represent finite evidence obligations."""
    migrated = _apply_migration(
        conn,
        current,
        91,
        [
            "ALTER TABLE scheduled_reconciliation_state RENAME TO scheduled_reconciliation_state_v90",
            """CREATE TABLE scheduled_reconciliation_state (
                dialog_id INTEGER PRIMARY KEY,
                repair_due_at INTEGER,
                discovery_due_at INTEGER,
                dirty_since INTEGER,
                dirty_generation INTEGER NOT NULL DEFAULT 0 CHECK(dirty_generation >= 0),
                updated_at INTEGER NOT NULL,
                snapshot_observation_order INTEGER,
                baseline_observed_at INTEGER,
                coverage_state TEXT NOT NULL DEFAULT 'unknown'
                    CHECK(coverage_state IN ('unknown','complete','inaccessible','unsupported')),
                coverage_reason TEXT,
                directory_generation INTEGER
            ) WITHOUT ROWID""",
            """INSERT INTO scheduled_reconciliation_state (
                dialog_id,repair_due_at,discovery_due_at,dirty_since,dirty_generation,
                updated_at,snapshot_observation_order
            ) SELECT dialog_id,NULL,unixepoch(),NULL,dirty_generation,updated_at,snapshot_observation_order
                FROM scheduled_reconciliation_state_v90""",
            "DROP TABLE scheduled_reconciliation_state_v90",
            "DROP INDEX IF EXISTS idx_scheduled_reconciliation_repair_due",
            "DROP INDEX IF EXISTS idx_scheduled_reconciliation_discovery_due",
            "CREATE INDEX idx_scheduled_reconciliation_repair_due ON scheduled_reconciliation_state(repair_due_at,dialog_id) WHERE repair_due_at IS NOT NULL",
            "CREATE INDEX idx_scheduled_reconciliation_discovery_due ON scheduled_reconciliation_state(discovery_due_at,dialog_id) WHERE discovery_due_at IS NOT NULL",
            "ALTER TABLE scheduled_sync_state ADD COLUMN account_id INTEGER",
            "ALTER TABLE scheduled_sync_state ADD COLUMN directory_generation INTEGER",
        ],
        ignore_duplicate_column=True,
    )
    # Unknown-missing rows retain useful message text and must remain searchable.
    # Reuse the idempotent scheduled FTS repair so old rows whose index was
    # removed by snapshot absence receive the same stemmed projection as new rows.
    if current < _SCHEDULED_FINITE_COVERAGE_MIGRATION:
        _ensure_scheduled_messages_fts(conn)
    return migrated


def _apply_migration_89(conn: sqlite3.Connection, current: int) -> int:
    return _apply_migration(
        conn,
        current,
        _PROFILE_HISTORY_MIGRATION,
        [
            """CREATE TABLE entity_profile_change_events (
            event_id INTEGER PRIMARY KEY,
            owner_account_id INTEGER NOT NULL CHECK(owner_account_id>0),
            entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            observation_order INTEGER NOT NULL CHECK(observation_order>0),
            change_key TEXT NOT NULL, category TEXT NOT NULL,
            before_json TEXT NOT NULL, after_json TEXT NOT NULL, previous_provenance_json TEXT NOT NULL,
            observation_started_at REAL, observation_completed_at REAL,
            observed_at INTEGER NOT NULL, source TEXT NOT NULL, server_time REAL,
            UNIQUE(owner_account_id,entity_id,observation_order,change_key)
        )""",
            "CREATE INDEX entity_profile_change_events_owner ON entity_profile_change_events(owner_account_id,entity_id,event_id)",
            """UPDATE entity_detail_sections SET payload_json=json_set(payload_json,'$.published.history_event_id',0)
            WHERE json_valid(payload_json) AND json_type(payload_json,'$.published')='object'""",
            """UPDATE entity_profile_refresh_state SET page_cursor_json=json_set(page_cursor_json,'$.baseline.history_event_id',0)
            WHERE json_valid(page_cursor_json) AND json_type(page_cursor_json,'$.baseline')='object'""",
        ],
    )


def _apply_migration_88(conn: sqlite3.Connection, current: int) -> int:
    if current >= _PROFILE_COLLECTION_MIGRATION:
        return current
    statements: list[str] = []
    for table in ("entity_detail_sections", "entity_profile_refresh_state"):
        indexes = [
            row[0]
            for row in cast(
                list[tuple[str]],
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
                ).fetchall(),
            )
        ]
        sql = cast(
            tuple[str], conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        )[0]
        # Preserve every historical column while extending only the section CHECK.
        sql = sql.replace(table, f"{table}_v88", 1).replace(
            "'personal_channel'", "'personal_channel','saved_music','saved_gifts','current_stories','pinned_stories'"
        )
        if table == "entity_profile_refresh_state":
            position = sql.rfind(")")
            sql = sql[:position] + ", page_cursor_json TEXT" + sql[position:]
        columns = ",".join(
            str(row[1])
            for row in cast(list[tuple[object, ...]], conn.execute(f"PRAGMA table_info({table})").fetchall())
        )
        statements.extend(
            [
                sql,
                f"INSERT INTO {table}_v88({columns}) SELECT {columns} FROM {table}",
                f"DROP TABLE {table}",
                f"ALTER TABLE {table}_v88 RENAME TO {table}",
            ]
        )
        statements.extend(indexes)
    statements.extend(
        [
            """CREATE TABLE entity_profile_collection_facts (
            owner_account_id INTEGER NOT NULL CHECK(owner_account_id>0),
            entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
            section TEXT NOT NULL, item_key TEXT NOT NULL,
            fields_json TEXT NOT NULL, coverage_json TEXT NOT NULL, provenance_json TEXT NOT NULL DEFAULT '{}',
            observation_order INTEGER NOT NULL CHECK(observation_order>0), observed_at INTEGER NOT NULL,
            PRIMARY KEY(owner_account_id,entity_id,section,item_key)
        ) WITHOUT ROWID""",
            """CREATE TABLE entity_profile_collection_membership (
            owner_account_id INTEGER NOT NULL, entity_id INTEGER NOT NULL, section TEXT NOT NULL,
            generation INTEGER NOT NULL, scan INTEGER NOT NULL DEFAULT 0, item_key TEXT NOT NULL,
            identity_kind TEXT NOT NULL CHECK(identity_kind IN ('remote','observation')),
            page_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
            detail_complete INTEGER NOT NULL CHECK(detail_complete IN (0,1)),
            PRIMARY KEY(owner_account_id,entity_id,section,generation,scan,item_key),
            FOREIGN KEY(owner_account_id,entity_id,section,item_key)
              REFERENCES entity_profile_collection_facts(owner_account_id,entity_id,section,item_key) ON DELETE CASCADE
        ) WITHOUT ROWID""",
        ]
    )
    return _apply_migration(conn, current, _PROFILE_COLLECTION_MIGRATION, statements)


_SEMANTIC_PROFILE_SNAPSHOT_DDL = """CREATE TABLE entity_profile_semantic_snapshots (
                owner_account_id INTEGER NOT NULL CHECK(typeof(owner_account_id)='integer' AND owner_account_id>0),
                entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE CHECK(entity_id>0),
                normalization_version TEXT NOT NULL,
                fields_json TEXT NOT NULL DEFAULT '{}',
                coverage_json TEXT NOT NULL DEFAULT '{}',
                provenance_json TEXT NOT NULL DEFAULT '{}',
                complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0,1)),
                observation_order INTEGER NOT NULL DEFAULT 0 CHECK(observation_order>=0),
                observation_started_at INTEGER,
                observation_completed_at INTEGER,
                source TEXT NOT NULL CHECK(source IN ('rpc','update','min','legacy')),
                PRIMARY KEY(owner_account_id,entity_id)
            ) WITHOUT ROWID"""


def _apply_migration_87(conn: sqlite3.Connection, current: int) -> int:
    """Retain legacy facts while requiring explicit v2 field coverage per account."""
    return _apply_migration(
        conn,
        current,
        _SEMANTIC_PROFILE_MIGRATION,
        [
            _SEMANTIC_PROFILE_SNAPSHOT_DDL,
            """INSERT INTO entity_profile_semantic_snapshots (
                owner_account_id,entity_id,normalization_version,coverage_json,source
            ) SELECT profile_owner_account_id,entity_id,'entity-profile-full-user-v2',
                '{"reason":"legacy_normalization_incomplete"}','legacy'
            FROM entity_details WHERE profile_owner_account_id>0 AND entity_id>0""",
        ],
    )


def _apply_migration_86(conn: sqlite3.Connection, current: int) -> int:
    return _apply_migration(
        conn,
        current,
        _UPDATE_DELIVERY_MIGRATION,
        [
            (
                "CREATE TABLE IF NOT EXISTS update_delivery (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                "account_id INTEGER NOT NULL, format INTEGER NOT NULL, safe_snapshot TEXT NOT NULL, pending BLOB)"
            ),
            (
                "CREATE TABLE IF NOT EXISTS update_delivery_tokens (position INTEGER PRIMARY KEY, "
                "observation_order INTEGER NOT NULL, reaction_sequence INTEGER NOT NULL)"
            ),
            "ALTER TABLE scheduled_messages ADD COLUMN observation_order INTEGER",
            "ALTER TABLE scheduled_reconciliation_state ADD COLUMN snapshot_observation_order INTEGER",
            "ALTER TABLE message_transcriptions ADD COLUMN observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN name_observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN username_observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN archived_observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN unread_count_observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN unread_mark_observation_order INTEGER",
            "ALTER TABLE dialog_directory_staging ADD COLUMN mute_until_observation_order INTEGER",
            _DIALOG_FACT_OBSERVATIONS_DDL,
            (
                "CREATE TABLE IF NOT EXISTS dialog_directory_pin_snapshots (generation INTEGER NOT NULL, "
                "folder_id INTEGER NOT NULL, observation_order INTEGER NOT NULL, PRIMARY KEY(generation,folder_id))"
            ),
            (
                "CREATE TABLE IF NOT EXISTS dialog_pin_observations (folder_id INTEGER NOT NULL, "
                "dialog_id INTEGER NOT NULL, observation_order INTEGER NOT NULL, pinned INTEGER NOT NULL, "
                "PRIMARY KEY(folder_id,dialog_id))"
            ),
            (
                "CREATE TABLE IF NOT EXISTS dialog_pin_snapshot_observations (folder_id INTEGER PRIMARY KEY, "
                "observation_order INTEGER NOT NULL)"
            ),
        ],
        ignore_duplicate_column=True,
    )


def _apply_migration_85(conn: sqlite3.Connection, current: int) -> int:
    """Finish historical FTS coverage once, preserving committed batch progress."""
    if current >= _HISTORICAL_FTS_BACKFILL_MIGRATION:
        return current
    from .fts import backfill_fts_index

    logger.info("sync_db v85: historical FTS backfill started")
    # Backfill owns bounded transactions; publish the ledger only after both passes.
    inserted = backfill_fts_index(conn)
    with write_transaction(conn):
        conn.execute("INSERT INTO schema_version VALUES (85, strftime('%s', 'now'))")
        conn.execute("DELETE FROM daemon_state WHERE key='fts_repair_receipt'")
    logger.info("sync_db v85: historical FTS backfill completed inserted=%d", inserted)
    return _HISTORICAL_FTS_BACKFILL_MIGRATION


def _ensure_scheduled_messages_fts(conn: sqlite3.Connection) -> None:
    """Repair the scheduled FTS companion if an earlier v27 rollout omitted it."""
    if (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scheduled_messages'").fetchone()
        is None
    ):
        return

    conn.execute(_SCHEDULED_MESSAGES_FTS_DDL)
    from .fts import stem_text

    rows = cast(
        list[tuple[int, int, str | None]],
        conn.execute(
            "SELECT sm.dialog_id, sm.message_id, sm.text "
            "FROM scheduled_messages sm "
            "LEFT JOIN scheduled_messages_fts sf "
            "  ON sf.dialog_id = sm.dialog_id AND sf.message_id = sm.message_id "
            "WHERE sf.message_id IS NULL AND sm.message_state IN ('scheduled','unknown_missing')"
        ).fetchall(),
    )
    if rows:
        conn.executemany(
            "INSERT INTO scheduled_messages_fts(dialog_id, message_id, stemmed_text) VALUES (?, ?, ?)",
            ((dialog_id, message_id, stem_text(text)) for dialog_id, message_id, text in rows),
        )
    conn.commit()


def _ensure_hydration_jobs(conn: sqlite3.Connection) -> None:
    """Ensure the current hydration queue and its due-time index exist."""
    conn.execute(_HYDRATION_JOBS_DDL)
    conn.execute(_HYDRATION_JOBS_SCHEDULE_INDEX_DDL)
    conn.execute(_TRANSCRIBABLE_TRANSCRIPTION_REPAIR_INDEX_DDL)
    conn.execute("DROP INDEX IF EXISTS idx_messages_voice_undeleted_sent")
    conn.execute(_MEDIA_METADATA_UNRESOLVED_CONTACT_OTHER_INDEX_DDL)
    conn.execute(_MEDIA_METADATA_UNRESOLVED_VIDEO_INDEX_DDL)
    conn.commit()


def ensure_own_only_schema(conn: sqlite3.Connection) -> None:
    """Create the ownership cache table used by scheduled reconciliation and reads."""
    conn.execute(_OWN_ONLY_DIALOGS_DDL)
    conn.commit()


def _sync_schema_table_names(conn: sqlite3.Connection) -> set[str]:
    rows = cast(
        list[tuple[object]],
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('entities', 'dialogs')"
        ).fetchall(),
    )
    return {cast(str, row[0]) for row in rows}


def _reserved_entity_rows(conn: sqlite3.Connection) -> list[tuple[object, object, object]]:
    return cast(
        list[tuple[object, object, object]],
        conn.execute("SELECT id, username, type FROM entities WHERE username IS NOT NULL").fetchall(),
    )


def _reserved_reply_ids(rows: list[tuple[object, object, object]]) -> list[int]:
    return [int(cast(int | str, row[0])) for row in rows if is_reserved_replies_username(row[1])]


def _repair_reserved_entities(conn: sqlite3.Connection, rows: list[tuple[object, object, object]]) -> None:
    conn.executemany(
        "UPDATE entities SET type = ? WHERE id = ?",
        (
            (SERVICE_DIALOG_TYPE, int(cast(int | str, row[0])))
            for row in rows
            if is_reserved_replies_username(row[1]) and is_bot_dialog_type(row[2])
        ),
    )


def _repair_reserved_dialogs(conn: sqlite3.Connection, reply_ids: list[int]) -> None:
    placeholders = ",".join("?" * len(reply_ids))
    dialog_rows = cast(
        list[tuple[object, object]],
        conn.execute(
            f"SELECT dialog_id, type FROM dialogs WHERE dialog_id IN ({placeholders})",
            reply_ids,
        ).fetchall(),
    )
    conn.executemany(
        "UPDATE dialogs SET type = ? WHERE dialog_id = ?",
        ((SERVICE_DIALOG_TYPE, int(cast(int | str, row[0]))) for row in dialog_rows if is_bot_dialog_type(row[1])),
    )


def repair_reserved_dialog_types(conn: sqlite3.Connection) -> None:
    """Repair persisted @replies rows through the normal startup path.

    Older snapshots classified Telegram's reserved Replies peer as ``bot``.
    Username matching is delegated to the canonical classifier so this repair
    cannot drift into numeric-ID or display-name heuristics.
    """
    tables = _sync_schema_table_names(conn)
    if "entities" not in tables:
        return
    rows = _reserved_entity_rows(conn)
    reply_ids = _reserved_reply_ids(rows)
    if not reply_ids:
        return
    with conn:
        _repair_reserved_entities(conn, rows)
        if "dialogs" in tables:
            _repair_reserved_dialogs(conn, reply_ids)


def ensure_sync_schema(db_path: Path) -> None:
    """Ensure sync.db exists and has the current schema.

    Probes the DB first, then acquires fcntl lock before applying migrations
    to prevent parallel-process races.
    """
    probe_conn = _open_sync_db(db_path)
    try:
        if _schema_ready(probe_conn):
            ensure_own_only_schema(probe_conn)
            _ensure_scheduled_messages_fts(probe_conn)
            _ensure_hydration_jobs(probe_conn)
            repair_reserved_dialog_types(probe_conn)
            return
    finally:
        probe_conn.close()

    lock_path = db_path.with_suffix(f"{db_path.suffix}.bootstrap.lock")
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        bootstrap_conn = None
        try:
            bootstrap_conn = _open_sync_db(db_path)
            if not _schema_ready(bootstrap_conn):
                _apply_migrations(bootstrap_conn)
                if not _schema_ready(bootstrap_conn):
                    raise sqlite3.DatabaseError("sync database migration did not reach current schema")

            ensure_own_only_schema(bootstrap_conn)
            _ensure_scheduled_messages_fts(bootstrap_conn)
            _ensure_hydration_jobs(bootstrap_conn)
            repair_reserved_dialog_types(bootstrap_conn)
        finally:
            if bootstrap_conn is not None:
                bootstrap_conn.close()


# ---------------------------------------------------------------------------
# Legacy DB migration
# ---------------------------------------------------------------------------


def _migrate_from_legacy_db(
    conn: sqlite3.Connection,
    legacy_path: Path,
    copy_stmts: list[str],
) -> int:
    """Attach legacy DB, run copy_stmts, detach. Returns rows copied. No-op if path missing."""
    if not legacy_path.exists():
        return 0
    conn.execute("ATTACH DATABASE ? AS legacy", (str(legacy_path),))
    rows_copied = 0
    try:
        for stmt in copy_stmts:
            cursor = conn.execute(stmt)
            rows_copied += cursor.rowcount
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE legacy")
    return rows_copied


def migrate_legacy_databases(
    conn: sqlite3.Connection,
    state_dir: Path,
    *,
    telemetry_retention_ttl_seconds: int,
) -> None:
    """One-shot migration of durable entities and removal of obsolete local databases.

    Called once at daemon startup after ensure_sync_schema(). Idempotent —
    INSERT OR IGNORE skips existing rows. Deletes legacy files after success.
    """
    if telemetry_retention_ttl_seconds < 1:
        raise ValueError("telemetry_retention_ttl_seconds must be positive")
    entity_cache_path = state_dir / "entity_cache.db"
    entity_lock_path = state_dir / "entity_cache.db.bootstrap.lock"
    analytics_path = state_dir / "analytics.db"

    # Migrate entities (only entities table — reaction_metadata, topic_metadata,
    # message_cache are cache-layer data with TTL, not worth migrating)
    entity_stmts = [
        (
            "INSERT OR IGNORE INTO entities (id, type, name, username, updated_at) "
            "SELECT id, type, name, username, updated_at FROM legacy.entities"
        ),
    ]
    copied_entities = _migrate_from_legacy_db(conn, entity_cache_path, entity_stmts)
    if copied_entities:
        logger.info("migrated %d entities from entity_cache.db", copied_entities)

    # Runtime observations deliberately start at the v51 cutover boundary;
    # analytics.db used a superseded event contract and is discarded below.
    for path in [entity_cache_path, entity_lock_path, analytics_path]:
        if path.exists():
            path.unlink()
            logger.info("deleted legacy file: %s", path)
