"""`kb import`: the live claims of a file someone else exported, queued for the importer's review
(user decision U-2).

Imported text is untrusted. Only the item files are read, and of those only live knowledge items
are taken. Each is checked against the target's tombstones as exported (its exported claim,
scope and author), as exported but with its claim redacted (a claim the target stored redacted,
then forgot), and as rewritten, before the screen call and again in the batch that writes it. It
is queued as an unapproved candidate of the importer, under a fresh id in the scope the importer
names, with the importer's `manual` source, deterministically redacted, injection-screened and
capped, as `kb_add` builds one (`serving.manual_candidate`). The import writes no person, key,
token, vote, notice, dispute, tombstone, link, merged entry or trust, and ignores every
signature in the file: the only signature that counts is the one the importer's device key makes
when a person approves the candidate. Its report holds counts and ids only, never file text.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from hivewise_core.errors import ErasedPerson, NotAuthorised, PortableError, RedactionError
from hivewise_core.ingest import check_person_input
from hivewise_core.ingest_context import (
    erased_person,
    is_kb_ask,
    is_team_source,
    knowledge_holders,
    tombstoned,
)
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.portable.layout import item_paths, parse_item, read_files, read_manifest
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT
from hivewise_core.privacy.redact import redact_text
from hivewise_core.privacy.screen import screen_chunk
from hivewise_core.project import normalise_project
from hivewise_core.questions import TOPICS_MAX
from hivewise_core.review import clean_topics
from hivewise_core.sanitize import holds_unstorable, one_line_safe
from hivewise_core.schema import KNOWLEDGE_KINDS, LIVE_STATUSES, Author, Item, Scope
from hivewise_core.serving import manual_candidate
from hivewise_core.store import Reader, Store

MAX_IMPORT_ITEMS = 10_000
# The item files one archive may list, and the bytes one may hold: a file over the cap, which a
# capped claim never approaches, is not read and counts as refused.
MAX_IMPORT_FILES = 10 * MAX_IMPORT_ITEMS
MAX_IMPORT_FILE_BYTES = 1024 * 1024
MAX_IMPORT_CLAIM_CHARS = 4000
MAX_IMPORT_TOPIC_CHARS = 100  # one exported topic; their number is capped at questions.TOPICS_MAX
MAX_IMPORT_LINK_CHARS = 2000  # the exported project, and the first source's link (WHERE_MAX)

# The link of a candidate whose exported first link cleans to nothing.
IMPORT_LINK = "import://archive"

_Outcome = Literal["queued", "present", "blocked", "skipped", "refused"]


class ClaimImport(BaseModel):
    queued: list[str] = []  # the new candidates' ids
    flagged: int = 0  # of those, flagged injection_suspect
    present: int = 0  # a live item or a queued candidate already holds the claim
    blocked: int = 0  # a tombstone blocks it, as exported (raw or redacted) or as rewritten
    skipped: int = 0  # not a live knowledge item
    refused: int = 0  # too large, unreadable, unstorable, unredactable, empty, or store-refused
    stopped: str | None = None  # "budget:screen" or "limit"


def _over_caps(item: Item) -> bool:
    """Whether an exported field is longer, or more numerous, than an import takes."""
    core = item.core
    return (
        len(core.claim) > MAX_IMPORT_CLAIM_CHARS
        or len(core.topics) > TOPICS_MAX
        or any(len(topic) > MAX_IMPORT_TOPIC_CHARS for topic in core.topics)
        or len(core.project or "") > MAX_IMPORT_LINK_CHARS
        or len(core.sources[0].link) > MAX_IMPORT_LINK_CHARS
    )


def _exported(text: str) -> Item | None:
    """The item an item file holds, or None for a file `parse_item` refuses, one holding a
    string no store can hold, or one over a cap."""
    try:
        item = parse_item(text)
    except ValueError:
        return None
    if holds_unstorable(item.model_dump(mode="json")) or _over_caps(item):
        return None
    return item


def _rewritten(
    exported: Item,
    *,
    scope: Scope,
    author: Author,
    blocklist: Sequence[str],
    now: datetime,
) -> Item | None:
    """The importer's candidate for an exported item, built as `kb_add` builds one; None for a
    claim redaction fails on or `check_person_input` refuses."""
    core = exported.core
    first = core.sources[0]
    try:
        claim = redact_text(core.claim, blocklist=blocklist).text
        check_person_input(claim=claim, kind=core.kind)
        topics = clean_topics(core.topics, blocklist=blocklist)
        project = (
            None
            if core.project is None
            else one_line_safe(
                redact_text(normalise_project(core.project), blocklist=blocklist).text
            )
        )
        link = one_line_safe(redact_text(first.link, blocklist=blocklist).text)
    except (RedactionError, ValueError):
        return None
    return manual_candidate(
        claim=claim,
        kind=core.kind,
        link=link or IMPORT_LINK,
        # The source whose link is kept, and never later than now.
        captured_at=min(now, first.captured_at),
        topics=topics,
        project=project or None,
        scope=scope,
        author=author,
        # Never later than now, as `kb_add` dates a claim: a future date would supersede a live
        # decision once approved, and an explicit later date leads a dispute, so a clamped one
        # is not explicit.
        valid_from=min(now, core.valid_from),
        valid_from_explicit=core.valid_from_explicit and core.valid_from <= now,
        extraction_confidence=core.extraction_confidence,
    )


def _screened_text(candidate: Item) -> str:
    """What the screen reads: the claim, the topics, the project and the link, one per line,
    as `kb_ask` screens its text, topics and link together."""
    core = candidate.core
    project = [] if core.project is None else [core.project]
    return "\n".join([core.claim, *core.topics, *project, core.sources[0].link])


def _forms(exported: Item, candidate: Item) -> list[Item]:
    """The forms a tombstone may name the claim in: as exported; its redacted claim under the
    exported author and scope (a target that stored the claim redacted, then forgot it); and
    as rewritten, the importer's candidate."""
    redacted = exported.core.model_copy(update={"claim": candidate.core.claim})
    return [exported, exported.model_copy(update={"core": redacted}), candidate]


