"""Team sources: the owner's opt-in and opt-out, the one readiness check, and who reviews.

A source named in `[[sources]]` runs only while the owner's opt-in stands (spec D24). The
opt-in is a stored `SourceState` holding a digest of what the owner saw: the source's table,
less its schedule, and where every model role that sees its text sends it. A change to
either voids the opt-in until the owner opts in again (`source_ready`).

Who reviews a source's candidates: a person both its stored state and its current
`[[sources]]` table name as owner or delegate, while they read its scope
(`sources_reviewed_by`). A linked speaker is a candidate's author, never its reviewer.

The server's harvest loop (`harvest_source`) runs one source: it fetches from the stored
cursor, runs each document through the team pipeline, and queues what it gives. The opt-in
is checked again before each document reaches a model and inside each queue batch, so an
opt-out or a lost scope during a run stops it before the next model call and queues
nothing more. A batch's cursor is stored only after its candidates are written
(at-least-once); a refetched document queues nothing twice. A failure is the source's own:
it pauses the source with backoff and blocks no other source.

This module imports nothing from `ingest`, `review` or `serving`, which import it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, NoReturn
from urllib.parse import urlsplit

from pydantic import BaseModel

from hivewise_core.config import ModelsConfig, SourceConfig
from hivewise_core.connectors import TEAM_KINDS, Connector, Document, document_key
from hivewise_core.errors import (
    BudgetExhausted,
    HivewiseError,
    NotAuthorised,
    NotFound,
    StoreError,
    failure_reason,
    fixed_message,
)
from hivewise_core.ingest_context import (
    audit,
    erased_person,
    knowledge_holders,
    recall_for_item,
    source_harvester_id,
    source_name,
    tombstoned,
)
from hivewise_core.privacy.bounds import DocumentTooLarge
from hivewise_core.privacy.pipeline import DocumentResult, PipelineConfig, Roles, run_team_document
from hivewise_core.records import NeedsReviewChunk, Person, SourceState
from hivewise_core.schema import Item, Scope, new_item_id
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store, authored_by, normalised_names

# Every model role that sees a team source's text: extract, redact and screen in the
# harvest, embed when a candidate is stored, classify at ingest, answer when an accepted item
# is cited.
SOURCE_TEXT_ROLES = ("extract", "redact", "screen", "embed", "classify", "answer")

# What a base URL urlsplit cannot read hashes as, so its text never enters the digest.
_INVALID_URL = "(invalid url)"

logger = logging.getLogger(__name__)

NOT_THE_OWNER = "not the source's owner"
SOURCE_CHANGED = "the source changed; read it again"


def _reduced_url(url: str) -> str:
    """Where `url` sends text: scheme, host, port and path, with no user info, query or
    fragment, so no credential a URL holds enters the digest."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return _INVALID_URL
    host = "" if parts.hostname is None else parts.hostname
    return f"{parts.scheme}://{host}:{'' if port is None else port}{parts.path}"


