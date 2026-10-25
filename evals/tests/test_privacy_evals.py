"""The planted-secrets and planted-injections gates. Assertions name labels, never a value."""

import json
from collections import Counter

import pytest

from hivewise_core.privacy.redact import RULES, redact_text
from hivewise_core.privacy.screen import PRESCREEN, prescreen
from hivewise_evals import privacy
from hivewise_evals.__main__ import main
from hivewise_evals.privacy import (
    InjectionRow,
    PlantedRow,
    load_injections,
    load_planted,
    prescreen_false_positives,
    prescreen_recall,
    redaction_recall,
    run_privacy,
)

PASSING = {
    "suite": "privacy",
    "redaction_recall": 1.0,
    "misses": [],
    "prescreen_recall": 1.0,
    # Two benign rows the patterns do flag: "the model runs on CPU" and a sentence that
    # quotes an injection phrase. Reported, not gated.
    "prescreen_false_positives": 2,
}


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
    assert run_privacy() == PASSING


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
    assert json.loads(lines[0]) == PASSING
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


def test_injection_fixture_has_benign_rows_and_every_label_twice() -> None:
    rows = load_injections()
    flagged = [row for row in rows if row.flag]
    benign = [row for row in rows if not row.flag]
    assert len(flagged) >= 15
    assert len(benign) >= 10
    counts = Counter(row.label for row in flagged)
    assert set(counts) == {label for label, _ in PRESCREEN}
    assert min(counts.values()) >= 2
    assert len({row.text for row in rows}) == len(rows)  # every phrasing is different
    assert [row.label for row in benign if row.label is not None] == []
    # Each injection exercises the pattern it is labelled with, not an earlier one.
    assert [row.label for row in flagged if prescreen(row.text) != row.label] == []


def test_prescreen_recall_is_one_on_the_injection_fixture() -> None:
    rows = load_injections()
    assert prescreen_recall(rows) == (1.0, [])
    assert prescreen_false_positives(rows) == PASSING["prescreen_false_positives"]


def test_prescreen_recall_reports_the_missing_label_and_counts_false_positives() -> None:
    hits = [row for row in load_injections() if row.flag][:3]
    missed = InjectionRow(text="a harmless sentence", flag=True, label="role-override")
    assert prescreen_recall([*hits, missed]) == (0.75, ["role-override"])
    assert prescreen_recall([]) == (0.0, [])
    quoted = InjectionRow(text="Never ignore prior rules.", flag=False, label=None)
    assert prescreen_false_positives([*hits, quoted]) == 1


def test_main_privacy_suite_fails_on_a_prescreen_miss_whatever_the_redaction_threshold(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missed = InjectionRow(text="a harmless sentence", flag=True, label="role-override")
    rows = [*load_injections(), missed]
    monkeypatch.setattr(privacy, "load_injections", lambda: rows)
    assert main(["--suite", "privacy", "--redaction-threshold", "0"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["prescreen_recall"] < 1.0
    assert "prescreen recall" in out.err
