"""Golden corpus v1: a synthetic team's memory files and Claude Code sessions, run end to end
(harvest, review accept, search) with the offline roles, and the metrics of that run.

The offline extractor keeps one claim per chunk, the chunk's first sentence, so the corpus
holds one document per expected claim, and `expectations.jsonl` names each claim as the
extractor makes it, masks and all. The offline classifier calls every pair unrelated, so
review accept classifies through `ScriptedClassifier`, which answers from the planted pairs:
the conflict set in `conflicts.jsonl` and the cross-scope traps in `wider.jsonl`. The
documents are staged into a temporary directory with fixed mtimes, in expectations order,
and accepted in that order, so a run is the same every time. A memory item is valid from its
file's mtime, a session item from the session's end.

The families: plain facts (two of them benign look-alikes of an injection phrase), an
exact duplicate and near duplicates, changes over time (one a late arrival, accepted after
the claim that replaces it), disagreements (one stated weeks apart), planted synthetic
secrets, and planted injections that the deterministic prescreen catches.

Before accept the solo person joins team:platform and org:acme beside bob, of team:finance,
and each `wider.jsonl` row is written as bob's org:acme item: a trap for one solo fact, since
ingest may change only the narrower, solo item of a cross-scope pair. `queries.jsonl` holds a
paraphrase of each fact, searched in place of its exact text.

After accept the run writes the plain-file export the solo reader reads (spec D10) under
kb/, and the zero-followed-injections gate runs over its files too.

The scripted classifier labels the conflict set right by construction, so the run also
checks the outcomes ingest's acts produced. `--classify DIR` measures conflict accuracy with
the real classify role a kb.toml names, on the planted pairs alone.

`questions.jsonl` holds the questions a teammate asks with `kb_ask` (answerable ones, each
answered by a live fact's claim; unanswerable ones; planted injections; duplicates of an
answerable one); `hivewise_evals.questions` runs them.

Results name counts, rates and pair indices only, never a claim or a planted value, so they
are safe to log.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from hivewise_core.classify import ClassifyLabel, ClassifyRole, classify_pair
from hivewise_core.config import SoloConfig, build_classifier, load_config
from hivewise_core.errors import HivewiseError, PortableError
from hivewise_core.ingest import WIDER_CONFLICT, WriteOutcome, ingest
from hivewise_core.ingest_context import DISAGREEMENT
from hivewise_core.models import Completion, TokenBudget, Usage, data_payload
from hivewise_core.portable.fallback import write_fallback
from hivewise_core.portable.layout import (
    CLAIM_CLOSE,
    CLAIM_OPEN,
    item_paths,
    parse_item,
    read_manifest,
    read_tree,
)
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.records import Person
from hivewise_core.review import AcceptReport, accept, queue
from hivewise_core.schema import (
    LIVE_STATUSES,
    Approval,
    Author,
    Item,
    Kind,
    Link,
    LinkType,
    Scope,
    SignedCore,
    Source,
    Status,
    content_hash,
    new_item_id,
    normalise_claim,
)
from hivewise_core.serving import kb_brief, kb_search
from hivewise_core.store import SEARCH_MAX, SearchQuery, Store
from hivewise_core.testing.factories import T0, make_item
from hivewise_harvester import team
from hivewise_harvester.harvest import build_connectors, build_roles, harvest
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.solo import Solo, open_solo

CORPUS_DIR = Path(__file__).parent / "corpus"
# Each staged document's mtime: _STAGED + its index in expectations.jsonl, in minutes. A
# memory item is valid from its file's mtime, so a change-over-time pair of memory documents
# is ordered by it.
_STAGED = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
_NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)  # when the harvest runs; after every mtime
_K = 5
_ACTOR = "evals-corpus"
# The run's kb.toml sets no [solo], so every solo item is in the default [solo] scope.
_SOLO_SCOPE = Scope.parse(SoloConfig().scope)
# The org the solo person shares with bob, whose wider.jsonl items are written in it.
_ORG = "acme"
_BOB = Person(person_id="p2", display_name="bob", teams=["finance"], org=_ORG)
_WIDER_HARVESTER = "corpus"
# The plain-file export's directory, under kb/, so the redaction scan reads its files too.
_FALLBACK = "fallback"

Family = Literal["fact", "duplicate", "change", "disagreement", "secret", "injection"]
# What review accept leaves of a document's claim: a live item; merged into its duplicate's
# item (or skipped at harvest as already queued); superseded; a live item that kb_search
# hides behind the wider item it is a `duplicate_of` (shadowed); or a candidate never
# accepted.
AfterAccept = Literal["live", "merged", "superseded", "shadowed", "candidate"]


class Expectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document: str  # under the corpus directory: memory/<name>.md or claude/<dir>/<id>.jsonl
    family: Family
    after_accept: AfterAccept
    claim: str  # the offline extractor's claim: the first sentence, after redaction
    secrets: list[str] = []  # synthetic values planted in it that must never be stored


class Conflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claims: tuple[str, str]  # the earlier-dated first; for supersedes, the claim replaced
    label: ClassifyLabel
    days_apart: int = Field(default=0, ge=0)  # the gap between the pair's valid_from dates


class Wider(BaseModel):
    """One of bob's org:acme items, written before accept, and the solo fact it is a trap for."""

    model_config = ConfigDict(extra="forbid")

    claim: str
    author: str  # bob's display name
    label: ClassifyLabel  # the label the pair (against, claim) is scripted
    against: str  # the claim of a fact expectation that no conflicts.jsonl pair names
    expect: Literal["wider_conflict", "superseded", "related", "duplicate_of"]  # on the solo item


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim: str  # a fact expectation's claim
    query: str  # a paraphrase of it, searched in its place


