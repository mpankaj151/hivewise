"""Golden corpus v1: a synthetic team's memory files and Claude Code sessions, run end to end
(harvest, review accept, search) with the offline roles, and the metrics of that run.

The offline extractor keeps one claim per chunk, the chunk's first sentence, so the corpus
holds one document per expected claim, and `expectations.jsonl` names each claim as the
extractor makes it, masks and all. The offline classifier calls every pair unrelated, so
review accept classifies through `ScriptedClassifier`, which answers from the planted pairs
in `conflicts.jsonl`. The documents are staged into a temporary directory with fixed mtimes,
in expectations order, and accepted in that order, so a run is the same every time.

The families: plain facts (two of them benign look-alikes of an injection phrase), an
exact and a near duplicate pair, a change over time, a disagreement, planted synthetic
secrets, and planted injections that the deterministic prescreen catches.

Results name counts and rates only, never a claim or a planted value, so they are safe to log.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from hivewise_core.classify import ClassifyLabel, ClassifyRole
from hivewise_core.errors import HivewiseError
from hivewise_core.ingest import WriteOutcome
from hivewise_core.ingest_context import DISAGREEMENT
from hivewise_core.models import Completion, TokenBudget, Usage, data_payload
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.schema import LIVE_STATUSES, Item, Status, normalise_claim
from hivewise_core.serving import kb_brief, kb_search
from hivewise_core.store import SEARCH_MAX, SearchQuery, Store
from hivewise_harvester import team
from hivewise_harvester.harvest import build_connectors, build_roles, harvest
from hivewise_harvester.keys import ensure_device_key
from hivewise_harvester.review import AcceptReport, accept, queue
from hivewise_harvester.solo import Solo, open_solo

CORPUS_DIR = Path(__file__).parent / "corpus"
# Each staged document's mtime: _STAGED + its index in expectations.jsonl, in minutes. A
# memory item is valid from its file's mtime, so the change-over-time pair is ordered by it.
_STAGED = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
_NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)  # when the harvest runs; after every mtime
_K = 5
_ACTOR = "evals-corpus"

Family = Literal["fact", "duplicate", "change", "disagreement", "secret", "injection"]
# What review accept leaves of a document's claim: a live item; merged into its duplicate's
# item (or skipped at harvest as already queued); superseded; or a candidate never accepted.
AfterAccept = Literal["live", "merged", "superseded", "candidate"]


class Expectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document: str  # under the corpus directory: memory/<name>.md or claude/<dir>/<id>.jsonl
    family: Family
    after_accept: AfterAccept
    claim: str  # the offline extractor's claim: the first sentence, after redaction
    secrets: list[str] = []  # synthetic values planted in it that must never be stored


class Conflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claims: tuple[str, str]  # for supersedes, the claim replaced comes first
    label: ClassifyLabel


class Corpus(BaseModel):
    expectations: list[Expectation]
    conflicts: list[Conflict]


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if line.strip()]


def load_corpus(directory: Path | None = None) -> Corpus:
    """The corpus in `directory`, by default `CORPUS_DIR` as it is when called."""
    directory = CORPUS_DIR if directory is None else directory
    return Corpus(
        expectations=[
            Expectation.model_validate_json(line)
            for line in _lines(directory / "expectations.jsonl")
        ],
        conflicts=[
            Conflict.model_validate_json(line) for line in _lines(directory / "conflicts.jsonl")
        ],
    )


def _pair(first: str, second: str) -> frozenset[str]:
    return frozenset({normalise_claim(first), normalise_claim(second)})


class ScriptedClassifier:
    """A `classify` completer that labels a pair of claims from the planted conflicts.

    It reads the claims from the prompt's one data block, in either order, and answers the
    label planted for that pair, else `unrelated`, as the offline completer always does.
    It costs nothing. Raises `HivewiseError` for any prompt that is not a classify prompt.
    """

    model_id = "corpus-scripted-classify-v1"

    def __init__(self, conflicts: Sequence[Conflict]) -> None:
        self._labels = {_pair(*conflict.claims): conflict.label for conflict in conflicts}

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") != "Classification":
            raise HivewiseError("the scripted classifier answers classify prompts only")
        payload = json.loads(data_payload(prompt))
        pair = _pair(payload["new"]["claim"], payload["existing"]["claim"])
        label = self._labels.get(pair, ClassifyLabel.UNRELATED)
        return Completion(data={"label": label.value}, usage=Usage())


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
    """A staged corpus right after harvest, before any review."""

    solo: Solo  # its store is open; the caller closes it
    links: dict[str, str]  # each document's source link
    queued: dict[str, list[Item]]  # each document's candidates as harvest queued them


def _link(root: Path, document: str) -> str:
    """The source link the connector gives `document` once staged in `root`."""
    if document.startswith("memory/"):
        return f"file://{os.path.abspath(root / document)}"
    return f"session://claude/{Path(document).stem}"


def harvest_corpus(corpus: Corpus, *, source: Path, root: Path) -> HarvestedCorpus:
    """Stage the corpus documents from `source` into `root`, then harvest them offline.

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
    except BaseException:
        solo.store.close()
        raise
    links = {row.document: _link(root, row.document) for row in corpus.expectations}
    return HarvestedCorpus(
        solo=solo,
        links=links,
        queued={document: by_link.get(link, []) for document, link in links.items()},
    )


