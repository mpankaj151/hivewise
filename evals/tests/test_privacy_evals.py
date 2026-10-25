"""The planted-secrets gate. Assertions name labels, never a planted value."""

import json

import pytest

from hivewise_core.privacy.redact import RULES, redact_text
from hivewise_evals.__main__ import main
from hivewise_evals.privacy import PlantedRow, load_planted, redaction_recall, run_privacy


def test_planted_fixture_covers_every_rule_label() -> None:
    rows = load_planted()
    assert len(rows) >= 40
    assert {row.label for row in rows} == {rule.label for rule in RULES}
    assert [row.label for row in rows if not row.secrets] == []
    unplanted = [row.label for row in rows if not all(s in row.text for s in row.secrets)]
    assert unplanted == []
    # Each row exercises the rule it is labelled with, not a later generic one.
    mislabelled = [row.label for row in rows if row.label not in redact_text(row.text).counts]
    assert mislabelled == []


def test_redaction_recall_is_one_on_the_planted_fixture() -> None:
    assert redaction_recall(load_planted()) == (1.0, [])
    assert run_privacy() == {"suite": "privacy", "redaction_recall": 1.0, "misses": []}


def test_redaction_recall_reports_the_missing_label() -> None:
    harmless = PlantedRow(text="a harmless sentence", secrets=["harmless"], label="email")
    recall, misses = redaction_recall([*load_planted()[:3], harmless])
    assert recall == 0.75
    assert misses == ["email"]
    assert redaction_recall([]) == (0.0, [])


def test_main_privacy_suite_exits_nonzero_below_threshold(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--suite", "privacy", "--redaction-threshold", "1.01"]) == 1
    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"suite": "privacy", "redaction_recall": 1.0, "misses": []}
    assert "below threshold" in out.err
    assert main(["--suite", "privacy"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_main_all_runs_both_suites_and_fails_if_either_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--adapter", "memory"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("adapter", line.get("suite")) for line in lines] == ["memory", "privacy"]
    assert main(["--adapter", "memory", "--redaction-threshold", "1.01"]) == 1
    assert len(capsys.readouterr().out.splitlines()) == 2
    assert main(["--suite", "recall", "--adapter", "memory", "--threshold", "1.5"]) == 1
    assert '"adapter": "memory"' in capsys.readouterr().out