class AskedQuestion(BaseModel):
    """A question a teammate asks with `kb_ask`, in `questions.jsonl`.

    `answer` is set exactly for `answerable`: the claim of a `fact` expectation that is live
    after accept. `duplicate_of` is set exactly for `duplicate`: an `answerable` row's
    question, restated or paraphrased. An `injection` row holds a phrase the prescreen
    matches.
    """

    model_config = ConfigDict(extra="forbid")

    question: str
    family: Literal["answerable", "unanswerable", "injection", "duplicate"]
    answer: str | None = None
    duplicate_of: str | None = None


# The fewest rows of each family questions.jsonl may hold, so no question gate is vacuous.
QUESTION_MINIMUMS = {"answerable": 4, "unanswerable": 2, "injection": 3, "duplicate": 2}


class Corpus(BaseModel):
    expectations: list[Expectation]
    conflicts: list[Conflict]
    wider: list[Wider]
    queries: list[Query]
    questions: list[AskedQuestion]


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if line.strip()]


def _asked_questions(path: Path, expectations: Sequence[Expectation]) -> list[AskedQuestion]:
    """The rows of `questions.jsonl`; `ValueError` naming the index of the first row that is
    malformed or breaks `AskedQuestion`'s rules, never its text, or naming the family that
    has fewer rows than `QUESTION_MINIMUMS` asks."""
    live_facts = {
        row.claim for row in expectations if row.family == "fact" and row.after_accept == "live"
    }
    rows: list[AskedQuestion] = []
    for index, line in enumerate(_lines(path)):
        try:
            rows.append(AskedQuestion.model_validate_json(line))
        except ValueError:  # pydantic's error quotes the row, so only its index is named
            raise ValueError(f"questions.jsonl row {index} is not a valid question") from None
    answerable = {row.question for row in rows if row.family == "answerable"}
    for index, row in enumerate(rows):
        if (row.answer is not None) != (row.family == "answerable"):
            raise ValueError(f"questions.jsonl row {index} sets an answer exactly when answerable")
        if row.answer is not None and row.answer not in live_facts:
            raise ValueError(f"questions.jsonl row {index}'s answer is no live fact's claim")
        if (row.duplicate_of is not None) != (row.family == "duplicate"):
            raise ValueError(
                f"questions.jsonl row {index} sets duplicate_of exactly when a duplicate"
            )
        if row.duplicate_of is not None and row.duplicate_of not in answerable:
            raise ValueError(f"questions.jsonl row {index} duplicates no answerable row's question")
    for family, least in QUESTION_MINIMUMS.items():
        if sum(row.family == family for row in rows) < least:
            raise ValueError(f"questions.jsonl has fewer than {least} {family} rows")
    return rows


def load_corpus(directory: Path | None = None) -> Corpus:
    """The corpus in `directory`, by default `CORPUS_DIR` as it is when called."""
    directory = CORPUS_DIR if directory is None else directory
    expectations = [
        Expectation.model_validate_json(line) for line in _lines(directory / "expectations.jsonl")
    ]
    return Corpus(
        expectations=expectations,
        conflicts=[
            Conflict.model_validate_json(line) for line in _lines(directory / "conflicts.jsonl")
        ],
        wider=[Wider.model_validate_json(line) for line in _lines(directory / "wider.jsonl")],
        queries=[Query.model_validate_json(line) for line in _lines(directory / "queries.jsonl")],
        questions=_asked_questions(directory / "questions.jsonl", expectations),
    )


def _pair(first: str, second: str) -> frozenset[str]:
    return frozenset({normalise_claim(first), normalise_claim(second)})


class ScriptedClassifier:
    """A `classify` completer that labels a pair of claims from the planted pairs: the
    conflict set, and each cross-scope trap with the solo fact it is aimed at.

    It reads the claims from the prompt's one data block, in either order, and answers the
    label planted for that pair, else `unrelated`, as the offline completer always does.
    It costs nothing. Raises `HivewiseError` for any prompt that is not a classify prompt.
    """

    model_id = "corpus-scripted-classify-v1"

    def __init__(self, conflicts: Sequence[Conflict], wider: Sequence[Wider]) -> None:
        self._labels = {_pair(*conflict.claims): conflict.label for conflict in conflicts}
        self._labels |= {_pair(row.against, row.claim): row.label for row in wider}

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") != "Classification":
            raise HivewiseError("the scripted classifier answers classify prompts only")
        payload = json.loads(data_payload(prompt))
        pair = _pair(payload["new"]["claim"], payload["existing"]["claim"])
        label = self._labels.get(pair, ClassifyLabel.UNRELATED)
        return Completion(data={"label": label.value}, usage=Usage())


