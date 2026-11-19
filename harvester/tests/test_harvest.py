"""Harvest orchestration: connectors through the pipeline into the candidate queue."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hivewise_connectors.agent_memory import AgentMemoryConnector
from hivewise_connectors.sessions import SessionsConnector
from hivewise_core.config import CONFIG_FILENAME, Config, default_config_toml
from hivewise_core.connectors import Document, FetchResult, document_key
from hivewise_core.errors import CompletionInvalid, ConfigError, HivewiseError, StoreError
from hivewise_core.ingest import WriteOutcome, write_approved
from hivewise_core.models import (
    Completer,
    Completion,
    OfflineCompleter,
    TokenBudget,
    Usage,
    data_payload,
)
from hivewise_core.privacy.extract import ExtractedItem
from hivewise_core.privacy.pipeline import Roles, build_candidate
from hivewise_core.schema import Item, Kind, Status
from hivewise_core.testing.questions import make_question
from hivewise_harvester.harvest import (
    NEEDS_REVIEW_DIR,
    STATUS_FILENAME,
    HarvestStatus,
    SourceHealth,
    build_connectors,
    build_roles,
    harvest,
    load_status,
    save_status,
)
from hivewise_harvester.solo import Solo, open_solo

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
CAPTURED = datetime(2026, 10, 20, 9, 30, tzinfo=UTC)
SCOPE = "person:solo"
ROLES = ("extract", "redact", "screen")


class StaticConnector:
    """Serves the given documents in order; the cursor counts the documents served so far."""

    def __init__(
        self, name: str, documents: Sequence[Document], *, waiting: int = 0, ignored: int = 0
    ) -> None:
        self.name = name
        self.documents = list(documents)
        self.waiting = waiting
        self.ignored = ignored
        self.cursors: list[str | None] = []  # the cursor each fetch was given
        self.limits: list[int] = []  # and the limit

    def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
        self.cursors.append(cursor)
        self.limits.append(limit)
        start = int(cursor) if cursor is not None else 0  # ValueError on a malformed cursor
        batch = self.documents[start : start + limit]
        return FetchResult(
            documents=batch,
            next_cursor=str(start + len(batch)) if batch else cursor,
            waiting=self.waiting,
            ignored=self.ignored,
        )


class Scripted:
    """The offline rules for every call, except one for the role whose schema is titled
    `title` whose data block holds a marker: that call gets the marker's answer, or raises
    the marker's error."""

    model_id = "scripted"

    def __init__(self, title: str, answers: dict[str, dict[str, Any] | HivewiseError]) -> None:
        self.title = title
        self.answers = answers

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        if schema.get("title") == self.title:
            payload = data_payload(prompt)
            for marker, answer in self.answers.items():
                if marker not in payload:
                    continue
                if isinstance(answer, HivewiseError):
                    raise answer
                return Completion(data=answer, usage=Usage(prompt_tokens=len(prompt) // 4))
        return OfflineCompleter().complete_json(prompt, schema)


def roles(
    *,
    extract: Completer | None = None,
    screen: Completer | None = None,
    limits: dict[str, int] | None = None,
) -> Roles:
    offline = OfflineCompleter()
    limits = limits or {}
    return Roles(
        extract=extract or offline,
        redact=offline,
        screen=screen or offline,
        budgets={role: TokenBudget(role, limits.get(role)) for role in ROLES},
    )


def claim(word: str) -> str:
    """The claim the offline extract rule takes from `doc(word)`: its first sentence."""
    return f"The {word} service deploys on Tuesday."


def doc(word: str, *, text: str | None = None, link: str | None = None) -> Document:
    return Document(
        connector="memory",
        link=link or f"file:///notes/{word}.md",
        kind="memory",
        text=text or f"{claim(word)} Ask the {word} team before you start.",
        captured_at=CAPTURED,
    )


def item(text: str) -> dict[str, Any]:
    return {
        "kind": "fact",
        "claim": text,
        "topics": [],
        "project": None,
        "valid_from": None,
        "confidence": 0.9,
        "excerpt": text,
    }


def queued(solo: Solo) -> list[str]:
    return sorted(candidate.core.claim for candidate in solo.store.list_candidates("solo"))


def stored_cursor(solo: Solo, name: str) -> str | None:
    state = solo.store.get_cursor(name, SCOPE)
    return None if state is None else state.cursor


def candidate(solo: Solo, text: str) -> Item:
    extracted = ExtractedItem(kind=Kind.FACT, claim=text, confidence=0.9, excerpt=text)
    return build_candidate(
        extracted, doc=doc("elsewhere"), scope=solo.scope, author=solo.author, flags=[]
    )


def write_live(solo: Solo, text: str) -> Item:
    """An active item with this claim, approved and written as `kb add` does."""
    pending = candidate(solo, text)
    solo.store.put_candidate(pending)
    approved = solo.store.approve(pending.core.id, "solo")
    [written] = write_approved(solo.store, [approved], actor="solo")
    assert written.outcome is WriteOutcome.WRITTEN
    return pending


def quiet(_: str) -> None:
    pass


@pytest.fixture
def solo(tmp_path: Path) -> Iterator[Solo]:
    (tmp_path / CONFIG_FILENAME).write_text(default_config_toml())
    opened = open_solo(tmp_path)
    yield opened
    opened.store.close()


def test_harvest_queues_candidates_and_advances_the_cursor(solo: Solo) -> None:
    docs = [doc("alpha"), doc("bravo"), doc("charlie")]
    probes: list[tuple[str | None, int]] = []

    class Probed(StaticConnector):
        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            probes.append((stored_cursor(solo, self.name), len(solo.store.list_candidates("solo"))))
            return super().fetch_since(cursor, now=now, limit=limit)

    connector = Probed("memory", docs, waiting=1)
    result = harvest(solo, connectors=[connector], roles=roles(), now=NOW, limit=2, log=quiet)

    assert result.stopped_early is None and result.queued == 3
    assert queued(solo) == [claim("alpha"), claim("bravo"), claim("charlie")]
    # Each batch's cursor is stored once its candidates are queued; an empty fetch ends it.
    assert connector.cursors == [None, "2", "3"]
    assert probes == [(None, 0), ("2", 2), ("3", 3)]
    assert stored_cursor(solo, "memory") == "3"

    [alpha] = [c for c in solo.store.list_candidates("solo") if c.core.claim == claim("alpha")]
    assert alpha.core.sources[0].link == docs[0].link
    assert alpha.core.author == solo.author and alpha.core.scope == solo.scope

    assert result.status.sources == {
        "memory": SourceHealth(last_run=NOW, last_ok=NOW, documents=3, candidates=3, waiting=1)
    }
    this_run = result.sources["memory"]
    assert (this_run.documents, this_run.queued, this_run.skipped_known) == (3, 3, 0)
    assert (this_run.needs_review, this_run.waiting) == (0, 1)
    assert set(result.status.spend) == set(ROLES) and all(result.status.spend.values())
    assert load_status(solo.directory) == result.status


def test_ignored_documents_are_the_latest_runs_count_like_waiting(solo: Solo) -> None:
    first = harvest(
        solo,
        connectors=[StaticConnector("sessions", [doc("alpha")], ignored=3)],
        roles=roles(),
        now=NOW,
        log=quiet,
    )
    assert first.sources["sessions"].ignored == 3
    assert first.status.sources["sessions"].ignored == 3

    later = harvest(
        solo,
        connectors=[StaticConnector("sessions", [doc("alpha")], ignored=1)],
        roles=roles(),
        now=NOW,
        log=quiet,
    )
    assert later.status.sources["sessions"].ignored == 1  # replaced, not added up
    assert load_status(solo.directory).sources["sessions"].ignored == 1


def test_known_claims_are_skipped_live_and_queued(solo: Solo) -> None:
    live = write_live(solo, claim("alpha"))
    solo.store.put_candidate(candidate(solo, claim("bravo")))
    # charlie's extraction holds its claim twice, the second time in capitals.
    twice = Scripted(
        "Extraction",
        {"charlie": {"items": [item(claim("charlie")), item(claim("charlie").upper())]}},
    )
    docs = [doc("alpha"), doc("bravo"), doc("charlie"), doc("delta")]

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", docs)],
        roles=roles(extract=twice),
        now=NOW,
        log=quiet,
    )

    assert result.queued == 2
    assert result.sources["memory"].skipped_known == 3
    assert result.status.sources["memory"].skipped_known == 3
    assert result.status.sources["memory"].candidates == 2
    assert queued(solo) == [claim("bravo"), claim("charlie"), claim("delta")]
    assert [i.core.id for i in solo.store.find_by_content_hash(live.content_hash, SCOPE)] == [
        live.core.id
    ]


def test_a_question_with_the_same_text_never_makes_a_claim_known(solo: Solo) -> None:
    # A question holds no claim: neither a pending flagged one in the solo queue nor a live
    # one, so a harvested claim with its text is queued, not skipped as known.
    pending = make_question(
        claim("alpha"),
        asker=solo.author,
        scope=solo.scope,
        flags=["injection_suspect"],
        approved=False,
    )
    solo.store.put_candidate(pending)
    live = make_question(claim("bravo"), asker=solo.author, scope=solo.scope, status=Status.ACTIVE)
    solo.store.insert([live], actor="solo")

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha"), doc("bravo")])],
        roles=roles(),
        now=NOW,
        log=quiet,
    )

    assert (result.sources["memory"].queued, result.sources["memory"].skipped_known) == (2, 0)
    facts = [c.core.claim for c in solo.store.list_candidates("solo") if c.core.kind is Kind.FACT]
    assert sorted(facts) == [claim("alpha"), claim("bravo")]


