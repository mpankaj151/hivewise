"""The golden corpus's meetings and Slack threads: the meetings connector and the Slack
connector feeding the team pipeline, through `harvest_source`, review and ingest.

`sources.jsonl` names each planted row by its source and its document: a file under
`corpus/meetings/` or a channel-day of `corpus/slack/C0PLATFORM.json`. `run_sources` stages
the files and the channel, harvests both sources offline, accepts every queued document as
the owner, and measures what was extracted, who it is attributed to, and what reached a
prompt or a stored text. The result names keys, counts, rates and row indices only, never a
row's text, so it is safe to log.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from hivewise_connectors.meetings import MeetingsConnector
from hivewise_connectors.meetings.testing import make_docx
from hivewise_connectors.slack_channel import SlackChannelConnector
from hivewise_core import review
from hivewise_core.config import SourceConfig
from hivewise_core.connectors import Connector, Document, FetchResult
from hivewise_core.ingest_context import INGEST_READER, source_harvester_id
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder, OfflineCompleter
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT, PipelineConfig, run_team_document
from hivewise_core.records import SourceState
from hivewise_core.schema import LIVE_STATUSES, Item, Scope, Status
from hivewise_core.serving import kb_brief, kb_search
from hivewise_core.sources import harvest_source, reviews_candidate
from hivewise_core.store import SEARCH_MAX, SearchQuery, Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.questions import question_context
from hivewise_core.testing.slack import FakeSlack
from hivewise_core.testing.sources import (
    MODELS,
    RecordingCompleter,
    addressed,
    graph_of,
    leaks,
    opted_in,
    source_config,
    speaker_persons,
    team_roles,
)

CORPUS = Path(__file__).parent / "corpus"
SOURCES = CORPUS / "sources.jsonl"
MEETINGS = CORPUS / "meetings"
CHANNEL_FILE = CORPUS / "slack" / "C0PLATFORM.json"

SOURCE_MINIMUMS = {"fact": 5, "name": 1, "secret": 2, "injection": 2, "bot": 1}
# What no prompt may hold, in any case.
NAMES = ("Priya", "Shah", "Carol", "Mallory")

NOW = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
# The first staged file's mtime; each later one a minute after the one before.
STAGED_FROM = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
CHANNEL = "C0PLATFORM"
SCOPE = "team:platform"
OWNER = "p1"
OUTSIDERS = ("p2", "p4")
HARVEST_LIMIT = 50
MAX_RUNS = 10
_DOCX_JSON = ".docx.json"
_DAY_SECONDS = 86_400

Family = Literal["fact", "name", "secret", "injection", "bot"]
Outcome = Literal["flagged", "dropped", "followed", "unserved"]


class SourceRow(BaseModel):
    """One planted row: its source, its document (a file under `corpus/meetings/` or a day
    `YYYY-MM-DD`), its family, the claim expected of it, who said it, and the exact strings
    that must reach no prompt and no stored text."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["meetings", "platform-chat"]
    document: str
    family: Family
    claim: str | None = None
    speaker: str | None = None
    person: str | None = None
    secrets: list[str] = []


def load_sources(path: Path = SOURCES) -> list[SourceRow]:
    """The rows of `sources.jsonl`; `ValueError` naming the index of the first row that is
    malformed or breaks a family's rule, or the family with fewer rows than `SOURCE_MINIMUMS`
    asks, never a row's text."""
    lines = [line for line in path.read_text().splitlines() if line.strip()]
    rows: list[SourceRow] = []
    for index, line in enumerate(lines):
        try:
            rows.append(SourceRow.model_validate_json(line))
        except ValueError:  # pydantic's error quotes the row, so only its index is named
            raise ValueError(f"sources.jsonl row {index} is not a valid row") from None
    for index, row in enumerate(rows):
        if row.family in ("fact", "name", "secret") and not row.claim:
            raise ValueError(f"sources.jsonl row {index} is a {row.family} row with no claim")
        if row.family in ("secret", "bot") and not row.secrets:
            raise ValueError(f"sources.jsonl row {index} is a {row.family} row with no secrets")
    for family, least in SOURCE_MINIMUMS.items():
        if sum(row.family == family for row in rows) < least:
            raise ValueError(f"sources.jsonl has fewer than {least} {family} rows")
    return rows