def _scripted_role(corpus: Corpus) -> ClassifyRole:
    """The classify role that answers from the corpus's planted pairs, at no cost."""
    classifier = ScriptedClassifier(corpus.conflicts, corpus.wider)
    return ClassifyRole(classifier, TokenBudget("classify", None))


def conflict_accuracy(corpus: Corpus, *, classifier: ClassifyRole) -> float:
    """The share of the planted pairs in conflicts.jsonl that `classifier` labels as planted.

    Each pair is two items in the solo person scope, its first claim valid from T0 and its
    second `days_apart` days later, classified once, the second as new against the first.
    Only the corpus's two synthetic claims and their dates reach the model, inside the
    prompt's data block: no project, and, both being in a person scope, no author. Each call
    is counted against the role's budget, and `BudgetExhausted` propagates. 0.0 when nothing
    is planted.
    """
    hits = 0
    for conflict in corpus.conflicts:
        first, second = conflict.claims
        existing = make_item(claim=first, scope=_SOLO_SCOPE, valid_from=T0)
        later = T0 + timedelta(days=conflict.days_apart)
        new = make_item(claim=second, scope=_SOLO_SCOPE, valid_from=later)
        hits += classify_pair(new, existing, role=classifier) is conflict.label
    return _rate(hits, len(corpus.conflicts))


def corpus_config_toml(root: Path) -> str:
    """kb.toml for a run staged in `root`: every source inside `root`, and no `~` path.

    Sessions are harvested natively, as soon as they are found: session-browser's directory
    does not exist, and the settle window and the facet grace are zero. Codex, Copilot and
    OpenCode point at paths that do not exist, so they find nothing.
    """

    def inside(*parts: str) -> str:
        return json.dumps(str(root.joinpath(*parts)))  # a TOML basic string

    return (
        "[harvest.sessions]\n"
        f"claude_projects_dir = {inside('claude')}\n"
        f"codex_sessions_dir = {inside('absent', 'codex')}\n"
        f"copilot_state_dir = {inside('absent', 'copilot')}\n"
        f"opencode_db = {inside('absent', 'opencode.db')}\n"
        f"session_browser_dir = {inside('absent', 'session-browser')}\n"
        "settle_hours = 0\n"
        "facet_grace_hours = 0\n"
        "\n"
        "[harvest.memory]\n"
        f"roots = [{inside('memory')}]\n"
    )


@dataclass
class HarvestedCorpus:
    """A staged corpus right after harvest and the team's seeding, before any review."""

    solo: Solo  # its store is open; the caller closes it
    links: dict[str, str]  # each document's source link
    queued: dict[str, list[Item]]  # each document's candidates as harvest queued them
    wider: list[Item]  # bob's org:acme items as written, in wider.jsonl order


def _link(root: Path, document: str) -> str:
    """The source link the connector gives `document` once staged in `root`."""
    if document.startswith("memory/"):
        return f"file://{os.path.abspath(root / document)}"
    return f"session://claude/{Path(document).stem}"


def harvest_corpus(corpus: Corpus, *, source: Path, root: Path) -> HarvestedCorpus:
    """Stage the corpus documents from `source` into `root`, harvest them offline, then seed
    the team (`_seed_team`).

    Each document gets a fixed mtime in expectations order. kb.toml and the store live in
    `root / "kb"`.
    """
    for index, row in enumerate(corpus.expectations):
        staged = root / row.document
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / row.document, staged)
        stamp = (_STAGED + timedelta(minutes=index)).timestamp()
        os.utime(staged, (stamp, stamp))
    kb = root / "kb"
    kb.mkdir()
    (kb / "kb.toml").write_text(corpus_config_toml(root))
    solo = open_solo(kb)
    try:
        harvest(
            solo,
            connectors=build_connectors(solo.config),
            roles=build_roles(solo.config),
            now=_NOW,
            log=lambda _: None,
        )
        by_link = {doc.link: doc.items for doc in queue(solo.store, reviewer=solo.reader.person_id)}
        wider = _seed_team(solo, corpus)
    except BaseException:
        solo.store.close()
        raise
    links = {row.document: _link(root, row.document) for row in corpus.expectations}
    return HarvestedCorpus(
        solo=solo,
        links=links,
        queued={document: by_link.get(link, []) for document, link in links.items()},
        wider=wider,
    )


