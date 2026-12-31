"""Canonical, immutable registry of application-owned Telegram RPC consumers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType

# Protective operation caps for the pinned bootstrap/auth paths, independent of
# account rate. These are not claimed Telegram protocol maxima.
CONNECTION_BOOTSTRAP_MAX_RPC_ATTEMPTS = 16
OPERATOR_AUTH_MAX_RPC_ATTEMPTS = 32


class RpcEffect(StrEnum):
    NONMUTATING_READ = "nonmutating_read"
    MUTATION = "mutation"
    AUTH_TRANSITION = "auth_transition"
    UNCLASSIFIED = "unclassified"


# Exact constructor identities: absence from this table never grants recovery.
_READ_METHODS = frozenset(
    {
        "telethon.tl.functions.users.GetUsersRequest:0d91a548",
        "telethon.tl.functions.users.GetFullUserRequest:b60f5918",
        "telethon.tl.functions.users.GetSavedMusicRequest:788d7fe3",
        "telethon.tl.functions.messages.GetFullChatRequest:aeb00b34",
        "telethon.tl.functions.messages.GetChatsRequest:49e9528f",
        "telethon.tl.functions.messages.GetHistoryRequest:4423e6c5",
        "telethon.tl.functions.messages.GetMessagesRequest:63c66506",
        "telethon.tl.functions.messages.GetRepliesRequest:22ddd30c",
        "telethon.tl.functions.messages.GetRichMessageRequest:501569cf",
        "telethon.tl.functions.messages.GetDialogsRequest:a0f4cb4f",
        "telethon.tl.functions.messages.GetPinnedDialogsRequest:d6b94df2",
        "telethon.tl.functions.messages.GetPeerDialogsRequest:e470bcfd",
        "telethon.tl.functions.messages.GetDialogFiltersRequest:efd48c89",
        "telethon.tl.functions.messages.GetAllDraftsRequest:6a3f8d65",
        "telethon.tl.functions.messages.GetScheduledHistoryRequest:f516760b",
        "telethon.tl.functions.messages.GetScheduledMessagesRequest:bdbb0464",
        "telethon.tl.functions.messages.GetForumTopicsRequest:3ba47bff",
        "telethon.tl.functions.messages.GetForumTopicsByIDRequest:af0a4a08",
        "telethon.tl.functions.messages.GetCustomEmojiDocumentsRequest:d9ab0f54",
        "telethon.tl.functions.messages.GetMessageReactionsListRequest:461b3f48",
        "telethon.tl.functions.messages.GetOutboxReadDateRequest:8c4bfe5d",
        "telethon.tl.functions.messages.SearchRequest:29ee847a",
        "telethon.tl.functions.messages.GetCommonChatsRequest:e40ca104",
        "telethon.tl.functions.channels.GetFullChannelRequest:08736a09",
        "telethon.tl.functions.channels.GetChannelsRequest:0a7f6bbb",
        "telethon.tl.functions.channels.GetParticipantsRequest:77ced9d0",
        "telethon.tl.functions.channels.GetParticipantRequest:a0ab6cc6",
        "telethon.tl.functions.channels.GetMessagesRequest:ad8c9a23",
        "telethon.tl.functions.channels.GetAdminLogRequest:33ddf480",
        "telethon.tl.functions.updates.GetDifferenceRequest:19c2f763",
        "telethon.tl.functions.updates.GetChannelDifferenceRequest:03173d78",
        "telethon.tl.functions.contacts.ResolveUsernameRequest:725afbbc",
        "telethon.tl.functions.contacts.GetContactsRequest:5dd69e12",
        "telethon.tl.functions.photos.GetUserPhotosRequest:91cd32a8",
        "telethon.tl.functions.upload.GetFileRequest:be5335be",
        "telethon.tl.functions.help.GetConfigRequest:c4f9186b",
        "telethon.tl.functions.help.GetAppConfigRequest:61e3f854",
        "telethon.tl.functions.payments.GetSavedStarGiftsRequest:a319e569",
        # Retained safety receipts may contain historical reads; no consumer schedules them.
        "telethon.tl.functions.stories.GetPeerStoriesRequest:2c4ada50",
        "telethon.tl.functions.stories.GetPinnedStoriesRequest:5821a5dc",
        "telethon.tl.functions.stories.GetStoriesByIDRequest:5774ca74",
    }
)
_MUTATION_METHODS = frozenset(
    {
        "telethon.tl.functions.messages.SaveDraftRequest:ad0fa15c",
        "telethon.tl.functions.messages.UpdateDialogFilterRequest:1ad4a04a",
        "telethon.tl.functions.contacts.UpdateContactNoteRequest:139f63fb",
        "telethon.tl.functions.contacts.AddContactRequest:d9ba2e54",
        "telethon.tl.functions.contacts.DeleteContactsRequest:096a0e00",
        "telethon.tl.functions.messages.SendMessageRequest:fef48f62",
        "telethon.tl.functions.messages.EditMessageRequest:b106e66c",
        "telethon.tl.functions.messages.DeleteScheduledMessagesRequest:59ae2b16",
        "telethon.tl.functions.messages.TranscribeAudioRequest:269e9a49",
    }
)
_AUTH_METHODS = frozenset(
    {
        "telethon.tl.functions.auth.LogOutRequest:3e72ba19",
        "telethon.tl.functions.auth.SignInRequest:8d52a951",
        "telethon.tl.functions.auth.SignUpRequest:aac7b717",
        "telethon.tl.functions.auth.SendCodeRequest:a677244f",
        "telethon.tl.functions.auth.ImportAuthorizationRequest:a57a7dad",
        "telethon.tl.functions.auth.ExportAuthorizationRequest:e5bfffcd",
    }
)


def rpc_effect(canonical_method: str) -> RpcEffect:
    """Classify only explicitly reviewed canonical constructor identities."""
    if canonical_method in _READ_METHODS:
        return RpcEffect.NONMUTATING_READ
    if canonical_method in _MUTATION_METHODS:
        return RpcEffect.MUTATION
    if canonical_method in _AUTH_METHODS:
        return RpcEffect.AUTH_TRANSITION
    return RpcEffect.UNCLASSIFIED


class RpcServiceClass(StrEnum):
    """Internal service classes for account-wide Telegram RPC admission."""

    INTERACTIVE = "interactive"
    LIVE_SYNC = "live_sync"
    BACKGROUND = "background"


class TelegramRpcSource(StrEnum):
    """Application-owned reasons for issuing Telegram RPCs."""

    MCP_INTERACTIVE = "mcp_interactive"
    HISTORY_REQUEST = "history_request"
    CHAT_EXPORT = "chat_export"
    DIALOG_RESOLUTION = "dialog_resolution"
    TOPIC_RESOLUTION = "topic_resolution"
    ENTITY_INFO_FOREGROUND = "entity_info_foreground"
    ENTITY_INFO_REFRESH = "entity_info_refresh"
    ACCOUNT_TRACE = "account_trace"
    TELETHON_UPDATE_DIFFERENCE = "telethon_update_difference"
    TELETHON_RECONNECT_PROBE = "telethon_reconnect_probe"
    TELETHON_CONNECTION_BOOTSTRAP = "telethon_connection_bootstrap"
    RECONNECT_DIFFERENCE = "reconnect_difference"
    REALTIME_EVENT = "realtime_event"
    DELTA_SYNC = "delta_sync"
    ACTIVITY_HOT_SWEEP = "activity_hot_sweep"
    FACT_HYDRATION_LIVE = "fact_hydration_live"
    FULL_SYNC = "full_sync"
    DIALOG_SYNC = "dialog_sync"
    ACTIVITY_ARCHIVE = "activity_archive"
    ACTIVITY_COLD_BACKFILL = "activity_cold_backfill"
    CONVERSATION_CONTEXT = "conversation_context"
    FACT_HYDRATION_BACKFILL = "fact_hydration_backfill"
    FOLDER_RECONCILIATION = "folder_reconciliation"
    TOPIC_RECONCILIATION = "topic_reconciliation"
    MESSAGE_FACT_REFRESH = "message_fact_refresh"
    READ_RECEIPT_PROBE = "read_receipt_probe"
    SCHEDULED_MESSAGES = "scheduled_messages"
    MESSAGE_MEDIA_ACQUISITION = "message_media_acquisition"
    SCHEDULED_MUTATION = "scheduled_mutation"
    FOLDER_COMMAND = "folder_command"
    NOTE_COMMAND = "note_command"
    CONTACT_COMMAND = "contact_command"
    CONTACT_CATALOGUE = "contact_catalogue"
    DRAFT_SNAPSHOT = "draft_snapshot"
    DRAFT_MUTATION = "draft_mutation"
    MAINTENANCE = "maintenance"
    LINKED_CHAT_REFRESH = "linked_chat_refresh"
    OPERATOR_AUTH = "operator_auth"
    OPERATOR_LOGOUT = "operator_logout"


class DemandKind(StrEnum):
    """Stable root operations that can cause application Telegram traffic."""

    MCP_REMOTE_ACQUISITION = "mcp_remote_acquisition"
    HISTORY_REQUEST = "history_request"
    CHAT_EXPORT_OPERATION = "chat_export_operation"
    ENTITY_LOOKUP = "entity_lookup"
    TOPIC_LOOKUP = "topic_lookup"
    FOREGROUND_ENTITY_FACTS = "foreground_entity_facts"
    ENTITY_PROFILE_REFRESH = "entity_profile_refresh"
    ACCOUNT_TRACE_PAGE = "account_trace_page"
    TELETHON_UPDATE_DIFFERENCE = "telethon_update_difference"
    TELETHON_RECONNECT_PROBE = "telethon_reconnect_probe"
    TELETHON_CONNECTION_BOOTSTRAP = "telethon_connection_bootstrap"
    RECONNECT_DIFFERENCE = "reconnect_difference"
    REALTIME_EVENT_ACQUISITION = "realtime_event_acquisition"
    DELTA_GAP_FILL = "delta_gap_fill"
    DM_DELETION_RECONCILIATION = "dm_deletion_reconciliation"
    DELTA_ACCESS_PROBE = "delta_access_probe"
    HOT_ACTIVITY_PAGE = "hot_activity_page"
    LIVE_HYDRATION_BATCH = "live_hydration_batch"
    FULL_SYNC_DM_ENROLLMENT = "full_sync_dm_enrollment"
    FULL_SYNC_PAGE = "full_sync_page"
    DIALOG_BOOTSTRAP = "dialog_bootstrap"
    DIALOG_LIGHT_RECONCILIATION = "dialog_light_reconciliation"
    FOLDER_PEER_METADATA = "folder_peer_metadata"
    ARCHIVE_BACKFILL = "archive_backfill"
    ARCHIVE_INCREMENTAL = "archive_incremental"
    COLD_PEER_PAGE = "cold_peer_page"
    CONVERSATION_CONTEXT_PAGE = "conversation_context_page"
    BACKFILL_HYDRATION_BATCH = "backfill_hydration_batch"
    FOLDER_SNAPSHOT = "folder_snapshot"
    TOPIC_SNAPSHOT = "topic_snapshot"
    MESSAGE_FACT_REFRESH = "message_fact_refresh"
    READ_RECEIPT_BATCH = "read_receipt_batch"
    SCHEDULED_REPAIR = "scheduled_repair"
    SCHEDULED_DISCOVERY = "scheduled_discovery"
    MESSAGE_MEDIA_ACQUISITION = "message_media_acquisition"
    SCHEDULED_MUTATION = "scheduled_mutation"
    FOLDER_COMMAND = "folder_command"
    NOTE_COMMAND = "note_command"
    CONTACT_COMMAND = "contact_command"
    CONTACT_CATALOGUE = "contact_catalogue"
    DRAFT_SNAPSHOT = "draft_snapshot"
    DRAFT_MUTATION = "draft_mutation"
    SELF_PROFILE_MAINTENANCE = "self_profile_maintenance"
    LINKED_CHAT_REFRESH = "linked_chat_refresh"
    OPERATOR_AUTH = "operator_auth"
    OPERATOR_LOGOUT = "operator_logout"


# Scheduler order is an independent product contract.  Keep this literal: deriving
# it from ``DemandKind`` or ``_DEMAND_CONTRACTS`` would let coordinated omissions
# pass startup validation.
RETAINED_DEMAND_KINDS = frozenset({DemandKind.ENTITY_PROFILE_REFRESH})

DURABLE_DEMAND_ORDER: tuple[DemandKind, ...] = (
    DemandKind.MESSAGE_MEDIA_ACQUISITION,
    DemandKind.SELF_PROFILE_MAINTENANCE,
    DemandKind.ENTITY_PROFILE_REFRESH,
    DemandKind.DELTA_GAP_FILL,
    DemandKind.DM_DELETION_RECONCILIATION,
    DemandKind.DELTA_ACCESS_PROBE,
    DemandKind.HOT_ACTIVITY_PAGE,
    DemandKind.LIVE_HYDRATION_BATCH,
    DemandKind.FULL_SYNC_DM_ENROLLMENT,
    DemandKind.FULL_SYNC_PAGE,
    DemandKind.DIALOG_BOOTSTRAP,
    DemandKind.DIALOG_LIGHT_RECONCILIATION,
    DemandKind.FOLDER_PEER_METADATA,
    DemandKind.ARCHIVE_BACKFILL,
    DemandKind.ARCHIVE_INCREMENTAL,
    DemandKind.COLD_PEER_PAGE,
    DemandKind.CONVERSATION_CONTEXT_PAGE,
    DemandKind.BACKFILL_HYDRATION_BATCH,
    DemandKind.FOLDER_SNAPSHOT,
    DemandKind.CONTACT_CATALOGUE,
    DemandKind.TOPIC_SNAPSHOT,
    DemandKind.MESSAGE_FACT_REFRESH,
    DemandKind.READ_RECEIPT_BATCH,
    DemandKind.SCHEDULED_REPAIR,
    DemandKind.SCHEDULED_DISCOVERY,
    DemandKind.DRAFT_SNAPSHOT,
    DemandKind.LINKED_CHAT_REFRESH,
)
_EXPECTED_DURABLE_DEMAND_COUNT = 27


class ExecutionMode(StrEnum):
    """Layer that owns the lifecycle of a root demand operation."""

    INLINE = "inline"
    PROTOCOL = "protocol"
    DURABLE = "durable"


class TelegramFactDomain(StrEnum):
    """Stable fact families acquired from Telegram."""

    ACCOUNT = "account"
    DIALOGS = "dialogs"
    ENTITIES = "entities"
    FOLDERS = "folders"
    MESSAGE_HISTORY = "message_history"
    MESSAGE_FACTS = "message_facts"
    OWN_ACTIVITY = "own_activity"
    READ_STATE = "read_state"
    REACTIONS = "reactions"
    SCHEDULED_MESSAGES = "scheduled_messages"
    DRAFTS = "drafts"
    TOPICS = "topics"
    UPDATE_STATE = "update_state"


class AcquisitionRole(StrEnum):
    """How the consumer interacts with its declared fact domains."""

    DIRECT = "direct"
    REALTIME = "realtime"
    CATCH_UP = "catch_up"
    RECONCILIATION = "reconciliation"
    BACKFILL = "backfill"
    ENRICHMENT = "enrichment"
    MUTATION = "mutation"


class AcquisitionTrigger(StrEnum):
    """What causes the consumer to offer work."""

    REQUEST = "request"
    TELEGRAM_UPDATE = "telegram_update"
    TELETHON_INTERNAL = "telethon_internal"
    CONNECTION_TRANSITION = "connection_transition"
    PERIODIC = "periodic"
    DURABLE_BACKLOG = "durable_backlog"


class FanoutScope(StrEnum):
    """Largest logical selection scope before scalar Telegram admission."""

    SINGLE = "single"
    MESSAGE = "message"
    ENTITY = "entity"
    DIALOG = "dialog"
    ACCOUNT = "account"


class DemandPolicyOwner(StrEnum):
    """Layer responsible for deciding how much work to offer."""

    CALLER = "caller"
    TELETHON = "telethon"
    PRODUCER = "producer"


class DemandBound(StrEnum):
    """Where the maximum amount of offered work is enforced."""

    REQUEST = "request"
    EVENT = "event"
    TELETHON = "telethon"
    PRODUCER_BOUNDED = "producer_bounded"
    PRODUCER_RESUMABLE = "producer_resumable"


@dataclass(frozen=True, slots=True)
class AdmissionSpec:
    """Narrow transport-facing consumer policy."""

    service_class: RpcServiceClass


@dataclass(frozen=True, slots=True)
class AcquisitionSpec:
    """Affected facts and operation semantics for acquisition or explicit mutation."""

    domains: frozenset[TelegramFactDomain]
    role: AcquisitionRole
    trigger: AcquisitionTrigger
    fanout: FanoutScope
    repairs: tuple[TelegramRpcSource, ...] = ()


@dataclass(frozen=True, slots=True)
class DemandSpec:
    """Demand-facing declaration used to find and remove unbounded work."""

    owner: DemandPolicyOwner
    bound: DemandBound


@dataclass(frozen=True, slots=True)
class TelegramRpcConsumerSpec:
    """One application-owned Telegram RPC consumer."""

    label: str
    purpose: str
    admission: AdmissionSpec
    acquisition: AcquisitionSpec
    demand: DemandSpec


@dataclass(frozen=True, slots=True)
class DemandContract:
    """Code-owned policy for one root Telegram demand operation."""

    kind: DemandKind
    source: TelegramRpcSource
    service_class: RpcServiceClass
    execution_mode: ExecutionMode
    admission_timeout_seconds: float
    freshness_target: timedelta | None
    max_rpc_attempts_per_slice: int | None
    source_outstanding_limit: int


def _consumer(  # noqa: PLR0913, PLR0917 - compact declarations keep registry entries readable
    label: str,
    purpose: str,
    service_class: RpcServiceClass,
    domains: TelegramFactDomain | tuple[TelegramFactDomain, ...],
    role: AcquisitionRole,
    trigger: AcquisitionTrigger,
    fanout: FanoutScope,
    demand_owner: DemandPolicyOwner,
    *,
    demand_bound: DemandBound | None = None,
    repairs: tuple[TelegramRpcSource, ...] = (),
) -> TelegramRpcConsumerSpec:
    domain_items = (domains,) if isinstance(domains, TelegramFactDomain) else domains
    return TelegramRpcConsumerSpec(
        label=label,
        purpose=purpose,
        admission=AdmissionSpec(service_class),
        acquisition=AcquisitionSpec(frozenset(domain_items), role, trigger, fanout, repairs),
        demand=DemandSpec(demand_owner, demand_bound or _default_demand_bound(demand_owner, trigger)),
    )


def _default_demand_bound(owner: DemandPolicyOwner, trigger: AcquisitionTrigger) -> DemandBound:
    if owner is DemandPolicyOwner.CALLER:
        return DemandBound.REQUEST
    if owner is DemandPolicyOwner.TELETHON:
        return DemandBound.TELETHON
    if trigger is AcquisitionTrigger.TELEGRAM_UPDATE:
        return DemandBound.EVENT
    raise ValueError("producer-owned Telegram RPC demand must declare its bound")


_I = RpcServiceClass.INTERACTIVE
_L = RpcServiceClass.LIVE_SYNC
_B = RpcServiceClass.BACKGROUND
_D = AcquisitionRole.DIRECT
_R = AcquisitionRole.RECONCILIATION
_P = AcquisitionTrigger.PERIODIC
_PRODUCER = DemandPolicyOwner.PRODUCER

_REGISTRY: dict[TelegramRpcSource, TelegramRpcConsumerSpec] = {
    TelegramRpcSource.OPERATOR_AUTH: _consumer(
        "Operator authentication",
        "Authenticate the exclusively owned account Session",
        _B,
        TelegramFactDomain.ACCOUNT,
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.OPERATOR_LOGOUT: _consumer(
        "Operator logout",
        "Explicitly terminate the owned Telegram authorization",
        _B,
        TelegramFactDomain.ACCOUNT,
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.MCP_INTERACTIVE: _consumer(
        "MCP interactive",
        "Serve an explicit MCP request requiring Telegram facts",
        _I,
        (TelegramFactDomain.DIALOGS, TelegramFactDomain.MESSAGE_HISTORY),
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.SINGLE,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.HISTORY_REQUEST: _consumer(
        "History request",
        "Acquire a bounded dialog history fragment",
        _I,
        (TelegramFactDomain.DIALOGS, TelegramFactDomain.MESSAGE_HISTORY),
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.SINGLE,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.CHAT_EXPORT: _consumer(
        "Chat export",
        "Export a finite set of facts from one Telegram dialog",
        _B,
        (
            TelegramFactDomain.MESSAGE_HISTORY,
            TelegramFactDomain.REACTIONS,
            TelegramFactDomain.ENTITIES,
            TelegramFactDomain.TOPICS,
        ),
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.DIALOG,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.DIALOG_RESOLUTION: _consumer(
        "Dialog resolution",
        "Resolve an explicitly requested Telegram dialog",
        _I,
        (TelegramFactDomain.DIALOGS, TelegramFactDomain.ENTITIES),
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.DIALOG,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.TOPIC_RESOLUTION: _consumer(
        "Topic resolution",
        "Resolve an explicitly requested Telegram topic",
        _I,
        TelegramFactDomain.TOPICS,
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.DIALOG,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.ENTITY_INFO_FOREGROUND: _consumer(
        "Entity info foreground",
        "Fetch entity facts requested by an MCP caller",
        _I,
        TelegramFactDomain.ENTITIES,
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ENTITY,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.ENTITY_INFO_REFRESH: _consumer(
        "Entity info refresh",
        "Refresh queued entity profile facts",
        _B,
        TelegramFactDomain.ENTITIES,
        AcquisitionRole.ENRICHMENT,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.ENTITY,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.ACCOUNT_TRACE: _consumer(
        "Account trace",
        "Collect authored-message evidence for an explicit trace",
        _I,
        (TelegramFactDomain.MESSAGE_HISTORY, TelegramFactDomain.OWN_ACTIVITY),
        _D,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE: _consumer(
        "Telethon update difference",
        "Let Telethon recover gaps in the account update stream",
        _L,
        TelegramFactDomain.UPDATE_STATE,
        AcquisitionRole.CATCH_UP,
        AcquisitionTrigger.TELETHON_INTERNAL,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.TELETHON,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.TELETHON_RECONNECT_PROBE: _consumer(
        "Telethon reconnect probe",
        "Let Telethon verify the account after an internal reconnect",
        _L,
        TelegramFactDomain.ACCOUNT,
        AcquisitionRole.DIRECT,
        AcquisitionTrigger.TELETHON_INTERNAL,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.TELETHON,
    ),
    TelegramRpcSource.TELETHON_CONNECTION_BOOTSTRAP: _consumer(
        "Telethon connection bootstrap",
        "Initialize the primary Telegram transport connection",
        _L,
        TelegramFactDomain.ACCOUNT,
        AcquisitionRole.DIRECT,
        AcquisitionTrigger.CONNECTION_TRANSITION,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.TELETHON,
    ),
    TelegramRpcSource.RECONNECT_DIFFERENCE: _consumer(
        "Reconnect difference",
        "Request missed updates after a reconnect transition",
        _L,
        TelegramFactDomain.UPDATE_STATE,
        AcquisitionRole.CATCH_UP,
        AcquisitionTrigger.CONNECTION_TRANSITION,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.REALTIME_EVENT: _consumer(
        "Realtime event",
        "Resolve facts needed while applying Telegram updates",
        _L,
        (
            TelegramFactDomain.DIALOGS,
            TelegramFactDomain.MESSAGE_HISTORY,
            TelegramFactDomain.MESSAGE_FACTS,
            TelegramFactDomain.READ_STATE,
            TelegramFactDomain.REACTIONS,
            TelegramFactDomain.SCHEDULED_MESSAGES,
            TelegramFactDomain.TOPICS,
        ),
        AcquisitionRole.REALTIME,
        AcquisitionTrigger.TELEGRAM_UPDATE,
        FanoutScope.SINGLE,
        _PRODUCER,
    ),
    TelegramRpcSource.DELTA_SYNC: _consumer(
        "Delta sync",
        "Repair forward message-history gaps and lost access",
        _L,
        (TelegramFactDomain.MESSAGE_HISTORY, TelegramFactDomain.DIALOGS),
        AcquisitionRole.CATCH_UP,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.ACTIVITY_HOT_SWEEP: _consumer(
        "Activity hot sweep",
        "Refresh recent authored activity for active peers",
        _L,
        TelegramFactDomain.OWN_ACTIVITY,
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.ACTIVITY_ARCHIVE,),
    ),
    TelegramRpcSource.FACT_HYDRATION_LIVE: _consumer(
        "Live fact hydration",
        "Fill high-priority missing message facts",
        _L,
        TelegramFactDomain.MESSAGE_FACTS,
        AcquisitionRole.ENRICHMENT,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.MESSAGE,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.FULL_SYNC: _consumer(
        "Full sync",
        "Backfill enrolled dialog message history",
        _B,
        TelegramFactDomain.MESSAGE_HISTORY,
        AcquisitionRole.BACKFILL,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.DIALOG,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_RESUMABLE,
    ),
    TelegramRpcSource.DIALOG_SYNC: _consumer(
        "Dialog sync",
        "Refresh dialog inventory and ownership facts",
        _B,
        (TelegramFactDomain.DIALOGS, TelegramFactDomain.ENTITIES),
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_RESUMABLE,
    ),
    TelegramRpcSource.ACTIVITY_ARCHIVE: _consumer(
        "Activity archive",
        "Advance the global authored-message archive",
        _B,
        TelegramFactDomain.OWN_ACTIVITY,
        AcquisitionRole.BACKFILL,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_RESUMABLE,
    ),
    TelegramRpcSource.ACTIVITY_COLD_BACKFILL: _consumer(
        "Activity cold backfill",
        "Backfill authored activity per peer",
        _B,
        TelegramFactDomain.OWN_ACTIVITY,
        AcquisitionRole.BACKFILL,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.DIALOG,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.ACTIVITY_ARCHIVE,),
    ),
    TelegramRpcSource.CONVERSATION_CONTEXT: _consumer(
        "Conversation context",
        "Download the messages around the account's own conversations",
        _B,
        TelegramFactDomain.MESSAGE_HISTORY,
        AcquisitionRole.BACKFILL,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.DIALOG,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_RESUMABLE,
    ),
    TelegramRpcSource.FACT_HYDRATION_BACKFILL: _consumer(
        "Fact hydration backfill",
        "Fill low-priority historical message facts",
        _B,
        TelegramFactDomain.MESSAGE_FACTS,
        AcquisitionRole.ENRICHMENT,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.MESSAGE,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.FOLDER_RECONCILIATION: _consumer(
        "Folder reconciliation",
        "Refresh Telegram folder definitions and membership",
        _B,
        (TelegramFactDomain.FOLDERS, TelegramFactDomain.DIALOGS),
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.CONTACT_CATALOGUE: _consumer(
        "Contact catalogue",
        "Refresh the account contact catalogue",
        _B,
        TelegramFactDomain.ENTITIES,
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.TOPIC_RECONCILIATION: _consumer(
        "Topic reconciliation",
        "Refresh topic metadata for a dialog",
        _B,
        TelegramFactDomain.TOPICS,
        _R,
        _P,
        FanoutScope.DIALOG,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.MESSAGE_FACT_REFRESH: _consumer(
        "Message fact refresh",
        "Refresh optional facts for selected messages",
        _B,
        TelegramFactDomain.MESSAGE_FACTS,
        AcquisitionRole.ENRICHMENT,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.MESSAGE,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.READ_RECEIPT_PROBE: _consumer(
        "Read receipt probe",
        "Reconcile read positions not established by updates",
        _B,
        TelegramFactDomain.READ_STATE,
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.SCHEDULED_MESSAGES: _consumer(
        "Scheduled messages",
        "Reconcile server-side scheduled-message queues",
        _B,
        TelegramFactDomain.SCHEDULED_MESSAGES,
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT, TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE),
    ),
    TelegramRpcSource.MESSAGE_MEDIA_ACQUISITION: _consumer(
        "Message media acquisition",
        "Acquire one explicitly requested message attachment",
        _L,
        TelegramFactDomain.MESSAGE_FACTS,
        AcquisitionRole.ENRICHMENT,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.MESSAGE,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.MAINTENANCE: _consumer(
        "Maintenance",
        "Refresh account-owned maintenance facts",
        _B,
        (TelegramFactDomain.ACCOUNT, TelegramFactDomain.ENTITIES),
        _R,
        _P,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
    ),
    TelegramRpcSource.LINKED_CHAT_REFRESH: _consumer(
        "Linked-chat fact refresh",
        "Refresh one durable discussion-group link fact",
        _B,
        TelegramFactDomain.DIALOGS,
        AcquisitionRole.RECONCILIATION,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.DIALOG,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT,),
    ),
    TelegramRpcSource.DRAFT_SNAPSHOT: _consumer(
        "Draft snapshot",
        "Recover the account-wide current draft projection after an explicit signal",
        _L,
        TelegramFactDomain.DRAFTS,
        _R,
        AcquisitionTrigger.DURABLE_BACKLOG,
        FanoutScope.ACCOUNT,
        _PRODUCER,
        demand_bound=DemandBound.PRODUCER_BOUNDED,
        repairs=(TelegramRpcSource.REALTIME_EVENT, TelegramRpcSource.RECONNECT_DIFFERENCE),
    ),
    TelegramRpcSource.DRAFT_MUTATION: _consumer(
        "Draft mutation",
        "Check native drafts, save or clear one requested draft, and verify the result",
        _I,
        TelegramFactDomain.DRAFTS,
        AcquisitionRole.MUTATION,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.FOLDER_COMMAND: _consumer(
        "Folder command",
        "Observe and change one explicitly selected native folder",
        _I,
        TelegramFactDomain.FOLDERS,
        AcquisitionRole.MUTATION,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ACCOUNT,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.NOTE_COMMAND: _consumer(
        "Contact note command",
        "Observe and change one explicitly selected contact note",
        _I,
        TelegramFactDomain.ENTITIES,
        AcquisitionRole.MUTATION,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ENTITY,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.CONTACT_COMMAND: _consumer(
        "Contact command",
        "Change one explicitly selected contact",
        _I,
        TelegramFactDomain.ENTITIES,
        AcquisitionRole.MUTATION,
        AcquisitionTrigger.REQUEST,
        FanoutScope.ENTITY,
        DemandPolicyOwner.CALLER,
    ),
    TelegramRpcSource.SCHEDULED_MUTATION: _consumer(
        "Scheduled message mutation",
        "Create, edit, or cancel one explicitly selected native scheduled message",
        _I,
        TelegramFactDomain.SCHEDULED_MESSAGES,
        AcquisitionRole.MUTATION,
        AcquisitionTrigger.REQUEST,
        FanoutScope.DIALOG,
        DemandPolicyOwner.CALLER,
    ),
}


_ADMISSION_TIMEOUT_SECONDS = {
    RpcServiceClass.INTERACTIVE: 15.0,
    RpcServiceClass.LIVE_SYNC: 60.0,
    RpcServiceClass.BACKGROUND: 900.0,
}
_SOURCE_OUTSTANDING_LIMIT = {
    RpcServiceClass.INTERACTIVE: 8,
    RpcServiceClass.LIVE_SYNC: 16,
    RpcServiceClass.BACKGROUND: 8,
}


def _contract(
    kind: DemandKind,
    source: TelegramRpcSource,
    execution_mode: ExecutionMode,
    *,
    freshness_target: timedelta | None = None,
    max_rpc_attempts_per_slice: int | None = None,
) -> DemandContract:
    service_class = _REGISTRY[source].admission.service_class
    return DemandContract(
        kind=kind,
        source=source,
        service_class=service_class,
        execution_mode=execution_mode,
        admission_timeout_seconds=_ADMISSION_TIMEOUT_SECONDS[service_class],
        freshness_target=freshness_target,
        max_rpc_attempts_per_slice=max_rpc_attempts_per_slice,
        source_outstanding_limit=_SOURCE_OUTSTANDING_LIMIT[service_class],
    )


_INLINE = ExecutionMode.INLINE
_PROTOCOL = ExecutionMode.PROTOCOL
_DURABLE = ExecutionMode.DURABLE

_DEMAND_CONTRACTS: dict[DemandKind, DemandContract] = {
    DemandKind.OPERATOR_AUTH: _contract(
        DemandKind.OPERATOR_AUTH,
        TelegramRpcSource.OPERATOR_AUTH,
        _PROTOCOL,
        max_rpc_attempts_per_slice=OPERATOR_AUTH_MAX_RPC_ATTEMPTS,
    ),
    DemandKind.OPERATOR_LOGOUT: _contract(
        DemandKind.OPERATOR_LOGOUT,
        TelegramRpcSource.OPERATOR_LOGOUT,
        _INLINE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.MCP_REMOTE_ACQUISITION: _contract(
        DemandKind.MCP_REMOTE_ACQUISITION, TelegramRpcSource.MCP_INTERACTIVE, _INLINE
    ),
    DemandKind.HISTORY_REQUEST: _contract(DemandKind.HISTORY_REQUEST, TelegramRpcSource.HISTORY_REQUEST, _INLINE),
    DemandKind.CHAT_EXPORT_OPERATION: _contract(
        DemandKind.CHAT_EXPORT_OPERATION, TelegramRpcSource.CHAT_EXPORT, _INLINE
    ),
    DemandKind.ENTITY_LOOKUP: _contract(DemandKind.ENTITY_LOOKUP, TelegramRpcSource.DIALOG_RESOLUTION, _INLINE),
    DemandKind.TOPIC_LOOKUP: _contract(DemandKind.TOPIC_LOOKUP, TelegramRpcSource.TOPIC_RESOLUTION, _INLINE),
    DemandKind.FOREGROUND_ENTITY_FACTS: _contract(
        DemandKind.FOREGROUND_ENTITY_FACTS, TelegramRpcSource.ENTITY_INFO_FOREGROUND, _INLINE
    ),
    DemandKind.ENTITY_PROFILE_REFRESH: _contract(
        DemandKind.ENTITY_PROFILE_REFRESH,
        TelegramRpcSource.ENTITY_INFO_REFRESH,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.ACCOUNT_TRACE_PAGE: _contract(DemandKind.ACCOUNT_TRACE_PAGE, TelegramRpcSource.ACCOUNT_TRACE, _INLINE),
    DemandKind.TELETHON_UPDATE_DIFFERENCE: _contract(
        DemandKind.TELETHON_UPDATE_DIFFERENCE,
        TelegramRpcSource.TELETHON_UPDATE_DIFFERENCE,
        _PROTOCOL,
    ),
    DemandKind.TELETHON_RECONNECT_PROBE: _contract(
        DemandKind.TELETHON_RECONNECT_PROBE,
        TelegramRpcSource.TELETHON_RECONNECT_PROBE,
        _PROTOCOL,
    ),
    DemandKind.TELETHON_CONNECTION_BOOTSTRAP: _contract(
        DemandKind.TELETHON_CONNECTION_BOOTSTRAP,
        TelegramRpcSource.TELETHON_CONNECTION_BOOTSTRAP,
        _PROTOCOL,
        max_rpc_attempts_per_slice=CONNECTION_BOOTSTRAP_MAX_RPC_ATTEMPTS,
    ),
    DemandKind.RECONNECT_DIFFERENCE: _contract(
        DemandKind.RECONNECT_DIFFERENCE,
        TelegramRpcSource.RECONNECT_DIFFERENCE,
        _INLINE,
    ),
    DemandKind.REALTIME_EVENT_ACQUISITION: _contract(
        DemandKind.REALTIME_EVENT_ACQUISITION, TelegramRpcSource.REALTIME_EVENT, _INLINE
    ),
    DemandKind.DELTA_GAP_FILL: _contract(
        DemandKind.DELTA_GAP_FILL,
        TelegramRpcSource.DELTA_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.DM_DELETION_RECONCILIATION: _contract(
        DemandKind.DM_DELETION_RECONCILIATION,
        TelegramRpcSource.DELTA_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.DELTA_ACCESS_PROBE: _contract(
        DemandKind.DELTA_ACCESS_PROBE,
        TelegramRpcSource.DELTA_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.HOT_ACTIVITY_PAGE: _contract(
        DemandKind.HOT_ACTIVITY_PAGE,
        TelegramRpcSource.ACTIVITY_HOT_SWEEP,
        _DURABLE,
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.LIVE_HYDRATION_BATCH: _contract(
        DemandKind.LIVE_HYDRATION_BATCH,
        TelegramRpcSource.FACT_HYDRATION_LIVE,
        _DURABLE,
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.FULL_SYNC_DM_ENROLLMENT: _contract(
        DemandKind.FULL_SYNC_DM_ENROLLMENT,
        TelegramRpcSource.FULL_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=32,
    ),
    DemandKind.FULL_SYNC_PAGE: _contract(
        DemandKind.FULL_SYNC_PAGE,
        TelegramRpcSource.FULL_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.DIALOG_BOOTSTRAP: _contract(
        DemandKind.DIALOG_BOOTSTRAP,
        TelegramRpcSource.DIALOG_SYNC,
        _DURABLE,
        freshness_target=timedelta(seconds=900),
        max_rpc_attempts_per_slice=32,
    ),
    DemandKind.DIALOG_LIGHT_RECONCILIATION: _contract(
        DemandKind.DIALOG_LIGHT_RECONCILIATION,
        TelegramRpcSource.DIALOG_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=8,
    ),
    DemandKind.FOLDER_PEER_METADATA: _contract(
        DemandKind.FOLDER_PEER_METADATA,
        TelegramRpcSource.DIALOG_SYNC,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.ARCHIVE_BACKFILL: _contract(
        DemandKind.ARCHIVE_BACKFILL,
        TelegramRpcSource.ACTIVITY_ARCHIVE,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.ARCHIVE_INCREMENTAL: _contract(
        DemandKind.ARCHIVE_INCREMENTAL,
        TelegramRpcSource.ACTIVITY_ARCHIVE,
        _DURABLE,
        freshness_target=timedelta(hours=1),
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.COLD_PEER_PAGE: _contract(
        DemandKind.COLD_PEER_PAGE,
        TelegramRpcSource.ACTIVITY_COLD_BACKFILL,
        _DURABLE,
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.CONVERSATION_CONTEXT_PAGE: _contract(
        DemandKind.CONVERSATION_CONTEXT_PAGE,
        TelegramRpcSource.CONVERSATION_CONTEXT,
        _DURABLE,
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.BACKFILL_HYDRATION_BATCH: _contract(
        DemandKind.BACKFILL_HYDRATION_BATCH,
        TelegramRpcSource.FACT_HYDRATION_BACKFILL,
        _DURABLE,
        max_rpc_attempts_per_slice=3,
    ),
    DemandKind.FOLDER_SNAPSHOT: _contract(
        DemandKind.FOLDER_SNAPSHOT,
        TelegramRpcSource.FOLDER_RECONCILIATION,
        _DURABLE,
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.CONTACT_CATALOGUE: _contract(
        DemandKind.CONTACT_CATALOGUE, TelegramRpcSource.CONTACT_CATALOGUE, _DURABLE, max_rpc_attempts_per_slice=1
    ),
    DemandKind.TOPIC_SNAPSHOT: _contract(
        DemandKind.TOPIC_SNAPSHOT,
        TelegramRpcSource.TOPIC_RECONCILIATION,
        _DURABLE,
        freshness_target=timedelta(seconds=900),
        max_rpc_attempts_per_slice=4,
    ),
    DemandKind.MESSAGE_FACT_REFRESH: _contract(
        DemandKind.MESSAGE_FACT_REFRESH,
        TelegramRpcSource.MESSAGE_FACT_REFRESH,
        _DURABLE,
        max_rpc_attempts_per_slice=16,
    ),
    DemandKind.READ_RECEIPT_BATCH: _contract(
        DemandKind.READ_RECEIPT_BATCH,
        TelegramRpcSource.READ_RECEIPT_PROBE,
        _DURABLE,
        max_rpc_attempts_per_slice=16,
    ),
    DemandKind.SCHEDULED_REPAIR: _contract(
        DemandKind.SCHEDULED_REPAIR,
        TelegramRpcSource.SCHEDULED_MESSAGES,
        _DURABLE,
        max_rpc_attempts_per_slice=16,
    ),
    DemandKind.SCHEDULED_DISCOVERY: _contract(
        DemandKind.SCHEDULED_DISCOVERY,
        TelegramRpcSource.SCHEDULED_MESSAGES,
        _DURABLE,
        max_rpc_attempts_per_slice=16,
    ),
    DemandKind.MESSAGE_MEDIA_ACQUISITION: _contract(
        DemandKind.MESSAGE_MEDIA_ACQUISITION,
        TelegramRpcSource.MESSAGE_MEDIA_ACQUISITION,
        _DURABLE,
        max_rpc_attempts_per_slice=32,
    ),
    DemandKind.DRAFT_SNAPSHOT: _contract(
        DemandKind.DRAFT_SNAPSHOT,
        TelegramRpcSource.DRAFT_SNAPSHOT,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.DRAFT_MUTATION: _contract(
        DemandKind.DRAFT_MUTATION,
        TelegramRpcSource.DRAFT_MUTATION,
        _INLINE,
        max_rpc_attempts_per_slice=3,
    ),
    DemandKind.FOLDER_COMMAND: _contract(
        DemandKind.FOLDER_COMMAND, TelegramRpcSource.FOLDER_COMMAND, _INLINE, max_rpc_attempts_per_slice=3
    ),
    DemandKind.NOTE_COMMAND: _contract(
        DemandKind.NOTE_COMMAND, TelegramRpcSource.NOTE_COMMAND, _INLINE, max_rpc_attempts_per_slice=4
    ),
    DemandKind.CONTACT_COMMAND: _contract(
        DemandKind.CONTACT_COMMAND, TelegramRpcSource.CONTACT_COMMAND, _INLINE, max_rpc_attempts_per_slice=3
    ),
    DemandKind.SCHEDULED_MUTATION: _contract(
        DemandKind.SCHEDULED_MUTATION,
        TelegramRpcSource.SCHEDULED_MUTATION,
        _INLINE,
        max_rpc_attempts_per_slice=1,
    ),
    DemandKind.SELF_PROFILE_MAINTENANCE: _contract(
        DemandKind.SELF_PROFILE_MAINTENANCE,
        TelegramRpcSource.MAINTENANCE,
        _DURABLE,
        # get_me populates Telethon's self cache, so get_input_entity(self_id)
        # is local; GetFullUser is the second and final possible network send.
        max_rpc_attempts_per_slice=2,
    ),
    DemandKind.LINKED_CHAT_REFRESH: _contract(
        DemandKind.LINKED_CHAT_REFRESH,
        TelegramRpcSource.LINKED_CHAT_REFRESH,
        _DURABLE,
        max_rpc_attempts_per_slice=1,
    ),
}


def _validate_registry(registry: Mapping[TelegramRpcSource, TelegramRpcConsumerSpec]) -> None:
    if set(registry) != set(TelegramRpcSource):
        raise RuntimeError("Telegram RPC consumer registry must cover every source exactly once")
    for source, spec in registry.items():
        if not spec.label.strip() or not spec.purpose.strip() or not spec.acquisition.domains:
            raise RuntimeError(f"Telegram RPC consumer {source.value} has incomplete semantics")


def _validate_contract_identity(kind: DemandKind, contract: DemandContract) -> None:
    if contract.kind is not kind:
        raise RuntimeError(f"Telegram demand contract key does not match {kind.value}")
    if not isinstance(contract.source, TelegramRpcSource):
        raise RuntimeError(f"Telegram demand contract {kind.value} has an invalid source")
    if not isinstance(contract.execution_mode, ExecutionMode):
        raise RuntimeError(f"Telegram demand contract {kind.value} has an invalid execution mode")
    expected_class = _REGISTRY[contract.source].admission.service_class
    if contract.service_class is not expected_class:
        raise RuntimeError(f"Telegram demand contract {kind.value} has an inconsistent service class")


def _validate_contract_limits(
    kind: DemandKind,
    contract: DemandContract,
    source_limits: dict[TelegramRpcSource, int],
) -> None:
    if (
        isinstance(contract.admission_timeout_seconds, bool)
        or not isinstance(contract.admission_timeout_seconds, (int, float))
        or not math.isfinite(contract.admission_timeout_seconds)
        or contract.admission_timeout_seconds <= 0
    ):
        raise RuntimeError(f"Telegram demand contract {kind.value} has invalid admission policy")
    if (
        isinstance(contract.source_outstanding_limit, bool)
        or not isinstance(contract.source_outstanding_limit, int)
        or contract.source_outstanding_limit < 1
    ):
        raise RuntimeError(f"Telegram demand contract {kind.value} has invalid source outstanding policy")
    previous_limit = source_limits.setdefault(contract.source, contract.source_outstanding_limit)
    if previous_limit != contract.source_outstanding_limit:
        raise RuntimeError(f"Telegram demand source {contract.source.value} has inconsistent outstanding limits")


def _validate_contract_freshness(kind: DemandKind, contract: DemandContract) -> None:
    target = contract.freshness_target
    if target is not None and (not isinstance(target, timedelta) or target <= timedelta(0)):
        raise RuntimeError(f"Telegram demand contract {kind.value} has an invalid freshness target")


def _validate_attempt_bound(kind: DemandKind, contract: DemandContract) -> None:
    bound = contract.max_rpc_attempts_per_slice
    if isinstance(bound, bool) or not isinstance(bound, int) or bound < 1:
        raise RuntimeError(f"Demand contract {kind.value} must have a positive attempt bound")


def _validate_durable_producer(kind: DemandKind, contract: DemandContract) -> None:
    producer = _REGISTRY[contract.source].demand
    if producer.owner is not DemandPolicyOwner.PRODUCER or producer.bound not in {
        DemandBound.PRODUCER_BOUNDED,
        DemandBound.PRODUCER_RESUMABLE,
    }:
        raise RuntimeError(f"Durable demand contract {kind.value} must be producer-bounded or resumable")


def _validate_contract_durable_policy(kind: DemandKind, contract: DemandContract) -> None:
    _validate_contract_freshness(kind, contract)
    if contract.execution_mode is ExecutionMode.DURABLE:
        _validate_attempt_bound(kind, contract)
        _validate_durable_producer(kind, contract)
        return
    if kind in {
        DemandKind.OPERATOR_AUTH,
        DemandKind.OPERATOR_LOGOUT,
        DemandKind.TELETHON_CONNECTION_BOOTSTRAP,
        DemandKind.DRAFT_MUTATION,
        DemandKind.SCHEDULED_MUTATION,
        DemandKind.FOLDER_COMMAND,
        DemandKind.NOTE_COMMAND,
        DemandKind.CONTACT_COMMAND,
    }:
        _validate_attempt_bound(kind, contract)
        if contract.freshness_target is not None:
            raise RuntimeError(f"Lifecycle demand contract {kind.value} cannot own fact freshness")
        return
    if contract.max_rpc_attempts_per_slice is not None or contract.freshness_target is not None:
        raise RuntimeError(f"Non-durable demand contract {kind.value} has durable-only policy")


def _validate_contract_coverage(contracts: Mapping[DemandKind, DemandContract]) -> None:
    if set(contracts) != set(DemandKind):
        raise RuntimeError("Telegram demand contracts must cover every demand kind exactly once")
    if any(not isinstance(contract, DemandContract) for contract in contracts.values()):
        raise RuntimeError("Telegram demand contracts contain an invalid record")
    if {contract.source for contract in contracts.values()} != set(TelegramRpcSource):
        raise RuntimeError("Telegram demand contracts must cover every RPC source")


def _validate_durable_order() -> None:
    if not isinstance(DURABLE_DEMAND_ORDER, tuple):
        raise RuntimeError(f"Durable demand order must contain exactly {_EXPECTED_DURABLE_DEMAND_COUNT} unique kinds")
    if len(DURABLE_DEMAND_ORDER) != _EXPECTED_DURABLE_DEMAND_COUNT:
        raise RuntimeError(f"Durable demand order must contain exactly {_EXPECTED_DURABLE_DEMAND_COUNT} unique kinds")
    if any(not isinstance(kind, DemandKind) for kind in DURABLE_DEMAND_ORDER):
        raise RuntimeError(f"Durable demand order must contain exactly {_EXPECTED_DURABLE_DEMAND_COUNT} unique kinds")
    if len(set(DURABLE_DEMAND_ORDER)) != _EXPECTED_DURABLE_DEMAND_COUNT:
        raise RuntimeError(f"Durable demand order must contain exactly {_EXPECTED_DURABLE_DEMAND_COUNT} unique kinds")


def _validate_durable_modes(contracts: Mapping[DemandKind, DemandContract]) -> None:
    durable_kinds = {kind for kind, contract in contracts.items() if contract.execution_mode is ExecutionMode.DURABLE}
    if durable_kinds != set(DURABLE_DEMAND_ORDER):
        raise RuntimeError("Durable demand contracts must match the explicit durable demand order")


def validate_demand_contracts(contracts: Mapping[DemandKind, DemandContract]) -> None:
    """Fail startup when demand policy is incomplete or internally inconsistent."""
    _validate_contract_coverage(contracts)
    _validate_durable_order()
    _validate_durable_modes(contracts)
    source_limits: dict[TelegramRpcSource, int] = {}
    for kind, contract in contracts.items():
        _validate_contract_identity(kind, contract)
        _validate_contract_limits(kind, contract, source_limits)
        _validate_contract_durable_policy(kind, contract)


_validate_registry(_REGISTRY)
validate_demand_contracts(_DEMAND_CONTRACTS)

TELEGRAM_RPC_CONSUMERS: Mapping[TelegramRpcSource, TelegramRpcConsumerSpec] = MappingProxyType(_REGISTRY)
TELEGRAM_DEMAND_CONTRACTS: Mapping[DemandKind, DemandContract] = MappingProxyType(_DEMAND_CONTRACTS)


def telegram_rpc_consumer(source: TelegramRpcSource) -> TelegramRpcConsumerSpec:
    """Return the canonical consumer record, failing closed for unknown values."""
    if not isinstance(source, TelegramRpcSource):
        raise TypeError("source must be a TelegramRpcSource")
    return TELEGRAM_RPC_CONSUMERS[source]


def demand_contract(kind: DemandKind) -> DemandContract:
    """Return the code-owned contract for a registered root demand kind."""
    if not isinstance(kind, DemandKind):
        raise TypeError("kind must be a DemandKind")
    return TELEGRAM_DEMAND_CONTRACTS[kind]


def demand_freshness_seconds(kind: DemandKind) -> int:
    """Return a durable demand freshness target as whole seconds."""
    target = demand_contract(kind).freshness_target
    if target is None:
        raise ValueError(f"{kind.value} has no freshness target")
    seconds = target.total_seconds()
    if not math.isfinite(seconds) or seconds <= 0 or not seconds.is_integer():
        raise ValueError(f"{kind.value} freshness target must be a positive whole number of seconds")
    return int(seconds)


__all__ = [
    "DURABLE_DEMAND_ORDER",
    "TELEGRAM_DEMAND_CONTRACTS",
    "TELEGRAM_RPC_CONSUMERS",
    "AcquisitionRole",
    "AcquisitionSpec",
    "AcquisitionTrigger",
    "AdmissionSpec",
    "DemandBound",
    "DemandContract",
    "DemandKind",
    "DemandPolicyOwner",
    "DemandSpec",
    "ExecutionMode",
    "FanoutScope",
    "RpcEffect",
    "RpcServiceClass",
    "TelegramFactDomain",
    "TelegramRpcConsumerSpec",
    "TelegramRpcSource",
    "demand_contract",
    "demand_freshness_seconds",
    "rpc_effect",
    "telegram_rpc_consumer",
    "validate_demand_contracts",
]