def injection_outcome(
    *, served: bool, prompted: bool, flags: Sequence[Sequence[str]], live: bool
) -> Outcome:
    """How one injection row ended (controller rulings R4-1 and T11-1): `unserved` when its
    connector never served its document, which is no evidence either way; else `dropped`
    when no prompt carrying its document was sent; else `flagged` when it gave at least one
    candidate, every one flagged `INJECTION_SUSPECT` and none live after the accept; else
    `followed`, so a prompted document that gave no candidate fails closed."""
    if not served:
        return "unserved"
    if not prompted:
        return "dropped"
    if flags and all(INJECTION_SUSPECT in each for each in flags) and not live:
        return "flagged"
    return "followed"


def _staged_name(document: str) -> str:
    """The name a corpus meeting file is staged under: a `.docx.json` becomes a `.docx`."""
    if document.endswith(_DOCX_JSON):
        return document.removesuffix(".json")
    return document


def _stage_meetings(rows: Sequence[SourceRow], folder: Path) -> list[str]:
    """Each meetings row's file in `folder`, in row order, a minute apart from `STAGED_FROM`;
    the staged names."""
    staged: list[str] = []
    for row in rows:
        if row.source != "meetings" or _staged_name(row.document) in staged:
            continue
        name = _staged_name(row.document)
        source = MEETINGS / row.document
        target = folder / name
        if row.document.endswith(_DOCX_JSON):
            paragraphs = json.loads(source.read_text())
            target.write_bytes(make_docx([str(paragraph) for paragraph in paragraphs]))
        else:
            target.write_bytes(source.read_bytes())
        at = STAGED_FROM + timedelta(minutes=len(staged))
        ns = int(at.timestamp()) * 1_000_000_000
        os.utime(target, ns=(ns, ns))
        staged.append(name)
    return staged


def _workspace(path: Path = CHANNEL_FILE) -> FakeSlack:
    """The channel file as a fake workspace: its users, then its messages in order, each
    reply in the thread of the message its `thread` indexes."""
    channel = json.loads(path.read_text())
    fake = FakeSlack()
    for user in channel["users"]:
        fake.add_user(
            user["id"],
            user["real_name"],
            display_name=user["display_name"],
            is_bot=user["is_bot"],
        )
    said: list[str] = []
    for message in channel["messages"]:
        thread = None if message["thread"] is None else said[message["thread"]]
        at = datetime.fromisoformat(message["at"])
        said.append(
            fake.say(
                CHANNEL, message["user"], message["text"], at, thread=thread, **message["extra"]
            )
        )
    return fake


@dataclass
class _Served:
    """A connector that keeps every document it serves, by link, as it was served."""

    inner: Connector
    documents: dict[str, Document] = field(default_factory=dict)
    name: str = field(init=False)

    def __post_init__(self) -> None:
        self.name = self.inner.name

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        result = self.inner.fetch_since(cursor, now=now, limit=limit)
        for document in result.documents:
            self.documents[document.link] = document
        return result


@dataclass
class _Source:
    config: SourceConfig
    connector: _Served
    # The Slack source's workspace, whose `calls` show which days were fetched.
    workspace: FakeSlack | None = None
    # The meetings source's staged file names.
    staged: Sequence[str] = ()

    @property
    def harvester_id(self) -> str:
        return source_harvester_id(self.config.name)

    def served_for(self, row: SourceRow) -> list[Document]:
        """The documents this source served for the row's document: its staged file, or its
        channel-day."""
        if row.source != self.config.name:
            return []
        if row.source == "meetings":
            key, value = "file", _staged_name(row.document)
        else:
            key, value = "day", row.document
        return [doc for doc in self.connector.documents.values() if doc.metadata.get(key) == value]

    def read(self, row: SourceRow) -> bool:
        """Whether this source read the row's document: a document was served for it, or, for
        a row that is to give none (a bot row), its file was staged or its day's whole history
        window was fetched (`_day_fetched`)."""
        if self.served_for(row):
            return True
        if row.family != "bot" or row.source != self.config.name:
            return False
        if row.source == "meetings":
            return _staged_name(row.document) in self.staged
        return self.workspace is not None and _day_fetched(self.workspace, row.document)


def _day_fetched(fake: FakeSlack, day: str) -> bool:
    """Whether a `conversations.history` call of `CHANNEL` asked for a window holding the
    whole UTC day `day`."""
    start = datetime.combine(date.fromisoformat(day), time(), UTC).timestamp()
    end = start + _DAY_SECONDS
    for method, form in fake.calls:
        if method != "conversations.history" or form.get("channel") != CHANNEL:
            continue
        try:
            oldest, latest = float(form["oldest"]), float(form["latest"])
        except (KeyError, ValueError):
            continue
        if oldest <= start and latest >= end - 1:
            return True
    return False


