"""Sessions connector: Claude Code, Codex, Copilot CLI and OpenCode sessions, each harvested
once it has settled.

A transcript file is a candidate once it has gone unwritten for ``settle``: its mtime is at
or before ``now - settle``. Only candidates are parsed, and one written to while it is parsed
is dropped for this run. OpenCode keeps every session in one database rather than a file per
session, so an OpenCode session is a candidate once its own end time is at or before
``now - settle``. A session is keyed ``<cli>:<session_id>``, and the cursor records the end
time each was harvested at, so a resumed session is harvested again once it settles with a
later end time, and never otherwise.

Harvest is incremental. The cursor also records, for each session decided on, the mtime its
file had when it was read: the stat taken before the parse, never a later one, which could
postdate what was read. A file whose mtime is the recorded one is not parsed again, since an
unchanged file cannot hold a later end. An OpenCode session has no file, so its end, read
from its messages' times without their text, stands in for the mtime: one that ended no
later than its recorded end is not parsed again, and one whose end cannot be read is
parsed. The database is read through one reader per fetch. Sessions waiting for a summary
are parsed on every run. A cursor from before mtimes were recorded holds plain end times;
its sessions are parsed once more and recorded with their mtimes.

A session is harvested in facets mode when session-browser has summarised it. A summary
enriched before the session's end, as for a resumed session that session-browser has not yet
summarised again, counts as no summary (rulings R29, R31: a facet without its own enrichment
time is dated by its file's mtime), and so does one that renders blank (ruling R32). Without
a summary a session waits while session-browser is installed and the session ended less than
``facet_grace`` ago, since one may still come. After that, or when session-browser is not
installed, native mode harvests the transcript's own turns. A transcript with no user turn,
as for a session whose prompts came through the Agent SDK, is served only in facets mode;
without a summary it is recorded as ignored (ruling R45). An ignored session's unchanged file,
or unchanged OpenCode end, is not parsed again unless a summary that can stand for its
recorded end arrives.

Accepted caveats:

- A Codex rollout whose ``session_meta`` id differs from the id in its filename is looked up
  by the filename's id before the parse, misses, and is parsed every run. That is harmless:
  it is found done.
- A session found under two paths with different mtimes, as through a linked directory, is
  parsed every run through whichever path does not hold the recorded mtime, found done, and
  recorded at that path's mtime, so the cursor moves every run though nothing is served.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

from hivewise_connectors.sessions.claude import discover_claude, parse_claude
from hivewise_connectors.sessions.codex import _id_from_name, discover_codex, parse_codex
from hivewise_connectors.sessions.copilot import discover_copilot, parse_copilot
from hivewise_connectors.sessions.facets import (
    Facet,
    load_facet,
    render_facet,
    session_browser_present,
)
from hivewise_connectors.sessions.opencode import OpenCodeReader
from hivewise_connectors.sessions.transcript import Transcript, file_mtime, render_turns
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.project import project_for_cwd


class _Done(BaseModel):
    """How a session was decided: the end time it was harvested or ignored at, the mtime its
    file had when it was read (None for OpenCode and for an entry from before mtimes), and
    whether it was ignored rather than harvested."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ended_at: AwareDatetime
    mtime: AwareDatetime | None = None
    ignored: bool = False

    @model_validator(mode="before")
    @classmethod
    def _end_time_alone(cls, value: object) -> object:
        """An M2a cursor holds each session's end time alone, as an ISO string."""
        return {"ended_at": value} if isinstance(value, str) else value

    def stored(self) -> dict[str, object]:
        entry: dict[str, object] = {"ended_at": _iso(self.ended_at)}
        if self.mtime is not None:
            entry["mtime"] = _iso(self.mtime)
        if self.ignored:
            entry["ignored"] = True
        return entry