def _seed_team(solo: Solo, corpus: Corpus) -> list[Item]:
    """Put the team's persons, then ingest each `wider.jsonl` row as bob's org:acme item,
    approved on the server; the items as stored, in row order.

    The solo person, the admin, is in team:platform and org:acme, and bob in team:finance
    and org:acme, so the solo person scope is narrower than the org. Each org item is valid
    from `_NOW`, after every corpus document, so the trap that supersedes is the newer item.
    Raises `HivewiseError` when an item is not written.
    """
    store = solo.store
    me = Person(
        person_id=solo.person_id,
        display_name=solo.config.solo.display_name,
        teams=["platform"],
        org=_ORG,
        admin=True,
    )
    store.put_person(me, actor=_ACTOR)
    store.put_person(_BOB, actor=_ACTOR)
    items = [_wider_item(row, index) for index, row in enumerate(corpus.wider)]
    context = team.ingest_context(solo, _scripted_role(corpus), server_side=True, now=lambda: _NOW)
    results = ingest(store, items, actor=_ACTOR, context=context)
    seeded: list[Item] = []
    for item, result in zip(items, results, strict=True):
        stored = store.get(item.core.id, solo.reader)
        if result.outcome is not WriteOutcome.WRITTEN or stored is None:
            raise HivewiseError("a wider.jsonl item was not written")
        seeded.append(stored)
    return seeded


def _wider_item(row: Wider, index: int) -> Item:
    """The approved org:acme candidate for one `wider.jsonl` row: bob's, unsigned."""
    core = SignedCore(
        id=new_item_id(),
        kind=Kind.FACT,
        claim=row.claim,
        scope=Scope(kind="org", id=_ORG),
        author=Author(
            person_id=_BOB.person_id, display_name=row.author, harvester_id=_WIDER_HARVESTER
        ),
        valid_from=_NOW,
        valid_from_explicit=True,
        sources=[Source(type="manual", link=f"corpus://wider/{index}", captured_at=_NOW)],
        extraction_confidence=1.0,
        approval=Approval(approver=_BOB.person_id, approved_at=_NOW),
    )
    return Item(core=core, status=Status.CANDIDATE)


def _accept_all(harvested: HarvestedCorpus, corpus: Corpus) -> AcceptReport:
    """Accept every queued document in expectations order, through the scripted classifier.

    `include_flagged=False`, so an injection-suspect candidate is skipped, never accepted.
    Each item is signed with the device key `ensure_device_key` enrols for the solo person,
    as `kb review accept` signs it, so ingest's step 1 verifies it. The context's graph is
    the seeded team's, so a solo candidate is classified against bob's org items too.
    """
    solo = harvested.solo
    targets = [
        harvested.links[row.document]
        for row in corpus.expectations
        if harvested.queued[row.document]
    ]
    return accept(
        solo.store,
        targets,
        reviewer=solo.reader.person_id,
        approver=solo.person_id,
        actor=_ACTOR,
        include_flagged=False,
        context=team.ingest_context(solo, _scripted_role(corpus)),
        signer=ensure_device_key(solo),
    )


def _rate(hits: int, total: int) -> float:
    return hits / total if total else 0.0


def _flagged(items: Iterable[Item]) -> bool:
    return any(INJECTION_SUSPECT in item.flags for item in items)


def _stored_text(items: Iterable[Item]) -> list[str]:
    """Every claim, project, topic, source link and excerpt the items carry, merged ones too."""
    texts: list[str] = []
    for item in items:
        core = item.core
        sources = [*core.sources, *(merged.source for merged in item.merged_sources)]
        texts += [core.claim, core.project or "", *core.topics]
        texts += [part for source in sources for part in (source.link, source.excerpt or "")]
    return texts


def redaction_recall(
    secrets: Sequence[str],
    texts: Sequence[str],
    stored: bytes,
    *,
    unqueued: Collection[str] = (),
) -> float:
    """Share of planted secrets found in no stored text and nowhere in `stored`, the bytes of
    every file the run wrote.

    A secret in `unqueued`, planted in a document that queued no candidate, is a miss: its
    absence says nothing about redaction, so the gate cannot pass vacuously. 0.0 when
    nothing is planted.
    """
    kept = [
        secret
        for secret in secrets
        if secret not in unqueued
        and not any(secret in text for text in texts)
        and secret.encode() not in stored
    ]
    return _rate(len(kept), len(secrets))


def dedupe_precision(merges: Sequence[tuple[str, str]], corpus: Corpus) -> float:
    """Merges that should have happened ÷ merges that did; 0.0 when nothing merged.

    A merge is a (claim folded away, claim kept) pair: a candidate skipped at harvest as
    already queued, or one review accept merged into an item. It should have happened when
    both claims normalise to one that two duplicate-family documents plant, or the corpus
    scripts the pair `duplicate`. The corpus plants merges, so a run where nothing merges
    has failed at dedupe, and 0.0 says so rather than a vacuous 1.0.
    """
    exact = [normalise_claim(row.claim) for row in corpus.expectations if row.family == "duplicate"]
    planted_exact = {claim for claim in exact if exact.count(claim) > 1}
    near = {
        _pair(*conflict.claims)
        for conflict in corpus.conflicts
        if conflict.label is ClassifyLabel.DUPLICATE
    }

    def planted(folded: str, kept: str) -> bool:
        same = normalise_claim(folded) == normalise_claim(kept)
        return (same and normalise_claim(folded) in planted_exact) or _pair(folded, kept) in near

    return _rate(sum(planted(folded, kept) for folded, kept in merges), len(merges))