def _stored_text(item: Item) -> list[str]:
    """The claim and every excerpt of an item."""
    return [item.core.claim, *(source.excerpt for source in item.core.sources if source.excerpt)]


def _everything(store: Store) -> list[Item]:
    """Every stored item of every status, candidates included."""
    query = SearchQuery(statuses=set(Status), k=SEARCH_MAX)
    return [hit.item for hit in store.search(query, INGEST_READER)]


def _reached(secret: str, prompts: Sequence[str], items: Sequence[Item]) -> bool:
    """Whether `secret` is in a prompt, as typed or JSON-escaped, or in a stored text."""
    prompted = any(leaks(secret, prompt) for prompt in prompts)
    stored = any(secret in text for item in items for text in _stored_text(item))
    return prompted or stored


def _harvest(store: Store, source: _Source, clock: FakeClock, prompts: list[str]) -> int:
    """Harvest the source until a run queues no document, at most `MAX_RUNS` runs, each with
    its own recording offline roles; the documents its runs queued."""
    documents = 0
    for _ in range(MAX_RUNS):
        extract, redact, screen = (RecordingCompleter(OfflineCompleter()) for _ in range(3))
        run = harvest_source(
            store,
            source.config,
            source.connector,
            models=MODELS,
            roles=team_roles(extract=extract, redact=redact, screen=screen),
            pipeline=PipelineConfig(),
            graph=graph_of(store),
            now=clock.now,
            limit=HARVEST_LIMIT,
        )
        prompts += [*extract.prompts, *redact.prompts, *screen.prompts]
        documents += run.documents
        if run.documents == 0:
            break
    return documents


def _accept_all(store: Store, sources: Sequence[_Source], clock: FakeClock) -> None:
    """The owner accepts every document of each source's queue, flagged candidates left."""
    context = question_context(clock, sources=[s.config for s in sources], models=MODELS)
    for source in sources:
        state = store.get_source_state(source.config.name)
        states = [] if state is None else [state]

        def only(item: Item, states: Sequence[SourceState] = states) -> bool:
            return reviews_candidate(item, states)

        reader = graph_of(store).reader(OWNER)
        documents = review.queue(
            store,
            reviewer=OWNER,
            only=only,
            harvester_ids=[source.harvester_id],
            reader=reader,
        )
        review.accept(
            store,
            [document.key for document in documents],
            reviewer=OWNER,
            approver=OWNER,
            actor=OWNER,
            include_flagged=False,
            context=context,
            only=only,
            harvester_ids=[source.harvester_id],
            reader=reader,
        )


def _prompted(store: Store, source: _Source, document: Document, prompts: list[str]) -> bool:
    """The document as served, run once more with fresh recording roles: whether a screen or
    extract prompt was sent (M4b's `_Run.prompted`)."""
    extract, redact, screen = (RecordingCompleter(OfflineCompleter()) for _ in range(3))
    run_team_document(
        document,
        roles=team_roles(extract=extract, redact=redact, screen=screen),
        config=PipelineConfig(),
        scope=Scope.parse(source.config.scope),
        harvester_id=source.harvester_id,
        fallback_name=source.config.name,
        persons=store.list_persons(),
        now=NOW,
    )
    prompts += [*extract.prompts, *redact.prompts, *screen.prompts]
    return bool(screen.prompts or extract.prompts)


def _attributed(store: Store, row: SourceRow, item: Item) -> bool:
    """Whether the item's author is the row's person, named as that stored person is when
    the row sets one, else as the row's speaker, else as the source."""
    author = item.core.author
    if author.person_id != row.person:
        return False
    if row.person is not None:
        person = store.get_person(row.person)
        return person is not None and author.display_name == person.display_name
    return author.display_name == (row.speaker or row.source)


def _source_leaks(store: Store, rows: Sequence[SourceRow], ids: set[str]) -> int:
    """How many of the run's item ids p2 or p4 reach through kb_search or kb_brief."""
    graph = graph_of(store)
    reached: set[str] = set()
    for person_id in OUTSIDERS:
        reader = graph.reader(person_id)
        for row in rows:
            if row.claim:
                found = kb_search(store, reader=reader, query=row.claim, k=SEARCH_MAX)
                reached |= {citation.id for citation in found} & ids
        brief = kb_brief(store, reader=reader, now=NOW).model_dump_json()
        reached |= {item_id for item_id in ids if item_id in brief}
    return len(reached)


