"""The one owner of "this dialog is unread": literal truth tables and SQL twins on the real schema."""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from mcp_telegram.sync_db import ensure_sync_schema
from mcp_telegram.unread_rule import (
    folder_unread,
    folder_unread_sql,
    has_unread_activity,
    has_unread_activity_sql,
)

# unread_count ∈ {NULL, 0, 3} × unread_mark ∈ {NULL, 0, 1} × unread_mentions_count ∈ {0, 2}
# × unread_reactions_count ∈ {0, 1}: every combination the dialogs row can hold.
_STORED_COMBINATIONS: list[tuple[int | None, int | None, int, int]] = [
    (count, mark, mentions, reactions)
    for count, mark, mentions, reactions in itertools.product((None, 0, 3), (None, 0, 1), (0, 2), (0, 1))
]


@pytest.mark.parametrize(
    ("unread_count", "unread_mark", "unread_mentions_count", "expected"),
    [
        (3, 0, 0, True),
        (0, 1, 0, True),
        (0, 0, 2, True),
        (0, 0, 0, False),
        (None, 0, 0, None),
        (0, None, 0, None),
        (None, None, 0, None),
        (None, None, 2, True),
        (None, 1, 0, True),
    ],
)
def test_folder_unread_is_three_valued(
    unread_count: int | None, unread_mark: int | None, unread_mentions_count: int, expected: bool | None
) -> None:
    assert folder_unread(unread_count, unread_mark, unread_mentions_count) is expected


@pytest.mark.parametrize(
    ("unread_count", "unread_mark", "unread_mentions_count", "unread_reactions_count", "expected"),
    [
        (0, 0, 0, 0, False),
        (0, 0, 0, 1, True),
        (None, None, 0, 1, True),
        (None, None, 0, 0, False),
        (None, None, 0, None, False),
    ],
)
def test_has_unread_activity_adds_reactions(
    unread_count: int | None,
    unread_mark: int | None,
    unread_mentions_count: int,
    unread_reactions_count: int | None,
    expected: bool,
) -> None:
    activity = has_unread_activity(unread_count, unread_mark, unread_mentions_count, unread_reactions_count)
    assert activity is expected


def test_sql_dialog_alias_must_be_an_identifier() -> None:
    with pytest.raises(ValueError, match="identifier"):
        folder_unread_sql("d.x")


def test_sql_twins_match_python_on_every_stored_combination(tmp_path: Path) -> None:
    path = tmp_path / "sync.db"
    ensure_sync_schema(path)
    assert len(_STORED_COMBINATIONS) == 36
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO dialogs(dialog_id,unread_count,unread_mark,unread_mentions_count,unread_reactions_count) "
            "VALUES(?,?,?,?,?)",
            [(dialog_id, *facts) for dialog_id, facts in enumerate(_STORED_COMBINATIONS)],
        )
        # The listings read the row aliased ``d`` and project rule 2 as a column.
        qualified = cast(
            list[tuple[int, int | None, int]],
            conn.execute(
                f"SELECT d.dialog_id, {folder_unread_sql('d')}, {has_unread_activity_sql('d')} FROM dialogs d"
            ).fetchall(),
        )
        assert [row[0] for row in qualified] == list(range(36))

        for dialog_id, rule_one_sql, rule_two_sql in qualified:
            count, mark, mentions, reactions = _STORED_COMBINATIONS[dialog_id]
            rule_one = folder_unread(count, mark, mentions)
            assert rule_one_sql == (None if rule_one is None else int(rule_one)), (count, mark, mentions)
            assert rule_two_sql == int(has_unread_activity(count, mark, mentions, reactions)), (
                count,
                mark,
                mentions,
                reactions,
            )
            # The two UPDATEs read the unqualified columns of one ``dialogs`` row.
            unqualified = cast(
                tuple[int | None],
                conn.execute(
                    f"SELECT ({folder_unread_sql('')}) FROM dialogs WHERE dialog_id=?", (dialog_id,)
                ).fetchone(),
            )
            assert unqualified == (rule_one_sql,)

        # Literal spot checks, independent of the Python functions.
        spot_checks: dict[tuple[int | None, int | None, int, int], tuple[int | None, int]] = {
            (0, 0, 0, 0): (0, 0),
            (0, 0, 0, 1): (0, 1),
            (3, 0, 0, 0): (1, 1),
            (None, 1, 0, 0): (1, 1),
            (None, None, 2, 0): (1, 1),
            (None, 0, 0, 0): (None, 0),
            (0, None, 0, 1): (None, 1),
            (None, None, 0, 0): (None, 0),
        }
        for facts, expected in spot_checks.items():
            assert qualified[_STORED_COMBINATIONS.index(facts)][1:] == expected, facts
