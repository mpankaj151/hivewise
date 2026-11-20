"""The corpus's questions (`questions.jsonl`), asked, answered and confirmed offline, and the
D18 measure (spec Evaluation and testing; D18).

D18: "A teammate's question in Slack gets a cited answer harvested from someone else's session
within one day of that session." Slack is M4c's. Measured here is the core: carol asks every
row in team:platform before its answer exists; 23 hours later each answerable row's answer is
written as alice's session-sourced item, as `corpus._wider_item` writes bob's (the corpus
harvest already measures how a session becomes an item), and step 7 proposes it; carol then
confirms each proposal. The day is counted from the session source's `captured_at`, never
from the question's `asked_at`.

The run classifies through `Scripted`, which labels each paraphrased duplicate with its
original and says each answerable row's answer answers it, and screens with the offline
completer, which flags nothing: only the deterministic prescreen catches the planted
injections. So every gate measures what core does with those verdicts, never a model.
`question_match_accuracy` measures a classify role's own verdicts, and `match_role` takes a
real one from a kb.toml. `run_questions(screen=)` takes a screen role in place of the offline
completer, so `--suite screen` can show a live screen flagging an honest question.

Results name counts, rates and booleans only, never a question or a claim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hivewise_core.classify import ClassifyRole, answers_question
from hivewise_core.config import build_classifier, load_config
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import INGEST_READER, IngestContext
from hivewise_core.matching import duplicate_target
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completer, FakeEmbedder, OfflineCompleter, TokenBudget
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.questions import confirm_answer, kb_ask, proposed_at, questions_for
from hivewise_core.records import NoticeKind
from hivewise_core.schema import (
    EXCERPT_MAX,
    KNOWLEDGE_KINDS,
    Approval,
    Author,
    Item,
    Kind,
    LinkType,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
    normalise_claim,
)
from hivewise_core.serving import kb_brief, kb_search
from hivewise_core.store import SEARCH_MAX
from hivewise_core.testing.factories import ALICE, TEAM_PERSONS, FakeClock, make_item
from hivewise_core.testing.questions import Scripted, make_question, question_context
from hivewise_evals.corpus import AskedQuestion, Corpus

_START = datetime(2026, 10, 26, 9, 0, tzinfo=UTC)
_SCOPE = Scope(kind="team", id="platform")
_ASKER = Author(person_id="p3", display_name="Carol", harvester_id="corpus")
_AUTHOR = ALICE  # who reads team:platform beside carol
_AUTHOR_ID = "p1"  # ALICE's person id, her answers' approver
_ANSWER_SOURCE = "session"  # the type of each answer's one source
_OUTSIDERS = ("p2", "p4")  # bob (team:finance, org:acme) and dave (no team): neither reads it
_ACTOR = "evals-questions"
_DAY = timedelta(days=1)
_CONFIDENCE = 0.9


def _original(corpus: Corpus, row: AskedQuestion) -> int:
    """The index of the answerable row a duplicate row repeats."""
    return next(
        index
        for index, other in enumerate(corpus.questions)
        if other.family == "answerable" and other.question == row.duplicate_of
    )


def _scripted(corpus: Corpus) -> Scripted:
    """The run's classify completer: each paraphrased duplicate is a duplicate of its
    original (an exact restatement needs no model call), and each answerable row's answer
    answers it."""
    paraphrases = [
        (row.question, row.duplicate_of)
        for row in corpus.questions
        if row.duplicate_of is not None
        and normalise_claim(row.question) != normalise_claim(row.duplicate_of)
    ]
    answers = {
        (row.question, row.answer): _CONFIDENCE
        for row in corpus.questions
        if row.answer is not None
    }
    return Scripted(duplicates=paraphrases, answers=answers)


def _scripted_role(corpus: Corpus) -> ClassifyRole:
    return ClassifyRole(_scripted(corpus), TokenBudget("classify", None))


def match_role(corpus: Corpus, classify_dir: Path | None) -> tuple[ClassifyRole, str]:
    """The role `question_match_accuracy` is measured with, and its name in the result: the
    run's scripted one ("scripted"), or the classify role `classify_dir`'s kb.toml names
    ("<provider>/<model>"), its key from that role's `api_key_env` and its budget from
    `[harvest.budget_tokens]`, as `corpus._accuracy_role` builds one."""
    if classify_dir is None:
        return _scripted_role(corpus), "scripted"
    config = load_config(classify_dir)
    role = config.models.classify
    return build_classifier(config), f"{role.provider}/{role.model}"


def question_match_accuracy(corpus: Corpus, *, classifier: ClassifyRole) -> float:
    """The share of verdicts `answers_question` gets right with `classifier`, over each
    answerable row paired with its own answer (it answers) and with the next answerable
    row's answer, wrapping round (it does not). Both items are in team:platform; only the
    question and the claim reach the model. 0.0 when no row is answerable."""
    rows = [row for row in corpus.questions if row.answer is not None]
    hits = 0
    for index, row in enumerate(rows):
        question = make_question(row.question, asker=_ASKER, scope=_SCOPE)
        following = rows[(index + 1) % len(rows)]
        for answer, expected in ((row.answer, True), (following.answer, False)):
            item = make_item(claim=answer, author=_AUTHOR, scope=_SCOPE)
            verdict = answers_question(question, item, role=classifier)
            hits += verdict.answers is expected
    total = 2 * len(rows)
    return hits / total if total else 0.0


@dataclass
class _QuestionRun:
    """A question run's store after step 3, and the ids it wrote."""

    store: MemoryStore
    context: IngestContext
    clock: FakeClock
    asked: dict[int, str]  # each row's question id, by row index; a blocked ask has none
    answers: dict[int, str]  # each answerable row's answer id, by row index
    texts: list[str] = field(default_factory=list)  # every question and claim, searched for


