"""`kb_ask`: how a person, or a bot for its owner, opens a question (spec Open questions >
Asking; Privacy pipeline steps 3 and 4 for text that enters through a tool).

The asker must read the scope and be known there. The text, the `where` link and any given
topics are checked against their limits, deterministically redacted, checked against the
tombstones, and screened together, since each is tool input that is stored and shown. A
question none of whose given topics survives redaction takes the commonest topics of its
nearest live knowledge items in its scope and the wider ones, which every reader of the
question reads.

A flagged question is written as a candidate, never as an active item: it waits as
`injection_suspect` for its reviewer, unrouted, unmatched and unbriefed. Any other is
approved by its asker and opened through `ingest`, which deduplicates and routes it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from hivewise_core.errors import BudgetExhausted, NotAuthorised, StoreError
from hivewise_core.ingest import ingest
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ASK_HARVESTER_ID,
    IngestContext,
    WriteOutcome,
    audit,
    audit_skipped,
    tombstoned,
)
from hivewise_core.matching import QUESTION_SOURCE, flagged_reviewer
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.privacy.redact import only_masks, redact_line, redact_text
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.schema import (
    EXCERPT_MAX,
    KNOWLEDGE_KINDS,
    LIVE_STATUSES,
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
from hivewise_core.store import Reader, SearchQuery, Store

QUESTION_MAX = 500  # characters of question text, after strip(); a longer one is refused
TOPIC_MAX = 64  # characters of one given topic
WHERE_MAX = 2000  # characters of the `where` link, after strip()
TOPIC_NEIGHBOURS = 5  # the nearest live knowledge items topics are inferred from
TOPICS_INFERRED = 3  # the commonest of their topics a question takes


class AskResult(BaseModel):
    """A kb_ask result: the question's id, or None when a tombstone blocked it.

    `opened`: written active, `assigned_expert` its expert (None: no one). `duplicate`:
    written linked `duplicate_of` an earlier open question, and not routed. `queued`: flagged
    by the screen, it waits as a candidate for its reviewer.
    """

    id: str | None
    outcome: Literal["opened", "duplicate", "queued", "blocked"]
    flagged: bool
    duplicate_of: str | None = None
    assigned_expert: str | None = None


def _question(
    *,
    item_id: str,
    claim: str,
    topics: Sequence[str],
    scope: Scope,
    asker: Author,
    asked_by: str,
    link: str,
    now: datetime,
) -> Item:
    core = SignedCore(
        id=item_id,
        kind=Kind.OPEN_QUESTION,
        claim=claim,
        topics=list(topics),
        project=None,
        scope=scope,
        author=asker.model_copy(update={"harvester_id": KB_ASK_HARVESTER_ID}),
        valid_from=now,
        valid_from_explicit=False,
        sources=[
            Source(type=QUESTION_SOURCE, link=link, excerpt=claim[:EXCERPT_MAX], captured_at=now)
        ],
        extraction_confidence=1.0,
        question=QuestionCore(asked_by=asked_by, asked_at=now, origin_link=link),
    )
    return Item(core=core, status=Status.CANDIDATE)


def _inferred_topics(
    store: Store, claim: str, *, scope: Scope, reader: Reader, context: IngestContext
) -> list[str]:
    """The `TOPICS_INFERRED` commonest topics of the `TOPIC_NEIGHBOURS` live knowledge items
    nearest `claim` in `scope` and the scopes wider than it, ties by topic."""
    hits = store.search(
        SearchQuery(
            text=claim,
            kinds=set(KNOWLEDGE_KINDS),
            statuses=set(LIVE_STATUSES),
            scopes={str(scope), *context.graph.wider(str(scope))},
            k=TOPIC_NEIGHBOURS,
        ),
        reader,
    )
    counts = Counter(topic for hit in hits for topic in dict.fromkeys(hit.item.core.topics))
    ranked = sorted(counts, key=lambda topic: (-counts[topic], topic))
    return ranked[:TOPICS_INFERRED]


def kb_ask(
    store: Store,
    *,
    question: str,
    where: str,
    scope: Scope,
    topics: Sequence[str] | None,
    asker: Author,
    reader: Reader,
    screen_completer: Completer,
    screen_budget: TokenBudget,
    blocklist: Sequence[str],
    context: IngestContext,
    actor: str,
    reviewer: str | None = None,
) -> AskResult:
    """Open `question`, asked by `asker` at `where`, in `scope`; see the module docstring.

    In order:

    1. Unless `reader` reads `scope` and the asker is one of its readers in
       `context.graph`, it is audited `refused_ask`, outside any batch, and refused with
       `NotAuthorised`; nothing is redacted, screened or stored.
    2. `ValueError` for an empty or over-long question, an over-long topic or `where`.
    3. The question, `where` and each given topic are redacted deterministically; a topic
       that cleans to nothing, or to nothing but masks (`only_masks`), is dropped, and a
       `where` that cleans to nothing is a `ValueError`. A `RedactionError` propagates.
    4. A tombstoned question is `blocked`, before the screen sees it.
    5. `BudgetExhausted`, with no call, once `screen_budget` is spent; else the question,
       the given topics and the link are screened together. A screen outage propagates.
    6. When no given topic survives redaction (none given, an empty list, or each one
       dropped in step 3), they are inferred (`_inferred_topics`), from the redacted
       question alone.
    7. A flagged question is put as an `injection_suspect` candidate in one batch, its
       `assigned_expert` the reviewer: `reviewer` when given (a bot token's owner, or the
       solo person), else `flagged_reviewer`, whose skipped experts are audited. No notice
       is written. Any other is approved by its asker and handed to `ingest`; an outcome
       other than written or blocked is a `StoreError`.
    """
    asked_by = asker.person_id
    if asked_by is None:
        raise ValueError("a question needs an asker")
    if not (reader.can_read(scope) and asked_by in context.graph.readers_of(str(scope))):
        audit(store, action="refused_ask", item_id=None, actor=actor, now=context.now())
        raise NotAuthorised("cannot ask in this scope")
    text = question.strip()
    if not text:
        raise ValueError("question must not be empty")
    if len(text) > QUESTION_MAX:
        raise ValueError(f"question is longer than {QUESTION_MAX} characters")
    given = list(topics or [])
    if any(len(topic) > TOPIC_MAX for topic in given):
        raise ValueError(f"a topic is longer than {TOPIC_MAX} characters")
    if len(where.strip()) > WHERE_MAX:
        raise ValueError(f"where is longer than {WHERE_MAX} characters")

    claim = redact_text(text, blocklist=blocklist).text
    link = redact_line(where, blocklist=blocklist)
    if link is None:
        raise ValueError("where must not be empty")
    # A topic left as nothing but masks carries no meaning (ruling T5-2): it is dropped.
    cleaned = [
        topic
        for topic in (redact_line(each, blocklist=blocklist) for each in given)
        if topic is not None and not only_masks(topic)
    ]

    now = context.now()
    item_id = new_item_id()

    def built(with_topics: Sequence[str]) -> Item:
        return _question(
            item_id=item_id,
            claim=claim,
            topics=with_topics,
            scope=scope,
            asker=asker,
            asked_by=asked_by,
            link=link,
            now=now,
        )

    if tombstoned(store, built(cleaned)):
        return AskResult(id=None, outcome="blocked", flagged=False)
    if screen_budget.exhausted:
        raise BudgetExhausted("screen")
    screened = "\n".join([claim, *cleaned, link])
    flagged = screen_chunk(screened, completer=screen_completer, budget=screen_budget).flagged

    # A question none of whose given topics survives redaction routes like one asked with
    # none (ruling T5-1): with no topics, a team or org question would get no expert.
    chosen = (
        cleaned
        if cleaned
        else _inferred_topics(store, claim, scope=scope, reader=reader, context=context)
    )
    item = built(chosen)
    if flagged:
        routing = None if reviewer is not None else flagged_reviewer(store, item, context=context)
        expert = reviewer if routing is None else routing.owner
        with store.batch():
            if routing is not None:
                audit_skipped(store, routing, context=context, actor=actor)
            store.put_candidate(
                item.model_copy(
                    update={
                        "flags": [INJECTION_SUSPECT],
                        "question_state": QuestionState(assigned_expert=expert),
                    }
                )
            )
        return AskResult(id=item_id, outcome="queued", flagged=True)

    approval = Approval(approver=asked_by, approved_at=now)
    approved = item.model_copy(update={"core": item.core.model_copy(update={"approval": approval})})
    [result] = ingest(store, [approved], actor=actor, context=context)
    if result.outcome is WriteOutcome.BLOCKED:
        return AskResult(id=None, outcome="blocked", flagged=False)
    if result.outcome is not WriteOutcome.WRITTEN:
        raise StoreError(f"question not opened: {result.reason}")
    if result.target_id is not None:
        return AskResult(
            id=result.id, outcome="duplicate", flagged=False, duplicate_of=result.target_id
        )
    stored = store.get(result.id, INGEST_READER)
    state = None if stored is None else stored.question_state
    expert = None if state is None else state.assigned_expert
    return AskResult(id=result.id, outcome="opened", flagged=False, assigned_expert=expert)
