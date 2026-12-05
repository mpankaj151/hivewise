"""Helpers the kb command modules share."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import httpx
import typer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hivewise_connectors.sessions.facets import latest_facet_model, session_browser_present
from hivewise_core.classify import ClassifyRole
from hivewise_core.config import Config, build_classifier, load_config
from hivewise_core.errors import (
    ConfigError,
    HivewiseError,
    NotAuthorised,
    NotFound,
    RedactionError,
)
from hivewise_core.ingest import check_person_input
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.records import KeyRecord
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Kind
from hivewise_harvester import team
from hivewise_harvester.harvest import load_status, save_status
from hivewise_harvester.keys import is_enrolled
from hivewise_harvester.push import PushReport, push_all
from hivewise_harvester.remote import Remote, RemoteError, open_remote, remote_mode
from hivewise_harvester.solo import Solo, open_solo, store_blocked

DirOption = Annotated[
    Path, typer.Option("--dir", help="Directory holding kb.toml", show_default=False)
]

JsonOption = Annotated[bool, typer.Option("--json", help="Machine-readable output")]

_BLOCKED = "blocked: this claim was forgotten and cannot be re-added by this author"


def _this_machine_only(verb: Literal["forgot", "retracted"]) -> str:
    """What a remote `kb forget` ("forgot") or `kb retract` ("retracted") prints on stderr
    when it withdrew this machine's copy alone."""
    return f"{verb} on this machine only: the server holds no such item for you"


def _ensure_solo_person(solo: Solo, *, unjoined_ok: bool = False) -> None:
    """Re-create the `[solo]` person when a local `kb forget --person` erased them (a solo
    install's, or a member's self-erasure), before any command writes under them: no later
    `put_key` (`ensure_device_key`) or `put_candidate` calls `ensure_person` first, and the
    store refuses an erased id (ruling R10-2). On the team store it never re-creates: there
    the `[solo]` person is a server person. On a blocked git store it re-creates nothing:
    the way-out commands write nothing first (ruling M5b2b-R8-1).

    On a clone of a shared git store the `[solo]` person has not joined (`team.unjoined`) it
    is ConfigError(NOT_A_STORE_PERSON) first, nothing written; with `unjoined_ok` it returns
    there without a write, for the commands that may run on such a clone."""
    if team.unjoined(solo):
        if unjoined_ok:
            return
        raise ConfigError(team.NOT_A_STORE_PERSON)
    if store_blocked(solo.store):
        return
    if not solo.on_team_store and solo.store.is_erased(solo.person_id):
        team.ensure_person(solo)


def _with_solo(directory: Path, body: Callable[[Solo], int], *, unjoined_ok: bool = False) -> None:
    """Open the install in `directory` and run `body` on it, as `_run_local` runs it; a
    non-zero code exits with it. The `[solo]` person is ensured first
    (`_ensure_solo_person`): without `unjoined_ok`, a clone of a shared git store the
    `[solo]` person has not joined prints NOT_A_STORE_PERSON on stderr and exits 1 before
    `body` runs. Only `kb init`, `kb status`, `kb export --plain`, `kb store sync`, `kb store
    reclone` and `kb store join` pass it."""
    try:
        solo = open_solo(directory)
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc

    def ensured(opened: Solo) -> int:
        _ensure_solo_person(opened, unjoined_ok=unjoined_ok)
        return body(opened)

    try:
        code = _run_local(solo, ensured)
    finally:
        solo.store.close()
    if code:
        raise typer.Exit(code)


def _run_local(solo: Solo, body: Callable[[Solo], int]) -> int:
    """`body(solo)`'s exit code, as the local path runs it: a NotFound, a NotAuthorised or
    any other HivewiseError prints its line on stderr and exits 1."""
    try:
        return body(solo)
    except NotFound as exc:
        typer.echo(f"not found: {exc}", err=True)
        raise typer.Exit(1) from exc
    except NotAuthorised as exc:
        typer.echo(f"not allowed: {exc}", err=True)
        raise typer.Exit(1) from exc
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def _erase_remote_or_local(
    solo: Solo,
    item_id: str,
    remote_erase: Callable[[], int],
    local_erase: Callable[[Solo], int],
    *,
    verb: Literal["forgot", "retracted"],
) -> int:
    """A remote `kb forget` or `kb retract` of `item_id`: `remote_erase()`, the team server's
    erasure; and when the server answers not found but this machine's own store holds the
    id (a row, or a merged entry), `local_erase` on it exactly as the local path runs it.

    Those are a member's pre-team items, which live only here, and a person can always erase
    their own (spec Erasure). No further request is sent, and the store is the member's own,
    so no existence oracle arises. An id held in neither place keeps the server's not found.
    A local erasure that succeeds then says so on stderr (`_this_machine_only(verb)`), so
    stdout stays the erasure's own output, one JSON document under --json.
    """
    try:
        return remote_erase()
    except RemoteError as exc:
        if exc.status != 404 or not _held_locally(solo, item_id):
            raise
    code = _run_local(solo, local_erase)
    if code == 0:
        typer.echo(_this_machine_only(verb), err=True)
    return code


