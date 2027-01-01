#!/usr/bin/env python3
"""Ratchet direct external imports to their current explicit owners.

Tach owns the package import graph.  This small AST check complements it where
third-party and stdlib dependencies need a deliberately narrow ownership
boundary.  It is intentionally an ownership ratchet, not a claim that the
currently allowed modules are otherwise clean.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "src" / "mcp_telegram"

# These exact package-relative paths are the import owners at the time this
# gate was introduced.  No parent-directory or glob matching is intentional.
ALLOWED_IMPORTER_PATHS: Mapping[str, frozenset[str]] = {
    # Process spawning and raw socket access have no production owners.  Keep
    # them explicit so any future use requires an architecture decision.
    "socket": frozenset(),
    "subprocess": frozenset(),
    "sqlite3": frozenset(
        {
            "telegram_session_storage.py",  # Telethon session storage recovery probe.
            "chat_export_checkpoint.py",  # Durable export sidecar; separate from the daemon archive.
            "chat_export_identity.py",  # Temporary export identity index; never writes the daemon archive.
            "chat_export.py",  # Finite read-only operations through the daemon-owned RPC client.
            "__init__.py",
            "access_lifecycle/__init__.py",
            "activity_cold_backfill.py",
            "activity_hot_sweep.py",
            "activity_peer_resolve.py",
            "channel_full_siblings.py",
            "linked_chat_fact.py",
            "local_entity_username.py",  # Exact local entity username lookup.
            "activity_peer_sweep.py",
            "activity_sync.py",
            "account_trace_sqlite.py",
            "daemon.py",
            "daemon_account_trace.py",
            "daemon_activity_stats.py",
            "daemon_api.py",
            "daemon_entity_info.py",
            "profile_service_owner.py",  # Local profile relationship lookup.
            "daemon_message.py",
            "reading/service.py",
            "reading/sender_identity.py",  # Local sender identity resolution.
            "reading/sqlite_projection.py",
            "reading/scheduled_projection.py",
            "reading/draft_projection.py",
            "delta_sync.py",
            "dialog_identity.py",
            "drafts/sqlite_projection.py",
            "drafts/history.py",  # Account-scoped draft history and receipt persistence.
            "drafts/read_service.py",  # Local-only draft query projection.
            "drafts/commands.py",  # Writer callbacks for native draft command receipts.
            "drafts/ports.py",  # Transaction-local projection binding to the shared SQLite owner.
            "dialog_sync.py",
            "dialog_directory.py",
            "dialog_targeted_metadata.py",  # Guarded targeted dialog publication.
            "dialog_directory_coverage.py",
            "dialog_availability.py",  # Account-scoped availability reads.
            "entity_store.py",
            "event_handlers.py",
            "fact_hydration.py",
            "feedback_db.py",
            "sqlite_schema.py",
            "contact_write_availability.py",  # Shared native contact receipt availability.
            "contact_receipt_persistence.py",  # Shared contact receipt writes inside owner transactions.
            "contact_notes/commands.py",  # Account-fenced note command and receipt coordination.
            "contact_notes/domain.py",  # Writer-only authority for note physical attempts.
            "contact_notes/receipts.py",  # Durable note attempt and verification receipts.
            "contact_notes/state.py",  # Local account-scoped canonical note projection.
            "contacts/commands.py",  # Account-fenced native contact commands and receipts.
            "contacts/demand.py",  # Transaction-local contact acquisition state.
            "contacts/domain.py",  # Writer-only authority for contact attempts.
            "contacts/receipts.py",  # Durable contact attempt and verification receipts.
            "contacts/refresh.py",  # Bounded contact catalogue publication.
            "contacts/repository.py",  # Local account-scoped contact catalogue.
            "contacts/state.py",  # Canonical contact command-state projection.
            "folders/references.py",  # Canonical account-scoped folder references.
            "folders/reference_demand.py",  # Bounded metadata acquisition and writer callbacks.
            "folders/command_receipts.py",  # Durable folder attempt and verification receipts.
            "folders/commands.py",  # Folder command owner and writer-bound preclaim.
            "folders/sqlite_repository.py",
            "folders/refresh.py",  # Typed writer callback for repository CAS and own-transaction receipt.
            "folders/ports.py",  # Transaction-local projection binding to the shared SQLite owner.
            "folders/read_repository.py",
            "fts.py",
            "message_history/identity_intake.py",  # Account-fenced history identity transaction owner.
            "history_enrollment.py",
            "history_request.py",  # Explicit history acquisition and writer coordination.
            "history_receipts.py",  # Durable acquisition receipts.
            "message_expiry.py",  # Retention marks and the only message deleter.
            "message_protection.py",  # Protected-conversation query.
            "non_member_retention.py",  # Non-member retention policy and marked insert.
            "conversation_context.py",  # Conversation context backlog and settled anchors.
            "mention_index.py",  # Mention check queue and findings.
            "mention_query.py",  # Local mention pages.
            "recent_history.py",  # Bounded automatic history progress.
            "hydration_queue.py",
            "observation_order.py",  # SQLite observation fence.
            "retained_peer_identity.py",  # Account-scoped last observed peer identity persistence.
            "rich_hydration_policy.py",  # Shared hydration eligibility queries.
            "hydration_progress.py",  # Read-only queue snapshots and scan-completion evidence.
            "image_authorization.py",  # Connection-bound active-target revocation registry.
            "peer_access.py",  # Connection-bound peer access revocation registry.
            "message_images/fence.py",  # Writer-owned account/source preflight and durable allowance.
            "message_images/repository.py",  # Canonical source and image job projection.
            "message_images/service.py",  # Account-fenced local image status and explicit preparation.
            "message_images/worker.py",  # Serialized image acquisition and conditional association.
            "media_download.py",  # Read-only HMAC capability validation for temporary HTTP downloads.
            "messages/sqlite_bundle.py",
            "messages/sqlite_hydration.py",
            "messages/sqlite_hydration_jobs.py",
            "message_fact_refresh.py",
            "media_hydration.py",
            "own_only.py",
            "reactions/persistence.py",
            "reactions/detail.py",
            "read_state.py",
            "runtime_observations.py",
            "event_recovery.py",
            "resolver.py",
            "scheduled_commands.py",  # Native scheduled receipt/fact writer through SQLiteWriter and the sole RPC gate.
            "scheduled_messages.py",
            "scheduled_state.py",  # Transactional scheduled permission and access state.
            "sync_db.py",
            "sync_transactions.py",
            "conversation_changes.py",
            "sync_worker.py",
            "sqlite_checkpoint.py",
            "sqlite_writer.py",
            "update_delivery.py",  # Bounded pending envelope through the existing writer.
            "dialog_fact_observations.py",  # Per-field canonical replay ordering.
            "dialog_pin_observations.py",  # Pin collection replay ordering.  # Sole runtime sync.db connection owner.
            "transcription_hydration.py",
            "telegram_fact_queries.py",
            "telegram_update_store.py",  # Bounded notification persistence through the existing SQLite writer.
            "telegram.py",  # Stopped-service factory binds the shared SQLite safety store.
            "topics/catalog.py",  # Durable topic catalog receipts and page progress in sync.db.
            "topics/demand.py",  # Read projection bound to the shared writer for topic acquisition.
            "topics/sqlite_repository.py",
            "unread_state.py",
            "entity_profile/repository.py",
            "entity_profile/reader.py",  # SELECT-only account-fenced profile projection.
            "entity_profile/collection_repository.py",  # Canonical facts inside the daemon-owned write unit.
            "entity_profile/profile_history.py",  # Journal appends require the same canonical write unit.
            "entity_profile/profile_history_store.py",  # Accepted canonical merge-to-journal adapter.
        }
    ),
    "telethon": frozenset(
        {
            "telegram_session_storage.py",  # Telethon session storage recovery probe.
            "chat_export.py",  # Finite read-only operations through the daemon-owned RPC client.
            "activity_peer_resolve.py",
            "channel_full_siblings.py",
            "linked_chat_fact.py",
            "activity_peer_sweep.py",
            "activity_sync.py",
            "daemon.py",
            "daemon_account_trace.py",
            "daemon_api.py",
            "daemon_entity_info.py",
            "dialog_sync.py",
            "dialog_directory.py",
            "dialog_targeted_metadata.py",  # Guarded targeted dialog publication.
            "dialog_directory_tl.py",
            "drafts/telethon_adapter.py",
            "drafts/snapshot.py",  # Private native composition codec and request construction.
            "drafts/snapshot_codec.py",  # Private snapshot format decoding without network access.
            "drafts/commands.py",  # Explicit draft mutation owner, using the sole RPC gate.
            "event_handlers.py",
            "contact_notes/commands.py",  # Native note command through the sole gateway.
            "contact_notes/composition.py",  # Native note intent construction.
            "contact_notes/domain.py",  # Native note request verification.
            "contact_notes/intake.py",  # Native note body and supplied update classification.
            "contacts/commands.py",  # Native contact commands through the sole gateway.
            "contacts/composition.py",  # Native contact intent construction.
            "contacts/domain.py",  # Native contact request verification.
            "contacts/refresh.py",  # Bounded native contact catalogue acquisition.
            "folders/commands.py",  # Native folder reconstruction through the sole gateway.
            "folders/telegram_adapter.py",
            "folders/reference_demand.py",  # Native peer lookup through the shared gateway.
            "entity_profile/updates.py",  # Normalizes supplied Telegram updates; never acquires remotely.
            "messages/telegram_adapter.py",
            "message_deletion_evidence.py",  # Classifies supplied Telegram deletion evidence without acquisition.
            "media_hydration.py",  # Bounded rich-message acquisition through the shared RPC gateway.
            "reactions/telegram_adapter.py",
            "rich_authoring.py",  # Constructs native rich inputs without client or network access.
            "scheduled_commands.py",  # Native scheduled receipt/fact writer through SQLiteWriter and the sole RPC gate.
            "scheduled_messages.py",
            "message_history/telegram_adapter.py",
            "telegram.py",
            "telegram_access.py",
            "telegram_auth.py",  # Verified User type returned by the shared authentication owner.
            "telegram_transport.py",  # Owned physical transport and vendor framing adapter.
            "telegram_image_download.py",  # Bounded vendor iterator behind the guarded dispatch port.
            "message_images/worker.py",  # Classifies selected vendor RPC errors without transport access.
            "telegram_gateway.py",
            "telegram_rpc.py",
            "telegram_rich_diagnostics.py",  # Classifies decoded native message responses without I/O.
            "telegram_update_admission.py",  # Gate-owned vendor gap bookkeeping; no network dispatch.
            "telegram_delivery.py",  # Versioned local TL recovery serialization, no acquisition.
            "telegram_update_ring.py",  # Bounded in-memory retention of decoded TL notifications.
            "telegram_rpc_error.py",
            "telegram_read_receipts.py",
            "transcription_hydration.py",
            "telethon_dialog.py",
            "telethon_media.py",
            "telethon_message.py",
            "topics/telegram_adapter.py",
        }
    ),
}

EXACT_SYMBOL_OWNER_PATHS: Mapping[str, str] = {
    "telethon.tl.functions.messages.GetFullChatRequest": "telegram_gateway.py",
    "telethon.tl.functions.users.GetFullUserRequest": "telegram_gateway.py",
}


@dataclass(frozen=True)
class ExternalImport:
    """A direct import of one of the dependencies this gate owns."""

    dependency: str
    line: int


def find_external_imports(source: str) -> list[ExternalImport]:
    """Return direct policy-controlled imports, including nested imports."""
    imports: list[ExternalImport] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported_modules = (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules = (node.module,)
        else:
            continue

        for module_name in imported_modules:
            dependency = module_name.split(".", 1)[0]
            if dependency in ALLOWED_IMPORTER_PATHS:
                imports.append(ExternalImport(dependency=dependency, line=node.lineno))
    return sorted(imports, key=lambda item: (item.line, item.dependency))


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return None if parent is None else f"{parent}.{node.attr}"
    return None


def _resolve_module_alias(name: str, aliases: Mapping[str, str]) -> str:
    parts = name.split(".")
    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        module = aliases.get(prefix)
        if module is not None:
            suffix = ".".join(parts[end:])
            return f"{module}.{suffix}" if suffix else module
    return name


def _exact_symbol_uses(source: str) -> list[tuple[str, int]]:  # noqa: PLR0912
    """Find exact owned symbols through direct, aliased, and qualified access."""
    tree = ast.parse(source)
    module_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module_aliases[alias.asname or alias.name.split(".", 1)[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                module_aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    uses: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                full_name = f"{node.module}.{alias.name}"
                if full_name in EXACT_SYMBOL_OWNER_PATHS:
                    uses.append((full_name, node.lineno))
            continue
        if not isinstance(node, ast.Attribute):
            continue
        dotted = _dotted_name(node)
        if dotted is None:
            continue
        resolved = _resolve_module_alias(dotted, module_aliases)
        if dotted in EXACT_SYMBOL_OWNER_PATHS:
            uses.append((dotted, node.lineno))
        elif resolved in EXACT_SYMBOL_OWNER_PATHS:
            uses.append((resolved, node.lineno))
    return uses


def _package_relative_path(path: Path, source_root: Path) -> str:
    return path.resolve().relative_to(source_root.resolve()).as_posix()


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def violations_for(
    path: Path,
    source: str,
    *,
    allowed_importer_paths: Mapping[str, frozenset[str]] = ALLOWED_IMPORTER_PATHS,
    source_root: Path = SOURCE_ROOT,
) -> list[str]:
    """Return direct-import owner violations for one package source file."""
    package_path = _package_relative_path(path, source_root)
    violations = [
        f"{_display_path(path)}:{item.line}: unexpected {item.dependency} import owner"
        for item in find_external_imports(source)
        if package_path not in allowed_importer_paths[item.dependency]
    ]
    for symbol, line in _exact_symbol_uses(source):
        owner = EXACT_SYMBOL_OWNER_PATHS[symbol]
        if package_path != owner:
            violations.append(f"{_display_path(path)}:{line}: unexpected {symbol.rsplit('.', 1)[-1]} owner")
    return sorted(violations, key=lambda item: int(item.split(":", 2)[1]))


def boundary_violations(
    source_root: Path = SOURCE_ROOT,
    *,
    allowed_importer_paths: Mapping[str, frozenset[str]] = ALLOWED_IMPORTER_PATHS,
) -> list[str]:
    """Return unexpected owners and stale explicit owner allowlist entries."""
    import_owners = {dependency: set() for dependency in allowed_importer_paths}
    violations: list[str] = []
    for path in sorted(source_root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        package_path = _package_relative_path(path, source_root)
        for item in find_external_imports(source):
            import_owners[item.dependency].add(package_path)
        violations.extend(
            violations_for(
                path,
                source,
                allowed_importer_paths=allowed_importer_paths,
                source_root=source_root,
            )
        )

    for dependency in sorted(allowed_importer_paths):
        violations.extend(
            f"{package_path}: stale {dependency} import allowlist entry"
            for package_path in sorted(allowed_importer_paths[dependency] - import_owners[dependency])
        )
    for symbol, owner in EXACT_SYMBOL_OWNER_PATHS.items():
        if not (source_root / owner).exists() or not any(
            symbol_name == symbol
            for path in source_root.rglob("*.py")
            for symbol_name, _ in _exact_symbol_uses(path.read_text(encoding="utf-8"))
        ):
            violations.append(f"{owner}: stale {symbol} owner entry")
    return violations


def main() -> int:
    violations = boundary_violations()
    if violations:
        print("External import boundary violations:", *[f"- {item}" for item in violations], sep="\n", file=sys.stderr)
        return 1
    print("External import boundary check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