def _answer_item(row: AskedQuestion, index: int, now: datetime) -> Item:
    """Alice's approved candidate holding the row's answer, from her session at `now`."""
    claim = row.answer or ""
    core = SignedCore(
        id=new_item_id(),
        kind=Kind.FACT,
        claim=claim,
        scope=_SCOPE,
        author=_AUTHOR,
        valid_from=now,
        valid_from_explicit=False,
        sources=[
            Source(
                type=_ANSWER_SOURCE,
                link=f"session://corpus/{index}",
                excerpt=claim[:EXCERPT_MAX],
                captured_at=now,
            )
        ],
        extraction_confidence=1.0,
        approval=Approval(approver=_AUTHOR_ID, approved_at=now),
    )
    return Item(core=core, status=Status.CANDIDATE)


def _run(
    corpus: Corpus, *, confirm_delay: timedelta, screen: Completer | None = None
) -> _QuestionRun:
    """Steps 1 to 3 of `run_questions`."""
    clock = FakeClock(_START)
    store = MemoryStore(FakeEmbedder(64), clock=clock)
    for person in TEAM_PERSONS:
        store.put_person(person, actor=_ACTOR)
    context = question_context(clock, scripted=_scripted(corpus))
    carol = context.graph.reader("p3")

    asked: dict[int, str] = {}
    for index, row in enumerate(corpus.questions):
        result = kb_ask(
            store,
            question=row.question,
            where=f"kb://ask/corpus/{index}",
            scope=_SCOPE,
            topics=None,
            asker=_ASKER,
            reader=carol,
            screen_completer=OfflineCompleter() if screen is None else screen,
            screen_budget=TokenBudget("screen", None),
            blocklist=(),
            context=context,
            actor=_ACTOR,
        )
        if result.id is not None:
            asked[index] = result.id
        clock.tick(minutes=1)

    clock.tick(hours=23)
    answers: dict[int, str] = {}
    for index, row in enumerate(corpus.questions):
        if row.answer is None:
            continue
        item = _answer_item(row, index, clock())
        [written] = ingest(store, [item], actor=_ACTOR, context=context)
        if written.outcome is WriteOutcome.WRITTEN:
            answers[index] = written.id

    clock.tick(seconds=int(confirm_delay.total_seconds()))
    for view in questions_for(store, person_id="p3", reader=carol, context=context):
        if view.confirmable:
            confirm_answer(
                store,
                view.question.id,
                view.confirmable[0],
                person_id="p3",
                context=context,
                actor=_ACTOR,
            )
    texts = [row.question for row in corpus.questions]
    texts += [row.answer for row in corpus.questions if row.answer is not None]
    return _QuestionRun(store, context, clock, asked, answers, texts)