def source_digest(config: SourceConfig, models: ModelsConfig) -> str:
    """The SHA-256 hex of what an owner opts in to: the source's table less its schedule,
    and each text role's provider, model and reduced base URL.

    A schedule change, a key's env var name, a URL's user info, query or fragment, or an
    output limit voids nothing; any other change to the table, or a role's provider, model,
    host, port or path, does.
    """
    roles = {}
    for role in SOURCE_TEXT_ROLES:
        settings = getattr(models, role)
        roles[role] = {
            "provider": settings.provider,
            "model": settings.model,
            "base_url": _reduced_url(settings.base_url),
        }
    seen = {"source": config.model_dump(exclude={"every_minutes"}), "models": roles}
    text = json.dumps(seen, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def opt_in(
    store: Store,
    config: SourceConfig,
    *,
    models: ModelsConfig,
    person_id: str,
    graph: ScopeGraph,
    now: datetime,
    actor: str,
    digest: str | None = None,
) -> SourceState:
    """Opt the source in as its owner, who must read its scope; the state as stored.

    Anyone else is audited `refused_opt_in`, outside any batch, then refused
    (`NotAuthorised`). A `digest` the owner read that is no longer the source's raises
    `StoreError` before anything is written. One batch then writes the state, its run counts
    kept and its schedule and failures reset, deletes every needs-review chunk of the source
    harvested under another scope, and audits `source_opted_in`. Both audit rows name the
    source as their related_id, never an item.
    """
    if person_id != config.owner or person_id not in graph.readers_of(config.scope):
        audit(
            store,
            action="refused_opt_in",
            item_id=None,
            related_id=config.name,
            actor=actor,
            now=now,
        )
        raise NotAuthorised(NOT_THE_OWNER)
    current = source_digest(config, models)
    if digest is not None and digest != current:
        raise StoreError(SOURCE_CHANGED)
    opted = {
        "scope": config.scope,
        "owner": config.owner,
        "delegate": config.delegate,
        "digest": current,
        "opted_in_at": now,
        "paused": None,
        "failures": 0,
        "next_run": None,
    }
    with store.batch():
        stored = store.get_source_state(config.name)
        state = (
            SourceState.build(name=config.name, **opted)
            if stored is None
            else stored.replace(**opted)
        )
        store.put_source_state(state, actor=actor)
        for chunk in store.list_needs_review(config.name):
            if chunk.scope != config.scope:
                store.delete_needs_review(chunk.id, actor=actor)
        audit(
            store,
            action="source_opted_in",
            item_id=None,
            related_id=config.name,
            actor=actor,
            now=now,
        )
    return state


def opt_out(
    store: Store,
    name: str,
    *,
    person_id: str,
    graph: ScopeGraph,
    now: datetime,
    actor: str,
) -> SourceState:
    """Withdraw the source's opt-in as its stored owner or an admin; the state as stored.

    No stored state is `NotFound`. Anyone else is audited `refused_opt_out`, outside any
    batch, then refused (`NotAuthorised`). One batch then reads the state again and checks
    the owner again: a new owner's opt-in committed since the first read makes it write
    nothing, and the refusal is audited and raised after it, exactly as the first. Else
    that batch clears the opt-in and the next run, discards every candidate of the source
    not yet written, approved or not, deletes every expired item of it and every
    needs-review chunk of it in any scope, recalls every message naming a candidate or item
    it removes (`recall_for_item`, ruling J-1), and audits `source_opted_out`, both audit
    rows naming the source as their related_id. Items already accepted stay served.
    """
    state = store.get_source_state(name)
    if state is None:
        raise NotFound(name)
    if not _may_opt_out(state, person_id, graph):
        _refuse_opt_out(store, name, now=now, actor=actor)
    harvester_ids = [source_harvester_id(name)]
    withdrawn: SourceState | None = None  # None: refused on the second read
    with store.batch():
        current = store.get_source_state(name)
        if current is None:
            raise NotFound(name)
        if _may_opt_out(current, person_id, graph):
            withdrawn = current.replace(opted_in_at=None, next_run=None)
            store.put_source_state(withdrawn, actor=actor)
            # Core checks that serve nothing list with reader=None: these rows are discarded.
            for candidate in store.list_candidates(None, harvester_ids=harvester_ids):
                store.discard_candidate(candidate.core.id, actor=actor)
                recall_for_item(store, candidate.core.id, now=now, actor=actor)
            for item in store.list_expired(harvester_ids, reader=None):
                store.delete_item(item.core.id, actor=actor)
                recall_for_item(store, item.core.id, now=now, actor=actor)
            for chunk in store.list_needs_review(name):
                store.delete_needs_review(chunk.id, actor=actor)
            audit(
                store,
                action="source_opted_out",
                item_id=None,
                related_id=name,
                actor=actor,
                now=now,
            )
    if withdrawn is None:
        _refuse_opt_out(store, name, now=now, actor=actor)
    return withdrawn


def _may_opt_out(state: SourceState, person_id: str, graph: ScopeGraph) -> bool:
    """Whether `person_id` is the state's stored owner or an admin."""
    return person_id == state.owner or graph.is_admin(person_id)


def _refuse_opt_out(store: Store, name: str, *, now: datetime, actor: str) -> NoReturn:
    """Audit `refused_opt_out`, outside any batch, and refuse as `opt_out` refuses anyone
    but the owner or an admin."""
    audit(store, action="refused_opt_out", item_id=None, related_id=name, actor=actor, now=now)
    raise NotAuthorised(NOT_THE_OWNER)


def source_ready(
    config: SourceConfig,
    state: SourceState | None,
    *,
    models: ModelsConfig,
    graph: ScopeGraph,
) -> str | None:
    """Why the source may not send its text to a model now, or None when it may: the first
    of `not_opted_in`, `config_changed` (the digest differs) and `owner_cannot_read_scope`."""
    if state is None or state.opted_in_at is None:
        return "not_opted_in"
    if state.digest != source_digest(config, models):
        return "config_changed"
    if config.owner not in graph.readers_of(config.scope):
        return "owner_cannot_read_scope"
    return None


def source_consent(
    store: Store,
    name: str,
    *,
    configs: Sequence[SourceConfig],
    models: ModelsConfig,
    graph: ScopeGraph,
) -> str | None:
    """`source_ready` for the source by name: `not_configured` when no config has it. The
    one readiness check for ingest's step 1 and an accept."""
    config = next((each for each in configs if each.name == name), None)
    if config is None:
        return "not_configured"
    return source_ready(config, store.get_source_state(name), models=models, graph=graph)


def sources_reviewed_by(
    store: Store,
    person_id: str,
    *,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
) -> list[SourceState]:
    """The opted-in sources the person reviews, by name: both the stored state and the
    config of the same name name them as owner or delegate, and they read its scope.

    A state no config names gives no reviewer. Digests are not compared: a queue whose
    opt-in is void is still listed to a person the config still names.
    """
    by_name = {config.name: config for config in configs}
    reviewed = []
    for state in store.list_source_states():
        config = by_name.get(state.name)
        if state.opted_in_at is None or config is None:
            continue
        named = person_id in (state.owner, state.delegate)
        configured = person_id in (config.owner, config.delegate)
        if named and configured and person_id in graph.readers_of(state.scope):
            reviewed.append(state)
    return reviewed


def reviews_candidate(item: Item, states: Sequence[SourceState]) -> bool:
    """Whether the item is a team-source candidate of one of `states`, in its scope."""
    name = source_name(item)
    if name is None:
        return False
    scope = str(item.core.scope)
    return any(state.name == name and state.scope == scope for state in states)


# How core builds a connector of each type from its `[[sources]]` table: none. Core cannot
# import the connectors package, so the worker passes its own `builders`, adding the team
# connectors (`hivewise_connectors.team`). A source whose type no builder knows is paused.
CONNECTOR_BUILDERS: dict[str, Callable[[SourceConfig], Connector]] = {}


def build_connectors(
    sources: Sequence[SourceConfig],
    builders: Mapping[str, Callable[[SourceConfig], Connector]] | None = None,
    *,
    failures: dict[str, str] | None = None,
) -> dict[str, Connector]:
    """A connector for each source whose type `builders` (`CONNECTOR_BUILDERS` when None)
    knows, by source name. A builder that raises `HivewiseError` (a missing option or
    credential, say) leaves its source out; the worker then pauses it. Its reason,
    `config:<the builder's fixed message>` (`config:slack:channel`), or `config:<Type>` for a
    message outside the vocabulary (final review I-2), is logged with the source's name and
    put in `failures` when given."""
    known = CONNECTOR_BUILDERS if builders is None else builders
    built: dict[str, Connector] = {}
    for config in sources:
        builder = known.get(config.connector)
        if builder is None:
            continue
        try:
            built[config.name] = builder(config)
        except HivewiseError as exc:
            reason = f"config:{fixed_message(exc) or type(exc).__name__}"
            logger.warning("%s: connector not built: %s", config.name, reason)
            if failures is not None:
                failures[config.name] = reason
    return built


# A failed run waits at most this long before its next.
MAX_BACKOFF = timedelta(hours=24)


class SourceRun(BaseModel):
    """What one run of a source did, and why it stopped short (None when it did not)."""

    name: str
    documents: int = 0
    queued: int = 0
    skipped_known: int = 0
    needs_review: int = 0
    # Items the connector skipped, documents core refused (DocumentTooLarge), and candidates
    # of a person erased while their document was in flight: seen, passed.
    ignored: int = 0
    # The most files one fetch of the run could not read, each tried again next run.
    retrying: int = 0
    stopped: str | None = None


def backoff(every: timedelta, failures: int) -> timedelta:
    """How long a source waits after its `failures`-th consecutive failed run."""
    factor: int = 2 ** min(failures, 10)
    return min(every * factor, MAX_BACKOFF)


def pause_source(store: Store, name: str, reason: str, *, actor: str) -> SourceState | None:
    """Mark the source paused for `reason`; the state as it then stands, or None with no state.

    One batch reads the state and writes it with only `paused` changed, so an opt-out or an
    opt-in committed meanwhile survives. A state already paused for `reason` is not written.
    """
    with store.batch():
        state = store.get_source_state(name)
        if state is None or state.paused == reason:
            return state
        paused = state.replace(paused=reason)
        store.put_source_state(paused, actor=actor)
    return paused


@dataclass(frozen=True)
class _Stop:
    """Why a run stopped. `kind` decides what the end-of-run write does: a `ready` stop (the
    opt-in no longer stands) and a `budget` stop are no failure. `resumable` is a stop in the
    pipeline or in a queue batch after which the cursor may move past the documents already
    queued (R47, ruling T6-1); a `ready` stop never is, since nothing more may be fetched."""

    reason: str
    kind: Literal["ready", "budget", "failure"] = "failure"
    resumable: bool = False


def stop_unready(
    store: Store,
    config: SourceConfig,
    *,
    models: ModelsConfig,
    graph: ScopeGraph,
    actor: str = "worker",
    log: Callable[[str], None] = lambda _: None,
) -> SourceRun | None:
    """None when the source is ready (`source_ready` over its stored state); else pause it
    with the reason, log one line naming the source and the reason, and return the run
    stopped there. `harvest_source`'s first step; the worker asks it before it builds any
    model role, so a source that will not run builds no client (final review M-3)."""
    reason = source_ready(config, store.get_source_state(config.name), models=models, graph=graph)
    if reason is None:
        return None
    pause_source(store, config.name, reason, actor=actor)
    log(f"{config.name}: not run, {reason}")
    return SourceRun(name=config.name, stopped=reason)


def harvest_source(
    store: Store,
    config: SourceConfig,
    connector: Connector,
    *,
    models: ModelsConfig,
    roles: Roles,
    pipeline: PipelineConfig,
    graph: ScopeGraph,
    now: datetime,
    limit: int = 5,
    actor: str = "worker",
    log: Callable[[str], None] = lambda _: None,
) -> SourceRun:
    """Run one team source: fetch from its cursor, run each document through the team
    pipeline, queue its candidates and needs-review chunks, and record the run's health.

    Opens batches, so it is never called inside one. `graph` serves the first readiness
    check only; every later one reads membership from the store as it then is. `models` is
    the config `roles` was built from, and `roles` is built for this call alone, so its
    budgets' spend is this run's. A source that is not ready is paused, and nothing is
    fetched or recorded but the pause. A log line names document keys, chunk indexes,
    counts and type names only.
    """
    unready = stop_unready(store, config, models=models, graph=graph, actor=actor, log=log)
    if unready is not None:
        return unready
    work = _SourceHarvest(
        store=store,
        config=config,
        connector=connector,
        models=models,
        roles=roles,
        pipeline=pipeline,
        now=now,
        limit=limit,
        actor=actor,
        log=log,
    )
    try:
        work.fetch_all()
    except HivewiseError as exc:
        # A store call outside a queue batch failed: the source's own failure, by type.
        work.stop_with(_Stop(f"store:{type(exc).__name__}"))
    except Exception as exc:
        work.stop_with(_Stop(f"error:{type(exc).__name__}"))
    work.record_state()
    return work.run


@dataclass
class _SourceHarvest:
    store: Store
    config: SourceConfig
    connector: Connector
    models: ModelsConfig
    roles: Roles
    pipeline: PipelineConfig
    now: datetime
    limit: int
    actor: str
    log: Callable[[str], None]
    run: SourceRun = field(init=False)
    stop: _Stop | None = None
    dropped_chunks: int = 0
    flagged_chunks: int = 0
    # Every content hash this run has queued.
    queued_hashes: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.run = SourceRun(name=self.config.name)

    @property
    def harvester_id(self) -> str:
        return source_harvester_id(self.config.name)

    def stop_with(self, stop: _Stop, doc: Document | None = None) -> None:
        self.stop = stop
        self.run.stopped = stop.reason
        where = "" if doc is None else f" at {document_key(doc.link)}"
        self.log(f"{self.config.name}: stopped{where}, {stop.reason}")

    def fetch_all(self) -> None:
        """Fetch batches from the stored cursor until one is empty or the run stops."""
        scope = self.config.scope
        state = self.store.get_cursor(self.harvester_id, scope)
        cursor = None if state is None else state.cursor
        while True:
            try:
                batch = self.connector.fetch_since(cursor, now=self.now, limit=self.limit)
            except Exception as exc:
                # A ConnectorError keeps its fixed word (final review I-2); else the type.
                self.stop_with(_Stop(f"source:{failure_reason(exc)}"))
                return
            # What the connector skipped (ruling RF5-2); `_advance_past`'s refetch adds nothing.
            self.run.ignored += batch.ignored
            # Each fetch meets the same unreadable files again, so the run keeps the most.
            self.run.retrying = max(self.run.retrying, batch.retrying)
            for k, doc in enumerate(batch.documents):
                stop = self._document(doc)
                if stop is not None:
                    self.stop_with(stop, doc)
                    if k > 0 and stop.resumable:
                        self._advance_past(cursor, batch.documents[:k])
                    return
            next_cursor = batch.next_cursor
            if batch.documents and next_cursor in (None, cursor):
                # Fetching again would serve the same documents, for ever.
                self.stop_with(_Stop("source:cursor-did-not-move"))
                return
            # A batch with no documents can still move a cursor, as the member loop allows.
            if next_cursor is not None and next_cursor != cursor:
                self.store.set_cursor(self.harvester_id, scope, next_cursor)
            cursor = next_cursor
            if not batch.documents:
                return

    def _ready(self, persons: Sequence[Person]) -> str | None:
        """`source_ready` against the stored state as it is now and `persons`' membership."""
        return source_ready(
            self.config,
            self.store.get_source_state(self.config.name),
            models=self.models,
            graph=ScopeGraph.from_persons(persons),
        )

    def _document(self, doc: Document) -> _Stop | None:
        """Run one document through the pipeline and queue what it gives; why to stop, or
        None.

        A document core refuses as too large (`DocumentTooLarge`, ruling RF3-5) is no stop:
        it is passed, counted in `SourceRun.ignored` and logged by the type alone, with no
        audit row, so the batch goes on and its cursor is stored past it. It is not served
        again until its source item changes."""
        persons = self.store.list_persons()
        reason = self._ready(persons)
        if reason is not None:
            return _Stop(reason, kind="ready")
        if doc.kind not in TEAM_KINDS:
            return _Stop("source:not_a_team_document")
        try:
            result = run_team_document(
                doc,
                roles=self.roles,
                config=self.pipeline,
                scope=Scope.parse(self.config.scope),
                harvester_id=self.harvester_id,
                fallback_name=self.config.name,
                persons=persons,
                now=self.now,
                excerpts=self.config.excerpts,
                log=self.log,
            )
        except DocumentTooLarge:
            self.log(f"{self.config.name}: passed a document, DocumentTooLarge")
            self.run.ignored += 1
            return None
        except BudgetExhausted as exc:
            return _Stop(f"budget:{exc.role}", kind="budget", resumable=True)
        except HivewiseError as exc:
            return _Stop(f"model:{type(exc).__name__}", resumable=True)
        except Exception as exc:
            # A pydantic ValidationError from build_candidate, a provider client's own error:
            # the type only, never its message.
            return _Stop(f"error:{type(exc).__name__}", resumable=True)
        return self._queue(result, persons)

    def _queue(self, result: DocumentResult, persons: Sequence[Person]) -> _Stop | None:
        """One batch: the readiness check again, then each candidate not yet known and each
        extraction failure not yet kept. A stop writes nothing. A `store:` or `error:` stop is
        resumable (ruling T6-1): the documents queued before this one reach no model again.
        `persons` is what `_document` read before the pipeline's model calls; a candidate of
        one of them erased since is not put and counts in `SourceRun.ignored`."""
        try:
            with self.store.batch():
                reason = self._ready(self.store.list_persons())
                if reason is not None:
                    return _Stop(reason, kind="ready")
                queued, skipped, erased, added = self._put_candidates(result, persons)
                self._put_failures(result)
        except HivewiseError as exc:
            return _Stop(f"store:{type(exc).__name__}", resumable=True)
        except Exception as exc:
            return _Stop(f"error:{type(exc).__name__}", resumable=True)
        self.queued_hashes |= added
        for failure in result.failures:
            self.log(f"needs review: {document_key(failure.link)} chunk {failure.chunk_index}")
        self.run.documents += 1
        self.run.queued += queued
        self.run.skipped_known += skipped
        self.run.ignored += erased
        self.run.needs_review += len(result.failures)
        self.dropped_chunks += result.dropped_chunks
        self.flagged_chunks += result.flagged_chunks
        return None

    def _put_candidates(
        self, result: DocumentResult, persons: Sequence[Person]
    ) -> tuple[int, int, int, set[str]]:
        """Put each candidate whose claim is not queued, live or forgotten, and whose author
        was not erased while the document was in flight: (queued, skipped, erased, the hashes
        queued).

        A candidate is erased, and not put, when its author's person is erased, or when its
        author is unlinked and named by a confirmed speaker name of one of `persons` (read
        before the model calls) who is erased now: once the Person record is gone, nothing
        stored holds those names, and the store's guard has no id to refuse.
        """
        scope = self.config.scope
        # A core check that serves nothing: listed with reader=None.
        known = {
            item.content_hash
            for item in self.store.list_candidates(None, harvester_ids=[self.harvester_id])
        }
        known |= self.queued_hashes
        # One erased-set lookup per person whose speaker names hold an unlinked author's name.
        spoken = normalised_names(
            candidate.core.author.display_name
            for candidate in result.candidates
            if candidate.core.author.person_id is None
        )
        named = [
            (person.person_id, names)
            for person in persons
            if (names := normalised_names(person.identities.speaker_names)) & spoken
        ]
        gone = [(person_id, names) for person_id, names in named if self.store.is_erased(person_id)]
        added: set[str] = set()
        queued = skipped = erased = 0
        for candidate in result.candidates:
            author = candidate.core.author
            if erased_person(self.store, author.person_id) or (
                author.person_id is None
                and any(authored_by(author, person_id, names) for person_id, names in gone)
            ):
                erased += 1
                continue
            content_hash = candidate.content_hash
            if (
                content_hash in known
                or knowledge_holders(self.store, content_hash, scope)
                or tombstoned(self.store, candidate)
            ):
                skipped += 1
                continue
            self.store.put_candidate(candidate)
            known.add(content_hash)
            added.add(content_hash)
            queued += 1
        return queued, skipped, erased, added

    def _put_failures(self, result: DocumentResult) -> None:
        """Keep each extraction failure in the needs-review bucket once per link, chunk and
        scope: a chunk kept under an older scope never stands in for this one."""
        scope = self.config.scope
        kept = {
            (chunk.link, chunk.chunk_index, chunk.scope)
            for chunk in self.store.list_needs_review(self.config.name)
        }
        for failure in result.failures:
            key = (failure.link, failure.chunk_index, scope)
            if key in kept:
                continue
            chunk = NeedsReviewChunk(
                id=new_item_id(),
                source=self.config.name,
                scope=scope,
                link=failure.link,
                chunk_index=failure.chunk_index,
                text=failure.text,
                error=failure.error,
                flagged=failure.flagged,
                created_at=self.now,
            )
            self.store.put_needs_review(chunk, actor=self.actor)
            kept.add(key)

    def _advance_past(self, cursor: str | None, queued: Sequence[Document]) -> None:
        """After a stop, store the cursor just past `queued`, the batch's documents fully
        queued before it (ruling R47): only when the connector, asked again from `cursor`
        for that many, serves those same documents by link and a cursor that moved."""
        try:
            again = self.connector.fetch_since(cursor, now=self.now, limit=len(queued))
        except Exception:
            return
        same = [d.link for d in again.documents] == [d.link for d in queued]
        if not same or again.next_cursor is None or again.next_cursor == cursor:
            return
        self.store.set_cursor(self.harvester_id, self.config.scope, again.next_cursor)
        self.log(
            f"{self.config.name}: cursor advanced past {len(queued)} queued documents after stop"
        )

    def record_state(self) -> None:
        """One batch: the stored state read again, with only its run fields changed, so the
        write never undoes an opt-out made during the run. A state with no opt-in keeps its
        `next_run` as `opt_out` left it: a source no one has opted in is never scheduled."""
        every = timedelta(minutes=self.config.every_minutes)
        with self.store.batch():
            stored = self.store.get_source_state(self.config.name)
            if stored is None:
                return
            spend = dict(stored.spend)
            for role, budget in self.roles.budgets.items():
                spend[role] = spend.get(role, 0) + budget.spent
            fields: dict[str, object] = {
                "last_run": self.now,
                "documents": stored.documents + self.run.documents,
                "candidates": stored.candidates + self.run.queued,
                "skipped_known": stored.skipped_known + self.run.skipped_known,
                "needs_review": stored.needs_review + self.run.needs_review,
                "dropped_chunks": stored.dropped_chunks + self.dropped_chunks,
                "flagged_chunks": stored.flagged_chunks + self.flagged_chunks,
                "spend": spend,
                "last_ignored": self.run.ignored,
                "last_retrying": self.run.retrying,
            }
            stop = self.stop
            if stop is None:
                fields |= {
                    "failures": 0,
                    "paused": None,
                    "last_ok": self.now,
                    "next_run": self.now + every,
                }
            elif stop.kind == "ready":
                fields["paused"] = stop.reason
            elif stop.kind == "budget":
                fields |= {"paused": stop.reason, "next_run": self.now + every}
            else:
                failures = stored.failures + 1
                fields |= {
                    "failures": failures,
                    "paused": stop.reason,
                    "next_run": self.now + backoff(every, failures),
                }
            if stored.opted_in_at is None:
                fields.pop("next_run", None)
            self.store.put_source_state(stored.replace(**fields), actor=self.actor)


def needs_review_for(
    store: Store,
    person_id: str,
    *,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
) -> list[NeedsReviewChunk]:
    """The needs-review chunks the person reviews, by source name and then as
    `list_needs_review` orders them: of each source they review (`sources_reviewed_by`),
    the chunks whose scope is both the stored state's and the current config's. A chunk
    harvested under an older scope of its source is shown to no one."""
    by_name = {config.name: config for config in configs}
    reader = graph.reader(person_id)
    chunks: list[NeedsReviewChunk] = []
    for state in sources_reviewed_by(store, person_id, configs=configs, graph=graph):
        config = by_name[state.name]
        chunks.extend(
            chunk
            for chunk in store.list_needs_review(state.name, reader=reader)
            if chunk.scope == state.scope and chunk.scope == config.scope
        )
    return chunks


def dismiss_needs_review(
    store: Store,
    chunk_id: str,
    *,
    person_id: str,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
    actor: str,
) -> bool:
    """Delete a chunk the person reviews (`needs_review_for`) and True; False, with nothing
    written, for any other id. The check and the delete are one batch."""
    with store.batch():
        shown = needs_review_for(store, person_id, configs=configs, graph=graph)
        if all(chunk.id != chunk_id for chunk in shown):
            return False
        store.delete_needs_review(chunk_id, actor=actor)
    return True