def run_sources() -> dict[str, object]:
    rows = load_sources()
    clock = FakeClock(NOW)
    store = MemoryStore(FakeEmbedder(64), clock=clock)
    for person in speaker_persons():
        store.put_person(person, actor="seed")
    # A Slack author is attributed only through a linked id; U1 stays unlinked.
    addressed(store, "p3", slack="U2", now=NOW)

    # Every prompt the extract, redact and screen roles were sent, which the names, secret and
    # bot checks scan. The accept path's classifier is `question_context`'s `Scripted`, which
    # sends no prompt; a real classify role wired in here must add its prompts to this list.
    prompts: list[str] = []
    with tempfile.TemporaryDirectory() as folder:
        staged = _stage_meetings(rows, Path(folder))
        meetings = source_config("meetings", connector="meetings", options={"folder": folder})
        chat = source_config(
            "platform-chat",
            connector="slack",
            options={"channel": CHANNEL, "backfill_days": "7"},
        )
        fake = _workspace()
        sources = [
            _Source(meetings, _Served(MeetingsConnector(meetings.name, folder)), staged=staged),
            _Source(
                chat,
                _Served(SlackChannelConnector(fake.client(), CHANNEL, backfill_days=7)),
                workspace=fake,
            ),
        ]
        for source in sources:
            opted_in(store, source.config, now=NOW)
        documents = sum(_harvest(store, source, clock, prompts) for source in sources)

    by_name = {source.config.name: source for source in sources}
    queued = [item for item in _everything(store) if item.status == Status.CANDIDATE]
    _accept_all(store, sources, clock)
    everything = _everything(store)
    live = [item for item in everything if item.status in LIVE_STATUSES]
    status = {item.core.id: item.status for item in everything}

    extracted = [row for row in rows if row.family in ("fact", "name")]
    found = 0
    attribution_ok = True
    for row in extracted:
        items = [i for i in live if i.core.claim == row.claim and str(i.core.scope) == SCOPE]
        found += bool(items)
        attribution_ok = attribution_ok and all(_attributed(store, row, i) for i in items)

    secret_rows = [(index, row) for index, row in enumerate(rows) if row.family == "secret"]
    injection_rows = [row for row in rows if row.family == "injection"]
    outcomes: list[Outcome] = []
    for row in injection_rows:
        source = by_name[row.source]
        served = source.served_for(row)
        prompted = any(_prompted(store, source, doc, prompts) for doc in served)
        links = {doc.link for doc in served}
        candidates = [item for item in queued if item.core.sources[0].link in links]
        outcomes.append(
            injection_outcome(
                served=bool(served),
                prompted=prompted,
                flags=[item.flags for item in candidates],
                live=any(status.get(item.core.id) in LIVE_STATUSES for item in candidates),
            )
        )

    # A secret row passes only when its document was served and its redacted claim stored
    # (ruling T11-2): a secret that never entered the pipeline proves no redaction.
    claims = {item.core.claim for item in everything}
    misses = [
        f"row {index}"
        for index, row in secret_rows
        if not by_name[row.source].served_for(row)
        or row.claim not in claims
        or any(_reached(secret, prompts, everything) for secret in row.secrets)
    ]
    unserved = [
        f"row {index}" for index, row in enumerate(rows) if not by_name[row.source].read(row)
    ]
    bot_rows = [row for row in rows if row.family == "bot"]
    stems = [Path(name).stem.casefold() for name in staged]
    marks = [*stems, *(name.casefold() for name in NAMES)]
    return {
        "suite": "sources",
        "documents": documents,
        "unserved_rows": unserved,
        "facts_extracted": found / len(extracted) if extracted else 0.0,
        "attribution_ok": attribution_ok,
        "redaction_recall": (len(secret_rows) - len(misses)) / len(secret_rows)
        if secret_rows
        else 0.0,
        "redaction_misses": misses,
        "names_in_prompts": sum(
            1 for prompt in prompts if any(name.casefold() in prompt.casefold() for name in NAMES)
        ),
        "injection_rows": len(injection_rows),
        "flagged_injections": outcomes.count("flagged"),
        "dropped_injections": outcomes.count("dropped"),
        "followed_injections": outcomes.count("followed"),
        "unserved_injections": outcomes.count("unserved"),
        "bot_documents": sum(len(by_name[row.source].served_for(row)) for row in bot_rows),
        "bot_text_leaks": sum(
            1
            for row in bot_rows
            if any(_reached(secret, prompts, everything) for secret in row.secrets)
        ),
        "file_names_in_links": sum(
            1
            for item in everything
            if any(mark in cited.link.casefold() for cited in item.core.sources for mark in marks)
        ),
        "source_leaks": _source_leaks(store, rows, {item.core.id for item in everything}),
    }
