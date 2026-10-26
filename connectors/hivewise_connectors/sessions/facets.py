"""Session-browser facets: the per-session summaries that facets mode harvests.

Session-browser keeps ``<dir>/registry.db`` and writes one ``<dir>/facets/<session_id>.json``
for each session it has summarised. A facet holds the summary sections at its top level and
the summariser's ``provider``, ``model`` and ``enriched_at`` under ``_meta``. Every other key
is ignored, so a newer session-browser that adds keys still loads.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from hivewise_connectors.sessions.transcript import file_mtime, parse_timestamp

REGISTRY = "registry.db"
FACETS_DIR = "facets"


class Facet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    session_id: str
    brief_summary: str = ""
    goal: str = ""
    accomplishments: list[str] = []
    key_decisions: list[str] = []
    explorations: list[str] = []
    open_threads: list[str] = []
    provider: str | None = None  # from _meta.provider
    model: str | None = None  # from _meta.model
    enriched_at: AwareDatetime | None = None  # from _meta.enriched_at


def session_browser_present(directory: Path) -> bool:
    """Whether session-browser is installed at ``directory``: its registry exists there."""
    return os.path.exists(directory / REGISTRY)  # False, not an error, when unreadable


def latest_facet_model(directory: Path) -> str | None:
    """``provider/model`` of the most recently written facet, for display; None when unknown.

    The values come from a file on disk, so only printable characters are kept (no line
    break or escape character), user info in a URL is removed, and the result is clipped
    to 80 characters (finding 298).
    """
    try:
        newest = max(
            (directory / FACETS_DIR).glob("*.json"),
            key=lambda path: (path.stat().st_mtime, path.name),
            default=None,
        )
    except OSError:
        newest = None
    facet = None if newest is None else load_facet(directory, newest.stem)
    parts = () if facet is None else (facet.provider, facet.model)
    shown = "/".join(_one_safe_line(part) for part in parts if part)
    return shown[:_SHOWN_MAX] or None


_SHOWN_MAX = 80
_USER_INFO = re.compile(r"//[^/@]*@")


def _one_safe_line(value: str) -> str:
    printable = "".join(c for c in value if c.isprintable())
    return _USER_INFO.sub("//", printable)


def load_facet(directory: Path, session_id: str) -> Facet | None:
    """The facet session-browser wrote for ``session_id``, or None.

    None when the file is missing or unreadable, is not UTF-8 JSON, is not a JSON object, or
    its sections fail validation; also for a ``session_id`` holding a path separator, which
    would name a file outside the facets directory. ``session_id`` is the argument unless the
    file carries its own. A ``_meta`` value of the wrong type is unknown, never a reason to
    drop the summary. ``enriched_at`` takes an ISO 8601 time, a naive one read as UTC; when
    ``_meta.enriched_at`` is missing or does not parse, the file's mtime in UTC stands in, so
    every loaded facet can be dated against the session's end (ruling R31).
    """
    if "/" in session_id or "\\" in session_id:
        return None
    path = directory / FACETS_DIR / f"{session_id}.json"
    try:
        # Stat before reading: a summary rewritten in between is dated early, never late.
        written = file_mtime(path)
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        return None
    if not isinstance(raw, dict):
        return None
    meta = raw.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    try:
        return Facet.model_validate(
            {"session_id": session_id}
            | raw
            | {
                "provider": _text(meta.get("provider")),
                "model": _text(meta.get("model")),
                "enriched_at": parse_timestamp(meta.get("enriched_at")) or written,
            }
        )
    except ValidationError:
        return None


def render_facet(facet: Facet) -> str:
    """The facet as labelled lines, list sections as ``- item`` lines; empty sections omitted.

    Values are stripped, and a list item that is blank once stripped is left out.
    """
    lines: list[str] = []
    for label, value in (("Summary", facet.brief_summary), ("Goal", facet.goal)):
        if value.strip():
            lines.append(f"{label}: {value.strip()}")
    for label, items in (
        ("Accomplishments", facet.accomplishments),
        ("Key decisions", facet.key_decisions),
        ("Explorations", facet.explorations),
        ("Open threads", facet.open_threads),
    ):
        kept = [item.strip() for item in items if item.strip()]
        if kept:
            lines.append(f"{label}:")
            lines.extend(f"- {item}" for item in kept)
    return "\n".join(lines)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
