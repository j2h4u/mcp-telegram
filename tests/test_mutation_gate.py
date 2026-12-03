import json
from pathlib import Path

import pytest
from scripts.check_mutation_gate import check_mutation_gate


def test_mutation_gate_requires_complete_killed_results(tmp_path: Path) -> None:
    path = tmp_path / "stats.json"
    stats: dict[str, int] = dict.fromkeys(
        (
            "total",
            "killed",
            "survived",
            "no_tests",
            "suspicious",
            "timeout",
            "check_was_interrupted_by_user",
            "segfault",
        ),
        0,
    )
    stats.update(total=2, killed=2)
    path.write_text(json.dumps(stats), encoding="utf-8")
    assert check_mutation_gate(path) == 0
    stats.update(killed=1, survived=1)
    path.write_text(json.dumps(stats), encoding="utf-8")
    assert check_mutation_gate(path) == 1
    stats.update(survived=0)
    path.write_text(json.dumps(stats), encoding="utf-8")
    with pytest.raises(SystemExit, match="does not match"):
        check_mutation_gate(path)
