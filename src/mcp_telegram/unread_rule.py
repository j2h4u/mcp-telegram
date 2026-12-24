"""The one owner of the rule "this dialog is unread" over persisted Telegram facts.

Both rules read only the Telegram observations on the ``dialogs`` row:
``unread_count``, ``unread_mark``, ``unread_mentions_count`` and
``unread_reactions_count``. They never read the local message mirror.

- Rule 1, "unread for folders" (:func:`folder_unread`), is three-valued. It is
  ``True`` when ``unread_count > 0`` or ``unread_mentions_count > 0`` or
  ``unread_mark = 1``; ``False`` when ``unread_count`` and ``unread_mark`` are both
  known; otherwise ``None`` ("not observed"). Reactions are left out on purpose:
  that is how Telegram folders decide (TDLib ``DialogFilter::need_dialog``).
- Rule 2, "has unread activity" (:func:`has_unread_activity`), is rule 1 ``True`` or
  ``unread_reactions_count > 0``. A fact Telegram never provided counts as no
  activity, so a dialog whose facts are all unobserved is not selected. This is the
  public contract of ``get_unread_summary`` and ``list_dialogs(unread_only=true)``.

Each rule has an SQL twin that evaluates the same columns of a ``dialogs`` row:
:func:`folder_unread_sql` yields ``1`` / ``0`` / ``NULL`` and
:func:`has_unread_activity_sql` yields ``1`` / ``0``. Pass ``"d"`` to read a row
aliased ``d`` in a listing, or ``""`` for the unqualified columns of a
``… FROM dialogs WHERE dialog_id=?`` subquery.

What a writer keeps in ``dialog_directory_facts.unread`` is the writer's policy, not
part of the rule: the directory publication keeps the prior value on ``NULL``, the
targeted publication overwrites it with ``NULL``, and realtime updates write ``1``
only when rule 1 is ``True``.
"""

from __future__ import annotations


def folder_unread(unread_count: int | None, unread_mark: int | None, unread_mentions_count: int | None) -> bool | None:
    """Return rule 1: ``True``, ``False``, or ``None`` when the facts were not observed."""
    if unread_count is not None and unread_count > 0:
        return True
    if unread_mentions_count is not None and unread_mentions_count > 0:
        return True
    if unread_mark == 1:
        return True
    if unread_count is not None and unread_mark is not None:
        return False
    return None


def has_unread_activity(
    unread_count: int | None,
    unread_mark: int | None,
    unread_mentions_count: int | None,
    unread_reactions_count: int | None,
) -> bool:
    """Return rule 2: rule 1 holds or reactions are reported; unobserved facts mean no activity."""
    return folder_unread(unread_count, unread_mark, unread_mentions_count) is True or (
        unread_reactions_count is not None and unread_reactions_count > 0
    )


def _column_prefix(dialog_alias: str) -> str:
    if dialog_alias and not dialog_alias.isidentifier():
        raise ValueError("dialog alias must be an identifier")
    return f"{dialog_alias}." if dialog_alias else ""


def folder_unread_sql(dialog_alias: str) -> str:
    """Return rule 1 as a SQL expression yielding 1, 0, or NULL over the ``dialogs`` row."""
    prefix = _column_prefix(dialog_alias)
    return (
        f"CASE WHEN {prefix}unread_count>0 OR {prefix}unread_mentions_count>0 OR {prefix}unread_mark=1 THEN 1 "
        f"WHEN {prefix}unread_count IS NOT NULL AND {prefix}unread_mark IS NOT NULL THEN 0 ELSE NULL END"
    )


def has_unread_activity_sql(dialog_alias: str) -> str:
    """Return rule 2 as a SQL expression yielding 1 or 0 over the ``dialogs`` row."""
    return (
        f"CASE WHEN ({folder_unread_sql(dialog_alias)})=1 "
        f"OR COALESCE({_column_prefix(dialog_alias)}unread_reactions_count, 0) > 0 THEN 1 ELSE 0 END"
    )


__all__ = ["folder_unread", "folder_unread_sql", "has_unread_activity", "has_unread_activity_sql"]
