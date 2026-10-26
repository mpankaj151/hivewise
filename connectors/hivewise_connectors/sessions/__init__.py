"""Sessions connector: Claude Code and Codex CLI sessions, each harvested once it has settled.

A transcript is a candidate once its file has gone unwritten for ``settle``: its mtime is at
or before ``now - settle``. Only candidates are parsed, and one written to while it is parsed
is dropped for this run. A session is keyed ``<cli>:<session_id>``, and the cursor records
the end time each was harvested at, so a resumed session is harvested again once it settles
with a later end time, and never otherwise.

A session is harvested in facets mode when session-browser has summarised it. A summary
enriched before the session's end, as for a resumed session that session-browser has not yet
summarised again, counts as no summary (rulings R29, R31: a facet without its own enrichment
time is dated by its file's mtime), and so does one that renders blank (ruling R32). Without
a summary a session waits while session-browser is installed and the session ended less than
``facet_grace`` ago, since one may still come. After that, or when session-browser is not
installed, native mode harvests the transcript's own turns.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict

from hivewise_connectors.sessions.claude import discover_claude, parse_claude
from hivewise_connectors.sessions.codex import discover_codex, parse_codex
from hivewise_connectors.sessions.facets import (
    Facet,
    load_facet,
    render_facet,
    session_browser_present,
)
from hivewise_connectors.sessions.transcript import Transcript, file_mtime, render_turns
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.project import project_for_cwd


class _Cursor(BaseModel):
    """The end time each harvested session was harvested at, by ``<cli>:<session_id>``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    done: dict[str, AwareDatetime]


def _key(transcript: Transcript) -> str:
    return f"{transcript.cli}:{transcript.session_id}"


def _link(transcript: Transcript) -> str:
    return f"session://{transcript.cli}/{transcript.session_id}"


def _current(facet: Facet | None, transcript: Transcript) -> Facet | None:
    """``facet`` when it can stand for the session, else None.

    A facet enriched before the session's end summarises an earlier end of a resumed session
    (rulings R29, R31), and one that renders blank has nothing to harvest (ruling R32).
    """
    if facet is None or not render_facet(facet):
        return None
    if facet.enriched_at is not None and facet.enriched_at < transcript.ended_at:
        return None
    return facet


class SessionsConnector:
    """Serves each settled session once per end time, in order of end time and then link.

    ``waiting`` counts the transcripts still inside the settle window, unparsed (ruling R30),
    and the settled sessions held back for a session-browser summary. ``ignored`` counts the
    settled transcripts that hold no harvestable turn, such as a session whose prompts came
    through the Agent SDK rather than typed (ruling R45). A file that cannot be read is
    skipped for this run and stays out of the cursor, so the next run tries it again. When
    one session is found in two files, as through a linked directory, the file with the
    later end time is served.
    """

    name = "sessions"

    def __init__(
        self,
        *,
        claude_projects_dir: Path,
        codex_sessions_dir: Path,
        session_browser_dir: Path | None,
        settle: timedelta,
        facet_grace: timedelta,
    ) -> None:
        self.claude_projects_dir = claude_projects_dir.expanduser()
        self.codex_sessions_dir = codex_sessions_dir.expanduser()
        self.session_browser_dir = (
            session_browser_dir.expanduser() if session_browser_dir is not None else None
        )
        self.settle = settle
        self.facet_grace = facet_grace

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        done = _Cursor.model_validate_json(cursor).done if cursor is not None else {}
        settled, waiting, ignored = self._scan(now - self.settle)
        latest: dict[str, Transcript] = {}
        for transcript in settled:
            held = latest.get(_key(transcript))
            # Discovery is in path order, so an equal end time keeps the first path.
            if held is None or transcript.ended_at > held.ended_at:
                latest[_key(transcript)] = transcript

        browser = self.session_browser_dir
        installed = browser is not None and session_browser_present(browser)
        ready: list[tuple[Transcript, Facet | None]] = []
        for key, transcript in latest.items():
            if key in done and done[key] >= transcript.ended_at:
                continue
            facet = load_facet(browser, transcript.session_id) if browser is not None else None
            facet = _current(facet, transcript)
            if facet is None and installed and transcript.ended_at > now - self.facet_grace:
                waiting += 1
                continue
            ready.append((transcript, facet))
        ready.sort(key=lambda pair: (pair[0].ended_at, _link(pair[0])))
        served = ready[: max(limit, 0)]

        if not served:
            return FetchResult(documents=[], next_cursor=cursor, waiting=waiting, ignored=ignored)
        state = done | {_key(transcript): transcript.ended_at for transcript, _ in served}
        next_cursor = json.dumps(
            {
                "done": {
                    key: when.isoformat(timespec="microseconds")
                    for key, when in sorted(state.items())
                }
            }
        )
        return FetchResult(
            documents=[self._document(transcript, facet) for transcript, facet in served],
            next_cursor=next_cursor,
            waiting=waiting,
            ignored=ignored,
        )

    def _scan(self, cutoff: datetime) -> tuple[list[Transcript], int, int]:
        """The sessions whose files were last written at or before ``cutoff``, parsed; how
        many files were written after it; and how many settled files held no session.

        A file written after ``cutoff`` is not parsed, and one written to while it is parsed
        counts as written after it. One that vanishes or cannot be read is skipped; one with
        no user turn is not a session, and is counted as ignored.
        """
        sources: list[tuple[Iterable[Path], Callable[[Path], Transcript | None]]] = [
            (discover_claude(self.claude_projects_dir), parse_claude),
            (discover_codex(self.codex_sessions_dir), parse_codex),
        ]
        settled: list[Transcript] = []
        live = ignored = 0
        for paths, parse in sources:
            for path in paths:
                try:
                    written = file_mtime(path)
                    if written > cutoff:
                        live += 1  # still being written, or only just finished
                        continue
                    transcript = parse(path)
                    if file_mtime(path) != written:
                        live += 1  # resumed while it was read: it has not settled
                        continue
                except OSError:
                    continue
                if transcript is None:
                    ignored += 1
                else:
                    settled.append(transcript)
        return settled, live, ignored

    def _document(self, transcript: Transcript, facet: Facet | None) -> Document:
        project = project_for_cwd(transcript.cwd)
        metadata = {"cli": transcript.cli, "path": transcript.path}
        if facet is None:
            return Document(
                connector=self.name,
                link=_link(transcript),
                kind="session_native",
                text=render_turns(transcript.turns),
                participants=["user", "assistant"],
                captured_at=transcript.ended_at,
                started_at=transcript.started_at,
                project=project,
                metadata={"mode": "native"} | metadata,
            )
        facet_model = "/".join(part for part in (facet.provider, facet.model) if part)
        return Document(
            connector=self.name,
            link=_link(transcript),
            kind="session_facets",
            text=render_facet(facet),
            participants=["user", "assistant"],
            captured_at=facet.enriched_at or transcript.ended_at,
            started_at=transcript.started_at,
            project=project,
            metadata={"mode": "facets"}
            | metadata
            | ({"facet_model": facet_model} if facet_model else {}),
        )