def _held_locally(solo: Solo, item_id: str) -> bool:
    """Whether this machine's store holds `item_id` as a row or a merged entry: what the
    local `kb forget` and `kb retract` erase."""
    if solo.store.get(item_id, INGEST_READER) is not None:
        return True
    return solo.store.merged_entry(item_id) is not None


def _with_remote(
    directory: Path, body: Callable[[Solo, Remote], int], *, not_found: str | None = None
) -> bool:
    """Run `body` against the team server when the install is in remote mode; whether it
    was. Outside remote mode it returns False and runs nothing, so the command runs locally.

    The config, and the install, are reported as `_with_solo` reports them. A RemoteError
    prints `_remote_failure`'s line on stderr and exits with its code (`not_found` is the
    argument a 404 names); a RedactionError prints its type and exits 1, nothing sent. A
    non-zero code from `body` exits with it, and any other HivewiseError is reported as
    `_with_solo` reports one.
    """
    try:
        config = load_config(directory)
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if not remote_mode(config):
        return False
    server_url = config.team.server_url or ""
    try:
        solo = open_solo(directory)
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    try:
        _ensure_solo_person(solo)
        with open_remote(solo) as remote:
            code = body(solo, remote)
    except RemoteError as exc:
        line, code = _remote_failure(exc, server_url, not_found=not_found)
        typer.echo(line, err=True)
        raise typer.Exit(code) from None
    except RedactionError:
        typer.echo(RedactionError.__name__, err=True)
        raise typer.Exit(1) from None
    except HivewiseError as exc:  # as _with_solo reports one
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        solo.store.close()
    if code:
        raise typer.Exit(code)
    return True


def _remote_failure(exc: RemoteError, server_url: str, *, not_found: str | None) -> tuple[str, int]:
    """The stderr line and exit code for a remote command that failed with `exc`. Every
    value in the line is one safe line, and the server is named by its host alone."""
    host = one_line_safe(_host(server_url))
    code = one_line_safe(exc.code)
    if exc.code == "not_signed_in":
        return f"not signed in to {host}; run kb login", 1
    if exc.code == "insecure_server":  # remote.secure_server refused it
        return f"{host} is not https: kb signs in only over https, or to this machine", 1
    if exc.code in ("other_server", "other_person") or exc.status == 401:
        return f"your sign-in to {host} is no longer valid; run kb login", 1
    if exc.status == 404:
        return ("not found" if not_found is None else f"not found: {one_line_safe(not_found)}"), 1
    if exc.status == 403:
        return f"not allowed: {code}", 1
    if exc.status == 400:
        return one_line_safe(exc.detail or exc.code), 2
    if exc.status == 409:
        return f"server refused: {code}", 1
    if exc.status == 503:
        return f"server unavailable: {code}", 1
    if exc.status is not None:
        return f"server answered {exc.status}", 1
    return f"server unreachable ({code})", 1


def _merged_target(solo: Solo, item_id: str) -> str | None:
    """The target an id with no row was merged into, which `kb forget` and `kb retract` erase
    it from; None when the id has a row or no merged entry. Read before the command runs:
    neither report carries it, and the erasure removes the entry."""
    if solo.store.get(item_id, INGEST_READER) is not None:
        return None
    found = solo.store.merged_entry(item_id)
    return None if found is None else found[0]


@contextmanager
def _classifier(solo: Solo) -> Iterator[ClassifyRole]:
    """The classify role for one `kb review accept`, `kb add`, local `kb ask` or local `kb
    rule` run, with a fresh budget. A ruling spends it only in step 7, classifying the ruling
    against open questions; a question spends it on its duplicate check.

    Its spend is added to harvest-status.json however the run ends, a stop on the budget or
    a crash included, so `kb status` shows it. The status file is read first, so an
    unreadable one stops the run before anything is written, and read again at the end, so
    what a harvest saved in between is kept.
    """
    load_status(solo.directory)
    classifier = build_classifier(solo.config)
    try:
        yield classifier
    finally:
        _add_spend(solo, classifier)


@contextmanager
def _withdrawal_classifier(solo: Solo) -> Iterator[ClassifyRole]:
    """The classify role for one withdrawal's re-checks (`kb forget`, `kb retract`), with a
    fresh budget.

    Unlike `_classifier`, it reads no status file first: an unreadable one must never block
    an erasure, a retraction or a hold. Its spend is added to harvest-status.json however
    the run ends, best-effort: when the file cannot be read or written, one stderr line says
    so, naming the error type, and the command's exit code stands.
    """
    classifier = build_classifier(solo.config)
    try:
        yield classifier
    finally:
        try:
            _add_spend(solo, classifier)
        except (HivewiseError, OSError) as exc:
            typer.echo(f"harvest status not updated ({type(exc).__name__})", err=True)