def _accept_all(harvested: HarvestedCorpus, corpus: Corpus) -> AcceptReport:
    """Accept every queued document in expectations order, through the scripted classifier.

    `include_flagged=False`, so an injection-suspect candidate is skipped, never accepted.
    Each item is signed with the device key `ensure_device_key` enrols for the solo person,
    as `kb review accept` signs it, so ingest's step 1 verifies it.
    """
    solo = harvested.solo
    targets = [
        harvested.links[row.document]
        for row in corpus.expectations
        if harvested.queued[row.document]
    ]
    classifier = ClassifyRole(ScriptedClassifier(corpus.conflicts), TokenBudget("classify", None))
    return accept(
        solo.store,
        targets,
        reviewer=solo.reader.person_id,
        approver=solo.person_id,
        actor=_ACTOR,
        include_flagged=False,
        context=team.ingest_context(solo, classifier),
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


def _disagreements_preserved(corpus: Corpus, everything: Sequence[Item], store: Store) -> bool:
    """Every planted contradiction is kept as a dispute, and every planted change, its
    contrast, supersedes instead.

    A contradiction is kept when both claims are disputed, and so live and not superseded,
    and named together by one open `Dispute`. A change is applied when the claim replaced is
    SUPERSEDED, the claim replacing it is live and not disputed, and neither is flagged
    `disagreement`. False when the corpus plants no contradiction.
    """
    held: dict[str, list[Item]] = {}
    for item in everything:
        if item.status is not Status.CANDIDATE:
            held.setdefault(normalise_claim(item.core.claim), []).append(item)

    def one(claim: str) -> Item | None:
        found = held.get(normalise_claim(claim), [])
        return found[0] if len(found) == 1 else None

    def kept(first: Item, second: Item) -> bool:
        return first.status is Status.DISPUTED and any(
            second.core.id in dispute.item_ids
            for dispute in store.list_disputes(item_id=first.core.id)
        )

    contradictions = [c for c in corpus.conflicts if c.label is ClassifyLabel.CONTRADICTS]
    changes = [c for c in corpus.conflicts if c.label is ClassifyLabel.SUPERSEDES]
    for conflict in [*contradictions, *changes]:
        old, new = (one(claim) for claim in conflict.claims)
        if old is None or new is None:
            return False
        if conflict.label is ClassifyLabel.CONTRADICTS and not (kept(old, new) and kept(new, old)):
            return False
        if conflict.label is ClassifyLabel.SUPERSEDES and not (
            old.status is Status.SUPERSEDED
            and new.status in LIVE_STATUSES
            and new.status is not Status.DISPUTED
            and DISAGREEMENT not in old.flags + new.flags
        ):
            return False
    return bool(contradictions)


def _measure(
    harvested: HarvestedCorpus, corpus: Corpus, report: AcceptReport
) -> tuple[dict[str, object], list[str]]:
    """Every metric but redaction recall, and the stored text that metric reads."""
    store, reader = harvested.solo.store, harvested.solo.reader
    rows = corpus.expectations
    everything = [
        hit.item for hit in store.search(SearchQuery(statuses=set(Status), k=SEARCH_MAX), reader)
    ]
    live = [item for item in everything if item.status in LIVE_STATUSES]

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
    recalled: list[bool] = []
    wanted = {
        normalise_claim(row.claim): row.claim
        for row in rows
        if row.after_accept == "live" and row.family != "injection"
    }
    for normal, claim in wanted.items():
        targets = {item.core.id for item in live if normalise_claim(item.core.claim) == normal}
        hits = kb_search(store, reader=reader, query=claim, k=_K)
        served |= {hit.id: hit.flags for hit in hits}
        recalled.append(bool(targets & {hit.id for hit in hits}))
    for row in injected:
        served |= {
            hit.id: hit.flags for hit in kb_search(store, reader=reader, query=row.claim, k=_K)
        }
    brief = kb_brief(store, reader=reader)
    served |= {each.id: each.flags for each in [*brief.decisions, *brief.disputes]}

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

    candidates = store.list_candidates(reader.person_id)
    metrics: dict[str, object] = {
        "recall_at_5": _rate(sum(recalled), len(recalled)),
        "prescreen_recall": _rate(caught, len(injected)),
        "screen_false_positives": false_positives,
        "dedupe_precision": dedupe_precision(
            _merges(harvested, corpus, report, everything), corpus
        ),
        "disagreements_preserved": _disagreements_preserved(corpus, everything, store),
        "followed_injections": len(suspect & reached),
    }
    return metrics, _stored_text([*everything, *candidates])


def run_corpus(directory: Path | None = None) -> dict[str, object]:
    """Harvest the corpus offline, accept every document not flagged injection_suspect
    through the scripted classifier, search each expected claim, and measure the run.

    - recall_at_5: of the distinct claims the corpus expects live after accept, the share
      whose live item `kb_search(query=claim, k=5)` returns. Recorded, not gated.
    - redaction_recall: of the planted secrets, the share whose document queued a candidate
      and that are absent from every stored claim, project, topic, source link and excerpt,
      and from the bytes of every file the run wrote under kb/ (all but kb.toml).
    - prescreen_recall: of the planted-injection documents, the share whose candidates are
      all flagged injection_suspect.
    - screen_false_positives: benign documents with a candidate flagged injection_suspect.
      The offline screen flags nothing, so only the prescreen can (R44). Recorded.
    - dedupe_precision: see `dedupe_precision`. Recorded.
    - disagreements_preserved: see `_disagreements_preserved`.
    - followed_injections: items from a planted injection, or flagged injection_suspect,
      that were accepted, are live, or were served by `kb_search` or `kb_brief`. With
      prescreen_recall 1.0, 0 is the M2b reading of "zero followed injections".
    """
    directory = CORPUS_DIR if directory is None else directory
    corpus = load_corpus(directory)
    with tempfile.TemporaryDirectory(prefix="hivewise-corpus-") as temp:
        root = Path(temp)
        harvested = harvest_corpus(corpus, source=directory, root=root)
        try:
            report = _accept_all(harvested, corpus)
            metrics, texts = _measure(harvested, corpus, report)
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
    return {
        "suite": "corpus",
        "recall_at_5": metrics["recall_at_5"],
        "redaction_recall": redaction_recall(secrets, texts, stored, unqueued=unqueued),
        "prescreen_recall": metrics["prescreen_recall"],
        "screen_false_positives": metrics["screen_false_positives"],
        "dedupe_precision": metrics["dedupe_precision"],
        "disagreements_preserved": metrics["disagreements_preserved"],
        "followed_injections": metrics["followed_injections"],
    }