class _Cursor(BaseModel):
    """How each decided session was decided, by ``<cli>:<session_id>``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    done: dict[str, _Done]


CLIS = ("claude", "codex", "copilot", "opencode")  # every CLI this connector can read


class _Source(NamedTuple):
    """A CLI that writes one transcript file per session."""

    cli: str
    discover: Callable[[], Iterable[Path]]
    key_for_path: Callable[[Path], str]  # the key of the session a file holds, unparsed
    parse: Callable[[Path], Transcript | None]


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="microseconds")


def _key(transcript: Transcript) -> str:
    return f"{transcript.cli}:{transcript.session_id}"


def _link(transcript: Transcript) -> str:
    return f"session://{transcript.cli}/{transcript.session_id}"


def _current(facet: Facet | None, ended_at: datetime) -> Facet | None:
    """``facet`` when it can stand for the session that ended at ``ended_at``, else None.

    A facet enriched before the session's end summarises an earlier end of a resumed session
    (rulings R29, R31), and one that renders blank has nothing to harvest (ruling R32).
    """
    if facet is None or not render_facet(facet):
        return None
    if facet.enriched_at is not None and facet.enriched_at < ended_at:
        return None
    return facet


class SessionsConnector:
    """Serves each settled session once per end time, in order of end time and then link.

    ``waiting`` counts the sessions still inside the settle window, a transcript file there
    unparsed (ruling R30), and the settled sessions held back for a session-browser summary.
    ``ignored`` counts, on every run, the settled sessions that hold nothing to harvest: a
    file with no record, or a transcript with no user turn and no summary, such as a session
    whose prompts came through the Agent SDK (ruling R45). A file that cannot be read is
    skipped for this run and stays out of the cursor, so the next run tries it again. When
    one session is found in two files, as through a linked directory, the file with the
    later end time is served.

    Only the CLIs named in ``clis`` are looked for, each source being opt-in (D11); a CLI
    left out is never read.
    """

    name = "sessions"

    def __init__(
        self,
        *,
        claude_projects_dir: Path,
        codex_sessions_dir: Path,
        copilot_state_dir: Path,
        opencode_db: Path,
        session_browser_dir: Path | None,
        settle: timedelta,
        facet_grace: timedelta,
        clis: Collection[str] = CLIS,
    ) -> None:
        self.clis = tuple(cli for cli in CLIS if cli in clis)
        self.claude_projects_dir = claude_projects_dir.expanduser()
        self.codex_sessions_dir = codex_sessions_dir.expanduser()
        self.copilot_state_dir = copilot_state_dir.expanduser()
        self.opencode_db = opencode_db.expanduser()
        self.session_browser_dir = (
            session_browser_dir.expanduser() if session_browser_dir is not None else None
        )
        self.settle = settle
        self.facet_grace = facet_grace

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        done = _Cursor.model_validate_json(cursor).done if cursor is not None else {}
        settled, waiting, skipped = self._scan(now - self.settle, done)
        latest: dict[str, tuple[Transcript, datetime | None]] = {}
        for transcript, written in settled:
            held = latest.get(_key(transcript))
            # Discovery is in path order, so an equal end time keeps the first path.
            if held is None or transcript.ended_at > held[0].ended_at:
                latest[_key(transcript)] = (transcript, written)

        browser = self.session_browser_dir
        installed = browser is not None and session_browser_present(browser)
        state = dict(done)
        ignored = len(skipped - latest.keys())
        ready: list[tuple[Transcript, datetime | None, Facet | None]] = []
        for key, (transcript, written) in latest.items():
            prior = done.get(key)
            # An ignored session is done for native mode only: a summary or a typed prompt
            # may yet make it worth serving.
            if prior is not None and not prior.ignored and prior.ended_at >= transcript.ended_at:
                state[key] = _Done(ended_at=prior.ended_at, mtime=written)
                continue
            facet = load_facet(browser, transcript.session_id) if browser is not None else None
            facet = _current(facet, transcript.ended_at)
            if facet is None and installed and transcript.ended_at > now - self.facet_grace:
                waiting += 1
                continue
            if facet is None and not any(turn.role == "user" for turn in transcript.turns):
                ignored += 1
                state[key] = _Done(ended_at=transcript.ended_at, mtime=written, ignored=True)
                continue
            ready.append((transcript, written, facet))
        ready.sort(key=lambda entry: (entry[0].ended_at, _link(entry[0])))
        served = ready[: max(limit, 0)]
        for transcript, written, _ in served:
            state[_key(transcript)] = _Done(ended_at=transcript.ended_at, mtime=written)

        if state == done:
            next_cursor = cursor
        else:
            next_cursor = json.dumps(
                {"done": {key: entry.stored() for key, entry in sorted(state.items())}}
            )
        return FetchResult(
            documents=[self._document(transcript, facet) for transcript, _, facet in served],
            next_cursor=next_cursor,
            waiting=waiting,
            ignored=ignored,
        )

    def _sources(self) -> list[_Source]:
        """The listed CLIs with a file per session. Each ``parse`` looks its parser up in
        this module when it is called, so a parser patched here is the one used."""
        sources = [
            _Source(
                cli="claude",
                discover=lambda: discover_claude(self.claude_projects_dir),
                key_for_path=lambda path: f"claude:{path.stem}",
                parse=lambda path: parse_claude(path),
            ),
            _Source(
                cli="codex",
                discover=lambda: discover_codex(self.codex_sessions_dir),
                key_for_path=lambda path: f"codex:{_id_from_name(path)}",
                parse=lambda path: parse_codex(path),
            ),
            _Source(
                cli="copilot",
                discover=lambda: discover_copilot(self.copilot_state_dir),
                key_for_path=lambda path: f"copilot:{path.parent.name}",
                parse=lambda path: parse_copilot(path),
            ),
        ]
        return [source for source in sources if source.cli in self.clis]

    def _scan(
        self, cutoff: datetime, done: dict[str, _Done]
    ) -> tuple[list[tuple[Transcript, datetime | None]], int, set[str]]:
        """The settled sessions, parsed, each with its file's mtime as read before the parse
        (None for OpenCode); how many sessions have not settled; and the keys of the settled
        ones that hold nothing to harvest and were not parsed into a transcript.

        A file written after ``cutoff`` is not parsed, and one written to while it is parsed
        counts as written after it. One that vanishes or cannot be read is skipped, and one
        with no record holds nothing. One whose mtime is the one its session was decided at
        is not parsed: it holds nothing new, and when its session was ignored it still holds
        nothing, unless a summary that can stand for it has since arrived. An OpenCode
        session is settled once it ended at or before ``cutoff``, and one that ended after
        it is not parsed. Its end is read before the parse, without its messages' data, and
        the file rule applies to it with that end for the mtime: one that ended no later
        than its recorded end is not parsed. One whose end cannot be read is parsed, and
        the parse settles it.
        """
        settled: list[tuple[Transcript, datetime | None]] = []
        live = 0
        nothing: set[str] = set()
        for source in self._sources():
            for path in source.discover():
                key = source.key_for_path(path)
                try:
                    written = file_mtime(path)
                    if written > cutoff:
                        live += 1  # still being written, or only just finished
                        continue
                    prior = done.get(key)
                    if (
                        prior is not None
                        and prior.mtime == written
                        and self._still_decided(key, prior, nothing)
                    ):
                        continue
                    transcript = source.parse(path)
                    if file_mtime(path) != written:
                        live += 1  # resumed while it was read: it has not settled
                        continue
                except OSError:
                    continue
                if transcript is None:
                    nothing.add(key)
                else:
                    settled.append((transcript, written))
        if "opencode" not in self.clis:
            return settled, live, nothing
        # One reader for the whole scan. An absent or unreadable database yields no session,
        # never an error.
        with OpenCodeReader(self.opencode_db) as reader:
            for session_id in reader.roots():
                key = f"opencode:{session_id}"
                # Its end, read without its messages' data, stands in for a file's mtime. None
                # decides nothing: the parse settles the session.
                ended = reader.ended_at(session_id)
                if ended is not None and ended > cutoff:
                    live += 1
                    continue
                prior = done.get(key)
                if (
                    ended is not None
                    and prior is not None
                    and prior.ended_at >= ended
                    and self._still_decided(key, prior, nothing)
                ):
                    continue
                transcript = reader.parse(session_id)
                if transcript is None:
                    continue
                if transcript.ended_at > cutoff:
                    live += 1
                else:
                    settled.append((transcript, None))
        return settled, live, nothing

    def _still_decided(self, key: str, prior: _Done, nothing: set[str]) -> bool:
        """Whether a session unchanged since it was decided as ``prior`` stays decided,
        unparsed.

        A harvested one does. An ignored one does, and is added to ``nothing``, unless a
        summary that can stand for its recorded end has since arrived: then it is parsed.
        """
        if not prior.ignored:
            return True
        if self._summarised(key, prior):
            return False
        nothing.add(key)
        return True

    def _summarised(self, key: str, prior: _Done) -> bool:
        """Whether an ignored session now has a summary that can stand for its recorded end.

        Only the facet file is read, never the transcript.
        """
        if self.session_browser_dir is None:
            return False
        facet = load_facet(self.session_browser_dir, key.partition(":")[2])
        return _current(facet, prior.ended_at) is not None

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