def test_a_forgotten_claim_is_not_queued_again(solo: Solo) -> None:
    forgotten = write_live(solo, claim("alpha"))
    report = solo.store.forget(forgotten.core.id, actor="solo")  # what `kb forget` does
    assert report.tombstones > 0
    assert solo.store.find_by_content_hash(forgotten.content_hash, SCOPE) == []

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha"), doc("bravo")])],
        roles=roles(),
        now=NOW,
        log=quiet,
    )

    assert queued(solo) == [claim("bravo")]
    assert (result.sources["memory"].queued, result.sources["memory"].skipped_known) == (1, 1)
    assert result.status.sources["memory"].skipped_known == 1


def test_failures_land_in_needs_review_files_and_are_counted(solo: Solo) -> None:
    garbled = Scripted("Extraction", {"bravo": {"facts": []}})
    secret = doc("bravo", text=f"{claim('bravo')} Mail alice@example.com for access.")
    key = document_key(secret.link)
    folder = solo.directory / NEEDS_REVIEW_DIR
    lines: list[str] = []

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha"), secret])],
        roles=roles(extract=garbled),
        now=NOW,
        log=lines.append,
    )

    assert sorted(path.name for path in folder.iterdir()) == [f"{key}-0.json"]
    assert json.loads((folder / f"{key}-0.json").read_text()) == {
        "link": secret.link,
        "chunk_index": 0,
        "error": "items: missing",
        "flagged": False,
        "text": f"{claim('bravo')} Mail [REDACTED:email] for access.",
        "captured_at": NOW.isoformat(),
    }
    assert result.queued == 1 and queued(solo) == [claim("alpha")]
    assert result.sources["memory"].needs_review == 1
    assert result.status.sources["memory"].failures == 1
    assert result.status.sources["memory"].last_ok == NOW
    assert result.status.needs_review == 1
    assert stored_cursor(solo, "memory") == "2"
    assert any(key in line for line in lines)
    assert not any("alice" in line or "Tuesday" in line for line in lines)

    # The same chunk failing again overwrites its record.
    later = NOW + timedelta(hours=1)
    again = harvest(
        solo,
        connectors=[StaticConnector("again", [secret])],
        roles=roles(extract=garbled),
        now=later,
        log=quiet,
    )
    assert sorted(path.name for path in folder.iterdir()) == [f"{key}-0.json"]
    assert json.loads((folder / f"{key}-0.json").read_text())["captured_at"] == later.isoformat()
    assert again.status.needs_review == 1