def _add_spend(solo: Solo, classifier: ClassifyRole) -> None:
    """Add the role's spend to harvest-status.json as the file is now, so what a harvest
    saved meanwhile is kept."""
    status = load_status(solo.directory)
    budget = classifier.budget
    status.spend[budget.role] = status.spend.get(budget.role, 0) + budget.spent
    save_status(solo.directory, status)


# Seconds each push request to the team server may take.
_PUSH_TIMEOUT = 30
# The push errors after which this device's key must be enrolled again.
_UNKNOWN_KEY = "HTTP 401 unknown_key"
_ENROL_AGAIN = frozenset({"HTTP 401 revoked_key", _UNKNOWN_KEY})
# What a push answered `unknown_key` prints when the server reports the key enrolled.
_UNVERIFIED = "push failed: the server could not verify this batch's signature"


def _not_enrolled(solo: Solo, key_id: str) -> bool:
    """Whether team mode refuses to sign with `key_id`: the server never reported it enrolled
    for the `[solo]` person (`is_enrolled`). The stderr line says so and names kb enrol.

    Checked before anything is approved, signed, stored, queued or discarded: an item signed
    under an approver the server does not hold for this key is rejected there after the
    queue has discarded its only local copy.
    """
    if is_enrolled(solo, key_id):
        return False
    server_url = (solo.config.team.server_url or "").rstrip("/")
    typer.echo(
        f"this device's key {key_id} is not enrolled on {server_url} for {solo.person_id}; "
        "run kb enrol",
        err=True,
    )
    return True


def _push(solo: Solo, key: Ed25519PrivateKey, key_id: str) -> PushReport:
    """Send the push queue to `[team] server_url` now, signed by this device's key."""
    with httpx.Client(timeout=_PUSH_TIMEOUT) as client:
        return push_all(solo, key=key, key_id=key_id, client=client, now=datetime.now(UTC))


def _push_line(report: PushReport) -> str:
    """The one line a push prints, every count in it."""
    return (
        f"pushed {report.sent_batches} batches: written {report.written}, merged "
        f"{report.merged}, noop {report.noop}, rejected {sum(report.rejected.values())}, "
        f"blocked {report.blocked}; {report.left} left"
    )


def _returned_line(report: PushReport) -> str | None:
    """The line naming the items a push put back for review, when it put any back."""
    if not report.returned:
        return None
    # A revoked key, a scope the approver does not read yet, an author name another person
    # holds for now: kb status lists which under server rejections.
    return (
        f"returned {report.returned} items for re-review (the server rejected them for now); "
        "run kb review"
    )


def _push_after_accept(solo: Solo, signer: tuple[Ed25519PrivateKey, KeyRecord]) -> None:
    """Push the queue a team-mode accept or add just added to, and print the push line (and
    the returned line). A failed push leaves its batch queued and says to run kb push, or kb
    enrol when the server refused the device key, or that the batch's signature failed
    (`_push_failure`); the accept stands, so it changes no exit code."""
    try:
        report = _push(solo, signer[0], signer[1].key_id)
    except (HivewiseError, OSError) as exc:  # a queued batch it cannot read: kb push names it
        typer.echo(f"push failed: {type(exc).__name__}; run kb push", err=True)
        return
    typer.echo(_push_line(report))
    returned = _returned_line(report)
    if returned is not None:
        typer.echo(returned)
    if report.error is not None:
        line = _push_failure(solo, signer[1].key_id, report.error, otherwise="run kb push")
        typer.echo(line, err=True)


class _Unanswered(Exception):
    """The server did not answer a key status; the message is the line to print."""


def _key_status(
    http: httpx.Client, server_url: str, key_id: str, person_id: str
) -> tuple[bool, bool]:
    """(enrolled, revoked) as the server reports `key_id` for `person_id`."""
    try:
        response = http.get(
            f"{server_url}/v1/keys/{key_id}/status", params={"person_id": person_id}
        )
    except (httpx.TransportError, httpx.InvalidURL) as exc:
        raise _Unanswered(f"server unreachable ({type(exc).__name__})") from None
    try:
        body = response.json() if response.status_code == 200 else None
    except ValueError:  # not JSON
        body = None
    if isinstance(body, dict):
        enrolled, revoked = body.get("enrolled"), body.get("revoked")
        if isinstance(enrolled, bool) and isinstance(revoked, bool):
            return enrolled, revoked
    raise _Unanswered(f"server answered {response.status_code} without a key status")


