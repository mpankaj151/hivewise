"""Test helpers every open-question test module shares: a scripted classify completer, an
ingest context for questions, an open question, and a proposal written without a classifier.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from hivewise_core.classify import ClassifyRole
from hivewise_core.errors import HivewiseError, NotFound
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    IngestContext,
    audit,
)
from hivewise_core.matching import QUESTION_SOURCE
from hivewise_core.models import Completion, TokenBudget, Usage, data_payload
from hivewise_core.owners import OwnersFile
from hivewise_core.schema import (
    EXCERPT_MAX,
    SCHEMA_VERSION,
    Approval,
    Author,
    Item,
    Kind,
    QuestionCore,
    QuestionState,
    Scope,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, T0, FakeClock, team_graph

QUESTION_LINK = "kb://ask/test"
TEAM_PLATFORM = Scope(kind="team", id="platform")
NO_USAGE = Usage()


class Scripted:
    """A classify completer for both of the role's questions, answering from a script.

    `Classification`: `duplicate` when the unordered pair of the two claims is in
    `duplicates`, else `unrelated`. `QuestionMatch`: raises `fail("scripted")` when `fail` is
    set; else answers with confidence `c` when `(question, item claim)` is a key of `answers`
    with value `c`, else no match. Every completion carries `usage`, and `calls` records each
    call's schema title, in order.
    """

    model_id = "scripted-questions"

    def __init__(
        self,
        *,
        duplicates: Iterable[tuple[str, str]] = (),
        answers: Mapping[tuple[str, str], float] | None = None,
        fail: type[HivewiseError] | None = None,
        usage: Usage = NO_USAGE,
    ) -> None:
        self._duplicates = {frozenset(pair) for pair in duplicates}
        self._answers = dict(answers or {})
        self._fail = fail
        self._usage = usage
        self.calls: list[str] = []

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        title = schema.get("title")
        self.calls.append(str(title))
        # The title is checked before the data block is read, so an unknown schema fails as
        # itself, whatever its prompt holds.
        if title not in ("Classification", "QuestionMatch"):
            raise AssertionError(f"Scripted answers no {title} schema")
        payload = json.loads(data_payload(prompt))
        if title == "Classification":
            pair = frozenset((payload["new"]["claim"], payload["existing"]["claim"]))
            label = "duplicate" if pair in self._duplicates else "unrelated"
            return Completion(data={"label": label}, usage=self._usage)
        if self._fail is not None:
            raise self._fail("scripted")
        confidence = self._answers.get((payload["question"], payload["item"]["claim"]))
        data: dict[str, Any] = (
            {"answers": False, "confidence": 0.0}
            if confidence is None
            else {"answers": True, "confidence": confidence}
        )
        return Completion(data=data, usage=self._usage)


def question_context(
    clock: FakeClock,
    *,
    scripted: Scripted | None = None,
    graph: ScopeGraph | None = None,
    owners: OwnersFile | None = None,
    **overrides: Any,
) -> IngestContext:
    """A server-side ingest context on `clock` that classifies with `scripted` (a fresh
    `Scripted` when None), over `graph` (the team graph) and `owners` (none), with
    `overrides` laid over it."""
    context = IngestContext(
        classifier=ClassifyRole(scripted or Scripted(), TokenBudget("classify", None)),
        shortlist_k=10,
        graph=graph or team_graph(),
        owners=owners or OwnersFile.empty(),
        server_side=True,
        now=clock,
    )
    return dataclasses.replace(context, **overrides)


def propose(
    store: Store, question_id: str, answer_id: str, *, now: datetime, actor: str = "test"
) -> Item:
    """Propose `answer_id` for the question as ingest step 7 does, with no classifier: append
    it to the stored `proposed_answers`, then audit `propose_answer` at `now`. It writes no
    notice. The question as stored."""
    question = store.get(question_id, INGEST_READER)
    if question is None:
        raise NotFound(question_id)
    state = question.question_state or QuestionState()
    proposed = state.model_copy(update={"proposed_answers": [*state.proposed_answers, answer_id]})
    stored = store.update_question(question_id, proposed, actor=actor)
    audit(
        store,
        action="propose_answer",
        item_id=question_id,
        related_id=answer_id,
        actor=actor,
        now=now,
    )
    return stored


def make_question(
    text: str = "When is the deploy window?",
    *,
    asker: Author = ALICE,
    scope: Scope = TEAM_PLATFORM,
    status: Status = Status.CANDIDATE,
    approved: bool = True,
    topics: Sequence[str] = ("deploys",),
    flags: Sequence[str] = (),
    asked_at: datetime = T0,
    item_id: str | None = None,
    question_state: QuestionState | None = None,
) -> Item:
    """An open question `asker` asked at `asked_at`, as kb_ask opens one: its author is the
    asker with the kb-ask marker, its one source the question's own, and its approval the
    asker's when `approved`. Age one with `item_id=str(ULID.from_datetime(made))`."""
    if asker.person_id is None:
        raise ValueError("a question's asker is a person")
    core = SignedCore(
        id=item_id or new_item_id(),
        schema_version=SCHEMA_VERSION,
        kind=Kind.OPEN_QUESTION,
        claim=text,
        topics=list(topics),
        project=None,
        scope=scope,
        author=asker.model_copy(update={"harvester_id": KB_ASK_HARVESTER_ID}),
        valid_from=asked_at,
        valid_from_explicit=False,
        sources=[
            Source(
                type=QUESTION_SOURCE,
                link=QUESTION_LINK,
                excerpt=text[:EXCERPT_MAX],
                captured_at=asked_at,
            )
        ],
        extraction_confidence=1.0,
        approval=Approval(approver=asker.person_id, approved_at=asked_at) if approved else None,
        question=QuestionCore(
            asked_by=asker.person_id, asked_at=asked_at, origin_link=QUESTION_LINK
        ),
    )
    return Item(core=core, status=status, flags=list(flags), question_state=question_state)
