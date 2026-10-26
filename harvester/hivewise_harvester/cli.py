"""The kb command line: init, add, search, status, forget, harvest and review."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import typer

from hivewise_connectors.sessions.facets import FACETS_DIR, load_facet, session_browser_present
from hivewise_core.config import CONFIG_FILENAME, Config, default_config_toml
from hivewise_core.errors import HivewiseError, NotFound
from hivewise_core.ingest import WriteOutcome, WriteResult, tombstoned, write_approved
from hivewise_core.schema import EXCERPT_MAX, Item, Kind, SignedCore, Source, Status, new_item_id
from hivewise_core.store import SearchQuery
from hivewise_harvester import review
from hivewise_harvester.harvest import build_connectors, build_roles, load_status
from hivewise_harvester.harvest import harvest as run_harvest
from hivewise_harvester.solo import Solo, open_solo

app = typer.Typer(
    help="Hivewise: a team knowledge base harvested from your own work.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
review_app = typer.Typer(
    help="Review harvested candidates one document at a time.", no_args_is_help=True
)
app.add_typer(review_app, name="review")

DirOption = Annotated[
    Path, typer.Option("--dir", help="Directory holding kb.toml", show_default=False)
]

_BLOCKED = "blocked: this claim was forgotten and cannot be re-added by this author"


def _with_solo(directory: Path, body: Callable[[Solo], int]) -> None:
    try:
        solo = open_solo(directory)
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    try:
        code = body(solo)
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(1) from exc
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        solo.store.close()
    if code:
        raise typer.Exit(code)


def _check_person_input(claim: str | None, kind: Kind | None) -> None:
    """Exit 1 with a one-line message for a claim or kind a person may not give."""
    try:
        review.check_person_input(claim=claim, kind=kind)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command()
def init(directory: DirOption = Path(".")) -> None:
    """Create kb.toml and an empty SQLite store in DIRECTORY."""
    path = directory / CONFIG_FILENAME
    if path.exists():
        typer.echo(f"{path} already exists; refusing to overwrite", err=True)
        raise typer.Exit(1)
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(default_config_toml())

    def body(solo: Solo) -> int:
        typer.echo(f"initialised {path} and {directory / solo.config.store.path}")
        return 0

    _with_solo(directory, body)


@app.command()
def add(
    claim: str,
    kind: Annotated[Kind, typer.Option(help="fact, decision, how-to or preference")] = Kind.FACT,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable topic tag")] = None,
    project: Annotated[
        str | None, typer.Option(help="Normalised git remote URL or folder name")
    ] = None,
    source_link: Annotated[
        str, typer.Option(help="Where this claim came from")
    ] = "manual://kb-add",
    valid_from: Annotated[
        datetime | None, typer.Option(help="When the claim started to hold, e.g. 2026-09-01")
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Add one claim by hand. It is approved by you and written immediately."""
    _check_person_input(claim, kind)

    def body(solo: Solo) -> int:
        now = datetime.now(UTC)
        explicit = valid_from is not None
        starts = (
            valid_from.replace(tzinfo=UTC)
            if valid_from and valid_from.tzinfo is None
            else valid_from
        ) or now
        core = SignedCore(
            id=new_item_id(),
            kind=kind,
            claim=claim,
            topics=topic or [],
            project=project,
            scope=solo.scope,
            author=solo.author,
            valid_from=starts,
            valid_from_explicit=explicit,
            sources=[
                Source(
                    type="manual", link=source_link, excerpt=claim[:EXCERPT_MAX], captured_at=now
                )
            ],
            extraction_confidence=1.0,
        )
        item = Item(core=core, status=Status.CANDIDATE)
        existing = solo.store.find_by_content_hash(item.content_hash, str(solo.scope))
        if existing:
            typer.echo(f"already present: {existing[0].core.id}")
            return 0
        # Checked before put_candidate so a forgotten claim is never written, even briefly.
        if tombstoned(solo.store, item):
            typer.echo(_BLOCKED, err=True)
            return 2
        solo.store.put_candidate(item)
        approved = solo.store.approve(core.id, solo.author.person_id or solo.author.harvester_id)
        [result] = write_approved(solo.store, [approved], actor=solo.author.person_id or "solo")
        match result.outcome:
            case WriteOutcome.BLOCKED:
                typer.echo(_BLOCKED, err=True)
                return 2
            case WriteOutcome.REJECTED:
                typer.echo(f"rejected {core.id}: {result.reason}", err=True)
                return 1
            case WriteOutcome.WRITTEN:
                typer.echo(f"added {core.id}")
            case WriteOutcome.MERGED:
                typer.echo(f"merged {core.id} into {result.target_id}")
            case WriteOutcome.NOOP:
                typer.echo(f"noop {core.id}")
        return 0

    _with_solo(directory, body)


