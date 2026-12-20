import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

from typer import Argument, BadParameter, Option, Typer

from .config import ConfigError, HttpServerConfig, load_config, resolve_http_server_config, resolve_logging_config
from .sqlite_values import row_first_int

if TYPE_CHECKING:
    from .daemon_client import DaemonConnection

app = Typer(no_args_is_help=True)


@app.command("repair-message")
def repair_message(dialog_id: int, message_id: int) -> None:
    """Queue rich composition recovery for one retained enrolled message."""
    import json
    import sys

    from .daemon_client import DaemonNotRunningError, daemon_connection

    async def request() -> dict:
        async with daemon_connection() as conn:
            return await conn.repair_message(dialog_id=dialog_id, message_id=message_id)

    try:
        result = asyncio.run(request())
    except (ConfigError, DaemonNotRunningError, OSError, TimeoutError) as exc:
        print(f"Repair unavailable: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False))
    if not result.get("ok"):
        raise SystemExit(1)


@app.command("verify-channel-deletions")
def verify_channel_deletions(
    dialog_id: Annotated[int, Option("--dialog-id", help="Canonical marked channel ID.")],
    control_id: Annotated[int, Option("--control-id", help="Known available message in the same channel.")],
    message_ids: Annotated[list[int], Option("--message-id", help="Message ID to verify; repeat up to 99 times.")],
) -> None:
    """Verify retained channel messages against one controlled Telegram response."""
    import json
    import sys

    from .daemon_client import DaemonNotRunningError, daemon_connection

    async def request() -> dict[str, object]:
        async with daemon_connection() as conn:
            return await conn.verify_channel_deletions(
                dialog_id=dialog_id, message_ids=message_ids, control_id=control_id
            )

    try:
        result = asyncio.run(request())
    except (ConfigError, DaemonNotRunningError, OSError, TimeoutError) as exc:
        print(f"Verification unavailable: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=False))
    if not result.get("ok"):
        raise SystemExit(1)


@app.command("export-chat")
def export_chat(
    dialog_id: Annotated[str, Argument(help="Public Telegram group URL, @username, or canonical negative group ID.")],
    output: Annotated[
        Path | None, Option("--output", help="JSON destination; interrupted exports resume automatically.")
    ] = None,
    output_dir: Annotated[
        Path | None, Option("--output-dir", help="Directory for safe filenames based on canonical group ID.")
    ] = None,
    update_from: Annotated[
        Path | None, Option("--update-from", help="Completed v1 base export; output is a new complete file.")
    ] = None,
    refresh_messages: Annotated[
        int, Option("--refresh-messages", min=0, help="Recent messages per peer to refresh during an update.")
    ] = 100,
) -> None:
    """Export current group history and available events without adding to the archive."""
    import sys

    from .chat_export_cli import ChatExportError, choose_output_directory, export_group
    from .daemon_client import AccountProtectionError, DaemonNotRunningError

    if (output is None) == (output_dir is None):
        raise BadParameter("Specify exactly one of --output or --output-dir.")
    selector: int | str = int(dialog_id) if dialog_id.lstrip("-").isdigit() else dialog_id
    if isinstance(selector, int) and selector >= 0:
        raise BadParameter("Use a canonical negative Telegram group ID.")
    try:
        if output_dir is not None:
            output = asyncio.run(
                choose_output_directory(
                    selector, output_dir, update_from=update_from, refresh_messages=refresh_messages
                )
            )
        assert output is not None
        result = asyncio.run(export_group(selector, output, update_from=update_from, refresh_messages=refresh_messages))
    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
        print("Export stopped; repeat the same command to resume saved progress.", file=sys.stderr)
        raise SystemExit(130) from exc
    except (ChatExportError, AccountProtectionError, DaemonNotRunningError, ConfigError, OSError, ValueError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(
        f"Exported {result['messages']} messages and {result['admin_events']} admin events to {output}",
        file=sys.stderr,
    )


def _resolve_http_host(host: str | None, *, base: HttpServerConfig | None = None) -> str:
    try:
        # Supplying the model default keeps host validation independent from a
        # malformed port override, matching the previous CLI behavior.
        defaults = HttpServerConfig() if base is None else base
        return resolve_http_server_config(host=host, port=defaults.port, base=defaults).host
    except ConfigError as exc:
        raise BadParameter(str(exc)) from exc


def _resolve_http_port(port: int | None, *, base: HttpServerConfig | None = None) -> int:
    try:
        return resolve_http_server_config(port=port, base=base).port
    except ConfigError as exc:
        raise BadParameter(str(exc)) from exc


@app.command()
def summary(
    since: Annotated[str, Option("--since", help="Telemetry window: 30m, 24h, or 2d.")] = "24h",
    profile_entity_id: Annotated[
        int | None, Option("--profile-entity-id", help="Inspect one current profile job by exact entity id.")
    ] = None,
) -> None:
    """Print one coherent operational report from durable telemetry."""
    if profile_entity_id is not None:
        if since != "24h":
            raise BadParameter("--since does not apply to current profile job inspection.")
        _print_profile_job(profile_entity_id)
        return
    from .operator_summary import build_operator_summary, parse_since

    try:
        since_seconds = parse_since(since)
        operator_config = load_config()
        state_dir = operator_config.state.dir
        report = build_operator_summary(
            state_dir / "sync.db",
            since_seconds=since_seconds,
            slow_request_seconds=operator_config.logging.daemon_api_slow_request_seconds,
        )
    except (ConfigError, OSError, sqlite3.Error, ValueError) as exc:
        raise BadParameter(str(exc)) from exc
    print(report.text)


def _print_profile_job(entity_id: int) -> None:
    import sys

    from .daemon_client import DaemonNotRunningError, daemon_connection

    async def read() -> dict[str, object]:
        async with daemon_connection() as conn:
            return cast(dict[str, object], await conn.get_profile_job_status(entity_id=entity_id))

    try:
        response = asyncio.run(read())
    except (ConfigError, DaemonNotRunningError, OSError, TimeoutError) as exc:
        print(f"Profile job unavailable: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    data = response.get("data")
    if not response.get("ok") or not isinstance(data, dict):
        print(f"Profile job unavailable: {response.get('message', 'unknown error')}", file=sys.stderr)
        raise SystemExit(1)
    durable = cast(dict[str, object], data["durable"])
    live = cast(dict[str, object], data["live"])
    print(f"Profile job for entity {entity_id}, observed {_profile_job_time(data['observed_at'])}.")
    if durable["availability"] == "not_enqueued":
        print("No saved refresh job was found for this entity.")
    else:
        print(
            f"Saved job: {durable['status']}; next section: {durable['next_section']}; reason: {_profile_job_value(durable['reason'])}."
        )
        print(
            f"Owner retry boundary: {_profile_job_time(durable['retry_at'])}; updated: {_profile_job_time(durable['updated_at'])}."
        )
    if live["availability"] == "unavailable":
        print(f"Coordinator state unavailable: {live['unavailable_reason']}.")
        return
    print(
        f"Coordinator (live, process-local): {live['coordinator_state']}; active for target: {live['active_for_target']}; "
        f"active revision matches saved job: {_profile_job_value(live['active_revision_matches'])}; excluded: {live['excluded']}."
    )
    print(
        f"Central hold: {live['hold_kind']}; reason: {_profile_job_value(live['reason'])}; retry after seconds: {_profile_job_value(live['retry_after_seconds'])}."
    )
    print(
        f"Selected for kind: {live['selected_for_kind']}; attempts: {_profile_job_value(live['attempts'])}; "
        f"invocation remaining seconds: {_profile_job_value(live['invocation_remaining_seconds'])}."
    )


def _profile_job_value(value: object) -> object:
    return "unknown" if value is None else value


def _profile_job_time(value: object) -> str:
    if type(value) is not int:
        return "unknown"
    try:
        return datetime.fromtimestamp(value, UTC).isoformat()
    except OverflowError, OSError, ValueError:
        return "unknown"


@app.command()
def logout() -> None:
    """Logout from Telegram API."""
    from .telegram import logout_from_telegram

    asyncio.run(logout_from_telegram())


@app.command()
def sync() -> None:
    """Run the sync daemon (owns TelegramClient exclusively)."""
    import logging
    import sys

    from .daemon import sync_main
    from .runtime_logging import install_telethon_log_filter

    log_level = resolve_logging_config().level
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        force=True,
    )
    install_telethon_log_filter()
    asyncio.run(sync_main())


@app.command("recover-dialog-directory")
def recover_dialog_directory() -> None:
    """Start a fresh directory attempt after an explicit semantic-invalid latch."""
    import sys

    from .daemon_client import daemon_connection

    async def _run() -> None:
        async with daemon_connection() as conn:
            response = await conn.recover_dialog_directory()
        data = response.get("data")
        if response.get("ok") and isinstance(data, dict):
            previous = data.get("previous")
            current = data.get("current")
            print(f"Directory recovery started: {previous} -> {current}")
            return
        message = response.get("message") or response.get("error") or "unknown error"
        print(f"Error: {message}")
        sys.exit(1)

    asyncio.run(_run())


@app.command("recover-account")
def recover_account(
    acknowledge_unknown_outcome: Annotated[
        bool, Option("--acknowledge-unknown-outcome", help="Acknowledge that recovery outcome may be unknown.")
    ] = False,
) -> None:
    """Authorize recovery for the currently latched account protection generation."""
    import sys

    from .daemon_client import daemon_connection

    if not acknowledge_unknown_outcome:
        print("Recovery requires --acknowledge-unknown-outcome.", file=sys.stderr)
        raise SystemExit(2)

    async def _run() -> None:
        async with daemon_connection() as conn:
            response = await _request_account_recovery(conn)
        _report_account_recovery(response)

    asyncio.run(_run())


async def _request_account_recovery(conn: "DaemonConnection") -> dict[str, object]:  # noqa: UP037
    import sys

    status = cast(dict[str, object], await conn.get_account_protection())
    data = status.get("data")
    protection = data.get("account_protection") if isinstance(data, dict) else None
    generation = protection.get("generation") if isinstance(protection, dict) else None
    if not status.get("ok") or not isinstance(generation, str) or not generation:
        code = status.get("error")
        message = status.get("message") or "No active account protection generation."
        detail = f"{code}: {message}" if code and message != code else str(code or message)
        print(f"Error: {detail}", file=sys.stderr)
        raise SystemExit(1)
    return cast(
        dict[str, object],
        await conn.recover_account(expected_generation=generation, acknowledge_unknown_outcome=True),
    )


def _report_account_recovery(response: dict[str, object]) -> None:
    import sys

    result = response.get("data")
    if (
        response.get("ok")
        and isinstance(result, dict)
        and result.get("recovery") == "authorized"
        and result.get("restart_scheduled") is True
    ):
        print("Account recovery authorized; daemon restart scheduled.")
        return
    code = response.get("error")
    message = response.get("message") or "Recovery authorization failed."
    detail = f"{code}: {message}" if code and message != code else str(code or message)
    print(f"Error: {detail}", file=sys.stderr)
    raise SystemExit(1)


@app.command()
def serve(
    host: Annotated[
        str | None,
        Option(
            "--host",
            help="HTTP bind host for the Streamable HTTP MCP endpoint.",
            envvar="MCP_TELEGRAM_HTTP_HOST",
        ),
    ] = None,
    port: Annotated[
        int | None,
        Option(
            "--port",
            help="HTTP bind port for the Streamable HTTP MCP endpoint.",
            envvar="MCP_TELEGRAM_HTTP_PORT",
        ),
    ] = None,
) -> None:
    """Run isolated sync and HTTP workers in one service."""
    from .service_processes import run_service

    operator_config = load_config()
    resolved_host = _resolve_http_host(host, base=operator_config.http)
    resolved_port = _resolve_http_port(port, base=operator_config.http)
    raise SystemExit(
        asyncio.run(run_service(host=resolved_host, port=resolved_port, state_dir=operator_config.state.dir))
    )


@app.command("http")
def http(
    host: Annotated[str | None, Option("--host", envvar="MCP_TELEGRAM_HTTP_HOST")] = None,
    port: Annotated[int | None, Option("--port", envvar="MCP_TELEGRAM_HTTP_PORT")] = None,
) -> None:
    """Run only the HTTP MCP endpoint against the existing sync daemon."""
    from .server import run_mcp_http_server

    operator_config = load_config()
    asyncio.run(
        run_mcp_http_server(
            host=_resolve_http_host(host, base=operator_config.http),
            port=_resolve_http_port(port, base=operator_config.http),
            state_dir=operator_config.state.dir,
        )
    )


# ---------------------------------------------------------------------------
# feedback sub-app — admin queue management for submit_feedback (Phase 48)
# ---------------------------------------------------------------------------

feedback_app = Typer(help="Inspect and manage agent feedback queue.")
app.add_typer(feedback_app, name="feedback")

_SMOKE_FEEDBACK_CONTEXT = "smoke-integration.json automated test"
_SMOKE_FEEDBACK_HARNESS = "devtools.mcp_client.cli"
_OPERATOR_FEEDBACK_SQL = "(context IS NULL OR context != ? OR harness IS NULL OR harness != ?)"
_SMOKE_FEEDBACK_SQL = "context = ? AND harness = ?"


def _feedback_list_select_rows(conn: sqlite3.Connection, limit: int, show_all: bool) -> list[tuple]:
    base_select = (
        "SELECT id, submitted_at, severity, status, status_changed_at, "
        "status_comment, message, context, model, harness FROM feedback"
    )
    order_limit = " ORDER BY submitted_at DESC, id DESC LIMIT ?"
    if show_all:
        return conn.execute(base_select + order_limit, (limit,)).fetchall()
    return conn.execute(
        base_select + " WHERE status IN ('open','in_progress')" + f" AND {_OPERATOR_FEEDBACK_SQL}" + order_limit,
        (_SMOKE_FEEDBACK_CONTEXT, _SMOKE_FEEDBACK_HARNESS, limit),
    ).fetchall()


def _feedback_list_empty_message(conn: sqlite3.Connection, show_all: bool) -> str:
    if show_all:
        return "No feedback recorded yet."
    return _feedback_list_default_empty_message(conn)


def _feedback_list_default_empty_message(conn: sqlite3.Connection) -> str:
    row = cast(tuple[object | None, ...] | None, conn.execute("SELECT COUNT(*) FROM feedback").fetchone())
    total = row_first_int(row)
    if total == 0:
        return "No feedback recorded yet."
    visible_open_row = cast(
        tuple[object | None, ...] | None,
        conn.execute(
            f"SELECT COUNT(*) FROM feedback WHERE status IN ('open','in_progress') AND {_OPERATOR_FEEDBACK_SQL}",
            (_SMOKE_FEEDBACK_CONTEXT, _SMOKE_FEEDBACK_HARNESS),
        ).fetchone(),
    )
    if row_first_int(visible_open_row) > 0:
        return "No feedback shown. Increase --limit to display open feedback."
    smoke_open_row = cast(
        tuple[object | None, ...] | None,
        conn.execute(
            f"SELECT COUNT(*) FROM feedback WHERE status IN ('open','in_progress') AND {_SMOKE_FEEDBACK_SQL}",
            (_SMOKE_FEEDBACK_CONTEXT, _SMOKE_FEEDBACK_HARNESS),
        ).fetchone(),
    )
    if row_first_int(smoke_open_row) > 0:
        return "No operator-actionable feedback. Use --all to show automated smoke entries and history."
    return "No open or in-progress feedback. Use --all to show history."


def _feedback_list_print_row(
    row: tuple[int, int, str | None, str, int | None, str | None, str, str | None, str | None, str | None],
) -> None:
    from datetime import UTC
    from datetime import datetime as _dt

    (
        rid,
        ts,
        sev,
        status,
        status_changed_at,
        status_comment,
        msg,
        ctx,
        mdl,
        harn,
    ) = row

    sev_tag = f"[{sev}]" if sev else "[?]"
    status_tag = f"[{status}]"
    ts_human = _dt.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M")
    metadata_parts = [f"id={rid}", sev_tag, status_tag, ts_human]
    if status_changed_at:
        changed_human = _dt.fromtimestamp(status_changed_at, tz=UTC).strftime("%Y-%m-%d %H:%M")
        metadata_parts.append(f"changed={changed_human}")
    if mdl:
        metadata_parts.append(f"model={mdl}")
    if harn:
        metadata_parts.append(f"harness={harn}")
    print(" ".join(metadata_parts))
    print(f"  message: {msg}")
    if ctx:
        print(f"  context: {ctx}")
    if status_comment:
        print(f"  status_comment: {status_comment}")
    print()  # blank line between rows


@feedback_app.command("list")
def feedback_list(
    limit: Annotated[int, Option(help="Max rows to display (default 50).")] = 50,
    show_all: Annotated[bool, Option("--all", help="Include done and dismissed items.")] = False,
) -> None:
    """List recent agent feedback (most-recent first).

    Default view shows only `open` and `in_progress` items -- what needs
    attention. Use --all to include `done` and `dismissed` history.
    """
    from .config import load_config
    from .feedback_db import get_feedback_db_path

    try:
        path = get_feedback_db_path(load_config().state.dir)
    except ConfigError as exc:
        raise BadParameter(
            "Local mcp-telegram config is unavailable. Run feedback list inside the production container."
        ) from exc
    if not path.exists():
        print("No feedback recorded yet.")
        return

    # Open with a short busy_timeout — daemon holds WAL but reads are non-blocking.
    # See Pitfall 3 in 48-RESEARCH.md.
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        rows = _feedback_list_select_rows(conn, limit, show_all)
        if not rows:
            print(_feedback_list_empty_message(conn, show_all))
            return
    finally:
        conn.close()

    for row in rows:
        _feedback_list_print_row(row)


@feedback_app.command("status")
def feedback_status(
    feedback_id: Annotated[int, Argument(help="Feedback row id (see `feedback list`).")],
    status: Annotated[
        str,
        Argument(help="New status: open | in_progress | done | dismissed"),
    ],
    reason: Annotated[
        str | None,
        Option("--reason", help="Optional rationale for this status change."),
    ] = None,
) -> None:
    """Set the status of a feedback row.

    Routes through the daemon Unix socket — feedback.db is daemon-write-only.
    Validates the status string locally before opening the socket so an
    invalid value never reaches the daemon.
    """
    import sys

    from .daemon_client import daemon_connection
    from .feedback_db import VALID_STATUSES

    if status not in VALID_STATUSES:
        valid_list = ", ".join(sorted(VALID_STATUSES))
        print(f"Invalid status '{status}'. Must be one of: {valid_list}")
        sys.exit(1)

    async def _run() -> None:
        async with daemon_connection() as conn:
            response = await conn.update_feedback_status(
                feedback_id=feedback_id,
                status=status,
                reason=reason,
            )
        if response.get("ok"):
            data = response.get("data", {}) or {}
            print(data.get("message", f"Feedback {feedback_id} -> {status}"))
        else:
            err_msg = response.get("message") or response.get("error") or "unknown error"
            print(f"Error: {err_msg}")
            sys.exit(1)

    asyncio.run(_run())