def test_a_needs_review_record_says_when_its_chunk_was_injection_suspect(solo: Solo) -> None:
    suspect = Scripted("ScreenVerdict", {"bravo": {"flagged": True, "reason": "addresses AI"}})
    garbled = Scripted("Extraction", {"bravo": {"facts": []}})
    harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("bravo")])],
        roles=roles(screen=suspect, extract=garbled),
        now=NOW,
        log=quiet,
    )
    [record] = (solo.directory / NEEDS_REVIEW_DIR).iterdir()
    assert json.loads(record.read_text())["flagged"] is True


def test_budget_exhaustion_stops_cleanly_without_moving_the_cursor(solo: Solo) -> None:
    solo.store.set_cursor("memory", SCOPE, "1")
    first = StaticConnector("memory", [doc("alpha"), doc("bravo"), doc("charlie")])
    second = StaticConnector("other", [doc("delta")])

    result = harvest(
        solo,
        connectors=[first, second],
        roles=roles(limits={"extract": 0}),
        now=NOW,
        log=quiet,
    )

    assert result.stopped_early == "budget:extract" and result.queued == 0
    health = result.status.sources["memory"]
    assert health.paused == "budget:extract"
    assert health.last_run == NOW and health.last_ok is None
    assert stored_cursor(solo, "memory") == "1"
    assert second.cursors == []  # the whole run ends
    assert "other" not in result.status.sources
    assert queued(solo) == []
    # The budget is checked before a document starts, so a spent one makes no call (R40).
    assert result.status.spend["extract"] == 0
    assert load_status(solo.directory) == result.status


def _one_document_spend(solo: Solo, role: str, document: Document) -> int:
    """What `document` costs `role`, measured by a dry run."""
    probe = roles()
    harvest(
        solo,
        connectors=[StaticConnector("probe", [document])],
        roles=probe,
        now=NOW,
        dry_run=True,
        log=quiet,
    )
    return probe.budgets[role].spent


def test_a_document_costing_more_than_the_whole_budget_is_queued_and_the_next_run_moves_on(
    solo: Solo,
) -> None:
    # Three chunks, each its own claim: far more screen tokens than one small document.
    words = ["alpha", "bravo", "charlie"]
    padding = "Padding words for this chunk.\n" * 180  # short lines: clean_text keeps them
    big = doc("big", text="\n\n".join(f"{claim(w)}\n{padding}" for w in words))
    small = doc("delta")
    limit = _one_document_spend(solo, "screen", small)
    assert _one_document_spend(solo, "screen", big) > 2 * limit

    # One document per batch, so each document's cursor is stored once it is queued.
    first = harvest(
        solo,
        connectors=[StaticConnector("memory", [big, small])],
        roles=roles(limits={"screen": limit}),
        now=NOW,
        limit=1,
        log=quiet,
    )
    assert first.stopped_early == "budget:screen"
    assert queued(solo) == sorted(claim(w) for w in words)  # the big document got through
    assert stored_cursor(solo, "memory") == "1"
    assert first.status.spend["screen"] > limit  # overspent by at most that one document

    second = harvest(
        solo,
        connectors=[StaticConnector("memory", [big, small])],
        roles=roles(limits={"screen": limit}),
        now=NOW,
        limit=1,
        log=quiet,
    )
    assert second.stopped_early is None
    assert queued(solo) == sorted([*(claim(w) for w in words), claim("delta")])
    assert stored_cursor(solo, "memory") == "2"


