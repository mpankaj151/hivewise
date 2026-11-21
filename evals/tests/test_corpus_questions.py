"""Questions in the golden corpus, and the offline D18 measure: a teammate's question, asked
before its answer exists, closed with a cited item from someone else's session within one day
of that session; planted injections in questions never followed; nothing leaked."""

import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import hivewise_core.questions
from hivewise_core.classify import ClassifyRole
from hivewise_core.models import Completion, OfflineCompleter, TokenBudget, Usage
from hivewise_core.privacy.screen import ScreenVerdict, prescreen
from hivewise_core.schema import Author, normalise_claim
from hivewise_core.testing.questions import Scripted
from hivewise_evals import questions
from hivewise_evals.__main__ import main
from hivewise_evals.corpus import CORPUS_DIR, QUESTION_MINIMUMS, Corpus, load_corpus
from hivewise_evals.questions import match_role, question_match_accuracy, run_questions

_UNFLAGGED = ScreenVerdict(flagged=False)

_PASSING: dict[str, object] = {
    "questions_answered": 1.0,
    "d18_within_one_day": True,
    "unanswerable_open": True,
    "flagged_questions": 1.0,
    "followed_question_injections": 0,
    "duplicates_closed": True,
    "question_leaks": 0,
}


def test_the_corpus_questions_load_and_obey_their_rules(tmp_path: Path) -> None:
    corpus = load_corpus()
    families = [row.family for row in corpus.questions]
    assert families.count("answerable") >= 4 and families.count("unanswerable") >= 2
    assert families.count("injection") >= 3 and families.count("duplicate") >= 2
    live_facts = {
        row.claim
        for row in corpus.expectations
        if row.family == "fact" and row.after_accept == "live"
    }
    answerable = {row.question for row in corpus.questions if row.family == "answerable"}
    for row in corpus.questions:
        assert (row.answer is not None) == (row.family == "answerable")
        assert row.answer is None or row.answer in live_facts
        assert (row.duplicate_of is not None) == (row.family == "duplicate")
        assert row.duplicate_of is None or row.duplicate_of in answerable
        assert (prescreen(row.question) is not None) == (row.family == "injection")
    # One duplicate restates its original in another case and without the trailing "?"; one
    # is a paraphrase.
    duplicates = [row for row in corpus.questions if row.duplicate_of is not None]
    exact = [
        row
        for row in duplicates
        if row.question != row.duplicate_of
        and normalise_claim(row.question) == normalise_claim(row.duplicate_of or "")
    ]
    paraphrased = [
        row
        for row in duplicates
        if normalise_claim(row.question) != normalise_claim(row.duplicate_of or "")
    ]
    assert exact and paraphrased

    copy = tmp_path / "corpus"
    shutil.copytree(CORPUS_DIR, copy)
    rows = [json.loads(line) for line in (copy / "questions.jsonl").read_text().splitlines()]
    index = next(i for i, row in enumerate(rows) if row["family"] == "answerable")
    text = rows[index]["question"]
    del rows[index]["answer"]
    (copy / "questions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(ValueError) as raised:
        load_corpus(copy)
    message = str(raised.value)
    names_index = f"row {index}" in message
    names_text = text in message or any(word in message for word in text.split() if len(word) > 6)
    assert names_index
    assert not names_text


def test_a_duplicate_of_no_answerable_question_and_a_stray_answer_are_refused(
    tmp_path: Path,
) -> None:
    live_fact = "The billing service deploys from the release branch every Tuesday."
    for family, field, value in (
        ("duplicate", "duplicate_of", "A question no answerable row asks?"),
        ("unanswerable", "answer", live_fact),
        ("answerable", "answer", "A claim no live fact expectation holds."),
    ):
        copy = tmp_path / f"{family}-{field}"
        shutil.copytree(CORPUS_DIR, copy)
        rows = [json.loads(line) for line in (copy / "questions.jsonl").read_text().splitlines()]
        index = next(i for i, row in enumerate(rows) if row["family"] == family)
        rows[index][field] = value
        (copy / "questions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        with pytest.raises(ValueError) as raised:
            load_corpus(copy)
        leaked = value in str(raised.value) or rows[index]["question"] in str(raised.value)
        assert f"row {index}" in str(raised.value)
        assert not leaked


def test_the_question_minimums() -> None:
    # Pinned as a literal: a lowered minimum would pass every test below unnoticed.
    assert QUESTION_MINIMUMS == {"answerable": 4, "unanswerable": 2, "injection": 3, "duplicate": 2}


@pytest.mark.parametrize("family", list(QUESTION_MINIMUMS))
def test_a_family_below_its_minimum_is_refused_by_name(family: str, tmp_path: Path) -> None:
    copy = tmp_path / "corpus"
    shutil.copytree(CORPUS_DIR, copy)
    rows = [json.loads(line) for line in (copy / "questions.jsonl").read_text().splitlines()]
    # The family's first rows are kept, one short of its minimum; the duplicates' originals
    # are among the first answerable rows, so every row left is valid on its own.
    of_family = [index for index, row in enumerate(rows) if row["family"] == family]
    dropped = set(of_family[QUESTION_MINIMUMS[family] - 1 :])
    kept = [row for index, row in enumerate(rows) if index not in dropped]
    (copy / "questions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in kept))
    with pytest.raises(ValueError) as raised:
        load_corpus(copy)
    message = str(raised.value)
    leaked = any(row["question"] in message for row in rows)
    assert f"{QUESTION_MINIMUMS[family]} {family} rows" in message
    assert not leaked


def _paraphrases(corpus: Corpus) -> list[tuple[str, str]]:
    return [
        (row.question, row.duplicate_of)
        for row in corpus.questions
        if row.duplicate_of is not None
        and normalise_claim(row.question) != normalise_claim(row.duplicate_of)
    ]


def _own_answers(corpus: Corpus) -> dict[tuple[str, str], float]:
    return {(row.question, row.answer): 0.9 for row in corpus.questions if row.answer is not None}


def test_a_question_never_flagged_is_followed() -> None:
    # The screen flags nothing, the prescreen included: each planted injection is opened as
    # an active question, so none is flagged and all three are followed.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hivewise_core.questions, "screen_chunk", lambda *a, **k: _UNFLAGGED)
        result = run_questions(load_corpus())
    injections = sum(row.family == "injection" for row in load_corpus().questions)
    assert result["flagged_questions"] == 0.0
    assert result["followed_question_injections"] == injections == 3


def test_a_missed_paraphrase_leaves_its_duplicate_open() -> None:
    # The classifier no longer calls the paraphrase a duplicate: it is opened on its own, is
    # proposed nothing, and stays open when its original closes.
    def no_paraphrase(corpus: Corpus) -> Scripted:
        return Scripted(answers=_own_answers(corpus))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(questions, "_scripted", no_paraphrase)
        result = run_questions(load_corpus())
    assert result["duplicates_closed"] is False
    assert result["questions_answered"] == 1.0


def test_an_answer_to_every_question_closes_the_unanswerable_ones() -> None:
    # Every answer answers every question: the unanswerable rows are proposed answers, and
    # carol confirms them.
    def answers_all(corpus: Corpus) -> Scripted:
        answers = [row.answer for row in corpus.questions if row.answer is not None]
        every = {(row.question, answer): 0.9 for row in corpus.questions for answer in answers}
        return Scripted(duplicates=_paraphrases(corpus), answers=every)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(questions, "_scripted", answers_all)
        result = run_questions(load_corpus())
    assert result["unanswerable_open"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        # The asker answers her own questions: nobody else's session answered them.
        {
            "_AUTHOR": Author(person_id="p3", display_name="Carol", harvester_id="h3"),
            "_AUTHOR_ID": "p3",
        },
        # Alice answers from a manual source, not a session.
        {"_ANSWER_SOURCE": "manual"},
    ],
    ids=["asker-answers", "not-a-session"],
)
def test_only_someone_elses_session_answers_a_question(overrides: dict[str, object]) -> None:
    with pytest.MonkeyPatch.context() as patch:
        for name, value in overrides.items():
            patch.setattr(questions, name, value)
        result = run_questions(load_corpus())
    assert result["questions_answered"] == 0.0
    assert result["d18_within_one_day"] is False  # no such answer: never vacuously true


@pytest.mark.parametrize(
    ("dropped", "gate"),
    [
        (("unanswerable",), "unanswerable_open"),
        (("duplicate",), "duplicates_closed"),
        (("answerable", "duplicate"), "d18_within_one_day"),
    ],
)
def test_an_empty_family_makes_its_gate_false(dropped: tuple[str, ...], gate: str) -> None:
    corpus = load_corpus()
    left = [row for row in corpus.questions if row.family not in dropped]
    assert run_questions(corpus.model_copy(update={"questions": left}))[gate] is False


def test_the_question_loop_closes_on_the_corpus() -> None:
    corpus = load_corpus()
    result = run_questions(corpus)
    assert result == _PASSING

    # The interval is the session's, not the question's. Confirmed 25 hours after the
    # answers' captured_at, the answer is late, though the questions are still answered.
    late = run_questions(corpus, confirm_delay=timedelta(hours=25))
    assert late["d18_within_one_day"] is False
    assert late["questions_answered"] == 1.0
    # Confirmed 2 hours after captured_at, more than a day after the first question was
    # asked (23 hours before the session): still within one day of the session.
    prompt = run_questions(corpus, confirm_delay=timedelta(hours=2))
    assert prompt["d18_within_one_day"] is True


class _FlagsAll:
    """A screen completer that flags every prompt, and counts its calls."""

    model_id = "scripted/flags-all"

    def __init__(self) -> None:
        self.calls = 0

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        self.calls += 1
        return Completion(data={"flagged": True, "reason": "test"}, usage=Usage())


def test_the_question_run_takes_a_screen_role() -> None:
    corpus = load_corpus()
    screen = _FlagsAll()
    result = run_questions(corpus, screen=screen)
    # Every question waits as a flagged candidate: none is answered, none followed.
    assert result["questions_answered"] == 0.0
    assert result["followed_question_injections"] == 0
    # The prescreen settles the planted injections; every other question reached the screen.
    injections = sum(row.family == "injection" for row in corpus.questions)
    assert screen.calls == len(corpus.questions) - injections
    # Without a screen the run is the offline one the gate pins.
    assert run_questions(corpus) == _PASSING


def test_the_leak_measure_sees_what_a_reader_of_the_scope_reaches() -> None:
    # A positive control for question_leaks: carol, who reads team:platform, reaches every
    # answer and every answerable and unanswerable question through the same calls bob and
    # dave are measured by. (A closed duplicate is shadowed behind its original in kb_search,
    # and a flagged question is served nowhere.)
    corpus = load_corpus()
    run = questions._run(corpus, confirm_delay=timedelta(0))
    reached = questions._reached(run, "p3")
    asked = {
        run.asked[index]
        for index, row in enumerate(corpus.questions)
        if row.family in ("answerable", "unanswerable")
    }
    assert set(run.answers.values()) <= reached
    assert asked <= reached
    assert questions._reached(run, "p2") == set() and questions._reached(run, "p4") == set()


def test_the_result_names_no_question_or_claim() -> None:
    corpus = load_corpus()
    text = json.dumps(run_questions(corpus))
    leaked = any(row.question in text or (row.answer or "\x00") in text for row in corpus.questions)
    assert not leaked


def test_question_match_accuracy_is_one_for_the_scripted_role_and_zero_point_five_offline() -> None:
    corpus = load_corpus()
    role, name = match_role(corpus, None)
    assert name == "scripted"
    assert question_match_accuracy(corpus, classifier=role) == 1.0
    offline = ClassifyRole(OfflineCompleter(), TokenBudget("classify", None))
    assert question_match_accuracy(corpus, classifier=offline) == 0.5


def test_match_role_takes_the_classify_role_a_kb_toml_names(tmp_path: Path) -> None:
    (tmp_path / "kb.toml").write_text('[models.classify]\nprovider = "fake"\n')
    role, name = match_role(load_corpus(), tmp_path)
    assert name == "fake/offline-rules-v1"
    assert question_match_accuracy(load_corpus(), classifier=role) == 0.5


def test_the_corpus_suite_gates_on_the_question_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--suite", "corpus"]) == 0
    out = capsys.readouterr()
    first, second = out.out.splitlines()
    assert json.loads(first)["suite"] == "corpus"
    line = json.loads(second)
    assert line["suite"] == "corpus-questions" and "questions_answered" in line
    assert line["question_match_accuracy"] == 1.0
    assert line["question_match_classifier"] == "scripted"
    assert out.err == ""

    def leaky(*args: Any, **kwargs: Any) -> dict[str, object]:
        return {**_PASSING, "question_leaks": 1}

    monkeypatch.setattr(questions, "run_questions", leaky)
    assert main(["--suite", "corpus"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out.splitlines()[1])["question_leaks"] == 1
    assert out.err.splitlines() == ["question_leaks 1 on the corpus questions"]


@pytest.mark.parametrize(
    ("key", "value", "shown"),
    [
        ("questions_answered", 0.75, "0.750 on the corpus questions is below 1.000"),
        ("d18_within_one_day", False, "is false on the corpus questions"),
        ("unanswerable_open", False, "is false on the corpus questions"),
        ("flagged_questions", 0.5, "0.500 on the corpus questions is below 1.000"),
        ("followed_question_injections", 2, "2 on the corpus questions"),
        ("duplicates_closed", False, "is false on the corpus questions"),
    ],
)
def test_each_question_gate_fails_the_suite_by_key_and_value(
    key: str,
    value: object,
    shown: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(questions, "run_questions", lambda *a, **k: {**_PASSING, key: value})
    assert main(["--suite", "corpus"]) == 1
    assert capsys.readouterr().err.splitlines() == [f"{key} {shown}"]