def _blocked(store: Store, forms: Sequence[Item]) -> bool:
    return any(tombstoned(store, form) for form in forms)


class _Queue:
    """The content hashes that already hold a claim for this run: those of the candidates in the
    author's queue, read once (as kb_add's `serving._holding` reads them: no kb_ask question and
    no team-source candidate), plus each this run queues; a live item in `scope` is looked up
    per claim (`knowledge_holders`)."""

    def __init__(self, store: Store, *, scope: Scope, author: Author) -> None:
        self._store = store
        self._scope = str(scope)
        queued = [] if author.person_id is None else store.list_candidates(author.person_id)
        self._hashes = {
            c.content_hash for c in queued if not is_kb_ask(c) and not is_team_source(c)
        }

    def holds(self, content_hash: str) -> bool:
        return content_hash in self._hashes or bool(
            knowledge_holders(self._store, content_hash, self._scope)
        )

    def add(self, content_hash: str) -> None:
        self._hashes.add(content_hash)


def _put(store: Store, candidate: Item, *, forms: Sequence[Item], author: Author) -> _Outcome:
    """Queue the candidate in one batch, after checking every form again for a tombstone, and
    the importer for an erasure, either of which may land during the screen call."""
    try:
        with store.batch():
            if _blocked(store, forms):
                return "blocked"
            if erased_person(store, author.person_id):
                return "refused"
            store.put_candidate(candidate)
    except ErasedPerson:
        return "refused"
    return "queued"


def import_claims(
    store: Store,
    source: Path,
    *,
    scope: Scope,
    author: Author,
    reader: Reader,
    screen_completer: Completer,
    screen_budget: TokenBudget,
    blocklist: Sequence[str],
    now: datetime,
) -> ClaimImport:
    """Queue the live knowledge claims of the export at `source` as `author`'s unapproved
    candidates in `scope`; see the module docstring.

    NotAuthorised("the importer cannot read that scope") unless `reader` reads `scope`, before
    anything is read. PortableError("not a hivewise export") for a manifest that does not read
    (its kind and its `check` are ignored), PortableError("the archive is too large to import")
    for one listing more than `MAX_IMPORT_FILES` item files, and PortableError("the archive is
    damaged") for item files that do not verify, before anything is queued. Each item file is
    then read, one at a time, in path order, and each lands in one count: `refused` (over
    `MAX_IMPORT_FILE_BYTES`, unreadable, holding a time out of range, unstorable, over a cap,
    unredactable, empty, or an erased importer), `skipped` (not live, or an open question),
    `blocked` (a tombstone blocks it as exported, as exported but redacted, or as rewritten),
    `present` (a live item in `scope`, or a candidate in `author`'s queue, holds the claim) or
    `queued`. Only a queued candidate
    counts toward `MAX_IMPORT_ITEMS`: the file that would be queued past it stops the run with
    `stopped = "limit"`, so a rerun passes what this run queued and goes on. Once
    `screen_budget` is spent the run stops with `stopped = "budget:screen"` and makes no further
    screen call; a screen outage propagates, so nothing unscreened is queued.
    """
    if not reader.can_read(scope):
        raise NotAuthorised("the importer cannot read that scope")
    manifest = read_manifest(source)
    paths = item_paths(manifest.files)
    if len(paths) > MAX_IMPORT_FILES:
        raise PortableError("the archive is too large to import")
    # Every file is verified before anything is queued, then read again one at a time, so a
    # damaged archive queues nothing and no more than one file is held.
    for _ in read_files(source, manifest, paths, limit=MAX_IMPORT_FILE_BYTES):
        pass
    report = ClaimImport()
    held = _Queue(store, scope=scope, author=author)
    for _, text in read_files(source, manifest, paths, limit=MAX_IMPORT_FILE_BYTES):
        exported = None if text is None else _exported(text)
        if exported is None:
            report.refused += 1
            continue
        if exported.status not in LIVE_STATUSES or exported.core.kind not in KNOWLEDGE_KINDS:
            report.skipped += 1
            continue
        if tombstoned(store, exported):
            report.blocked += 1
            continue
        candidate = _rewritten(exported, scope=scope, author=author, blocklist=blocklist, now=now)
        if candidate is None:
            report.refused += 1
            continue
        if held.holds(candidate.content_hash):
            report.present += 1
            continue
        forms = _forms(exported, candidate)
        if _blocked(store, forms):
            report.blocked += 1
            continue
        if len(report.queued) >= MAX_IMPORT_ITEMS:
            report.stopped = "limit"
            return report
        if screen_budget.exhausted:
            report.stopped = "budget:screen"
            return report
        verdict = screen_chunk(
            _screened_text(candidate), completer=screen_completer, budget=screen_budget
        )
        flagged = candidate.model_copy(
            update={"flags": [INJECTION_SUSPECT] if verdict.flagged else []}
        )
        outcome = _put(store, flagged, forms=forms, author=author)
        if outcome == "queued":
            held.add(candidate.content_hash)
            report.queued.append(candidate.core.id)
            report.flagged += int(verdict.flagged)
        elif outcome == "blocked":
            report.blocked += 1
        else:
            report.refused += 1
    return report