def _big(word: str) -> Document:
    """Three chunks, each its own claim: far more tokens than one small document."""
    padding = "Padding words for this chunk.\n" * 180  # short lines: clean_text keeps them
    parts = [f"{claim(f'{word}-{i}')}\n{padding}" for i in range(3)]
    return doc(word, text="\n\n".join(parts))


def test_a_stop_mid_batch_moves_the_cursor_past_the_documents_already_queued(
    solo: Solo,
) -> None:
    # R47, at the default batch limit: documents 0 and 1 spend the screen budget, so the run
    # stops before document 2, which alone costs more than the whole budget.
    delta, echo, big = doc("delta"), doc("echo"), _big("big")
    limit = _one_document_spend(solo, "screen", delta) + _one_document_spend(solo, "screen", echo)
    assert _one_document_spend(solo, "screen", big) > limit
    connector = StaticConnector("memory", [delta, echo, big])
    lines: list[str] = []

    first = harvest(
        solo,
        connectors=[connector],
        roles=roles(limits={"screen": limit}),
        now=NOW,
        log=lines.append,
    )

    assert first.stopped_early == "budget:screen"
    assert queued(solo) == [claim("delta"), claim("echo")]
    # The batch from the stored cursor, then the same cursor again for the two queued.
    assert (connector.cursors, connector.limits) == ([None, None], [20, 2])
    assert stored_cursor(solo, "memory") == "2"
    assert "memory: cursor advanced past 2 queued documents after stop" in lines

    again = StaticConnector("memory", [delta, echo, big])
    second = harvest(
        solo, connectors=[again], roles=roles(limits={"screen": limit}), now=NOW, log=quiet
    )

    # Run 2 starts at document 2: documents 0 and 1 are not run through the pipeline again.
    assert again.cursors == ["2", "3"]
    assert second.stopped_early is None
    this_run = second.sources["memory"]
    assert (this_run.documents, this_run.queued, this_run.skipped_known) == (1, 3, 0)
    assert stored_cursor(solo, "memory") == "3"


def test_after_a_stop_the_cursor_stays_put_when_the_source_changed_meanwhile(
    solo: Solo,
) -> None:
    class Changing(StaticConnector):
        """A source that gains a document between the batch and the refetch."""

        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            if self.cursors:  # every fetch after the first
                self.documents = [doc("newcomer"), *self.documents[-2:]]
            return super().fetch_since(cursor, now=now, limit=limit)

    one = _one_document_spend(solo, "extract", doc("alpha"))
    docs = [doc("alpha"), doc("bravo")]
    changing = Changing("memory", docs)
    lines: list[str] = []

    stopped = harvest(
        solo,
        connectors=[changing],
        roles=roles(limits={"extract": one}),
        now=NOW,
        log=lines.append,
    )

    assert stopped.stopped_early == "budget:extract"
    assert changing.limits == [20, 1]  # it asked again for the one queued document
    assert stored_cursor(solo, "memory") is None  # but got another one back, so no move
    assert not any("cursor advanced" in line for line in lines)

    # Review Focus 3: the rerun fetches alpha again and skips its queued candidate.
    rerun = harvest(
        solo, connectors=[StaticConnector("memory", docs)], roles=roles(), now=NOW, log=quiet
    )
    assert (rerun.sources["memory"].queued, rerun.sources["memory"].skipped_known) == (1, 1)
    assert queued(solo) == [claim("alpha"), claim("bravo")]


def test_a_dry_run_that_stops_mid_batch_stores_no_cursor(solo: Solo) -> None:
    one = _one_document_spend(solo, "extract", doc("alpha"))
    connector = StaticConnector("memory", [doc("alpha"), doc("bravo")])
    result = harvest(
        solo,
        connectors=[connector],
        roles=roles(limits={"extract": one}),
        now=NOW,
        dry_run=True,
        log=quiet,
    )
    assert result.stopped_early == "budget:extract"
    assert connector.limits == [20]  # no refetch either
    assert stored_cursor(solo, "memory") is None


def test_a_document_that_starts_within_budget_is_finished_and_the_next_one_waits(
    solo: Solo,
) -> None:
    one = _one_document_spend(solo, "extract", doc("alpha"))
    docs = [doc("alpha"), doc("bravo"), doc("charlie")]

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", docs)],
        roles=roles(limits={"extract": one + 1}),
        now=NOW,
        log=quiet,
    )

    # bravo starts with one token left and runs to completion; charlie waits for next run.
    assert result.stopped_early == "budget:extract"
    assert queued(solo) == [claim("alpha"), claim("bravo")]
    assert result.status.spend["extract"] > one + 1
    assert stored_cursor(solo, "memory") == "2"  # past the two queued, not charlie (R47)