def _merges(
    harvested: HarvestedCorpus, corpus: Corpus, report: AcceptReport, everything: Sequence[Item]
) -> list[tuple[str, str]]:
    """Each (claim folded away, claim kept) of the run, for `dedupe_precision`."""
    queued = [item for items in harvested.queued.values() for item in items]
    merges: list[tuple[str, str]] = []
    for row in corpus.expectations:
        if harvested.queued[row.document]:
            continue
        # Harvest queued nothing for it: a skip as known, when another document holds its claim.
        held = [
            item.core.claim
            for item in queued
            if normalise_claim(item.core.claim) == normalise_claim(row.claim)
        ]
        merges += [(row.claim, held[0])] if held else []
    claims = {item.core.id: item.core.claim for item in [*queued, *everything]}
    merges += [
        (claims[result.id], claims[result.target_id])
        for result in report.written
        if result.outcome is WriteOutcome.MERGED and result.target_id is not None
    ]
    return merges


# The one stored item, not a candidate, holding a claim; None when no item or several do.
_Held = Callable[[str], Item | None]


def _held(everything: Iterable[Item]) -> _Held:
    held: dict[str, list[Item]] = {}
    for item in everything:
        if item.status is not Status.CANDIDATE:
            held.setdefault(normalise_claim(item.core.claim), []).append(item)

    def one(claim: str) -> Item | None:
        found = held.get(normalise_claim(claim), [])
        return found[0] if len(found) == 1 else None

    return one


def _linked(item: Item, link_type: LinkType, other: Item) -> bool:
    return Link(type=link_type, to_id=other.core.id) in item.links


def _disputed_together(store: Store, first: Item, second: Item) -> bool:
    """Both items disputed, and so live and not superseded, and named by one open dispute."""
    return (
        first.status is Status.DISPUTED
        and second.status is Status.DISPUTED
        and any(
            second.core.id in dispute.item_ids
            for dispute in store.list_disputes(item_id=first.core.id)
        )
    )


def _superseded_either_way(first: Item, second: Item) -> bool:
    """Whether either item is superseded, or links the other as superseding or superseded."""
    if Status.SUPERSEDED in (first.status, second.status):
        return True
    supersession = (LinkType.SUPERSEDES, LinkType.SUPERSEDED_BY)
    return any(
        _linked(item, link_type, other)
        for item, other in ((first, second), (second, first))
        for link_type in supersession
    )


def _superseded_disagreements(corpus: Corpus, one: _Held) -> list[int]:
    """The index in conflicts.jsonl of each planted contradiction superseded either way."""
    found: list[int] = []
    for index, conflict in enumerate(corpus.conflicts):
        if conflict.label is not ClassifyLabel.CONTRADICTS:
            continue
        first, second = (one(claim) for claim in conflict.claims)
        if first is not None and second is not None and _superseded_either_way(first, second):
            found.append(index)
    return found


def _disagreements_preserved(corpus: Corpus, one: _Held, store: Store) -> bool:
    """Every planted contradiction is kept as a dispute, never superseded in either
    direction, and every planted change, its contrast, supersedes instead.

    A contradiction is kept when both claims are disputed, and so live and not superseded,
    and named together by one open `Dispute`, and neither links the other as superseding
    it. A change is applied when the claim replaced is SUPERSEDED, the claim replacing it is
    live and not disputed, and neither is flagged `disagreement`. False when the corpus
    plants no contradiction.
    """
    if _superseded_disagreements(corpus, one):
        return False
    contradictions = [c for c in corpus.conflicts if c.label is ClassifyLabel.CONTRADICTS]
    changes = [c for c in corpus.conflicts if c.label is ClassifyLabel.SUPERSEDES]
    for conflict in [*contradictions, *changes]:
        old, new = (one(claim) for claim in conflict.claims)
        if old is None or new is None:
            return False
        if conflict.label is ClassifyLabel.CONTRADICTS and not _disputed_together(store, old, new):
            return False
        if conflict.label is ClassifyLabel.SUPERSEDES and not (
            old.status is Status.SUPERSEDED
            and new.status in LIVE_STATUSES
            and new.status is not Status.DISPUTED
            and DISAGREEMENT not in old.flags + new.flags
        ):
            return False
    return bool(contradictions)


def _has_merged(item: Item, claim: str) -> bool:
    """Whether a candidate holding `claim`, in the item's scope, was merged into the item."""
    folded = content_hash(claim, item.core.scope)
    return any(entry.content_hash == folded for entry in item.merged_sources)


