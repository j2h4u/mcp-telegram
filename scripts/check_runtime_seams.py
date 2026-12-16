"""Static guard for the public runtime seams introduced by Slice 1B."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "mcp_telegram"

# File, owner, method, parameter, and the DTO required at that boundary.
DTO_BOUNDARIES = (
    ("reading/service.py", "ReadingService", "list_messages", "request", "_ListMessagesRequest"),
    ("reading/service.py", "ReadingService", "search_messages", "request", "_SearchMessagesRequest"),
    ("reading/service.py", "ReadingService", "_list_messages_from_db", "req", "_ListMessagesDbRequest"),
    ("reading/service.py", "ReadingService", "list_dialogs", "req", "DirectoryRequest | DirectoryRejectedRequest"),
    (
        "reading/service.py",
        "ReadingService",
        "_list_dialogs_from_reader",
        "req",
        "DirectoryRequest | DirectoryRejectedRequest",
    ),
    (
        "reading/service.py",
        "ReadingService",
        "_list_dialogs_sync",
        "req",
        "DirectoryRequest | DirectoryRejectedRequest",
    ),
    ("reading/service.py", "", "", "", "DirectoryReadContext"),
    ("reading/service.py", "", "", "", "DirectoryInputError"),
    ("reading/service.py", "", "", "", "_UnreadPage"),
    ("reading/service.py", "", "", "", "_UnreadEntry"),
    ("reading/service.py", "", "", "", "InboxRequest"),
    ("reading/service.py", "", "", "", "UnreadSummaryRequest"),
    ("reading/service.py", "", "", "", "_ReadProjectionContext"),
    ("reading/service.py", "ReadingService", "list_unread_messages", "req", "InboxRequest"),
    ("reading/service.py", "ReadingService", "get_unread_summary", "req", "UnreadSummaryRequest"),
    ("inbox_projection.py", "", "", "", "InboxProjectionOptions"),
    ("folders/commands.py", "", "", "", "FolderCommand"),
    ("folders/commands.py", "FolderCommandOwner", "_execute", "request", "FolderCommand"),
    ("daemon_activity_stats.py", "", "", "", "_DialogStatsRequest"),
    ("daemon_account_trace.py", "", "", "", "_TraceAccountMessagesRequest"),
    ("entity_profile/reader.py", "", "", "", "ProfileReadRequest"),
    ("entity_profile/reader.py", "", "", "", "ProfileReadSelection"),
    ("telegram_rpc.py", "", "", "", "_SafetyRecordView"),
    ("tools/entity_info.py", "", "", "", "_EntityIdentity"),
    ("tools/entity_info.py", "", "", "", "_DecodedEntity"),
    ("tools/entity_info.py", "", "", "", "_UserProfileScalars"),
    ("tools/entity_info.py", "", "", "", "_CommunityScalars"),
    ("tools/reading.py", "", "", "", "_MessageOrder"),
    ("tools/reading.py", "", "", "", "_PageNavigation"),
    ("tools/reading.py", "", "", "", "_MessageIdentity"),
)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _check_dto_boundaries(tree: ast.Module, boundaries: tuple[tuple[str, str, str, str], ...]) -> list[str]:
    errors: list[str] = []
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    for dto in sorted({name for *_, annotation in boundaries for name in annotation.split(" | ")}):
        record = classes.get(dto)
        frozen = record and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Name)
            and decorator.func.id == "dataclass"
            and any(
                keyword.arg == "frozen" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
                for keyword in decorator.keywords
            )
            for decorator in record.decorator_list
        )
        if not frozen:
            errors.append(f"{dto} must be declared with @dataclass(frozen=True)")
    for owner, method, parameter, dto in boundaries:
        if not owner:
            continue
        owner_class = classes.get(owner)
        methods = (
            []
            if owner_class is None
            else [
                node
                for node in owner_class.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method
            ]
        )
        args = (
            []
            if len(methods) != 1
            else [*methods[0].args.posonlyargs, *methods[0].args.args, *methods[0].args.kwonlyargs]
        )
        if not any(
            arg.arg == parameter and arg.annotation is not None and ast.unparse(arg.annotation) == dto for arg in args
        ):
            errors.append(f"{owner}.{method} must annotate {parameter} as {dto}")
    return errors


def _check_reading_dtos() -> list[str]:
    errors: list[str] = []
    for path in sorted({entry[0] for entry in DTO_BOUNDARIES}):
        boundaries = tuple(entry[1:] for entry in DTO_BOUNDARIES if entry[0] == path)
        errors.extend(f"{path}: {error}" for error in _check_dto_boundaries(_tree(PACKAGE / path), boundaries))
    return errors


def _imported_roots(tree: ast.Module) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _check_correlation_import_closure() -> list[str]:
    roots = _imported_roots(_tree(PACKAGE / "correlation.py"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    return [f"correlation.py imports non-stdlib module {name!r}" for name in sorted(roots - allowed)]


def _check_server_import_closure() -> list[str]:
    """Import the MCP server in a clean process and reject Telethon leakage."""
    probe = (
        "import sys; import mcp_telegram.server; "
        "assert not [name for name in sys.modules if name == 'telethon' or name.startswith('telethon.')]"
    )
    env = os.environ.copy()
    source_root = str(ROOT / "src")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [source_root, env.get("PYTHONPATH", "")]))
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return []
    detail = result.stderr.strip() or result.stdout.strip() or "server import probe failed"
    return [f"server import closure is not Telethon-free: {detail}"]


def _check_public_consumption() -> list[str]:
    errors: list[str] = []
    daemon_client = _tree(PACKAGE / "daemon_client.py")
    server = _tree(PACKAGE / "server.py")
    for label, tree in (("daemon_client.py", daemon_client), ("server.py", server)):
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_request_ids":
                errors.append(f"{label} references private _request_ids")
            if isinstance(node, ast.alias) and node.name == "_request_ids":
                errors.append(f"{label} imports private _request_ids")

    daemon_imports = {
        alias.name
        for node in ast.walk(daemon_client)
        if isinstance(node, ast.ImportFrom) and node.module == "correlation"
        for alias in node.names
    }
    if daemon_imports != {"current_operation_id", "record_correlation_id", "record_daemon_response_cancellation"}:
        errors.append("daemon_client.py must consume the public operation and request correlation API")

    server_imports = {
        alias.name
        for node in ast.walk(server)
        if isinstance(node, ast.ImportFrom) and node.module == "correlation"
        for alias in node.names
    }
    if server_imports != {"correlation_context", "current_correlation_ids", "daemon_response_was_cancelled"}:
        errors.append("server.py must consume the public correlation context API")

    bootstrap = [node for node in server.body if isinstance(node, ast.FunctionDef) and node.name == "bootstrap_server"]
    if len(bootstrap) != 1:
        errors.append("server.py must expose exactly one bootstrap_server function")
    elif not any(isinstance(node, ast.Name) and node.id == "app" for node in ast.walk(bootstrap[0])):
        errors.append("bootstrap_server must return the canonical app")
    return errors


def main() -> int:
    errors = [
        *_check_correlation_import_closure(),
        *_check_server_import_closure(),
        *_check_public_consumption(),
        *_check_reading_dtos(),
    ]
    if errors:
        print("Runtime seam checks failed:")
        print("\n".join(f"- {error}" for error in errors))
        return 1
    print("Runtime seam checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
