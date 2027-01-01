"""Tool package — aggregates domain modules and triggers registration."""

# Infrastructure (used by server.py + tests)
from ._base import (
    TOOL_REGISTRY,
    DaemonNotRunningError,
    ToolArgs,
    ToolResult,
    daemon_connection,
    mcp_tool,
    normalize_output_schema,
    omit_none_mapping_values,
    preserve_meaningful_nulls,
    tool_args,
    tool_description,
    tool_runner,
    verify_tool_registry,
)
from .account_trace import TraceAccountMessages, trace_account_messages
from .activity import GetMyRecentActivity, get_my_recent_activity
from .contact_notes import ManageContactNote, manage_contact_note
from .contacts import ListContacts, ManageContact, list_contacts, manage_contact
from .conversation_changes import ListConversationChanges, list_conversation_changes

# --- Domain modules (import triggers @mcp_tool registration) ---
from .discovery import ListDialogs, ListTopics, list_dialogs, list_topics
from .drafts import GetDraft, ManageDraft, get_draft, manage_draft
from .entity_info import GetEntityInfo, get_entity_info
from .feedback import SubmitFeedback, submit_feedback
from .folders import GetFolder, ManageFolder, get_folder, manage_folder
from .history_request import RequestMessageHistory, request_message_history
from .mentions import ListMentions, list_mentions
from .message_images import FetchMessageMedia, MessageImage, fetch_message_media
from .reading import ListMessages, SearchMessages, list_messages, search_messages
from .scheduled import ManageScheduledMessage, manage_scheduled_message
from .stats import GetDialogStats, GetUsageStats, get_dialog_stats, get_usage_stats
from .sync import (
    GetSyncStatus,
    MarkDialogForSync,
    get_sync_status,
    mark_dialog_for_sync,
)
from .unread import GetInbox, GetUnreadSummary, get_inbox, get_unread_summary

__all__ = [
    "TOOL_REGISTRY",
    "DaemonNotRunningError",
    "FetchMessageMedia",
    "GetDialogStats",
    "GetDraft",
    "GetEntityInfo",
    "GetFolder",
    "GetInbox",
    "GetMyRecentActivity",
    "GetSyncStatus",
    "GetUnreadSummary",
    "GetUsageStats",
    "ListContacts",
    "ListConversationChanges",
    "ListDialogs",
    "ListMentions",
    "ListMessages",
    "ListTopics",
    "ManageContact",
    "ManageContactNote",
    "ManageDraft",
    "ManageFolder",
    "ManageScheduledMessage",
    "MarkDialogForSync",
    "MessageImage",
    "RequestMessageHistory",
    "SearchMessages",
    "SubmitFeedback",
    "ToolArgs",
    "ToolResult",
    "TraceAccountMessages",
    "daemon_connection",
    "fetch_message_media",
    "get_dialog_stats",
    "get_draft",
    "get_entity_info",
    "get_folder",
    "get_inbox",
    "get_my_recent_activity",
    "get_sync_status",
    "get_unread_summary",
    "get_usage_stats",
    "list_contacts",
    "list_conversation_changes",
    "list_dialogs",
    "list_mentions",
    "list_messages",
    "list_topics",
    "manage_contact",
    "manage_contact_note",
    "manage_draft",
    "manage_folder",
    "manage_scheduled_message",
    "mark_dialog_for_sync",
    "mcp_tool",
    "normalize_output_schema",
    "omit_none_mapping_values",
    "preserve_meaningful_nulls",
    "request_message_history",
    "search_messages",
    "submit_feedback",
    "tool_args",
    "tool_description",
    "tool_runner",
    "trace_account_messages",
    "verify_tool_registry",
]
