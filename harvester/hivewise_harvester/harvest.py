"""Harvest orchestration: each connector's documents through the pipeline into the queue.

`harvest` runs the connectors in order. For each one it fetches batches from the stored
cursor until a batch comes back empty, runs every document through `run_document`, queues
each candidate that is not already known, and writes each extraction failure to the
needs-review directory. A batch's cursor is stored only once every candidate and
needs-review record from it has been written. So a run that stops partway, on a budget, an
outage or a crash, fetches the document in flight again next time, and the known-claim
check skips whatever of its batch was already queued.

When a budget or an outage stops a run at document k > 0 of a batch, the first k documents
are fully queued, so the connector is asked again from the same cursor for exactly k
documents. When it serves the same k, by link, its cursor is stored, and the next run starts
at the document in flight instead of running the first k through the pipeline again; a
source that changed in between moves nothing (ruling R47).

Health per source, cumulative across runs, and the tokens each role has spent live in
`harvest-status.json` beside kb.toml, saved however a run ends, a crash included.

A log line names document keys, chunk indexes, counts and exception type names only, never
source text, a claim or a secret.
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel

from hivewise_connectors.agent_memory import AgentMemoryConnector
from hivewise_connectors.sessions import SessionsConnector
from hivewise_core.config import Config, build_completer
from hivewise_core.connectors import Connector, Document, document_key
from hivewise_core.errors import BudgetExhausted, ConfigError, HivewiseError, StoreError
from hivewise_core.ingest_context import is_kb_ask, knowledge_holders, tombstoned
from hivewise_core.models import TokenBudget
from hivewise_core.privacy.extract import ExtractionFailure
from hivewise_core.privacy.pipeline import DocumentResult, PipelineConfig, Roles, run_document
from hivewise_harvester.solo import Solo

STATUS_FILENAME = "harvest-status.json"
NEEDS_REVIEW_DIR = "needs-review"
SOURCES = ("sessions", "memory")


class SourceHealth(BaseModel):
    """One source's health. Each count adds up across runs, except `waiting` and `ignored`."""

    last_run: AwareDatetime | None = None  # when its latest run started
    last_ok: AwareDatetime | None = None  # when a run last ended with no fetch failing or pause
    documents: int = 0  # documents through the pipeline
    candidates: int = 0  # candidates queued
    skipped_known: int = 0  # candidates whose claim was already live, queued or forgotten
    failures: int = 0  # chunks sent to needs-review, and fetches that failed or stuck
    dropped_chunks: int = 0
    flagged_chunks: int = 0
    waiting: int = 0  # the latest run's count of documents not yet eligible
    ignored: int = 0  # the latest run's count of documents with nothing to harvest (R45)
    paused: str | None = None  # why its latest run stopped short, or None


class HarvestStatus(BaseModel):
    sources: dict[str, SourceHealth] = {}
    spend: dict[str, int] = {}  # cumulative tokens per role
    needs_review: int = 0  # records in the needs-review directory
    # What the team server rejected or blocked of this member's pushes, by reason, a refused
    # device key under its code (kb push).
    server_rejections: dict[str, int] = {}
    # The ids kb push put back in the review queue (rejected for a reason that can pass
    # later, push.RETURNED_REASONS), each once, pruned on each save to those still queued
    # unapproved.
    returned_for_review: list[str] = []
    # Where the next tombstone sync asks from: the `until` of the last page the team server
    # answered (remote.sync_tombstones); None until a sync has run.
    tombstones_until: datetime | None = None


class SourceRun(BaseModel):
    """What one run did for one source; `HarvestStatus.sources` keeps the totals."""

    documents: int = 0
    queued: int = 0
    skipped_known: int = 0
    needs_review: int = 0
    waiting: int = 0
    ignored: int = 0


class HarvestRun(BaseModel):
    status: HarvestStatus
    stopped_early: str | None  # "budget:extract", "model:HivewiseError", ...
    queued: int
    sources: dict[str, SourceRun] = {}  # this run's counts, in the order the sources ran