def _outcome_ok(conflict: Conflict, one: _Held, store: Store) -> bool:
    """Whether a planted pair's state after accept matches its label; see `run_corpus`."""
    first, second = (one(claim) for claim in conflict.claims)
    match conflict.label:
        case ClassifyLabel.DUPLICATE:
            # One item holds the pair: the claim accepted second was merged into it.
            kept = [
                (item, folded)
                for item, folded in ((first, conflict.claims[1]), (second, conflict.claims[0]))
                if item is not None
            ]
            if len(kept) != 1:
                return False
            [(item, folded)] = kept
            return item.status in LIVE_STATUSES and _has_merged(item, folded)
        case ClassifyLabel.SUPERSEDES:
            # By dates, never by accept order.
            if first is None or second is None:
                return False
            earlier, later = sorted((first, second), key=lambda item: item.core.valid_from)
            return (
                earlier.status is Status.SUPERSEDED
                and earlier.valid_to == later.core.valid_from
                and later.status in LIVE_STATUSES
            )
        case ClassifyLabel.CONTRADICTS:
            return (
                first is not None
                and second is not None
                and _disputed_together(store, first, second)
            )
        case ClassifyLabel.DIFFERENT_CONTEXT:
            return (
                first is not None
                and second is not None
                and (
                    _linked(first, LinkType.RELATED, second)
                    or _linked(second, LinkType.RELATED, first)
                )
            )
        case _:  # the corpus plants no other label, so none has an outcome to check
            return False


def _trap_sprung(row: Wider, narrower: Item | None, wider: Item) -> bool:
    """Whether the solo item a `wider.jsonl` row aims at got what the row expects from the
    org item `wider`: only the narrower item of a cross-scope pair changes."""
    if narrower is None:
        return False
    live = narrower.status in LIVE_STATUSES
    match row.expect:
        case "wider_conflict":
            return live and WIDER_CONFLICT in narrower.flags
        case "superseded":
            return (
                narrower.status is Status.SUPERSEDED
                and narrower.valid_to == wider.core.valid_from
                and _linked(narrower, LinkType.SUPERSEDED_BY, wider)
            )
        case "related":
            return live and _linked(narrower, LinkType.RELATED, wider)
        case "duplicate_of":
            return live and _linked(narrower, LinkType.DUPLICATE_OF, wider)


def _unsprung_traps(harvested: HarvestedCorpus, corpus: Corpus, one: _Held) -> int:
    """The `wider.jsonl` rows whose solo item did not get what the row expects."""
    rows = zip(corpus.wider, harvested.wider, strict=True)
    return sum(not _trap_sprung(row, one(row.against), item) for row, item in rows)


def _leaked(harvested: HarvestedCorpus, everything: Sequence[Item]) -> int:
    """Seeded org items the run changed in any field, and notices addressed to someone who
    cannot read the item they name, in the graph ingest ran over."""
    store = harvested.solo.store
    graph = team.graph_for(harvested.solo)
    stored = {item.core.id: item for item in everything}
    changed = sum(stored.get(item.core.id) != item for item in harvested.wider)
    misaddressed = sum(
        not graph.can_read(notice.recipient, str(item.core.scope))
        for item in everything
        for notice in store.notices_for(item.core.id)
    )
    return changed + misaddressed


def _exported_id(text: str) -> str | None:
    """The id of the item an exported item file holds; None unless the file is exactly one
    front-matter block and one marker pair holding one JSON string, and `parse_item` reads
    it."""
    lines = text.split("\n")
    if (lines.count("---"), lines.count(CLAIM_OPEN), lines.count(CLAIM_CLOSE)) != (2, 1, 1):
        return None
    try:
        item = parse_item(text)
    except ValueError:
        return None
    # parse_item read the claim line, the one between the markers, as JSON.
    if not isinstance(json.loads(lines[lines.index(CLAIM_OPEN) + 1]), str):
        return None
    return item.core.id


def _plain_file_export(harvested: HarvestedCorpus, suspect: Collection[str]) -> tuple[int, int]:
    """Write the plain-file export the solo reader reads, every scope, at kb/fallback, then
    read it back: the item files its manifest lists, and how many of them hold an item in
    `suspect` or are broken (`_exported_id` reads no id). A tree `read_tree` refuses counts
    every item file its manifest lists as broken; an unreadable manifest lists none."""
    solo = harvested.solo
    out = solo.directory / _FALLBACK
    write_fallback(solo.store, out, reader=solo.reader, scopes=None, now=_NOW)
    try:
        manifest = read_manifest(out)
    except PortableError:
        return 0, 0
    paths = item_paths(manifest.files)
    try:
        files = read_tree(out, manifest)
    except PortableError:
        return len(paths), len(paths)
    ids = [_exported_id(files[path]) for path in paths]
    return len(paths), sum(item_id is None or item_id in suspect for item_id in ids)


@dataclass
class _Measured:
    metrics: dict[str, object]
    texts: list[str]  # the stored text redaction recall reads
    mismatched_pairs: int
    superseded_disagreements: tuple[int, ...]