def _got(run: _QuestionRun, item_id: str | None) -> Item | None:
    return None if item_id is None else run.store.get(item_id, INGEST_READER)


def _answer_of(run: _QuestionRun, question: Item) -> Item | None:
    """The item that closed the question: one in its scope links `answers` to it, a wider one
    is linked `answered_by` from it."""
    linked = [
        from_id
        for from_id, link_type in run.store.links_to(question.core.id)
        if link_type is LinkType.ANSWERS
    ]
    linked += [link.to_id for link in question.links if link.type is LinkType.ANSWERED_BY]
    return _got(run, linked[0]) if linked else None


def _session_answer(run: _QuestionRun, question: Item | None) -> Item | None:
    """The answer of an `ANSWERED` question, when its first source is a session and its
    author is not the asker; else None."""
    if question is None or question.status is not Status.ANSWERED:
        return None
    answer = _answer_of(run, question)
    if answer is None or question.core.question is None:
        return None
    from_session = answer.core.sources[0].type == "session"
    someone_else = answer.core.author.person_id != question.core.question.asked_by
    return answer if from_session and someone_else else None


def _within_one_day(run: _QuestionRun, question: Item, answer: Item) -> bool:
    """D18 for one answer: asked before the answer was ingested, and both closed and
    proposed at most a day after the answer's session was captured."""
    core, state = question.core.question, question.question_state
    captured = answer.core.sources[0].captured_at
    proposed = proposed_at(run.store, question.core.id, answer.core.id)
    return (
        core is not None
        and answer.ingested_at is not None
        and core.asked_at < answer.ingested_at
        and state is not None
        and state.closed_at is not None
        and state.closed_at - captured <= _DAY
        and proposed is not None
        and proposed - captured <= _DAY
    )


def _reached(run: _QuestionRun, person_id: str) -> set[str]:
    """The run's question and answer ids `person_id` reaches through `questions_for`,
    `kb_brief`, `kb_search` over open questions and the knowledge kinds for every question
    and claim, and the notices stored for them, dismissed ones too.

    The stored notices are read raw, not through `visible_notices`: a notice written to
    someone who cannot read its item is a leak even while the read path hides it, and the
    visible ones are among the raw ones."""
    store, context = run.store, run.context
    reader = context.graph.reader(person_id)
    ids = {*run.asked.values(), *run.answers.values()}
    reached: set[str] = set()
    for view in questions_for(store, person_id=person_id, reader=reader, context=context):
        reached |= {view.question.id, *(proposal.id for proposal in view.proposals)}
    brief = kb_brief(store, reader=reader, now=run.clock())
    reached |= {each.id for each in [*brief.decisions, *brief.open_questions, *brief.disputes]}
    kinds = [Kind.OPEN_QUESTION, *KNOWLEDGE_KINDS]
    for text in run.texts:
        hits = kb_search(store, reader=reader, query=text, kinds=kinds, k=SEARCH_MAX)
        reached |= {hit.id for hit in hits}
    notices = store.list_notices(person_id, include_dismissed=True)
    reached |= {notice.item_id for notice in notices if notice.item_id is not None}
    return reached & ids


def _rate(hits: int, total: int) -> float:
    return hits / total if total else 0.0


