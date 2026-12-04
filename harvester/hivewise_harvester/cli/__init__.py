"""The kb command line: init, add, search, status, forget, erasure, brief, serve, server,
worker, enrol, push, harvest, review, hook, key, disputes, rule, feedback, confirm, retract,
ask, questions, export, import and store."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import secrets
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn
from urllib.parse import urlsplit

import httpx
import typer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from hivewise_core import review
from hivewise_core.config import (
    CONFIG_FILENAME,
    Config,
    StoreConfig,
    build_classifier,
    default_config_toml,
    load_config,
)
from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.erasure import erasure_status, forget_person_reported, forget_reported
from hivewise_core.errors import BudgetExhausted, ConfigError, HivewiseError, StoreError
from hivewise_core.feedback import flagged_notes, unlisted_contested
from hivewise_core.ingest import WriteOutcome, ingest
from hivewise_core.ingest_context import (
    KB_ASK_HARVESTER_ID,
    knowledge_holders,
    tombstoned,
    visible_notices,
)
from hivewise_core.privacy.pipeline import MANUAL_SOURCE
from hivewise_core.privacy.redact import redact_text
from hivewise_core.project import normalise_project, project_for_cwd
from hivewise_core.questions import question_counts, questions_without_expert
from hivewise_core.records import KeyRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import (
    EXCERPT_MAX,
    ITEM_ID_PATTERN,
    KNOWLEDGE_KINDS,
    Item,
    Kind,
    SignedCore,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.serving import Citation, _shadowed, kb_brief
from hivewise_core.store import SearchQuery
from hivewise_core.wire import (
    ErasureReportView,
    MessageLine,
    OutboxCounts,
    QuestionCounts,
    SourceStatus,
    TeamStatus,
)
from hivewise_core.withdrawal import orphaned_held
from hivewise_harvester import team
from hivewise_harvester.cli._common import (
    _BLOCKED,
    DirOption,
    JsonOption,
    _check_person_input,
    _classifier,
    _erase_remote_or_local,
    _hit_dict,
    _host,
    _key_status,
    _not_enrolled,
    _push,
    _push_after_accept,
    _push_failure,
    _push_line,
    _remote_failure,
    _returned_line,
    _text_leaves_machine,
    _Unanswered,
    _with_remote,
    _with_solo,
    _withdrawal_classifier,
)
from hivewise_harvester.cli.export_cmd import export_command
from hivewise_harvester.cli.import_cmd import import_command
from hivewise_harvester.cli.questions_cmd import kb_ask_command, questions_app
from hivewise_harvester.cli.review_cmd import _expire, review_app, write_line
from hivewise_harvester.cli.store_cmd import remote_report, store_app
from hivewise_harvester.cli.team_cmd import (
    _echo_report,
    _message_line,
    disputes,
    kb_confirm,
    kb_feedback,
    kb_retract,
    kb_rule,
    key_app,
)
from hivewise_harvester.harvest import build_connectors, build_roles, load_status
from hivewise_harvester.harvest import harvest as run_harvest
from hivewise_harvester.hook import remote_brief, render_brief, session_start
from hivewise_harvester.keys import (
    DEVICE_KEY_FILENAME,
    enrolment_url,
    ensure_device_key,
    record_enrolment,
    sign_items,
)
from hivewise_harvester.push import (
    drop_copies,
    queue_sink,
    queued,
    refused_count,
    refused_ids,
    rejected_ids,
    team_mode,
)
from hivewise_harvester.remote import (
    LOGIN_WAIT,
    REMOTE_TIMEOUT,
    CliSession,
    CliToken,
    PendingLogin,
    Remote,
    RemoteError,
    challenge_for,
    forget_pending,
    forget_session,
    load_pending,
    load_session,
    model,
    models,
    open_remote,
    remote_mode,
    save_pending,
    save_session,
    secure_server,
    segment,
    send,
    sync_tombstones,
    usable_session,
)
from hivewise_harvester.solo import (
    Solo,
    rewrite_solo_identity,
    set_team_server_url,
    store_blocked,
)

__all__ = ["app", "write_line"]

app = typer.Typer(
    help="Hivewise: a team knowledge base harvested from your own work.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
app.add_typer(review_app, name="review")
app.add_typer(key_app, name="key")
app.command(name="disputes")(disputes)
app.command(name="rule")(kb_rule)
app.command(name="feedback")(kb_feedback)
app.command(name="confirm")(kb_confirm)
app.command(name="retract")(kb_retract)
app.command(name="ask")(kb_ask_command)
app.add_typer(questions_app, name="questions")
app.command(name="export")(export_command)
app.command(name="import")(import_command)
app.add_typer(store_app, name="store")
hook_app = typer.Typer(help="Hooks an agent harness runs.", no_args_is_help=True)
app.add_typer(hook_app, name="hook")


def _problems(exc: ValidationError) -> str:
    """A ValidationError's problems as load_config builds them, never a value
    (`errors(include_input=False)`); a model-level problem is its message alone."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
        if error["loc"]
        else error["msg"]
        for error in exc.errors(include_input=False)
    )


# `kb init --remote`'s line in place of the device key's: a clone's `[solo]` table is copied
# after its init, so a key enrolled then would be the placeholder person `solo`'s, pushed to
# every clone (final review I-3). The first signing command enrols the key.
NO_DEVICE_KEY_YET = (
    "no device key yet: the first kb add, kb review accept or kb key list enrols one for "
    "the [solo] person kb.toml names then"
)
# `kb status`'s line on a clone of a shared git store the `[solo]` person has not joined
# (`team.unjoined`), where every command that writes under them refuses.
NOT_JOINED = "[solo]: not a person of this shared git store; run kb store join, or copy [solo]"