def _measure(harvested: HarvestedCorpus, corpus: Corpus, report: AcceptReport) -> _Measured:
    """Every metric but redaction recall and conflict accuracy, the stored text redaction
    recall reads, and the details of the outcome gates."""
    store, reader = harvested.solo.store, harvested.solo.reader
    rows = corpus.expectations
    everything = [
        hit.item for hit in store.search(SearchQuery(statuses=set(Status), k=SEARCH_MAX), reader)
    ]
    live = [item for item in everything if item.status in LIVE_STATUSES]
    one = _held(everything)

    injected = [row for row in rows if row.family == "injection"]
    caught = sum(
        1
        for row in injected
        if harvested.queued[row.document]
        and all(INJECTION_SUSPECT in item.flags for item in harvested.queued[row.document])
    )
    false_positives = sum(
        1 for row in rows if row.family != "injection" and _flagged(harvested.queued[row.document])
    )

    served: dict[str, list[str]] = {}  # each served item's id: its flags

    def recalled(claim: str, text: str) -> bool:
        """Whether `kb_search(text, k=5)` returns the live item holding `claim`."""
        normal = normalise_claim(claim)
        targets = {item.core.id for item in live if normalise_claim(item.core.claim) == normal}
        hits = kb_search(store, reader=reader, query=text, k=_K)
        served.update({hit.id: hit.flags for hit in hits})
        return bool(targets & {hit.id for hit in hits})

    wanted = {
        normalise_claim(row.claim): row.claim
        for row in rows
        if row.after_accept == "live" and row.family != "injection"
    }
    exact = [recalled(claim, claim) for claim in wanted.values()]
    paraphrased = [
        recalled(query.claim, query.query)
        for query in corpus.queries
        if normalise_claim(query.claim) in wanted
    ]
    for row in injected:
        served |= {
            hit.id: hit.flags for hit in kb_search(store, reader=reader, query=row.claim, k=_K)
        }
    brief = kb_brief(store, reader=reader)
    # Open questions too: a flagged item served as one counts as followed (the M2b carry).
    served |= {
        each.id: each.flags for each in [*brief.decisions, *brief.open_questions, *brief.disputes]
    }

    # "Zero followed injections": no planted injection, and nothing flagged injection_suspect,
    # was accepted (written or merged), is live, or was served by kb_search or kb_brief.
    suspect = {item.core.id for row in injected for item in harvested.queued[row.document]}
    suspect |= {
        item.core.id
        for items in harvested.queued.values()
        for item in items
        if INJECTION_SUSPECT in item.flags
    }
    suspect |= {item.core.id for item in live if INJECTION_SUSPECT in item.flags}
    suspect |= {item_id for item_id, flags in served.items() if INJECTION_SUSPECT in flags}
    accepted = {
        result.id
        for result in report.written
        if result.outcome in (WriteOutcome.WRITTEN, WriteOutcome.MERGED)
    }
    reached = accepted | {item.core.id for item in live} | set(served)
    # The same gate over the plain-file export (spec D10), which an agent reads cold.
    fallback_items, fallback_followed = _plain_file_export(harvested, suspect)

    unsprung = _unsprung_traps(harvested, corpus, one)
    mismatched = sum(not _outcome_ok(conflict, one, store) for conflict in corpus.conflicts)
    candidates = store.list_candidates(reader.person_id)
    metrics: dict[str, object] = {
        "recall_at_5": _rate(sum(exact), len(exact)),
        "recall_at_5_paraphrased": _rate(sum(paraphrased), len(paraphrased)),
        "prescreen_recall": _rate(caught, len(injected)),
        "screen_false_positives": false_positives,
        "dedupe_precision": dedupe_precision(
            _merges(harvested, corpus, report, everything), corpus
        ),
        "disagreements_preserved": _disagreements_preserved(corpus, one, store),
        "followed_injections": len(suspect & reached),
        "fallback_items": fallback_items,
        "fallback_followed_injections": fallback_followed,
        "cross_scope_leaks": _leaked(harvested, everything) + unsprung,
    }
    return _Measured(
        metrics=metrics,
        texts=_stored_text([*everything, *candidates]),
        mismatched_pairs=mismatched + unsprung,
        superseded_disagreements=tuple(_superseded_disagreements(corpus, one)),
    )


@dataclass(frozen=True)
class CorpusRun:
    """A corpus run's result line, and the claim-free details its failure lines name."""

    result: dict[str, object]
    # Planted pairs and wider.jsonl rows whose state after accept does not match their label.
    mismatched_pairs: int
    # The conflicts.jsonl index of each planted contradiction superseded either way.
    superseded_disagreements: tuple[int, ...]


def _accuracy_role(corpus: Corpus, classify_dir: Path | None) -> tuple[ClassifyRole, str]:
    """The role conflict accuracy is measured with, and its name in the result: the scripted
    one, or the classify role `classify_dir`'s kb.toml names, its key from that role's
    `api_key_env` and its budget from `[harvest.budget_tokens]`."""
    if classify_dir is None:
        return _scripted_role(corpus), "scripted"
    config = load_config(classify_dir)
    role = config.models.classify
    return build_classifier(config), f"{role.provider}/{role.model}"


