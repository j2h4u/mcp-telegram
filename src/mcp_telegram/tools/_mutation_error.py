"""MCP error responses for dialog-scoped operations."""

from collections.abc import Mapping
from typing import cast

from ._base import ToolResult, _check_daemon_response, error_result
from .dialog_resolution import project_dialog_resolution_error


def mutation_error_response(response: Mapping[str, object], fields: tuple[str, ...]) -> ToolResult | None:
    """Preserve operation evidence in errors after dialog resolution."""
    if response.get("ok") is True:
        return None
    projection = project_dialog_resolution_error(response, fallback_action="Retry with an exact_dialog_id.")
    if projection is not None:
        return ToolResult(
            content=error_result(projection.text).content,
            is_error=True,
            structured_content=projection.structured_content,
        )
    supplied = response.get("details")
    details = dict(cast(Mapping[str, object], supplied)) if isinstance(supplied, Mapping) else {}
    details.update({field: response[field] for field in fields if field in response})
    return _check_daemon_response({**response, "details": details})
