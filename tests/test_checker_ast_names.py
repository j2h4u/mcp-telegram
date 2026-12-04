"""Boundary checkers preserve names when expressions contain dynamic attributes."""

import ast
from collections.abc import Callable

import pytest

from scripts import check_access_lifecycle_boundaries, check_telegram_rpc_boundaries, check_transaction_boundaries


@pytest.mark.parametrize(
    "flatten",
    [
        check_access_lifecycle_boundaries._name,
        check_telegram_rpc_boundaries._qualified_name,
        check_transaction_boundaries._qualified,
    ],
)
@pytest.mark.parametrize(
    ("expression", "expected"),
    [("a.b.c", "a.b.c"), ("factory().b.c", "b.c"), ("factory()", None)],
)
def test_checker_names(flatten: Callable[[ast.AST], str | None], expression: str, expected: str | None) -> None:
    assert flatten(ast.parse(expression, mode="eval").body) == expected
