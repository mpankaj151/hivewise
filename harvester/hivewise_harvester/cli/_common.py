"""Helpers the kb command modules share."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import typer

from hivewise_connectors.sessions.facets import latest_facet_model, session_browser_present
from hivewise_core.classify import ClassifyRole
from hivewise_core.config import Config, build_classifier
from hivewise_core.errors import HivewiseError, NotAuthorised, NotFound
from hivewise_core.ingest import check_person_input
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.schema import Kind
from hivewise_harvester.harvest import load_status, save_status
from hivewise_harvester.solo import Solo, open_solo

DirOption = Annotated[
    Path, typer.Option("--dir", help="Directory holding kb.toml", show_default=False)
]

JsonOption = Annotated[bool, typer.Option("--json", help="Machine-readable output")]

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
    except NotAuthorised as exc:
        typer.echo(f"not allowed: {exc}", err=True)
        raise typer.Exit(1) from exc
    except HivewiseError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    finally:
        solo.store.close()
    if code:
        raise typer.Exit(code)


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
    """The classify role for one `kb review accept` or `kb add` run, with a fresh budget.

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


def _text_leaves_machine(config: Config) -> list[str]:
    """Every path by which text leaves this machine, naming hosts only."""
    models = config.models
    leaves: list[str] = []
    if config.store.adapter == "postgres":
        # The database may be on another host. The variable is named, never the DSN it holds.
        leaves.append(
            "items (claims, excerpts, source links, projects) are stored in the Postgres "
            f"database {config.store.dsn_env} names"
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