def test_rerun_after_a_stop_queues_no_duplicate_candidates(solo: Solo) -> None:
    docs = [doc("alpha"), doc("bravo")]
    probe = roles()
    harvest(
        solo,
        connectors=[StaticConnector("memory", docs[:1])],
        roles=probe,
        now=NOW,
        dry_run=True,
        log=quiet,
    )
    one_document = probe.budgets["extract"].spent

    stopped = harvest(
        solo,
        connectors=[StaticConnector("memory", docs)],
        roles=roles(limits={"extract": one_document}),
        now=NOW,
        log=quiet,
    )
    assert stopped.stopped_early == "budget:extract"
    assert queued(solo) == [claim("alpha")]
    # The cursor moves past alpha, which was queued, and never past bravo, in flight (R47).
    assert stored_cursor(solo, "memory") == "1"

    rerun = harvest(
        solo, connectors=[StaticConnector("memory", docs)], roles=roles(), now=NOW, log=quiet
    )
    assert rerun.stopped_early is None
    # alpha is not fetched again; the stale-source case keeps the dedupe check (see above).
    assert (rerun.sources["memory"].queued, rerun.sources["memory"].skipped_known) == (1, 0)
    assert queued(solo) == [claim("alpha"), claim("bravo")]
    assert stored_cursor(solo, "memory") == "2"
    assert rerun.status.sources["memory"].paused is None
    assert rerun.status.sources["memory"].last_ok == NOW


def test_rerun_after_a_crash_mid_document_queues_the_rest_once(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    two = Scripted(
        "Extraction",
        {"alpha": {"items": [item("Alpha deploys on Tuesday."), item("Alpha ships from main.")]}},
    )
    put = solo.store.put_candidate
    calls: list[str] = []

    def crash_on_the_second(candidate: Item) -> None:
        calls.append(candidate.core.claim)
        if len(calls) == 2:
            raise OSError("disk full")
        put(candidate)

    monkeypatch.setattr(solo.store, "put_candidate", crash_on_the_second)
    with pytest.raises(OSError):
        harvest(
            solo,
            connectors=[StaticConnector("memory", [doc("alpha")])],
            roles=roles(extract=two),
            now=NOW,
            log=quiet,
        )
    monkeypatch.undo()
    assert queued(solo) == ["Alpha deploys on Tuesday."]
    assert stored_cursor(solo, "memory") is None
    # The status is saved however the run ends, with the spend of the crashed run in it.
    crashed = load_status(solo.directory)
    assert crashed.spend["extract"] > 0 and crashed.sources["memory"].last_run == NOW

    rerun = harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha")])],
        roles=roles(extract=two),
        now=NOW,
        log=quiet,
    )
    assert (rerun.sources["memory"].queued, rerun.sources["memory"].skipped_known) == (1, 1)
    assert queued(solo) == ["Alpha deploys on Tuesday.", "Alpha ships from main."]
    assert stored_cursor(solo, "memory") == "1"


@pytest.mark.parametrize("title", ["ScreenVerdict", "Extraction"])
def test_an_invalid_model_answer_is_charged_and_the_run_goes_on(solo: Solo, title: str) -> None:
    # A truncated answer is an answer, not an outage (R41): it must not stall the source.
    cut_off = CompletionInvalid("cut off at the output limit", Usage(prompt_tokens=1000))
    scripted = Scripted(title, {"bravo": cut_off})
    model_roles = roles(screen=scripted) if title == "ScreenVerdict" else roles(extract=scripted)
    docs = [doc("alpha"), doc("bravo"), doc("charlie")]

    result = harvest(
        solo, connectors=[StaticConnector("memory", docs)], roles=model_roles, now=NOW, log=quiet
    )

    assert result.stopped_early is None
    assert stored_cursor(solo, "memory") == "3"
    if title == "ScreenVerdict":
        # The screen fails closed: bravo's candidate needs explicit review.
        assert result.status.spend["screen"] > 1000
        [bravo] = [c for c in solo.store.list_candidates("solo") if "bravo" in c.core.claim]
        assert bravo.flags == ["injection_suspect"]
    else:
        # Extraction retries once, then sends the chunk to needs-review.
        assert result.status.spend["extract"] > 2000
        assert queued(solo) == [claim("alpha"), claim("charlie")]
        assert result.sources["memory"].needs_review == 1
        [record] = (solo.directory / NEEDS_REVIEW_DIR).iterdir()
        assert json.loads(record.read_text())["error"] == (
            "invalid answer: cut off at the output limit"
        )