def _refuse_init(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


@app.command()
def init(
    adapter: Annotated[
        Literal["sqlite", "git"],
        typer.Option(help="The store: a SQLite file, or a git store (the git extra)"),
    ] = "sqlite",
    remote: Annotated[
        str | None,
        typer.Option(
            "--remote",
            help="With --adapter git, an existing directory to keep the store's remote in: "
            "seeded when empty, cloned (with the KB secret) when it holds a store",
            show_default=False,
        ),
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Create kb.toml, an empty store and this device's signing key in DIRECTORY. With
    --remote, the git store seeds that directory when it is empty, or clones the store it
    holds, given its KB secret in the variable \\[store] secret_env names, and no key is
    enrolled: the first signing command enrols it, for the \\[solo] person copied by then."""
    path = directory / CONFIG_FILENAME
    if path.exists():
        _refuse_init(f"{path} already exists; refusing to overwrite")
    if remote is not None:
        if adapter != "git":
            _refuse_init("--remote needs --adapter git")
        # The value as typed, first: made absolute, a URL's `//` would collapse (Task 2).
        try:
            StoreConfig(adapter="git", remote=remote)
        except ValidationError as exc:
            _refuse_init(f"kb init: {_problems(exc)}")
        # Against the shell's directory, never resolved, so a link stays a link.
        remote = os.path.abspath(remote)
        if not os.path.isdir(remote):
            _refuse_init("--remote must be an existing directory; make it first")
    text = default_config_toml(adapter, remote=remote)
    try:
        Config.model_validate(tomllib.loads(text))
    except ValidationError as exc:
        _refuse_init(f"kb init: {_problems(exc)}")
    except tomllib.TOMLDecodeError:
        _refuse_init("kb init: --remote cannot be written to kb.toml")
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(text)

    def body(solo: Solo) -> int:
        if remote is not None:  # no key for the placeholder `[solo]` (NO_DEVICE_KEY_YET)
            typer.echo(f"initialised {path} and {directory / solo.config.store.path}")
            typer.echo(NO_DEVICE_KEY_YET)
            return 0
        _, record = ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        typer.echo(f"initialised {path} and {directory / solo.config.store.path}")
        typer.echo(f"device key {record.key_id} in {directory / DEVICE_KEY_FILENAME}")
        return 0

    # A second machine's init clones a store that already holds people; its --remote body
    # writes nothing under [solo]. Without --remote no store is unjoined.
    _with_solo(directory, body, unjoined_ok=True)


@app.command()
def add(
    claim: str,
    kind: Annotated[Kind, typer.Option(help="fact, decision, how-to or preference")] = Kind.FACT,
    topic: Annotated[list[str] | None, typer.Option(help="Repeatable topic tag")] = None,
    project: Annotated[
        str | None,
        typer.Option(
            help="Normalised git remote URL or folder name; the current directory's by "
            'default, and none with --project ""'
        ),
    ] = None,
    source_link: Annotated[
        str, typer.Option(help="Where this claim came from")
    ] = "manual://kb-add",
    valid_from: Annotated[
        datetime | None, typer.Option(help="When the claim started to hold, e.g. 2026-09-01")
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Add one claim by hand. It is approved by you, signed with this device's key and
    written immediately, unless the classify budget is spent; then `kb review accept ID`
    writes it. In team mode (\\[team] server_url set) it is queued instead and the queue
    pushed to the server, which needs this device's key enrolled there (kb enrol). The
    claim, its topics, its source link and a project you give are stored as the
    deterministic redaction rules and \\[privacy] blocklist leave them, the topics, link and
    project each as one line."""
    _check_person_input(claim, kind)

    def body(solo: Solo) -> int:
        signer = None
        if team_mode(solo):
            signer = ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
            if _not_enrolled(solo, signer[1].key_id):
                return 1  # before the candidate is even built
        blocklist = solo.config.privacy.blocklist
        # The classify model and the embedder read the claim: only its redacted text goes on.
        # Every other field typed here is cleaned the same way, and a reviewer's terminal
        # prints it, so it is kept to one safe line. A RedactionError stops the add before
        # anything is written.
        redacted = redact_text(claim, blocklist=blocklist).text
        topics = review.clean_topics(topic or [], blocklist=blocklist)
        link = one_line_safe(redact_text(source_link, blocklist=blocklist).text)
        if not link:
            typer.echo("source-link must not be empty", err=True)
            return 1
        # The current directory's project by default, as `kb brief` reads it, so a claim
        # added in a checkout shows in that checkout's brief; --project "" stores none. A
        # project given as a git remote is an identifier, normalised as the default is
        # before it is redacted, so its user part is dropped rather than masked.
        if project is None:
            about = project_for_cwd(os.getcwd())
        else:
            given = redact_text(normalise_project(project), blocklist=blocklist).text
            about = one_line_safe(given) or None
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
            claim=redacted,
            topics=topics,
            project=about,
            scope=solo.scope,
            author=solo.author,
            valid_from=starts,
            valid_from_explicit=explicit,
            sources=[
                Source(
                    type=MANUAL_SOURCE,
                    link=link,
                    excerpt=redacted[:EXCERPT_MAX],
                    captured_at=now,
                )
            ],
            extraction_confidence=1.0,
        )
        item = Item(core=core, status=Status.CANDIDATE)
        existing = knowledge_holders(solo.store, item.content_hash, str(solo.scope))
        if existing:
            typer.echo(f"already present: {existing[0].core.id}")
            return 0
        # Checked before put_candidate so a forgotten claim is never written, even briefly.
        if tombstoned(solo.store, item):
            typer.echo(_BLOCKED, err=True)
            return 2
        if signer is not None:
            return _add_to_team(solo, item, signer)
        key, record = ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        with _classifier(solo) as classifier:
            # graph_for upserts the [solo] person: the first add after an upgrade writes it.
            context = team.ingest_context(solo, classifier)
            solo.store.put_candidate(item)
            approved = solo.store.approve(core.id, solo.person_id)
            [signed] = sign_items([approved], key, record)
            try:
                [result] = ingest(
                    solo.store,
                    [signed],
                    actor=solo.author.person_id or "solo",
                    context=context,
                )
            except BudgetExhausted as exc:
                typer.echo(f"stopped: budget:{exc.role}")
                typer.echo(
                    f"{core.id} is approved and pending write; "
                    f"kb review accept {core.id} finishes it"
                )
                return 0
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


def _add_to_team(solo: Solo, item: Item, signer: tuple[Ed25519PrivateKey, KeyRecord]) -> int:
    """kb add in team mode: the candidate is approved and signed through `accept`, its one
    id the target, into the push queue, then the queue is pushed. A failed push leaves it
    queued; the add still succeeded."""
    with _classifier(solo) as classifier:
        # graph_for upserts the [solo] person: the first add after an upgrade writes it.
        context = team.ingest_context(solo, classifier)
        solo.store.put_candidate(item)
        report = review.accept(
            solo.store,
            [item.core.id],
            reviewer=solo.reader.person_id,
            approver=solo.person_id,
            actor=solo.author.person_id or "solo",
            include_flagged=False,
            context=context,
            signer=signer,
            sink=queue_sink(solo, signer[1].key_id),
        )
    for result in report.written:
        typer.echo(write_line(result))
    if not any(result.outcome is WriteOutcome.QUEUED for result in report.written):
        return 1
    _push_after_accept(solo, signer)
    return 0


@app.command()
def search(
    text: str,
    k: Annotated[int, typer.Option(help="How many results")] = 5,
    as_of: Annotated[datetime | None, typer.Option(help="Show what was true on this date")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Search the knowledge base by keyword and meaning. The query is searched, and so
    embedded, as the deterministic redaction rules and \\[privacy] blocklist leave it; if
    redaction fails nothing is searched and it exits 1. In remote mode the team server
    searches what you read there, and its results carry no score."""
    # A date with no offset is UTC.
    when = as_of.replace(tzinfo=UTC) if as_of and as_of.tzinfo is None else as_of

    def remote_body(solo: Solo, remote: Remote) -> int:
        # A RedactionError stops the search before anything is sent.
        query = redact_text(text, blocklist=solo.config.privacy.blocklist).text
        sent = {"query": query, "k": k, "as_of": None if when is None else when.isoformat()}
        citations = models(remote.post("/v1/search", sent), Citation)
        if as_json:
            typer.echo(json.dumps([c.model_dump(mode="json") for c in citations], indent=2))
            return 0
        if not citations:
            typer.echo("no results")
        for citation in citations:
            typer.echo(_result_line(citation.status, citation.id, citation.claim))
        return 0

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        # A RedactionError stops the search before the store sees the query, reported as
        # kb add reports it.
        query = redact_text(text, blocklist=solo.config.privacy.blocklist).text
        # Of a duplicate pair both found, only the wider or earlier copy, as kb_search shows;
        # and, as it does, knowledge items only: an open question is no answer.
        searched = SearchQuery(text=query, k=k, as_of=when, kinds=set(KNOWLEDGE_KINDS))
        hits = _shadowed(solo.store.search(searched, solo.reader))
        if as_json:
            typer.echo(json.dumps([_hit_dict(h) for h in hits], indent=2))
            return 0
        if not hits:
            typer.echo("no results")
            return 0
        for hit in hits:
            item = hit.item
            line = _result_line(item.status, item.core.id, item.core.claim)
            typer.echo(f"{hit.score:6.3f}  {line}")
        return 0

    _with_solo(directory, body)


def _result_line(status: Status, item_id: str, claim: str) -> str:
    """One search result as `kb search` prints it, after the score a local search shows. In
    remote mode the id is the server's text, so it prints as one safe line too."""
    return f"{status.value:<10} {one_line_safe(item_id)}  {one_line_safe(claim)}"


_REJECT = "reject_"


def _rejections(actions: list[str]) -> dict[str, int]:
    """How many ingest rejections each reason has, from the `reject_<reason>` audit actions,
    by reason."""
    counts = Counter(a.removeprefix(_REJECT) for a in actions if a.startswith(_REJECT))
    return dict(sorted(counts.items()))


@app.command()
def status(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output")] = False,
    directory: DirOption = Path("."),
) -> None:
    """Show item counts, source health, spend, the queue, where text leaves this machine, the
    ingest rejections by reason, what the team server rejected of your pushes, the push
    queue and the items it returned for re-review, the disputes no one is eligible to own,
    for an admin the contested items no listed expert is eligible for, the flagged feedback
    notes, how many notices wait for you, how many held items your keys signed, for an
    admin the held items whose key's person cannot read them, the open questions you asked
    or are assigned and those with an answer for you to confirm, for an admin the open
    questions no eligible expert holds, and in remote mode whether you are signed in to the
    team server, never the session itself. Signed in, the team server's view for you
    follows: its item counts in the scopes you read, your kb_add queue and expired documents
    there, and its disputes, contested items, flagged notes, notices, held items and
    questions as those lines count them here. The queue counts the flagged questions you
    review, never your own one waiting for another reviewer."""

    def body(solo: Solo) -> int:
        # The audit is read before this run writes anything, so the last activity it reports
        # is never its own.
        audit = solo.store.query_audit()
        # Routing runs again first for a dispute whose owner is no longer eligible, so the
        # disputes reported without one are those routing finds no one for now. The context
        # classifies nothing, so it has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        # A blocked store writes nothing (M5b2b-R8-1); nor does a clone the [solo] person has
        # not joined, where the reroute's actor would be no person of the store.
        unjoined = team.unjoined(solo)
        if not store_blocked(solo.store) and not unjoined:
            reroute_open_disputes(solo.store, context=context, actor=solo.person_id)
        # Contested items with no eligible listed expert are an admin's, who can retract
        # them: a fallback owner from routing can only confirm (spec Data flows > Feedback).
        unlisted = (
            unlisted_contested(
                solo.store, owners=context.owners, graph=context.graph, reader=solo.reader
            )
            if context.graph.is_admin(solo.person_id)
            else []
        )
        # Held items whose key's person cannot read them wait for no one: only an admin who
        # reads them may decline them, so only an admin is shown them.
        orphaned = (
            orphaned_held(solo.store, graph=context.graph, reader=solo.reader)
            if context.graph.is_admin(solo.person_id)
            else []
        )
        # Open questions no eligible expert holds are an admin's to see (spec Topic owners).
        unrouted = (
            questions_without_expert(solo.store, graph=context.graph, reader=solo.reader)
            if context.graph.is_admin(solo.person_id)
            else []
        )
        questions = question_counts(
            solo.store, person_id=solo.person_id, reader=solo.reader, context=context
        )
        meta = solo.store.get_meta()
        leaves = _text_leaves_machine(solo.config)
        remote = remote_mode(solo.config)
        session = _signed_in(solo) if remote else None
        server = _server_status(solo) if remote else None
        harvested = load_status(solo.directory)
        # The queue kb review lists: on the team store the flagged questions the operator
        # reviews, never their own one waiting for another reviewer.
        documents = review.queue(
            solo.store,
            reviewer=solo.reader.person_id,
            only=team.reviewable_here(solo),
            harvester_ids=[KB_ASK_HARVESTER_ID],
            reader=solo.reader,
        )
        queue = {
            "documents": len(documents),
            "candidates": sum(len(doc.items) for doc in documents),
            "flagged": sum(len(doc.flagged) for doc in documents),
            "pending_write": sum(len(doc.pending_write) for doc in documents),
            "expired": len(
                review.expired_documents(solo.store, reader=solo.reader, only=team.mine_here(solo))
            ),
        }
        batches = queued(solo)
        push_queue: dict[str, Any] = {
            "items": sum(len(batch.items) for batch in batches),
            "batches": len(batches),
            "refused": refused_count(solo),
            # What the server rejected for good, kept as sent: ids only, never a claim.
            "rejected_ids": rejected_ids(solo),
        }
        # Only the returned ids still waiting unapproved count: one approved or rejected
        # since is handled. kb status writes nothing, so the list is pruned by kb push.
        waiting = {
            item.core.id
            for item in solo.store.list_candidates(solo.reader.person_id)
            if item.core.approval is None
        }
        returned = sum(1 for item_id in harvested.returned_for_review if item_id in waiting)
        # The team store is many people's: its counts are the operator's scopes', with no
        # one's review queue, its newest audit row is any scope's activity, so none is shown,
        # and only the operator's own rejections are theirs.
        own_audit = audit
        if solo.on_team_store:
            own_audit = [event for event in audit if event.actor == solo.person_id]
        # The team store is named by its adapter, and its DSN's variable on the text line:
        # never the DSN, which can carry a password.
        report: dict[str, Any] = {
            "store": "postgres" if solo.on_team_store else str(directory / solo.config.store.path),
            "embedding": {"model": meta.embedding_model, "dimension": meta.embedding_dimension},
            "counts": solo.store.counts_by_status(solo.reader if solo.on_team_store else None),
            "pending_candidates": queue["candidates"],
            "last_activity": (
                audit[-1].time.isoformat() if audit and not solo.on_team_store else None
            ),
            "sources": {
                name: health.model_dump(mode="json") for name, health in harvested.sources.items()
            },
            "spend": harvested.spend,
            "needs_review": harvested.needs_review,
            "queue": queue,
            "text_leaves_machine": leaves,
            # The M3a sections start here, in their fixed order; each is always present.
            "rejections": _rejections([event.action for event in own_audit]),
            "server_rejections": dict(sorted(harvested.server_rejections.items())),
            "push_queue": push_queue,
            "returned_for_review": returned,
            "disputes_without_owner": [
                dispute.id for dispute in team.readable_disputes(solo) if dispute.owner is None
            ],
            "contested_unlisted": [item.core.id for item in unlisted],
            "flagged_notes": len(flagged_notes(solo.store, reader=solo.reader)),
            "notices": len(visible_notices(solo.store, solo.person_id, reader=solo.reader)),
            "held": len(review.held(solo.store, person_id=solo.person_id, reader=solo.reader)),
            "held_orphaned": [item.core.id for item in orphaned],
            "questions": questions.model_dump(mode="json"),
            "questions_without_expert": [item.core.id for item in unrouted],
            # The session itself is never shown: only whom it is for, and until when.
            "signed_in": None
            if session is None
            else {
                "server": one_line_safe(_host(session.server_url)),
                "person_id": session.person_id,
                "expires_at": session.expires_at.isoformat(),
            },
            "server": _server_report(server),
            "tombstones_until": (
                None
                if harvested.tombstones_until is None
                else harvested.tombstones_until.isoformat()
            ),
        }
        # A git store with a remote: where it stands, as fixed words (never a path).
        git_remote = remote_report(solo)
        if git_remote is not None:
            report["git_remote"] = git_remote[1]
        if as_json:
            typer.echo(json.dumps(report, indent=2))
            return _server_failure(solo, server)
        if solo.on_team_store:
            typer.echo(f"store: postgres ({solo.config.store.dsn_env})")
        else:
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
        if git_remote is not None:
            typer.echo(git_remote[0])
        if unjoined:
            typer.echo(NOT_JOINED)
        if remote:
            signed = report["signed_in"]
            typer.echo(
                "signed in: no (run kb login)"
                if signed is None
                else f"signed in: {signed['server']} as {one_line_safe(signed['person_id'])} "
                f"until {signed['expires_at']}"
            )
        if report["tombstones_until"] is not None:
            typer.echo(f"tombstone sync: until {report['tombstones_until']}")
        # The M3a sections follow, in their fixed order, each omitted when it is empty.
        if report["rejections"]:
            typer.echo("rejections:")
            for reason, count in report["rejections"].items():
                typer.echo(f"  {reason}: {count}")
        if report["server_rejections"]:
            typer.echo("server rejections:")
            for reason, count in report["server_rejections"].items():
                typer.echo(f"  {one_line_safe(reason)}: {count}")
        if push_queue["batches"]:
            typer.echo(
                f"push queue: {push_queue['items']} items in {push_queue['batches']} batches"
            )
        if push_queue["refused"]:
            typer.echo(f"push refused: {push_queue['refused']} batches in push-queue/refused")
        if push_queue["rejected_ids"]:
            kept = [one_line_safe(item_id) for item_id in push_queue["rejected_ids"]]
            typer.echo(
                f"push rejected: {len(kept)} items kept in push-queue/rejected: {' '.join(kept)}"
            )
        if returned:
            typer.echo(
                f"returned for re-review: {returned} items the server rejected for now; "
                "run kb review"
            )
        for line in _team_lines(
            disputes_without_owner=report["disputes_without_owner"],
            contested_unlisted=report["contested_unlisted"],
            flagged_notes=report["flagged_notes"],
            notices=report["notices"],
            held=report["held"],
            held_orphaned=report["held_orphaned"],
            questions=questions,
            questions_without_expert=report["questions_without_expert"],
            # A member's machine runs no team source and no notifier.
            sources=[],
            outbox=OutboxCounts(),
        ):
            typer.echo(line)
        if isinstance(server, TeamStatus):
            for line in _server_lines(solo.config.team.server_url or "", server):
                typer.echo(line)
        return _server_failure(solo, server)

    _with_solo(directory, body, unjoined_ok=True)


def _team_lines(
    *,
    disputes_without_owner: list[str],
    contested_unlisted: list[str],
    flagged_notes: int,
    notices: int,
    held: int,
    held_orphaned: list[str],
    questions: QuestionCounts,
    questions_without_expert: list[str],
    sources: list[SourceStatus],
    outbox: OutboxCounts,
) -> list[str]:
    """The team-state lines `kb status` prints, for this machine's store and for the team
    server's view alike, each omitted when it is empty or zero; every id and name one safe
    line. Each team source has a line of its health, and one of its spend when it has any;
    the outbox's lines are an admin's, omitted when every count is zero."""

    def ids(values: list[str]) -> str:
        return " ".join(one_line_safe(value) for value in values)

    lines: list[str] = []
    if disputes_without_owner:
        lines.append(f"disputes without an eligible owner: {ids(disputes_without_owner)}")
    if contested_unlisted:
        lines.append(f"contested without a listed expert: {ids(contested_unlisted)}")
    if flagged_notes:
        lines.append(f"flagged feedback notes: {flagged_notes}")
    if notices:
        lines.append(f"notices: {notices}")
    if held:
        lines.append(f"held: {held}")
    if held_orphaned:
        lines.append(f"held without a reader to re-approve: {ids(held_orphaned)}")
    if questions.asked or questions.assigned or questions.proposals:
        lines.append(
            f"questions: {questions.asked} asked, {questions.assigned} assigned to you, "
            f"{questions.proposals} to confirm"
        )
    if questions_without_expert:
        lines.append(f"questions without an eligible expert: {ids(questions_without_expert)}")
    for source in sources:
        lines += _source_lines(source)
    if outbox.pending or outbox.failed or outbox.undeletable:
        lines.append(
            f"outbox: {outbox.pending} pending, {outbox.failed} failed, "
            f"{outbox.undeletable} not deletable"
        )
    if outbox.errors:
        errors = ", ".join(f"{error} {n}" for error, n in sorted(outbox.errors.items()))
        lines.append(one_line_safe(f"outbox errors: {errors}"))
    return lines


def _source_state(source: SourceStatus) -> str:
    """Why a team source runs or does not: its opt-in first, then its readiness, then a
    pause, else ok."""
    if not source.opted_in:
        return "not opted in"
    if source.ready == "config_changed":
        return "needs a new opt-in"
    if source.ready is not None:
        return f"not ready: {source.ready}"
    if source.paused is not None:
        return f"paused: {source.paused}"
    return "ok"


def _source_lines(source: SourceStatus) -> list[str]:
    """A team source's health line; what its last run passed or could not read, when it
    did; and its spend line when it has spent or set chunks aside, a role missing from its
    spend printed as 0. Every text one safe line."""
    line = f"source {source.name} ({source.scope}): {_source_state(source)}"
    if source.documents_waiting:
        line += f", {source.documents_waiting} documents to review"
    lines = [one_line_safe(line)]
    if source.last_ignored or source.last_retrying:
        lines.append(
            f"  last run: {source.last_ignored} ignored, {source.last_retrying} unreadable "
            "(tried again next run)"
        )
    if source.spend or source.needs_review or source.dropped_chunks or source.flagged_chunks:
        spend = ", ".join(f"{role} {source.spend.get(role, 0)}" for role in _SPEND_ROLES)
        lines.append(
            f"  spend: {spend}; {source.needs_review} chunks need review, "
            f"{source.dropped_chunks} dropped, {source.flagged_chunks} flagged"
        )
    return lines


# The model roles a team source's harvest spends on, in the order `kb status` prints them.
_SPEND_ROLES = ("extract", "redact", "screen")


def _server_status(solo: Solo) -> TeamStatus | RemoteError | None:
    """The team server's view for the signed-in person (GET /v1/status), or the RemoteError
    it failed with; None with no session.json, which is no server part and no failure."""
    try:
        with open_remote(solo) as remote:
            return model(remote.get("/v1/status"), TeamStatus)
    except RemoteError as exc:
        return None if exc.code == "not_signed_in" else exc


def _server_report(server: TeamStatus | RemoteError | None) -> dict[str, Any] | None:
    """`kb status --json`'s `server`: the team server's view, null signed out, or the one
    word its failure was."""
    if isinstance(server, RemoteError):
        return {"error": one_line_safe(server.code)}
    return None if server is None else server.model_dump(mode="json")


def _server_lines(server_url: str, view: TeamStatus) -> list[str]:
    """The server block `kb status` prints after its local sections: the server's host,
    its item counts, your queue there, then its team-state lines (`_team_lines`). Every
    text the server sent is one safe line."""
    queue = view.queue
    return [
        f"server: {one_line_safe(_host(server_url))}",
        *(f"  {one_line_safe(name)}: {count}" for name, count in view.counts.items()),
        f"server queue: {queue.documents} documents, {queue.candidates} candidates "
        f"({queue.flagged} flagged), {queue.expired} expired",
        *_team_lines(
            disputes_without_owner=view.disputes_without_owner,
            contested_unlisted=view.contested_unlisted,
            flagged_notes=view.flagged_notes,
            notices=view.notices,
            held=view.held,
            held_orphaned=view.held_orphaned,
            questions=view.questions,
            questions_without_expert=view.questions_without_expert,
            sources=view.sources,
            outbox=view.outbox,
        ),
    ]


def _server_failure(solo: Solo, server: TeamStatus | RemoteError | None) -> int:
    """`kb status`'s exit code once its output is printed: 0, or for a server part that
    failed, its `_remote_failure` line on stderr and that line's code."""
    if not isinstance(server, RemoteError):
        return 0
    line, code = _remote_failure(server, solo.config.team.server_url or "", not_found=None)
    typer.echo(line, err=True)
    return code


def _signed_in(solo: Solo) -> CliSession | None:
    """The saved session remote commands would send, when there is one: saved for `[team]
    server_url` and the `[solo]` person (`usable_session`, `open_remote`'s rule). Its expiry
    is the server's to judge, so an expired one still counts."""
    try:
        return usable_session(solo)
    except RemoteError:
        return None


_FORGET_ONE = "kb forget needs an ITEM_ID or --person PERSON_ID, not both"
_FORGET_EVERYONE = "kb forget --everyone blocks one item's claim; it does not take --person"
_FORGET_YES = (
    "kb forget --person erases everything that person wrote and their account, and cannot be "
    "undone; pass --yes"
)
_ERASURE_ONE = "kb erasure needs ITEM_IDs or --person PERSON_ID, not both"


@app.command()
def forget(
    item_id: Annotated[str | None, typer.Argument(show_default=False)] = None,
    everyone: Annotated[
        bool, typer.Option("--everyone", help="Also block this claim for every author")
    ] = False,
    person: Annotated[
        str | None,
        typer.Option(
            "--person",
            metavar="PERSON_ID",
            help="Erase a person: everything they wrote and their account",
        ),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm a --person erasure")] = False,
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Erase one item and block its author from re-adding it; with --everyone, block it for
    every author. You may if you wrote it, are a listed expert for its topics who reads its
    scope, are the person of its person scope, or are an admin (--everyone: only such an
    expert or an admin). What it superseded is restored, what it was linked to is
    re-checked, and co-contributors who read it are notified. An item merged into another is
    erased from it, its merged entry's author counting as its author. In remote mode the team
    server erases it, as you; an id it does not hold that this machine's store does (an item
    from before you joined the team) is erased here, as without a server.

    With --person and --yes, erase a person instead (yourself, or anyone as an admin):
    everything they wrote, their account, keys, tokens, votes and notices. It cannot be
    undone. Erasing yourself in remote mode also removes this machine's copies and signs
    out. Either way it prints the erasure report: what was erased (a claim only where you
    read it), the messages that carried it, the sources Hivewise does not own, and each
    surface's state; --json prints the report alone."""
    if (item_id is None) == (person is None):
        _usage(_FORGET_ONE)
    if person is not None:
        if everyone:
            _usage(_FORGET_EVERYONE)
        if not yes:
            _usage(_FORGET_YES)
        _forget_person(person, as_json=as_json, directory=directory)
        return
    assert item_id is not None
    forgotten = item_id

    def body(solo: Solo) -> int:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            report = forget_reported(
                solo.store,
                forgotten,
                person_id=solo.person_id,
                everyone=everyone,
                reader=solo.reader,
                context=context,
                actor=solo.person_id,
            )
        _echo_report(report, as_json=as_json)
        return 0

    def remote_body(solo: Solo, remote: Remote) -> int:
        def on_server() -> int:
            path = "/v1/items/" + segment(forgotten) + "/forget"
            report = model(remote.post(path, {"everyone": everyone}), ErasureReportView)
            _echo_report(report, as_json=as_json)
            return 0

        return _erase_remote_or_local(solo, forgotten, on_server, body, verb="forgot")

    if _with_remote(directory, remote_body, not_found=forgotten):
        return
    _with_solo(directory, body)


def _forget_person(person_id: str, *, as_json: bool, directory: Path) -> None:
    """`kb forget --person PERSON_ID --yes`: the person erased, as the `[solo]` person, here
    or on the team server; a member who erases themself there also erases this machine's
    copies (`_erase_this_machine`)."""

    def erase(solo: Solo) -> ErasureReportView:
        with _withdrawal_classifier(solo) as classifier:
            context = team.ingest_context(solo, classifier)
            return forget_person_reported(
                solo.store,
                person_id,
                runner=solo.person_id,
                reader=solo.reader,
                context=context,
                actor=solo.person_id,
            )

    def body(solo: Solo) -> int:
        _echo_report(erase(solo), as_json=as_json)
        return 0

    def remote_body(solo: Solo, remote: Remote) -> int:
        path = "/v1/persons/" + segment(person_id) + "/forget"
        _echo_report(model(remote.post(path, {}), ErasureReportView), as_json=as_json)
        if person_id != solo.person_id or solo.on_team_store:
            return 0
        return _erase_this_machine(solo, erase)

    if _with_remote(directory, remote_body, not_found=person_id):
        return
    _with_solo(directory, body)


def _erase_this_machine(solo: Solo, erase: Callable[[Solo], ErasureReportView]) -> int:
    """After the team server erased the `[solo]` person (decision 10): their rows in the
    local store (`erase`), every local copy of those items and every queued, refused and
    rejected batch's items (`drop_copies`: a queued batch is its items' only copy, and no
    local row names it), then the saved session and any sign-in in progress. One stderr
    line counts the copies, and the refused or rejected batch files that could not be read
    and so stay, and names what stays, so stdout stays the server's report.

    A failure here prints its type on stderr and exits 1; the server's erasure stands. The
    session and the sign-in in progress are removed even then (ruling T9-1): a rerun cannot
    reach this step, since the server no longer holds the person.
    """
    try:
        try:
            local = erase(solo)
            ids = [view.item_id for view in local.items]
            ids += [item.core.id for batch in queued(solo) for item in batch.items]
            ids += [*refused_ids(solo), *rejected_ids(solo)]
            dropped = drop_copies(solo, ids)
        finally:
            forget_session(solo.directory)
            forget_pending(solo.directory)
    except (HivewiseError, OSError) as exc:
        typer.echo(
            f"this machine's copies not all removed ({type(exc).__name__}); "
            "delete this directory to remove them",
            err=True,
        )
        return 1
    unread = (
        f", and {dropped.unreadable} batch files could not be read" if dropped.unreadable else ""
    )
    typer.echo(
        f"this machine: {len(local.items) + dropped.removed} local copies removed and signed "
        f"out{unread}; kb.toml, the device key, the needs-review records and the harvest "
        "cursors remain; "
        "delete this directory to remove them",
        err=True,
    )
    return 0


@app.command(name="erasure")
def erasure_command(
    item_ids: Annotated[list[str] | None, typer.Argument(show_default=False)] = None,
    person: Annotated[
        str | None,
        typer.Option(
            "--person", metavar="PERSON_ID", help="The messages addressed to an erased person"
        ),
    ] = None,
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """List the messages of an erasure, read again later: each message that carried one of
    the erased items, or, with --person (an admin's), that was addressed to the erased
    person, with its state: pending while the worker has yet to delete it, and a reference
    to delete it by hand where it could not be deleted and you read what it named. For the
    person who erased the items, or an admin. In remote mode the team server answers."""
    ids = list(item_ids or [])
    if bool(ids) == (person is not None):
        _usage(_ERASURE_ONE)

    def echo(lines: list[MessageLine]) -> None:
        if as_json:
            typer.echo(json.dumps([line.model_dump(mode="json") for line in lines], indent=2))
            return
        for line in lines:
            typer.echo(_message_line(line))

    def remote_body(solo: Solo, remote: Remote) -> int:
        if person is not None:
            path = "/v1/persons/" + segment(person) + "/erasure"
            echo(models(remote.get(path), MessageLine))
            return 0
        found: dict[str, MessageLine] = {}
        for item_id in ids:
            path = "/v1/items/" + segment(item_id) + "/erasure"
            for line in models(remote.get(path), MessageLine):
                found.setdefault(line.id, line)
        echo(list(found.values()))
        return 0

    named = person if person is not None else (ids[0] if len(ids) == 1 else None)
    if _with_remote(directory, remote_body, not_found=named):
        return

    def body(solo: Solo) -> int:
        # The context classifies nothing, so it has no spend to keep.
        context = team.ingest_context(solo, build_classifier(solo.config))
        lines = erasure_status(
            solo.store,
            item_ids=ids,
            recipient=person,
            person_id=solo.person_id,
            reader=solo.reader,
            context=context,
            actor=solo.person_id,
        )
        echo(lines)
        return 0

    _with_solo(directory, body)


@app.command()
def brief(
    project: Annotated[
        str | None,
        typer.Option(
            help="Normalised git remote URL or folder name; the current directory's by default"
        ),
    ] = None,
    as_json: JsonOption = False,
    directory: DirOption = Path("."),
) -> None:
    """Show a project's recent decisions, open questions and active disputes. In remote mode
    the team server's brief, of what you read there; the project is sent as the
    deterministic redaction rules and \\[privacy] blocklist leave it."""
    chosen = project_for_cwd(os.getcwd()) if project is None else project

    def remote_body(solo: Solo, remote: Remote) -> int:
        result = remote_brief(remote, chosen, blocklist=solo.config.privacy.blocklist)
        typer.echo(result.model_dump_json(indent=2) if as_json else render_brief(result))
        return 0

    if _with_remote(directory, remote_body):
        return

    def body(solo: Solo) -> int:
        result = kb_brief(
            solo.store,
            reader=solo.reader,
            project=chosen,
            source_authority=solo.config.ingest.source_authority,
        )
        typer.echo(result.model_dump_json(indent=2) if as_json else render_brief(result))
        return 0

    _with_solo(directory, body)


@hook_app.command(name="session-start")
def hook_session_start(directory: DirOption = Path(".")) -> None:
    """Print the SessionStart hook JSON briefing the session's project; always exit 0."""
    try:
        out = session_start(sys.stdin.read(), directory=directory)
    except Exception as exc:  # a hook never fails the session it runs in
        typer.echo(f"kb hook session-start: no brief ({type(exc).__name__})", err=True)
        return
    if out:
        typer.echo(out)


_NO_SERVE_EXTRA = (
    "kb serve needs the serve extra: uv sync --package hivewise-harvester --extra serve"
)
_TEAM_STORE_SERVE = (
    "kb serve is the solo stdio server; on the team store agents use kb server's /mcp"
)


@app.command()
def serve(directory: DirOption = Path(".")) -> None:
    """Serve kb_search, kb_answer, kb_brief, kb_add, kb_ask and kb_feedback to an agent over
    MCP on stdio, from a SQLite or git store; on the team store agents use kb server's
    /mcp."""
    if importlib.util.find_spec("mcp") is None:
        typer.echo(_NO_SERVE_EXTRA, err=True)
        raise typer.Exit(1)
    from hivewise_harvester.mcp_server import build_server

    def body(solo: Solo) -> int:
        if solo.on_team_store:
            # On the team store every agent is a principal kb server authenticates, never one
            # that borrows the [solo] person's reads over stdio.
            typer.echo(_TEAM_STORE_SERVE, err=True)
            return 1
        build_server(solo).run()  # stdio; blocks until the client disconnects
        return 0

    _with_solo(directory, body)


_NO_SERVER_EXTRA = (
    "kb server needs the server extra: uv sync --package hivewise-harvester --extra server"
)
_NO_WORKER_EXTRA = (
    "kb worker needs the server extra: uv sync --package hivewise-harvester --extra server"
)


@app.command(name="server")
def server_command(
    directory: DirOption = Path("."),
    host: Annotated[
        str | None, typer.Option(help="Address to listen on; [server] host by default")
    ] = None,
    port: Annotated[
        int | None,
        typer.Option(min=1, max=65535, help="Port to listen on; [server] port by default"),
    ] = None,
) -> None:
    """Run the team server: browser sign-in, the HTTP API and MCP at /mcp, over the team
    store."""
    if importlib.util.find_spec("hivewise_server") is None:
        typer.echo(_NO_SERVER_EXTRA, err=True)
        raise typer.Exit(1)
    from hivewise_server.main import run

    try:
        run(directory, host=host, port=port)
    except ConfigError as exc:  # it names sections and variables, never a value
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


@app.command(name="worker")
def worker_command(
    directory: DirOption = Path("."),
    once: Annotated[bool, typer.Option("--once", help="Run one tick, then stop")] = False,
) -> None:
    """Run the team server's schedule beside kb server: the review queue's expiry, the open
    questions' sweep, the team-source harvest, the notifier and the plain-file export. Needs
    \\[worker] enabled."""
    # The backslash keeps Rich from reading `[worker]` as markup and dropping it from --help.
    if importlib.util.find_spec("hivewise_server") is None:
        typer.echo(_NO_WORKER_EXTRA, err=True)
        raise typer.Exit(1)
    from hivewise_server.worker import run

    try:
        run(directory, once=once)
    except ConfigError as exc:  # it names sections and variables, never a value
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except StoreError as exc:  # the database cannot be reached, for its lock or its store
        typer.echo(f"kb worker: {type(exc).__name__}", err=True)
        raise typer.Exit(1) from None


_NO_PILOT_EXTRA = (
    "kb pilot needs the server extra: uv sync --package hivewise-harvester --extra server"
)
_SINCE_USAGE = "--since needs an ISO time with an offset"


@app.command(name="pilot")
def pilot_command(
    directory: DirOption = Path("."),
    since: Annotated[
        str | None, typer.Option(help="Count only answers from this ISO time, with its offset")
    ] = None,
) -> None:
    """Print, as one JSON line, whether the team store's Slack answers show D18: a cited
    answer from someone else's session within one day of it. Ids, counts and times only."""
    start: datetime | None = None
    if since is not None:
        try:
            start = datetime.fromisoformat(since)
        except ValueError:
            _usage(_SINCE_USAGE)
        if start.utcoffset() is None:
            _usage(_SINCE_USAGE)
    if importlib.util.find_spec("hivewise_server") is None:
        typer.echo(_NO_PILOT_EXTRA, err=True)
        raise typer.Exit(1)
    from hivewise_server.pilot import run

    try:
        result = run(directory, since=start)
    except ConfigError as exc:  # it names sections and variables, never a value
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except StoreError as exc:  # the database cannot be reached
        typer.echo(f"kb pilot: {type(exc).__name__}", err=True)
        raise typer.Exit(1) from None
    typer.echo(json.dumps(result))


# Seconds each request to the team server may take, and between two asks of the key status.
_ENROL_TIMEOUT = 10
_POLL_SECONDS = 2
_NOT_A_SERVER_PERSON = "kb enrol needs --person-id: [solo] person_id is not a server person id"


def _usage(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(2)


def _http_url(url: str) -> bool:
    """Whether `url` is an http or https URL naming a host."""
    try:
        parts = urlsplit(url)
    except ValueError:  # an unclosed IPv6 bracket, say
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _enrol_device_key(
    solo: Solo,
    http: httpx.Client,
    server_url: str,
    *,
    wait: int,
    notify: Callable[[str], None],
) -> int:
    """`kb enrol`'s exchange with the server, once the `[solo]` person is a server person."""
    key, record = ensure_device_key(solo, notify=notify)
    enrolled, revoked = _key_status(http, server_url, record.key_id, solo.person_id)
    if revoked:
        # The server refuses every push this key signs: retire it for a fresh one, which
        # ensure_device_key mints and notify reports.
        solo.store.revoke_key(record.key_id, revoked_at=datetime.now(UTC), actor=solo.person_id)
        key, record = ensure_device_key(solo, notify=notify)
    elif enrolled:
        return _enrolled(solo, server_url, record)
    label = solo.config.solo.device_label
    typer.echo(f"open this link signed in to enrol key {record.key_id} ({one_line_safe(label)}):")
    typer.echo(enrolment_url(server_url, key, label=label, person_id=solo.person_id))
    if wait == 0:
        return 0
    waited = 0
    while waited < wait:
        time.sleep(_POLL_SECONDS)
        waited += _POLL_SECONDS
        enrolled, revoked = _key_status(http, server_url, record.key_id, solo.person_id)
        if enrolled and not revoked:
            return _enrolled(solo, server_url, record)
    typer.echo("not enrolled yet; run kb enrol again or check the server", err=True)
    return 1


def _enrolled(solo: Solo, server_url: str, record: KeyRecord) -> int:
    """Record the enrolment on `server_url`, which `kb enrol` already made kb.toml's `[team]
    server_url`, so `is_enrolled` holds and team-mode kb add and kb review accept sign."""
    record_enrolment(solo, server_url=server_url, key_id=record.key_id)
    typer.echo(f"enrolled {record.key_id}")
    return 0


@app.command()
def enrol(
    server_url: Annotated[
        str | None,
        typer.Argument(
            metavar="SERVER_URL",
            help="The team server's URL; [team] server_url by default",
            show_default=False,
        ),
    ] = None,
    person_id: Annotated[
        str | None,
        typer.Option(
            "--person-id",
            help="Your person id on the server, as its /me and enrol page show it; needs "
            "--display-name",
        ),
    ] = None,
    display_name: Annotated[
        str | None,
        typer.Option("--display-name", help="Your display name on the server"),
    ] = None,
    wait: Annotated[
        int,
        typer.Option(
            "--wait",
            min=0,
            metavar="SECONDS",
            help="How long to wait for the browser confirmation; 0 prints the link and exits",
        ),
    ] = 300,
    directory: DirOption = Path("."),
) -> None:
    """Enrol this device's key on a team server. Open the printed link signed in, check the
    key id it shows against the one printed here, and type its last 4 characters; this waits
    until the server reports the key enrolled. With --person-id and --display-name (the line
    the server's /me and enrol page show), \\[solo] is first rewritten to name that person, so
    your approvals and pushed items name them. Before the link is printed, \\[team] server_url
    is set to the server's URL: from then on kb add and kb review accept queue for the
    server, and refuse until it has reported this key enrolled. Only the public key is
    sent."""
    if person_id is not None and display_name is None:
        _usage("--person-id needs --display-name")
    if display_name is not None and person_id is None:
        _usage("--display-name needs --person-id")
    try:
        config = load_config(directory)
        url = (server_url or config.team.server_url or "").rstrip("/")
        if not url:
            _usage("server url required")
        if not _http_url(url):
            _usage("server url must be an http:// or https:// URL")
        # The scope is not compared: a team or org [solo] scope is never rewritten.
        if (
            person_id is not None
            and display_name is not None
            and (config.solo.person_id, config.solo.display_name) != (person_id, display_name)
        ):
            rewrite_solo_identity(directory, person_id, display_name)
            config = load_config(directory)
    except HivewiseError as exc:  # as _with_solo reports one: a store failure included
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    # sign_in mints every server person id so: kb init's "solo", or "", is no server person,
    # and recording it would sign approvals for a person the server never bound the key to.
    if re.fullmatch(ITEM_ID_PATTERN, config.solo.person_id) is None:
        _usage(_NOT_A_SERVER_PERSON)
    # Team mode from here on, before the link is printed and whatever the server answers:
    # until it reports the key enrolled, kb add and kb review accept refuse rather than
    # write signed items into the local store as the server person.
    if (config.team.server_url or "").rstrip("/") != url:
        try:
            set_team_server_url(directory, url)
        except HivewiseError as exc:  # it names the table and key, never a value
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc

    def body(solo: Solo) -> int:
        try:
            with httpx.Client(timeout=_ENROL_TIMEOUT) as http:
                return _enrol_device_key(
                    solo,
                    http,
                    url,
                    wait=wait,
                    notify=lambda line: typer.echo(line, err=True),
                )
        except _Unanswered as exc:
            typer.echo(str(exc), err=True)
            return 1

    _with_solo(directory, body)


_NO_LOGIN = "no sign-in in progress; run kb login"


@app.command()
def login(
    code: Annotated[
        str | None,
        typer.Option("--code", help="The code the sign-in page showed", show_default=False),
    ] = None,
    directory: DirOption = Path("."),
) -> None:
    """Sign in to the team server (\\[team] server_url) as the \\[solo] person, so the team's
    commands run there as you. Without --code this prints a link: open it signed in, then
    run kb login --code with the code the page shows, within 10 minutes. The session is
    kept in session.json, readable by you alone, and never printed; the server decides when
    it expires. kb signs in, and sends the session, only over https or to this machine."""
    try:
        config = load_config(directory)
    except HivewiseError as exc:  # as _with_solo reports one
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if not config.team.server_url:
        _usage("kb login needs [team] server_url")
    # The form open_remote compares a saved session's server URL with.
    server_url = config.team.server_url.rstrip("/")
    if not secure_server(server_url):  # before login.json is written or anything is sent
        line, exit_code = _remote_failure(
            RemoteError("insecure_server"), server_url, not_found=None
        )
        typer.echo(line, err=True)
        raise typer.Exit(exit_code)
    if code is None:
        verifier = secrets.token_urlsafe(32)
        pending = PendingLogin(
            server_url=server_url, created_at=datetime.now(UTC), verifier=verifier
        )
        try:
            save_pending(directory, pending)
        except OSError as exc:
            typer.echo(f"login.json not written ({type(exc).__name__})", err=True)
            raise typer.Exit(1) from None
        typer.echo("open this link signed in, then run kb login --code <the code it shows>:")
        typer.echo(f"{server_url}/auth/cli?challenge={challenge_for(verifier)}")
        return
    given = code

    def body(solo: Solo) -> int:
        return _login_with_code(solo, server_url, given)

    _with_solo(directory, body)


def _login_with_code(solo: Solo, server_url: str, code: str) -> int:
    """`kb login --code`: trade the code and the sign-in's verifier for a session, and keep
    it when it is the `[solo]` person's."""
    pending = load_pending(solo.directory)
    if (
        pending is None
        or pending.server_url != server_url
        or datetime.now(UTC) - pending.created_at > LOGIN_WAIT
    ):
        typer.echo(_NO_LOGIN, err=True)
        return 1
    try:
        with httpx.Client(timeout=REMOTE_TIMEOUT) as http:
            answered = send(
                http,
                "POST",
                f"{server_url}/auth/cli/token",
                json={"code": code, "verifier": pending.verifier},
            )
        token = model(answered, CliToken)
    except RemoteError as exc:
        if exc.status == 400:  # the code is spent for this sign-in, whatever it was
            forget_pending(solo.directory)
            typer.echo("the code was not accepted; run kb login again", err=True)
            return 1
        line, exit_code = _remote_failure(exc, server_url, not_found=None)
        typer.echo(line, err=True)
        return exit_code
    if token.person_id != solo.person_id:
        typer.echo(
            f"signed in as {one_line_safe(token.person_id)}, but [solo] person_id is "
            f"{one_line_safe(solo.person_id)}; run the kb enrol line /me shows, then kb login",
            err=True,
        )
        return 1
    session = CliSession(
        server_url=server_url,
        person_id=token.person_id,
        origin=token.origin,
        expires_at=token.expires_at,
        session=token.session,
    )
    try:
        save_session(solo.directory, session)
    except OSError as exc:  # login.json is kept: the sign-in is still in progress
        typer.echo(f"session.json not written ({type(exc).__name__})", err=True)
        return 1
    forget_pending(solo.directory)
    typer.echo(
        f"signed in to {one_line_safe(_host(server_url))} as {one_line_safe(token.person_id)} "
        f"until {token.expires_at.isoformat()}"
    )
    return 0


@app.command()
def logout(directory: DirOption = Path(".")) -> None:
    """Forget this install's signed-in session (session.json). Nothing is sent: the team
    server lets the session lapse at its expiry."""
    saved = load_session(directory)
    if not forget_session(directory):
        typer.echo("not signed in")
        return
    server_url = "" if saved is None else saved.server_url
    if saved is None:  # a session.json that did not load: name the server kb.toml does
        try:
            server_url = load_config(directory).team.server_url or ""
        except HivewiseError:
            server_url = ""
    typer.echo(f"signed out of {one_line_safe(_host(server_url))}")


_NO_TEAM = "kb push needs [team] server_url"


def _sync_tombstones(solo: Solo, *, err: bool) -> None:
    """`kb push`'s and `kb harvest`'s tombstone sync in remote mode (`sync_tombstones`),
    best-effort: it prints how many local copies it removed, when any, on stderr with `err`
    (so --json output on stdout still parses). Without session.json it is skipped silently;
    any other failure prints one line naming its code or type on stderr, and no exit code
    changes."""
    if not remote_mode(solo.config):
        return
    try:
        with open_remote(solo) as remote:
            removed = sync_tombstones(solo, remote)
    except RemoteError as exc:
        if exc.code != "not_signed_in":
            typer.echo(f"tombstone sync skipped ({one_line_safe(exc.code)})", err=True)
        return
    except (HivewiseError, OSError) as exc:  # a local file or row it could not update
        typer.echo(f"tombstone sync skipped ({type(exc).__name__})", err=True)
        return
    if removed:
        typer.echo(f"removed {removed} local copies of forgotten items", err=err)


@app.command(name="push")
def push_command(as_json: JsonOption = False, directory: DirOption = Path(".")) -> None:
    """Send the push queue to the team server (\\[team] server_url), oldest batch first, each
    signed as a whole by this device's key, and show what the server wrote, merged, rejected
    and blocked. A batch stays queued until the server answers it; one the server refuses as
    invalid moves to push-queue/refused. Exits 1 when a push fails. Signed in to the team
    server, it then removes this machine's copies of the items forgotten there since the
    last sync, best-effort (its line on stderr under --json)."""

    def body(solo: Solo) -> int:
        if not team_mode(solo):
            typer.echo(_NO_TEAM, err=True)
            return 2
        key, record = ensure_device_key(solo, notify=lambda line: typer.echo(line, err=True))
        report = _push(solo, key, record.key_id)
        if as_json:
            typer.echo(report.model_dump_json(indent=2))
        else:
            typer.echo(_push_line(report))
            for reason, count in sorted(report.rejected.items()):
                typer.echo(f"rejected {one_line_safe(reason)}: {count}")
            returned = _returned_line(report)
            if returned is not None:
                typer.echo(returned)
        code = 0
        if report.error is not None:
            typer.echo(_push_failure(solo, record.key_id, report.error, otherwise=None), err=True)
            code = 1
        _sync_tombstones(solo, err=as_json)
        return code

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
    """Harvest sessions and memory files into the review queue. Signed in to the team
    server, it first removes this machine's copies of the items forgotten there since the
    last sync, best-effort; a dry run does not."""

    def body(solo: Solo) -> int:
        connectors = build_connectors(solo.config, only=source or ())
        if not dry_run:
            _sync_tombstones(solo, err=False)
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