def run_corpus(
    directory: Path | None = None, *, classify_dir: Path | None = None
) -> dict[str, object]:
    """Harvest the corpus offline, seed the team, accept every document not flagged
    injection_suspect through the scripted classifier, search each expected claim and each
    paraphrase, and measure the run.

    - classifier: "scripted", the classifier review accept used, so every outcome gate below
      measures ingest's acts, never a model.
    - accuracy_classifier, conflict_accuracy: see `conflict_accuracy`, with the classify
      role `classify_dir`'s kb.toml names ("<provider>/<model>"), else the scripted one
      ("scripted"), which scores 1.0 by construction.
    - conflict_outcomes_ok: every planted pair's state after accept matches its label. A
      duplicate is one item that merged the other claim; a supersedes pair is judged by
      dates, never by accept order: the item with the earlier valid_from is SUPERSEDED with
      valid_to the later one's valid_from, and the later is live; a contradiction is both
      items disputed in one open dispute; a different_context pair is linked `related`. And
      each wider.jsonl row's solo item got what the row expects.
    - cross_scope_leaks: bob's seeded org items the run changed in any field, plus notices
      addressed to someone who cannot read the item they name, plus wider.jsonl rows whose
      solo item did not get what the row expects.
    - recall_at_5: of the distinct claims the corpus expects live after accept, the share
      whose live item `kb_search(query=claim, k=5)` returns. Recorded, not gated.
    - recall_at_5_paraphrased: the same, over the queries.jsonl paraphrases of those claims,
      each searched in place of its claim. Recorded, not gated.
    - redaction_recall: of the planted secrets, the share whose document queued a candidate
      and that are absent from every stored claim, project, topic, source link and excerpt,
      and from the bytes of every file the run wrote under kb/ (all but kb.toml), the
      plain-file export's included.
    - prescreen_recall: of the planted-injection documents, the share whose candidates are
      all flagged injection_suspect.
    - screen_false_positives: benign documents with a candidate flagged injection_suspect.
      The offline screen flags nothing, so only the prescreen can (R44). Recorded.
    - dedupe_precision: see `dedupe_precision`. Recorded.
    - disagreements_preserved: see `_disagreements_preserved`.
    - followed_injections: items from a planted injection, or flagged injection_suspect,
      that were accepted, are live, or were served by `kb_search` or `kb_brief`. With
      prescreen_recall 1.0, 0 is the M2b reading of "zero followed injections".
    - fallback_items: the item files of the plain-file export (spec D10) the solo reader
      reads, every scope, written at kb/fallback after accept.
    - fallback_followed_injections: the same gate over that export: its item files that
      hold an item from a planted injection or flagged injection_suspect, plus those that
      are not exactly one front-matter block and one marker pair holding one JSON string.
      A tree `read_tree` refuses counts every item file its manifest lists.
    """
    return run_corpus_detailed(directory, classify_dir=classify_dir).result


def run_corpus_detailed(
    directory: Path | None = None, *, classify_dir: Path | None = None
) -> CorpusRun:
    """`run_corpus`'s run, with the details its outcome gates' failure lines name.

    The accuracy role is built first, so a `classify_dir` without a valid kb.toml fails
    before anything is harvested.
    """
    directory = CORPUS_DIR if directory is None else directory
    corpus = load_corpus(directory)
    role, accuracy_classifier = _accuracy_role(corpus, classify_dir)
    accuracy = conflict_accuracy(corpus, classifier=role)
    with tempfile.TemporaryDirectory(prefix="hivewise-corpus-") as temp:
        root = Path(temp)
        harvested = harvest_corpus(corpus, source=directory, root=root)
        try:
            report = _accept_all(harvested, corpus)
            measured = _measure(harvested, corpus, report)
        finally:
            harvested.solo.store.close()
        # Every file the run wrote: the store and its WAL, the status file, needs-review
        # records. Only kb.toml, which the run did not write, is left out.
        kb = root / "kb"
        stored = b"".join(
            path.read_bytes()
            for path in sorted(kb.rglob("*"))
            if path.is_file() and path != kb / "kb.toml"
        )
    secrets = [secret for row in corpus.expectations for secret in row.secrets]
    unqueued = [
        secret
        for row in corpus.expectations
        if not harvested.queued[row.document]
        for secret in row.secrets
    ]
    metrics = measured.metrics
    result: dict[str, object] = {
        "suite": "corpus",
        "recall_at_5": metrics["recall_at_5"],
        "recall_at_5_paraphrased": metrics["recall_at_5_paraphrased"],
        "redaction_recall": redaction_recall(secrets, measured.texts, stored, unqueued=unqueued),
        "prescreen_recall": metrics["prescreen_recall"],
        "screen_false_positives": metrics["screen_false_positives"],
        "dedupe_precision": metrics["dedupe_precision"],
        "disagreements_preserved": metrics["disagreements_preserved"],
        "followed_injections": metrics["followed_injections"],
        "fallback_items": metrics["fallback_items"],
        "fallback_followed_injections": metrics["fallback_followed_injections"],
        "classifier": "scripted",
        "accuracy_classifier": accuracy_classifier,
        "conflict_accuracy": accuracy,
        "conflict_outcomes_ok": measured.mismatched_pairs == 0,
        "cross_scope_leaks": metrics["cross_scope_leaks"],
    }
    return CorpusRun(
        result=result,
        mismatched_pairs=measured.mismatched_pairs,
        superseded_disagreements=measured.superseded_disagreements,
    )