@pytest.mark.parametrize("title", ["ScreenVerdict", "Extraction"])
def test_model_outage_pauses_the_source_and_reports(solo: Solo, title: str) -> None:
    down = Scripted(title, {"bravo": HivewiseError("completion request failed: 503")})
    docs = [doc("alpha"), doc("bravo"), doc("charlie")]
    second = StaticConnector("other", [doc("delta")])
    lines: list[str] = []
    model_roles = roles(screen=down) if title == "ScreenVerdict" else roles(extract=down)

    result = harvest(
        solo,
        connectors=[StaticConnector("memory", docs), second],
        roles=model_roles,
        now=NOW,
        log=lines.append,
    )

    assert result.stopped_early == "model:HivewiseError"
    health = result.status.sources["memory"]
    assert health.paused == "model:HivewiseError" and health.last_ok is None
    # alpha, queued before the outage, stays; the cursor moves past alpha only (R47), so
    # bravo is fetched again.
    assert queued(solo) == [claim("alpha")] and result.queued == 1
    assert health.documents == 1 and health.candidates == 1
    assert stored_cursor(solo, "memory") == "1"
    assert second.cursors == []
    assert load_status(solo.directory) == result.status
    assert any(document_key(docs[1].link) in line and "HivewiseError" in line for line in lines)
    assert not any("503" in line for line in lines)


def test_a_failing_source_is_paused_and_the_rest_of_the_run_goes_on(solo: Solo) -> None:
    class Unreadable:
        name = "sessions"

        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            raise PermissionError("/home/dev/.claude/projects: permission denied")

    files = solo.directory / "memory-files"
    files.mkdir()
    (files / "alpha.md").write_text(doc("alpha").text)
    solo.store.set_cursor("memory", SCOPE, "not-a-cursor")
    solo.store.set_cursor("counted", SCOPE, "not-a-counter")
    healthy = StaticConnector("other", [doc("bravo")])
    lines: list[str] = []

    result = harvest(
        solo,
        connectors=[
            Unreadable(),
            AgentMemoryConnector([str(files / "*.md")]),
            StaticConnector("counted", [doc("charlie")]),
            healthy,
        ],
        roles=roles(),
        now=NOW,
        log=lines.append,
    )

    assert result.stopped_early is None
    sources = result.status.sources
    assert sources["sessions"].paused == "source:PermissionError"
    assert sources["memory"].paused == "cursor:ValidationError"
    assert sources["counted"].paused == "cursor:ValueError"
    for name in ("sessions", "memory", "counted"):
        assert sources[name].failures == 1 and sources[name].documents == 0
        assert sources[name].last_run == NOW and sources[name].last_ok is None
    assert stored_cursor(solo, "memory") == "not-a-cursor"
    assert stored_cursor(solo, "counted") == "not-a-counter"
    assert sources["other"].last_ok == NOW and sources["other"].paused is None
    assert queued(solo) == [claim("bravo")]
    assert not any("/home/dev" in line or "not-a-" in line for line in lines)


def test_an_empty_batch_that_moves_the_cursor_stores_it(solo: Solo) -> None:
    class Retrying:
        """Like the memory connector once a file on its retry list is gone: nothing to
        serve, and a cursor without that file."""

        name = "memory"

        def __init__(self) -> None:
            self.cursors: list[str | None] = []

        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            self.cursors.append(cursor)
            return FetchResult(documents=[], next_cursor="retry-list-cleared")

    solo.store.set_cursor("memory", SCOPE, "retry-list-with-a-file")
    connector = Retrying()

    result = harvest(solo, connectors=[connector], roles=roles(), now=NOW, log=quiet)

    assert connector.cursors == ["retry-list-with-a-file"]  # an empty batch ends the source
    assert stored_cursor(solo, "memory") == "retry-list-cleared"
    assert result.status.sources["memory"].last_ok == NOW


@pytest.mark.parametrize("stored", [None, "stuck-here"])
def test_a_connector_whose_cursor_does_not_move_is_paused(solo: Solo, stored: str | None) -> None:
    class Stuck:
        """Serves the same document from any cursor and hands that cursor back (or None)."""

        name = "stuck"

        def __init__(self) -> None:
            self.fetches = 0

        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            self.fetches += 1
            if self.fetches > 3:  # fail fast instead of hanging if the guard regresses
                raise AssertionError("the harvester kept fetching from a stuck cursor")
            return FetchResult(documents=[doc("alpha", text="   \n  ")], next_cursor=cursor)

    if stored is not None:
        solo.store.set_cursor("stuck", SCOPE, stored)
    stuck = Stuck()
    lines: list[str] = []

    result = harvest(
        solo,
        connectors=[stuck, StaticConnector("memory", [doc("bravo")])],
        roles=roles(),
        now=NOW,
        log=lines.append,
    )

    assert stuck.fetches == 1
    assert result.stopped_early is None
    health = result.status.sources["stuck"]
    assert health.paused == "source:cursor-did-not-move"
    assert health.failures == 1 and health.last_ok is None
    assert stored_cursor(solo, "stuck") == stored
    assert result.status.sources["memory"].last_ok == NOW
    assert queued(solo) == [claim("bravo")]
    assert "stuck: skipped, source:cursor-did-not-move" in lines