def _hit_dict(hit: Any) -> dict[str, Any]:
    item = hit.item
    return {
        "id": item.core.id,
        "score": round(hit.score, 4),
        "status": item.status.value,
        "kind": item.core.kind.value,
        "scope": str(item.core.scope),
        "project": item.core.project,
        "topics": item.core.topics,
        "claim": item.core.claim,
        "valid_from": item.core.valid_from.isoformat(),
        "valid_from_explicit": item.core.valid_from_explicit,
        "valid_to": item.valid_to.isoformat() if item.valid_to else None,
        "sources": [s.model_dump(mode="json") for s in item.core.sources],
    }


@app.command()
def search(
    text: str,
    k: Annotated[int, typer.Option(help="How many results")] = 5,
    as_of: Annotated[datetime | None, typer.Option(help="Show what was true on this date")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Search the knowledge base by keyword and meaning."""

    def body(solo: Solo) -> int:
        when = as_of.replace(tzinfo=UTC) if as_of and as_of.tzinfo is None else as_of
        hits = solo.store.search(SearchQuery(text=text, k=k, as_of=when), solo.reader)
        if as_json:
            typer.echo(json.dumps([_hit_dict(h) for h in hits], indent=2))
            return 0
        if not hits:
            typer.echo("no results")
            return 0
        for hit in hits:
            typer.echo(
                f"{hit.score:6.3f}  {hit.item.status.value:<10} "
                f"{hit.item.core.id}  {hit.item.core.claim}"
            )
        return 0

    _with_solo(directory, body)


def _host(url: str) -> str:
    """The host a URL names, without its user info, port or path; never the URL itself."""
    try:
        host = urlparse(url).hostname
    except ValueError:  # an unclosed IPv6 bracket, say
        host = None
    return host or "an unknown host"


def _facet_model(browser: Path) -> str:
    """`provider/model` from the most recently written facet, or "model unknown"."""
    try:
        newest = max(
            (browser / FACETS_DIR).glob("*.json"),
            key=lambda path: (path.stat().st_mtime, path.name),
            default=None,
        )
    except OSError:
        newest = None
    facet = None if newest is None else load_facet(browser, newest.stem)
    parts = () if facet is None else (facet.provider, facet.model)
    return "/".join(part for part in parts if part) or "model unknown"


def _text_leaves_machine(config: Config) -> list[str]:
    """Every path by which text leaves this machine, naming hosts only."""
    models = config.models
    leaves: list[str] = []
    if models.embed.provider != "fake":
        leaves.append(f"claims are sent to {_host(models.embed.base_url)} for embedding")
    for role, settings in (
        ("extract", models.extract),
        ("redact", models.redact),
        ("screen", models.screen),
    ):
        if settings.provider != "fake":
            leaves.append(f"redacted text is sent to {_host(settings.base_url)} for {role}")
    browser = Path(config.harvest.sessions.session_browser_dir).expanduser()
    if session_browser_present(browser):
        leaves.append(
            "session-browser facets are summaries written by the model configured in "
            f"session-browser ({_facet_model(browser)})"
        )
    return leaves


@app.command()
def status(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Show item counts, source health, spend, the queue and where text leaves this machine."""

    def body(solo: Solo) -> int:
        meta = solo.store.get_meta()
        leaves = _text_leaves_machine(solo.config)
        audit = solo.store.query_audit()
        harvested = load_status(solo.directory)
        documents = review.queue(solo.store, reviewer=solo.reader.person_id)
        queue = {
            "documents": len(documents),
            "candidates": sum(len(doc.items) for doc in documents),
            "flagged": sum(len(doc.flagged) for doc in documents),
            "pending_write": sum(len(doc.pending_write) for doc in documents),
            "expired": len(review.expired_documents(solo.store, reader=solo.reader)),
        }
        report: dict[str, Any] = {
            "store": str(directory / solo.config.store.path),
            "embedding": {"model": meta.embedding_model, "dimension": meta.embedding_dimension},
            "counts": solo.store.counts_by_status(),
            "pending_candidates": queue["candidates"],
            "last_activity": audit[-1].time.isoformat() if audit else None,
            "sources": {
                name: health.model_dump(mode="json") for name, health in harvested.sources.items()
            },
            "spend": harvested.spend,
            "needs_review": harvested.needs_review,
            "queue": queue,
            "text_leaves_machine": leaves,
        }
        if as_json:
            typer.echo(json.dumps(report, indent=2))
            return 0
        typer.echo(f"store: {report['store']}")
        typer.echo(f"embedding: {meta.embedding_model} ({meta.embedding_dimension} dims)")
        for status_name, count in report["counts"].items():
            typer.echo(f"  {status_name}: {count}")
        typer.echo(f"pending candidates: {report['pending_candidates']}")
        typer.echo("sources:")
        for name, health in harvested.sources.items():
            paused = f", paused {health.paused}" if health.paused else ""
            typer.echo(
                f"  {name}: {health.documents} documents, {health.candidates} candidates, "
                f"{health.failures} failures, waiting {health.waiting}, "
                f"ignored {health.ignored}{paused}"
            )
        typer.echo("spend:")
        for role, tokens in harvested.spend.items():
            typer.echo(f"  {role}: {tokens} tokens")
        typer.echo(f"needs review: {harvested.needs_review}")
        typer.echo(
            f"queue: {queue['documents']} documents, {queue['candidates']} candidates "
            f"({queue['flagged']} flagged, {queue['pending_write']} pending write), "
            f"{queue['expired']} expired"
        )
        typer.echo("text leaves this machine: " + ("; ".join(leaves) if leaves else "no"))
        return 0

    _with_solo(directory, body)


@app.command()
def forget(
    item_id: str,
    everyone: Annotated[
        bool, typer.Option("--everyone", help="Also block this claim for every author")
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Erase one item and block its author from re-adding it."""

    def body(solo: Solo) -> int:
        report = solo.store.forget(
            item_id, actor=solo.author.person_id or "solo", everyone=everyone
        )
        typer.echo(
            f"forgot {item_id}: {report.tombstones} tombstones, {report.unlinked} links removed, "
            f"restored {report.restored or 'nothing'}"
        )
        return 0

    _with_solo(directory, body)


@app.command(name="harvest")
def harvest_command(
    source: Annotated[
        list[str] | None,
        typer.Option("--source", help="Harvest only this source, sessions or memory; repeatable"),
    ] = None,
    limit: Annotated[int, typer.Option(min=1, help="Documents per connector batch")] = 20,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Run the pipeline and count, but write nothing")
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Harvest sessions and memory files into the review queue."""

    def body(solo: Solo) -> int:
        connectors = build_connectors(solo.config, only=source or ())
        if not dry_run:
            _expire(solo)
        result = run_harvest(
            solo,
            connectors=connectors,
            roles=build_roles(solo.config),
            now=datetime.now(UTC),
            limit=limit,
            dry_run=dry_run,
            log=lambda line: typer.echo(line, err=True),
        )
        for name, counts in result.sources.items():
            ignored = f", {counts.ignored} ignored" if counts.ignored else ""
            typer.echo(
                f"{name}: {counts.documents} documents, {counts.queued} candidates queued, "
                f"{counts.skipped_known} already known, {counts.waiting} waiting{ignored}"
            )
            if counts.needs_review:
                typer.echo(f"  needs review: {counts.needs_review}")
        if result.stopped_early is not None:
            typer.echo(f"stopped early: {result.stopped_early}")
        if dry_run:
            typer.echo("dry run: nothing written")
        # A spent budget resumes next run on its own; a model outage needs attention.
        outage = result.stopped_early is not None and result.stopped_early.startswith("model:")
        return 1 if outage else 0

    _with_solo(directory, body)


# --- kb review -------------------------------------------------------------------------

JsonOption = Annotated[bool, typer.Option("--json", help="Machine-readable output")]


def _expire(solo: Solo) -> None:
    window = timedelta(days=solo.config.harvest.review_expiry_days)
    expired = review.expire_candidates(
        solo.store,
        reviewer=solo.reader.person_id,
        now=datetime.now(UTC),
        window=window,
        actor="review",
    )
    if expired:
        typer.echo(f"expired {len(expired)} candidates", err=True)


def _header(doc: review.QueueDocument) -> str:
    return (
        f"{doc.key}  {len(doc.items)} candidates  {len(doc.flagged)} flagged  "
        f"{len(doc.pending_write)} pending write  {doc.source_type}  {doc.link}"
    )


def write_line(result: WriteResult) -> str:
    """The line `kb review accept` prints for one write."""
    match result.outcome:
        case WriteOutcome.MERGED:
            return f"merged {result.id} into {result.target_id}"
        case WriteOutcome.REJECTED:
            return f"rejected {result.id}: {result.reason}"
        case _:
            return f"{result.outcome} {result.id}"


@review_app.command(name="list")
def review_list(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """Expire stale candidates, then list the queue, one line per document."""

    def body(solo: Solo) -> int:
        _expire(solo)
        documents = review.queue(solo.store, reviewer=solo.reader.person_id)
        if as_json:
            typer.echo(json.dumps([doc.model_dump(mode="json") for doc in documents], indent=2))
            return 0
        for doc in documents:
            typer.echo(_header(doc))
        expired = review.expired_documents(solo.store, reader=solo.reader)
        if expired:
            typer.echo(f"expired documents: {len(expired)} (kb review requeue KEY)")
        for doc in expired:
            typer.echo(f"  {_header(doc)}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="show")
def review_show(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Show one document's candidates with their flags, excerpts, topics, project and
    valid_from; an expired document too."""

    def body(solo: Solo) -> int:
        doc = review.find_document(
            solo.store, target, reviewer=solo.reader.person_id, reader=solo.reader
        )
        if as_json:
            typer.echo(doc.model_dump_json(indent=2))
            return 0
        typer.echo(_header(doc))
        for item in doc.items:
            core = item.core
            flags = f"  flags: {', '.join(item.flags)}" if item.flags else ""
            typer.echo(f"  {core.id}  [{core.kind}]  {core.claim}{flags}")
            # The excerpts are what a reviewer checks the claim against (R43).
            for source in core.sources:
                typer.echo(f"    excerpt: {source.excerpt or 'none'}")
            if core.topics:
                typer.echo(f"    topics: {', '.join(core.topics)}")
            if core.project:
                typer.echo(f"    project: {core.project}")
            typer.echo(f"    valid_from: {core.valid_from.isoformat()}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="accept")
def review_accept(
    targets: Annotated[list[str], typer.Argument(help="Document keys, links or item ids")],
    include_flagged: Annotated[
        bool, typer.Option("--include-flagged", help="Also accept injection-suspect candidates")
    ] = False,
    directory: DirOption = Path("."),
) -> None:
    """Approve and write each target's candidates; injection-suspect ones need a flag."""

    def body(solo: Solo) -> int:
        person = solo.config.solo.person_id
        report = review.accept(
            solo.store,
            targets,
            reviewer=solo.reader.person_id,
            approver=person,
            actor=person,
            include_flagged=include_flagged,
        )
        for result in report.written:
            typer.echo(write_line(result))
        skipped = report.skipped_flagged
        if skipped:
            typer.echo(
                f"skipped {len(skipped)} injection-suspect candidates: {', '.join(skipped)}; "
                "pass --include-flagged to accept them deliberately"
            )
        for missing in report.not_found:
            typer.echo(f"not found: {missing}", err=True)
        return 1 if report.not_found and not (report.written or skipped) else 0

    _with_solo(directory, body)


@review_app.command(name="reject")
def review_reject(
    item_ids: Annotated[list[str], typer.Argument(help="Candidate ids")],
    directory: DirOption = Path("."),
) -> None:
    """Discard candidates."""

    def body(solo: Solo) -> int:
        rejected = review.reject(solo.store, item_ids, actor=solo.config.solo.person_id)
        for item_id in rejected:
            typer.echo(f"rejected {item_id}")
        for item_id in item_ids:
            if item_id not in rejected:
                typer.echo(f"not found: {item_id}", err=True)
        return 0 if rejected else 1

    _with_solo(directory, body)


@review_app.command(name="edit")
def review_edit(
    item_id: str,
    claim: Annotated[str | None, typer.Option(help="The new claim")] = None,
    kind: Annotated[Kind | None, typer.Option(help="fact, decision, how-to or preference")] = None,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable; replaces the topics")] = None,
    directory: DirOption = Path("."),
) -> None:
    """Rewrite an unapproved candidate's claim, kind or topics."""
    _check_person_input(claim, kind)

    def body(solo: Solo) -> int:
        edited = review.edit(solo.store, item_id, claim=claim, kind=kind, topics=topic)
        typer.echo(f"edited {edited.core.id}")
        return 0

    _with_solo(directory, body)


@review_app.command(name="requeue")
def review_requeue(
    target: Annotated[str, typer.Argument(help="Document key, document link or item id")],
    directory: DirOption = Path("."),
) -> None:
    """Move a document's expired candidates back into the queue."""

    def body(solo: Solo) -> int:
        ids = review.requeue(
            solo.store, target, reader=solo.reader, actor=solo.config.solo.person_id
        )
        typer.echo(f"requeued {len(ids)} candidates")
        return 0

    _with_solo(directory, body)
