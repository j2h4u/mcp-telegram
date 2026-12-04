import json
from pathlib import Path

import pytest
from scripts.check_clones import contract, validate_acceptances
from scripts.clone_tools import CloneFinding

from scripts import check_clones


def _ledger(path: Path, records: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps({"schema_version": 1, "contract": contract(), "accepted": records}), encoding="utf-8")
    return path


def _finding(identity: str = "a" * 64) -> CloneFinding:
    return CloneFinding("pyscn", identity, ("one.py:1-8", "two.py:1-8"))


def _acceptance(reason: str = "Independent validation contracts") -> dict[str, object]:
    return {"detector": "pyscn", "identity": "a" * 64, "count": 1, "reason": reason}


def test_new_clone_is_rejected(tmp_path: Path) -> None:
    path = _ledger(tmp_path / "ledger.json", [])
    assert validate_acceptances(path, [_finding()]) == [(("pyscn", "a" * 64), 1, 0)]


def test_reviewed_pair_passes_and_third_copy_fails(tmp_path: Path) -> None:
    path = _ledger(tmp_path / "ledger.json", [_acceptance()])
    assert validate_acceptances(path, [_finding()]) == []
    assert validate_acceptances(path, [_finding(), _finding()]) == [(("pyscn", "a" * 64), 2, 1)]


def test_removed_or_changed_pair_revokes_acceptance(tmp_path: Path) -> None:
    path = _ledger(tmp_path / "ledger.json", [_acceptance()])
    assert validate_acceptances(path, []) == [(("pyscn", "a" * 64), 0, 1)]
    assert len(validate_acceptances(path, [_finding("b" * 64)])) == 2


def test_blank_reason_or_duplicate_acceptance_is_rejected(tmp_path: Path) -> None:
    path = _ledger(tmp_path / "ledger.json", [_acceptance(" ")])
    with pytest.raises(ValueError, match="reason"):
        validate_acceptances(path, [_finding()])
    _ledger(path, [_acceptance(), _acceptance()])
    with pytest.raises(ValueError, match="duplicate"):
        validate_acceptances(path, [_finding()])


def test_policy_change_requires_explicit_migration(tmp_path: Path) -> None:
    path = _ledger(tmp_path / "ledger.json", [])
    changed = contract()
    changed["roots"] = ["tests"]
    path.write_text(json.dumps({"schema_version": 1, "contract": changed, "accepted": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="policy changed"):
        validate_acceptances(path, [])


def test_advisory_reports_unreviewed_locations_and_stale_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _ledger(tmp_path / check_clones.LEDGER_NAME, [_acceptance()])
    monkeypatch.setattr(check_clones, "analyze", lambda *_: [_finding("b" * 64)])
    assert check_clones.check(tmp_path, tmp_path / "report", advisory=True) == 0
    output = capsys.readouterr().out
    assert "1 unreviewed and 1 stale" in output
    assert "one.py:1-8 ~ two.py:1-8" in output
    assert check_clones.check(tmp_path, tmp_path / "report") == 1


@pytest.mark.parametrize("failure", [RuntimeError("detector failed"), ValueError("malformed report"), OSError("disk")])
def test_advisory_fails_when_analysis_fails(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: object) -> list[CloneFinding]:
        raise failure

    monkeypatch.setattr(check_clones, "analyze", fail)
    assert check_clones.main(["--advisory"]) == 1
    assert str(failure) in capsys.readouterr().err


def test_advisory_rejects_malformed_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ledger(tmp_path / check_clones.LEDGER_NAME, [_acceptance(" ")])
    monkeypatch.setattr(check_clones, "analyze", lambda *_: [_finding()])
    with pytest.raises(ValueError, match="reason"):
        check_clones.check(tmp_path, tmp_path / "report", advisory=True)
