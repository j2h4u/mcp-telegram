from __future__ import annotations

import ast

import pytest
from scripts.check_runtime_seams import _check_dto_boundaries


@pytest.mark.parametrize(
    ("decorator", "annotation", "expected"),
    [
        ("@dataclass(frozen=True)", "Request", []),
        ("@dataclass", "Request", ["Request must be declared with @dataclass(frozen=True)"]),
        ("@dataclass(frozen=True)", "dict[str, object]", ["Service.read must annotate request as Request"]),
    ],
)
def test_dto_boundary(decorator: str, annotation: str, expected: list[str]) -> None:
    tree = ast.parse(
        f"{decorator}\nclass Request: pass\nclass Service:\n    def read(self, request: {annotation}): pass\n"
    )
    assert _check_dto_boundaries(tree, (("Service", "read", "request", "Request"),)) == expected


def test_dto_union_requires_both_frozen_types_and_exact_annotation() -> None:
    tree = ast.parse(
        "@dataclass(frozen=True)\nclass Request: pass\n"
        "@dataclass\nclass Rejected: pass\n"
        "class Service:\n    def read(self, request: Request): pass\n"
    )
    assert _check_dto_boundaries(tree, (("Service", "read", "request", "Request | Rejected"),)) == [
        "Rejected must be declared with @dataclass(frozen=True)",
        "Service.read must annotate request as Request | Rejected",
    ]


def test_mutable_dto_is_rejected_at_actual_unread_boundary() -> None:
    tree = ast.parse(
        "@dataclass\nclass InboxRequest: pass\n"
        "class ReadingService:\n    async def list_unread_messages(self, req: InboxRequest): pass\n"
    )
    assert _check_dto_boundaries(tree, (("ReadingService", "list_unread_messages", "req", "InboxRequest"),)) == [
        "InboxRequest must be declared with @dataclass(frozen=True)"
    ]