def test_dry_run_writes_nothing(solo: Solo) -> None:
    garbled = Scripted("Extraction", {"bravo": {"facts": []}})
    copy = doc("alpha", link="file:///notes/alpha-copy.md")
    connector = StaticConnector(
        "memory", [doc("alpha"), doc("bravo"), copy, doc("charlie")], waiting=2
    )

    result = harvest(
        solo,
        connectors=[connector],
        roles=roles(extract=garbled),
        now=NOW,
        limit=1,
        dry_run=True,
        log=quiet,
    )

    assert result.stopped_early is None and result.queued == 2
    this_run = result.sources["memory"]
    assert (this_run.documents, this_run.queued, this_run.skipped_known) == (4, 2, 1)
    assert (this_run.needs_review, this_run.waiting) == (1, 2)
    assert result.status.sources["memory"].documents == 4
    assert result.status.spend["extract"] > 0
    assert connector.cursors == [None, "1", "2", "3", "4"]  # it still pages through
    assert solo.store.counts_by_status() == {}
    assert stored_cursor(solo, "memory") is None
    assert not (solo.directory / NEEDS_REVIEW_DIR).exists()
    assert not (solo.directory / STATUS_FILENAME).exists()


def test_status_file_round_trips_and_accumulates_spend(solo: Solo, tmp_path: Path) -> None:
    folder = tmp_path / "status"
    folder.mkdir()
    assert load_status(folder) == HarvestStatus()
    status = HarvestStatus(
        sources={"memory": SourceHealth(last_run=NOW, documents=2, paused="budget:extract")},
        spend={"extract": 10},
        needs_review=1,
    )
    save_status(folder, status)
    assert load_status(folder) == status
    assert [path.name for path in folder.iterdir()] == [STATUS_FILENAME]

    first_roles, second_roles = roles(), roles()
    harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha")], waiting=3)],
        roles=first_roles,
        now=NOW,
        log=quiet,
    )
    later = NOW + timedelta(days=1)
    second = harvest(
        solo,
        connectors=[StaticConnector("memory", [doc("alpha"), doc("bravo")])],
        roles=second_roles,
        now=later,
        log=quiet,
    )

    assert second.status.spend == {
        role: first_roles.budgets[role].spent + second_roles.budgets[role].spent for role in ROLES
    }
    health = second.status.sources["memory"]
    assert (health.documents, health.candidates, health.waiting) == (2, 2, 0)
    assert health.last_run == later and health.last_ok == later
    assert load_status(solo.directory) == second.status


def test_a_status_file_saved_during_a_run_keeps_both_writers_spend(solo: Solo) -> None:
    # A kb add or kb review accept that saves the status file while a harvest runs: the
    # harvest adds its own spend and health to what the file then holds.
    save_status(
        solo.directory, HarvestStatus(spend={"extract": 5}, sources={"memory": SourceHealth()})
    )
    other = SourceHealth(last_run=NOW, documents=9)

    class SavesMeanwhile(StaticConnector):
        def fetch_since(self, cursor: str | None, *, now: datetime, limit: int) -> FetchResult:
            status = load_status(solo.directory)
            status.spend["classify"] = status.spend.get("classify", 0) + 7
            status.sources["sessions"] = other
            save_status(solo.directory, status)
            return super().fetch_since(cursor, now=now, limit=limit)

    run_roles = roles()
    result = harvest(
        solo,
        connectors=[SavesMeanwhile("memory", [doc("alpha")])],
        roles=run_roles,
        now=NOW,
        log=quiet,
    )

    saved = load_status(solo.directory)
    assert saved == result.status
    spent = {role: run_roles.budgets[role].spent for role in ROLES}
    assert spent["extract"] > 0
    assert saved.spend == {**spent, "extract": 5 + spent["extract"], "classify": 14}
    # This run's health for the source it ran; the other writer's for the one it did not.
    assert saved.sources["sessions"] == other
    assert (saved.sources["memory"].documents, saved.sources["memory"].last_ok) == (1, NOW)


def test_an_unreadable_status_file_is_a_clean_error(tmp_path: Path) -> None:
    (tmp_path / STATUS_FILENAME).write_text('{"sources": "sk-ant-api03-not-a-real-key"}')
    with pytest.raises(HivewiseError) as caught:
        load_status(tmp_path)
    assert STATUS_FILENAME in str(caught.value) and "sk-ant" not in str(caught.value)
    (tmp_path / STATUS_FILENAME).write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(HivewiseError, match=STATUS_FILENAME):
        load_status(tmp_path)
    # A status path that cannot be read at all is a clean error too, naming the type only.
    (tmp_path / STATUS_FILENAME).unlink()
    (tmp_path / STATUS_FILENAME).mkdir()
    with pytest.raises(StoreError, match="^harvest status unreadable: IsADirectoryError$"):
        load_status(tmp_path)