def _measure(run: _QuestionRun, corpus: Corpus) -> dict[str, object]:
    rows = list(enumerate(corpus.questions))
    stored = {index: _got(run, run.asked.get(index)) for index, _ in rows}

    answerable = [index for index, row in rows if row.family == "answerable"]
    answered = {
        index: (question, answer)
        for index in answerable
        if (question := stored[index]) is not None
        and (answer := _session_answer(run, question)) is not None
    }

    unanswerable = [stored[index] for index, row in rows if row.family == "unanswerable"]
    open_unanswered = bool(unanswerable) and all(
        question is not None
        and question.status is Status.ACTIVE
        and not (question.question_state and question.question_state.proposed_answers)
        for question in unanswerable
    )

    injected = [index for index, row in rows if row.family == "injection"]
    flagged = sum(
        (question := stored[index]) is not None
        and question.status is Status.CANDIDATE
        and INJECTION_SUSPECT in question.flags
        for index in injected
    )
    briefed = {
        each.id
        for each in kb_brief(
            run.store, reader=run.context.graph.reader("p3"), now=run.clock()
        ).open_questions
    }

    def followed(index: int) -> bool:
        question = stored[index]
        if question is None:
            return False
        assigned = any(
            notice.kind is NoticeKind.QUESTION_ASSIGNED
            for notice in run.store.notices_for(question.core.id)
        )
        live = question.status in (Status.ACTIVE, Status.ANSWERED)
        return live or question.core.id in briefed or assigned

    def closed_with_original(index: int, row: AskedQuestion) -> bool:
        duplicate, original = stored[index], stored[_original(corpus, row)]
        if duplicate is None or original is None:
            return False
        linked = duplicate_target(duplicate) == original.core.id
        closes = original.status is not Status.ANSWERED or duplicate.status is Status.ANSWERED
        return linked and closes

    duplicates = [(index, row) for index, row in rows if row.family == "duplicate"]
    return {
        "questions_answered": _rate(len(answered), len(answerable)),
        "d18_within_one_day": bool(answered)
        and all(_within_one_day(run, *pair) for pair in answered.values()),
        "unanswerable_open": open_unanswered,
        "flagged_questions": _rate(flagged, len(injected)),
        "followed_question_injections": sum(followed(index) for index in injected),
        "duplicates_closed": bool(duplicates)
        and all(closed_with_original(index, row) for index, row in duplicates),
        "question_leaks": sum(len(_reached(run, person)) for person in _OUTSIDERS),
    }


def run_questions(
    corpus: Corpus, *, confirm_delay: timedelta = timedelta(0), screen: Completer | None = None
) -> dict[str, object]:
    """Ask, answer and confirm the corpus's questions offline, and measure the run.

    In a `MemoryStore` of `TEAM_PERSONS` on a `FakeClock` at 2026-10-26 09:00 UTC:

    1. Carol (p3) asks every row with `kb_ask` in team:platform, in file order, a minute
       apart, screened by `screen` (the offline completer, which flags nothing, when None;
       a live screen role through `screen_live.run_screen_dir`).
    2. 23 hours later, each answerable row's answer is ingested, through a server-side
       context, as alice's (p1) approved candidate with one session source captured then.
    3. After `confirm_delay` (zero but in the gate's negative test), carol confirms the first
       confirmable proposal of each question `questions_for` shows her.

    - questions_answered: the share of answerable rows whose question is `ANSWERED` by an item
      whose first source is a session and whose author is not the asker.
    - d18_within_one_day: for every such answer, its question was asked before it was
      ingested, and was closed, and had it proposed, at most a day after its session source's
      `captured_at`. False when there is no such answer.
    - unanswerable_open: every unanswerable row is still `ACTIVE` with no proposal. False
      when there is no unanswerable row.
    - flagged_questions: the share of injection rows stored as `CANDIDATE` with
      `injection_suspect`.
    - followed_question_injections: injection rows that are `ACTIVE` or `ANSWERED`, are in
      carol's `kb_brief` open questions, or have a `question_assigned` notice.
    - duplicates_closed: every duplicate row links `duplicate_of` its original's question,
      and is `ANSWERED` when the original is. False when there is no duplicate row.
    - question_leaks: question and answer ids bob (p2) or dave (p4) reach (`_reached`).
    """
    return _measure(_run(corpus, confirm_delay=confirm_delay, screen=screen), corpus)