def load_status(directory: Path) -> HarvestStatus:
    """The status saved in `directory`, or an empty one before the first harvest.

    Raises `StoreError` naming only the error type when the file cannot be read (a
    directory, no permission), and `HivewiseError` when it is not a status file.
    """
    path = directory / STATUS_FILENAME
    try:
        return HarvestStatus.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return HarvestStatus()
    except OSError as exc:
        raise StoreError(f"harvest status unreadable: {type(exc).__name__}") from None
    except ValueError as exc:
        # The error type only, unchained: a validation error quotes the file's contents.
        raise HivewiseError(f"{path} is not a harvest status file: {type(exc).__name__}") from None


def save_status(directory: Path, status: HarvestStatus) -> None:
    _write_atomically(directory / STATUS_FILENAME, status.model_dump_json(indent=2) + "\n")


def _write_atomically(path: Path, text: str) -> None:
    """Write a temporary file beside `path`, flush it to disk, rename it over `path`, then
    flush the directory, so the new name survives a crash too.

    A reader sees the old file or the new one, never part of either. The file is created
    readable by its owner only. A push batch is its items' only copy once it is written.
    """
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    """Flush a directory's entries to disk (POSIX); skipped where the platform cannot open a
    directory or sync one."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:  # Windows opens no directory
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _needs_review_count(directory: Path) -> int:
    return sum(1 for _ in (directory / NEEDS_REVIEW_DIR).glob("*.json"))


def build_roles(config: Config) -> Roles:
    """A completer for each model role, each with a fresh budget from [harvest.budget_tokens].

    A role whose provider is "fake" runs the offline rules, which cost nothing, so its
    budget is unlimited; its spend is still counted and reported (R40).
    """
    models, limits = config.models, config.harvest.budget_tokens
    settings = {"extract": models.extract, "redact": models.redact, "screen": models.screen}
    allowed = {"extract": limits.extract, "redact": limits.redact, "screen": limits.screen}
    return Roles(
        extract=build_completer(models.extract),
        redact=build_completer(models.redact),
        screen=build_completer(models.screen),
        budgets={
            role: TokenBudget(role, None if role_config.provider == "fake" else allowed[role])
            for role, role_config in settings.items()
        },
    )


def build_connectors(config: Config, *, only: Sequence[str] = ()) -> list[Connector]:
    """The enabled connectors, sessions then memory, narrowed to those `only` names if any.

    Raises `ConfigError` when `only` names a source that does not exist.
    """
    unknown = sorted(set(only) - set(SOURCES))
    if unknown:
        raise ConfigError(
            f"unknown source {', '.join(unknown)}; the sources are {', '.join(SOURCES)}"
        )
    wanted = set(only) or set(SOURCES)
    sessions, memory = config.harvest.sessions, config.harvest.memory
    connectors: list[Connector] = []
    if sessions.enabled and "sessions" in wanted:
        connectors.append(
            SessionsConnector(
                claude_projects_dir=Path(sessions.claude_projects_dir).expanduser(),
                codex_sessions_dir=Path(sessions.codex_sessions_dir).expanduser(),
                copilot_state_dir=Path(sessions.copilot_state_dir).expanduser(),
                opencode_db=Path(sessions.opencode_db).expanduser(),
                session_browser_dir=Path(sessions.session_browser_dir).expanduser(),
                settle=timedelta(hours=sessions.settle_hours),
                facet_grace=timedelta(hours=sessions.facet_grace_hours),
                clis=sessions.clis,
            )
        )
    if memory.enabled and "memory" in wanted:
        connectors.append(AgentMemoryConnector([_memory_glob(root) for root in memory.roots]))
    return connectors


def _memory_glob(root: str) -> str:
    """A root ending in .md names memory files; any other names memory directories (R35)."""
    path = Path(root).expanduser()
    return str(path if root.endswith(".md") else path / "*.md")


def harvest(
    solo: Solo,
    *,
    connectors: Sequence[Connector],
    roles: Roles,
    now: datetime,
    limit: int = 20,
    dry_run: bool = False,
    log: Callable[[str], None],
) -> HarvestRun:
    """Harvest each connector in turn into the candidate queue; see the module docstring.

    A `BudgetExhausted`, or any other `HivewiseError`, from the pipeline pauses that source
    and ends the whole run, named in `stopped_early`; the cursor moves past the documents
    of the batch already queued, as the module docstring says (R47). A fetch that raises
    `ValueError` (a malformed cursor) or `OSError`, a batch of documents whose cursor did
    not move, or a `HivewiseError` while queuing a document's candidates (`store:<Type>`,
    an embedder outage say), pauses its source and the run goes on to the next. A pause or
    stop reason reads `<kind>:<detail>`, such as `budget:extract` or
    `cursor:ValidationError` (R34).

    A candidate is skipped as known when its claim is live, queued or forgotten (R33). A
    candidate discarded in review is not remembered, so one refetched after a stop is queued
    again, by design.

    The status is saved however the run ends, an exception included, except in a dry run:
    the file as it is then, with this run's spend added and the health of the sources this
    run ran replaced by this run's. `dry_run` runs the pipeline and counts as usual, but
    writes no candidate, needs-review record, cursor or status file. `kb harvest` expires
    stale candidates before calling this (R1).
    """
    run = HarvestRun(status=load_status(solo.directory), stopped_early=None, queued=0)
    pipeline = PipelineConfig(
        chunk_chars=solo.config.harvest.chunk_chars,
        low_confidence=solo.config.harvest.low_confidence,
        blocklist=solo.config.privacy.blocklist,
    )
    worker = _Harvest(
        solo=solo,
        roles=roles,
        pipeline=pipeline,
        now=now,
        limit=limit,
        dry_run=dry_run,
        log=log,
        run=run,
    )
    try:
        for connector in connectors:
            run.stopped_early = worker.source(connector)
            if run.stopped_early is not None:
                break
    finally:
        # However the run ends: a crash must not lose the spend or the health it gathered.
        # The file is read again first, so what a kb add, an accept or another harvest saved
        # meanwhile is kept: this run writes the health of the sources it ran and adds its
        # spend to what the file then holds.
        status = run.status
        if not dry_run:
            status = load_status(solo.directory)
            status.sources.update({name: run.status.sources[name] for name in run.sources})
        spend = status.spend
        for role, budget in roles.budgets.items():
            spend[role] = spend.get(role, 0) + budget.spent
        status.needs_review = _needs_review_count(solo.directory)
        run.status = status
        if not dry_run:
            save_status(solo.directory, status)
    return run


class _SourcePaused(Exception):
    """Queuing failed in the store: pause this source, and let the run go on (264)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Harvest:
    solo: Solo
    roles: Roles
    pipeline: PipelineConfig
    now: datetime
    limit: int
    dry_run: bool
    log: Callable[[str], None]
    run: HarvestRun
    # Every content hash this run has queued, so a dry run's counts match a real run's.
    queued_hashes: set[str] = field(default_factory=set)

    def source(self, connector: Connector) -> str | None:
        """Harvest one connector. The reason the whole run must stop, or None."""
        name, scope = connector.name, str(self.solo.scope)
        health = self.run.status.sources.setdefault(name, SourceHealth())
        tally = self.run.sources.setdefault(name, SourceRun())
        health.last_run, health.paused = self.now, None
        state = self.solo.store.get_cursor(name, scope)
        cursor = None if state is None else state.cursor
        while True:
            try:
                batch = connector.fetch_since(cursor, now=self.now, limit=self.limit)
            except (ValueError, OSError) as exc:
                kind = "cursor" if isinstance(exc, ValueError) else "source"
                self._fail(name, health, f"{kind}:{type(exc).__name__}")
                return None
            tally.waiting = health.waiting = batch.waiting
            tally.ignored = health.ignored = batch.ignored
            for k, doc in enumerate(batch.documents):
                try:
                    reason = self._document(doc, health, tally)
                except _SourcePaused as paused:
                    self._fail(name, health, paused.reason)
                    return None
                if reason is not None:
                    health.paused = reason
                    self.log(f"{name}: stopped at {document_key(doc.link)}, {reason}")
                    if k > 0 and not self.dry_run:
                        self._advance_past(connector, cursor, batch.documents[:k])
                    return reason
            next_cursor = batch.next_cursor
            if batch.documents and next_cursor in (None, cursor):
                # Fetching again would serve the same documents, for ever.
                self._fail(name, health, "source:cursor-did-not-move")
                return None
            # A batch with no documents can still move a cursor, as a memory retry list does.
            if next_cursor is not None and next_cursor != cursor and not self.dry_run:
                self.solo.store.set_cursor(name, scope, next_cursor)
            cursor = next_cursor
            if not batch.documents:
                break
        health.last_ok = self.now
        return None

    def _advance_past(
        self, connector: Connector, cursor: str | None, queued: Sequence[Document]
    ) -> None:
        """After a stop, store the cursor just past `queued`, the batch's documents that were
        fully queued before it (ruling R47).

        The connector is asked again from the same `cursor` for exactly that many documents.
        Its cursor is stored only when it serves those same documents, by link; a source that
        changed in between, or a fetch that fails, stores nothing.
        """
        name = connector.name
        try:
            again = connector.fetch_since(cursor, now=self.now, limit=len(queued))
        except (ValueError, OSError):
            return
        same = [d.link for d in again.documents] == [d.link for d in queued]
        if not same or again.next_cursor is None or again.next_cursor == cursor:
            return
        self.solo.store.set_cursor(name, str(self.solo.scope), again.next_cursor)
        self.log(f"{name}: cursor advanced past {len(queued)} queued documents after stop")

    def _fail(self, name: str, health: SourceHealth, reason: str) -> None:
        """Count a failure of the source itself and pause it; its cursor stays where it is."""
        health.failures += 1
        health.paused = reason
        self.log(f"{name}: skipped, {reason}")

    def _document(self, doc: Document, health: SourceHealth, tally: SourceRun) -> str | None:
        """Run one document and queue what it gives. A reason to stop the run, or None.

        Raises `_SourcePaused` when the store fails while its candidates are queued.
        """
        try:
            result = run_document(
                doc,
                roles=self.roles,
                config=self.pipeline,
                scope=self.solo.scope,
                author=self.solo.author,
                now=self.now,
                log=self.log,
            )
        except BudgetExhausted as exc:
            return f"budget:{exc.role}"
        except HivewiseError as exc:
            return f"model:{type(exc).__name__}"
        try:
            queued, skipped = self._queue(result)
        except HivewiseError as exc:
            # The type only: an embedder's message names its status, never its body.
            raise _SourcePaused(f"store:{type(exc).__name__}") from None
        for failure in result.failures:
            self.log(f"needs review: {document_key(failure.link)} chunk {failure.chunk_index}")
            if not self.dry_run:
                self._needs_review(failure)
        tally.documents += 1
        tally.queued += queued
        tally.skipped_known += skipped
        tally.needs_review += len(result.failures)
        health.documents += 1
        health.candidates += queued
        health.skipped_known += skipped
        health.failures += len(result.failures)
        health.dropped_chunks += result.dropped_chunks
        health.flagged_chunks += result.flagged_chunks
        self.run.queued += queued
        return None

    def _queue(self, result: DocumentResult) -> tuple[int, int]:
        """Queue each candidate whose claim is not live, queued or forgotten: (queued, skipped).

        A question holds no claim: neither a live one nor a pending kb_ask one in the queue.
        """
        store, scope = self.solo.store, str(self.solo.scope)
        known = {
            item.content_hash
            for item in store.list_candidates(self.solo.reader.person_id)
            if not is_kb_ask(item)
        }
        known |= self.queued_hashes
        queued = skipped = 0
        for candidate in result.candidates:
            content_hash = candidate.content_hash
            if (
                content_hash in known
                or knowledge_holders(store, content_hash, scope)
                or tombstoned(store, candidate)
            ):
                skipped += 1
                continue
            if not self.dry_run:
                store.put_candidate(candidate)
            known.add(content_hash)
            self.queued_hashes.add(content_hash)
            queued += 1
        return queued, skipped

    def _needs_review(self, failure: ExtractionFailure) -> None:
        """Write the failed chunk, already redacted, where a person can look at it.

        `flagged` says the screen took the chunk for an injection attempt.
        """
        folder = self.solo.directory / NEEDS_REVIEW_DIR
        folder.mkdir(exist_ok=True)
        record = {
            "link": failure.link,
            "chunk_index": failure.chunk_index,
            "error": failure.error,
            "flagged": failure.flagged,
            "text": failure.text,
            "captured_at": self.now.isoformat(),
        }
        path = folder / f"{document_key(failure.link)}-{failure.chunk_index}.json"
        _write_atomically(path, json.dumps(record, indent=2, ensure_ascii=False) + "\n")