def test_a_store_error_while_queuing_pauses_that_source_and_the_run_goes_on(
    solo: Solo, monkeypatch: pytest.MonkeyPatch
) -> None:
    put = solo.store.put_candidate

    def embedder_down(candidate: Item) -> None:
        if "alpha" in candidate.core.claim:
            # What an embedding outage looks like from put_candidate.
            raise HivewiseError("embedding request failed: 503")
        put(candidate)

    monkeypatch.setattr(solo.store, "put_candidate", embedder_down)
    first = StaticConnector("memory", [doc("alpha")])
    second = StaticConnector("other", [doc("bravo")])
    lines: list[str] = []

    result = harvest(solo, connectors=[first, second], roles=roles(), now=NOW, log=lines.append)

    assert result.stopped_early is None  # only that source pauses (264)
    health = result.status.sources["memory"]
    assert health.paused == "store:HivewiseError" and health.failures == 1
    assert health.last_ok is None
    assert stored_cursor(solo, "memory") is None  # its batch was not finished
    assert result.status.sources["other"].last_ok == NOW
    assert queued(solo) == [claim("bravo")]
    assert "memory: skipped, store:HivewiseError" in lines
    assert not any("503" in line for line in lines)
    assert load_status(solo.directory) == result.status


def test_build_roles_reads_the_budgets_from_the_config() -> None:
    online = {"provider": "openai", "base_url": "http://llm.invalid/v1"}
    config = Config.model_validate(
        {
            "models": {role: online for role in ROLES},
            "harvest": {"budget_tokens": {"extract": 7, "redact": 8, "screen": 9}},
        }
    )
    built = build_roles(config)
    assert {name: (b.role, b.limit, b.spent) for name, b in built.budgets.items()} == {
        "extract": ("extract", 7, 0),
        "redact": ("redact", 8, 0),
        "screen": ("screen", 9, 0),
    }
    # The offline rules cost nothing, so a "fake" role is never capped; spend still counts.
    offline = build_roles(config.model_copy(update={"models": Config().models}))
    assert {name: b.limit for name, b in offline.budgets.items()} == dict.fromkeys(ROLES)
    assert all(
        isinstance(c, OfflineCompleter) for c in (offline.extract, offline.redact, offline.screen)
    )
    online_defaults = Config.model_validate({"models": {role: online for role in ROLES}})
    assert {name: b.limit for name, b in build_roles(online_defaults).budgets.items()} == {
        "extract": 200_000,
        "redact": 50_000,
        "screen": 200_000,
    }


def test_build_connectors_follows_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    sessions, memory = build_connectors(Config())
    assert isinstance(sessions, SessionsConnector)
    assert sessions.claude_projects_dir == tmp_path / ".claude" / "projects"
    assert sessions.codex_sessions_dir == tmp_path / ".codex" / "sessions"
    assert sessions.copilot_state_dir == tmp_path / ".copilot" / "session-state"
    assert sessions.opencode_db == tmp_path / ".local" / "share" / "opencode" / "opencode.db"
    assert sessions.session_browser_dir == tmp_path / ".session-browser"
    assert sessions.settle == timedelta(hours=2)
    assert sessions.facet_grace == timedelta(hours=48)
    # A configured root names memory directories; the connector globs their markdown files.
    assert isinstance(memory, AgentMemoryConnector)
    assert memory.roots == [str(tmp_path / ".claude" / "projects" / "*" / "memory" / "*.md")]

    assert [c.name for c in build_connectors(Config(), only=["memory"])] == ["memory"]
    both = build_connectors(Config(), only=["memory", "sessions"])
    assert [c.name for c in both] == ["sessions", "memory"]
    no_sessions = Config.model_validate({"harvest": {"sessions": {"enabled": False}}})
    assert [c.name for c in build_connectors(no_sessions)] == ["memory"]
    no_memory = Config.model_validate({"harvest": {"memory": {"enabled": False}}})
    assert [c.name for c in build_connectors(no_memory)] == ["sessions"]
    with pytest.raises(ConfigError, match="bogus"):
        build_connectors(Config(), only=["memory", "bogus"])


def test_build_connectors_harvests_only_the_configured_session_clis() -> None:
    # An M2a kb.toml (no clis) keeps Claude Code and Codex; the kb init template has all four.
    [sessions] = build_connectors(Config(), only=["sessions"])
    assert isinstance(sessions, SessionsConnector)
    assert sessions.clis == ("claude", "codex")
    template = Config.model_validate(tomllib.loads(default_config_toml()))
    [sessions] = build_connectors(template, only=["sessions"])
    assert isinstance(sessions, SessionsConnector)
    assert sessions.clis == ("claude", "codex", "copilot", "opencode")


def test_a_memory_root_names_files_when_it_ends_in_md_else_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = ["~/notes/*.md", "~/team/memory", "~/one/memory/"]
    config = Config.model_validate({"harvest": {"memory": {"roots": roots}}})

    [memory] = build_connectors(config, only=["memory"])

    assert isinstance(memory, AgentMemoryConnector)
    assert memory.roots == [
        str(tmp_path / "notes" / "*.md"),
        str(tmp_path / "team" / "memory" / "*.md"),
        str(tmp_path / "one" / "memory" / "*.md"),
    ]
    # Both forms reach the files: a file glob as written, a directory through its *.md.
    for directory in ("notes", "team/memory", "one/memory"):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "fact.md").write_text("Deploys run on Tuesday.")
    fetched = memory.fetch_since(None, now=NOW, limit=10)
    assert len(fetched.documents) == 3