def _signature_failed(solo: Solo, key_id: str) -> bool:
    """Whether a push the server answered `unknown_key` failed only on its batch signature:
    the server reports this device's key enrolled, and not revoked, for the `[solo]` person
    (`GET /v1/keys/{key_id}/status`, the pair the key status route answers truthfully). An
    unanswered status counts as no, so the line falls back to kb enrol."""
    server_url = (solo.config.team.server_url or "").rstrip("/")
    try:
        with httpx.Client(timeout=_PUSH_TIMEOUT) as http:
            enrolled, revoked = _key_status(http, server_url, key_id, solo.person_id)
    except _Unanswered:
        return False
    return enrolled and not revoked


def _push_failure(solo: Solo, key_id: str, error: str, *, otherwise: str | None) -> str:
    """The stderr line for a push that failed with `error`, the batch still queued.

    Since the server answers a known key whose batch signature does not verify exactly as
    an unknown key, `unknown_key` from a key the server reports enrolled says the signature
    failed: `kb enrol` would report `enrolled` and change nothing. Any other refused key
    names kb enrol; every other failure names `otherwise`, when given.
    """
    if error == _UNKNOWN_KEY and _signature_failed(solo, key_id):
        return _UNVERIFIED
    then = "run kb enrol" if error in _ENROL_AGAIN else otherwise
    return f"push failed: {error}" + ("" if then is None else f"; {then}")


def _check_person_input(claim: str | None, kind: Kind | None) -> None:
    """Exit 1 with a one-line message for a claim or kind a person may not give."""
    try:
        check_person_input(claim=claim, kind=kind)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def _host(url: str) -> str:
    """The host a URL names, without its user info, port or path; never the URL itself."""
    try:
        host = urlparse(url).hostname
    except ValueError:  # an unclosed IPv6 bracket, say
        host = None
    return host or "an unknown host"


# The git store's remote, named by its setting: the directory's own name can say whose machine
# or share it is, so the path is never printed.
REMOTE_LEAVES = (
    "the store's records (claims, excerpts, source links, supporting records) are pushed to "
    "the git remote [store] remote names"
)


def _text_leaves_machine(config: Config) -> list[str]:
    """Every path by which text leaves this machine, naming hosts only."""
    models = config.models
    leaves: list[str] = []
    if config.store.adapter == "git" and config.store.remote is not None:
        leaves.append(REMOTE_LEAVES)
    if config.store.adapter == "postgres":
        # The database may be on another host. The variable is named, never the DSN it holds.
        leaves.append(
            "items (claims, excerpts, source links, projects) are stored in the Postgres "
            f"database {config.store.dsn_env} names"
        )
    if config.team.server_url is not None:
        leaves.append(
            "approved items (claims, excerpts, source links, projects) are pushed to "
            f"{_host(config.team.server_url)} by kb push"
        )
    if remote_mode(config):
        leaves.append(
            "kb's remote commands send their arguments (search queries, questions, projects, "
            "feedback notes, ruling claims, revocation reasons) to "
            f"{_host(config.team.server_url or '')}"
        )
    if models.embed.provider != "fake":
        # `kb search` embeds its query text with the same model as the claims (295).
        host = _host(models.embed.base_url)
        leaves.append(f"claims and search queries are sent to {host} for embedding")
    for role, settings in (
        ("extract", models.extract),
        ("redact", models.redact),
        ("screen", models.screen),
    ):
        if settings.provider != "fake":
            leaves.append(f"redacted text is sent to {_host(settings.base_url)} for {role}")
    if models.classify.provider != "fake":
        # The classify prompt carries each item's claim, project and valid_from date.
        host = _host(models.classify.base_url)
        leaves.append(f"claims, projects and dates are sent to {host} for classification")
    if models.answer.provider != "fake":
        host = _host(models.answer.base_url)
        leaves.append(f"questions and retrieved claims are sent to {host} for answering")
    browser = Path(config.harvest.sessions.session_browser_dir).expanduser()
    if session_browser_present(browser):
        leaves.append(
            "session-browser facets are summaries written by the model configured in "
            f"session-browser ({latest_facet_model(browser) or 'model unknown'})"
        )
    # The notifier's transports, in the order it tries them (controller ruling RF1-2). Only a
    # host is named: never the SMTP username, sender, password variable or port.
    for transport in config.notifier.transports:
        if transport == "slack":
            host = "slack.com"
        else:
            # Config refuses "email" in transports without [notifier.email].
            assert config.notifier.email is not None
            host = config.notifier.email.host
        leaves.append(
            "notices and dispute threads (item claims, excerpts, question text) are sent to "
            f"{host} by the notifier"
        )
    if config.slack is not None and config.slack.app:
        # Slack's API host is a constant, never config.
        leaves.append(
            "questions asked in Slack and their answers (item claims) are sent to slack.com "
            "by the Slack app"
        )
    return leaves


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
