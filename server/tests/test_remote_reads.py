"""Remote reads and votes: `kb search`, `kb brief` and `kb feedback` from a member install in
remote mode, against the real app as the signed-in person, on both stores. The member's
httpx.Client is the app's own TestClient, and the app records every request body it reads.

Every session and key here is synthetic, and every check of a planted secret against text is
a bare boolean computed first, so no failure message prints it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.records import Person
from hivewise_core.schema import Item, Kind, Scope, Status
from hivewise_core.serving import Brief, Citation
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE_PERSON, BOB_PERSON, make_item
from hivewise_harvester.hook import render_brief
from hivewise_server.app import build_app
from hivewise_server.context import ServerContext
from hivewise_server.testing import (
    MemberKb,
    Recorded,
    Recording,
    UnclosedClient,
    cli_login,
    member_directory,
    persons,
)

PLATFORM = Scope(kind="team", id="platform")
FINANCE = Scope(kind="team", id="finance")
PROJECT = "github.com/acme/app"
# A synthetic AKIA-shaped key, which redaction masks as [REDACTED:aws-key].
PLANTED = "AKIASYNTHETIC0000001"
MASKED = "[REDACTED:aws-key]"


@pytest.fixture
def recorded() -> Recorded:
    """Every request the app has seen and every request body it has read, in order."""
    return Recorded()


@pytest.fixture
def app(ctx: ServerContext, recorded: Recorded) -> Starlette:
    """The server's app, recording what it sees into `recorded`."""
    built = build_app(ctx)
    built.add_middleware(Recording, recorded=recorded)
    return built


def _seed(store: Store, claim: str, scope: Scope, **core: object) -> Item:
    """An active item, already in the store."""
    item = make_item(claim=claim, scope=scope, **core)
    store.insert([item], actor="test")
    return item


def _member(
    client: TestClient,
    recorded: Recorded,
    signed_in: Callable[..., Person],
    root: Path,
    person: Person,
) -> MemberKb:
    """`person`'s member install, signed in through their own browser sign-in."""
    kb = MemberKb(member_directory(root, person), client, recorded)
    cli_login(kb, client, signed_in, f"sub-{person.person_id}")
    return kb


def _bodies_holding(recorded: Recorded, field: str) -> list[str]:
    """Every request body the app read that is a JSON object naming `field`."""
    found: list[str] = []
    for raw in recorded.request_bodies:
        try:
            body = json.loads(raw)
        except ValueError:
            continue
        if isinstance(body, dict) and field in body:
            found.append(raw.decode())
    return found


def test_remote_search_and_brief_read_as_the_signed_in_person(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    [alice] = persons(store, ALICE_PERSON)
    platform = _seed(
        store, "Deploys happen on Tuesday.", PLATFORM, kind=Kind.DECISION, project=PROJECT
    )
    finance = _seed(
        store, "Ledger deploys happen on Friday.", FINANCE, kind=Kind.DECISION, project=PROJECT
    )
    kb = _member(client, recorded, signed_in, tmp_path, alice)

    # One line per citation, with no score: alice reads team:platform, not team:finance.
    lines = kb("search", "deploys").stdout.splitlines()
    assert lines == [f"{'active':<10} {platform.core.id}  Deploys happen on Tuesday."]
    everything = "\n".join(kb.printed)
    assert finance.core.id not in everything
    # --json: the citations as the route dumps them.
    dumped = json.loads(kb("search", "deploys", "--json").stdout)
    assert [entry["id"] for entry in dumped] == [platform.core.id]
    assert [Citation.model_validate(entry).model_dump(mode="json") for entry in dumped] == dumped
    # Nothing was true yet in 2000, and a date with no offset is UTC, as the local search's.
    past = kb("search", "deploys", "--as-of", "2000-01-01", "--k", "3")
    assert past.stdout.splitlines() == ["no results"]
    dated = json.loads(_bodies_holding(recorded, "query")[-1])
    assert dated == {"query": "deploys", "k": 3, "as_of": "2000-01-01T00:00:00+00:00"}

    # The brief, for the project given, as alice reads it.
    briefed = json.loads(kb("brief", "--project", PROJECT, "--json").stdout)
    assert [entry["id"] for entry in briefed["decisions"]] == [platform.core.id]
    text = kb("brief", "--project", PROJECT).stdout
    assert text.rstrip("\n") == render_brief(Brief.model_validate(briefed))

    # A query holding a key leaves the machine redacted.
    kb("search", f"deploys {PLANTED}")
    searches = _bodies_holding(recorded, "query")
    assert any(MASKED in body for body in searches)  # the positive control: it was recorded
    leaked = any(PLANTED in body.decode(errors="replace") for body in recorded.request_bodies)
    assert not leaked
    sent = json.loads(searches[0])
    assert sent == {"query": "deploys", "k": 5, "as_of": None}
    # Every remote command went to its route as alice's session, never a bearer.
    paths = {path for path, _ in kb.requests}
    assert {"/v1/search", "/v1/brief"} <= paths
    for path, names in kb.requests:
        if path in ("/v1/search", "/v1/brief"):
            assert "cookie" in names and "authorization" not in names


def test_remote_feedback_is_a_human_vote(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    voters = persons(
        store,
        ALICE_PERSON,
        BOB_PERSON.replace(teams=["platform"]),
        Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme"),
    )
    item = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    finance = _seed(store, "Ledger deploys happen on Friday.", FINANCE)
    members = [_member(client, recorded, signed_in, tmp_path, voter) for voter in voters]

    alice = members[0]
    voted = alice("feedback", item.core.id, "wrong", "--note", f"see {PLANTED}")
    [line] = voted.stdout.splitlines()
    assert line.startswith(f"voted {item.core.id}: wrong, trust ")
    assert line.endswith(", active")
    for kb in members[1:]:
        last = kb("feedback", item.core.id, "wrong").stdout.splitlines()
    assert last[-1].startswith(f"voted {item.core.id}: wrong, trust ")
    assert last[-1].endswith(", contested")
    # Three people's own votes through their sessions are human votes, and contest it.
    contested = store.get(item.core.id, INGEST_READER)
    assert contested is not None and contested.status is Status.CONTESTED
    votes = sorted(store.list_votes(item.core.id), key=lambda vote: vote.principal.id)
    assert [(vote.principal.id, vote.principal.kind) for vote in votes] == [
        (voter.person_id, "human") for voter in voters
    ]

    # The note left the machine redacted.
    notes = _bodies_holding(recorded, "note")
    assert any(MASKED in body for body in notes)  # the positive control: it was recorded
    leaked = any(PLANTED in body.decode(errors="replace") for body in recorded.request_bodies)
    assert not leaked
    first = json.loads(notes[0])
    assert first == {"item_id": item.core.id, "value": "wrong", "note": f"see {MASKED}"}

    # An id in a scope alice cannot read is not found, exactly as an absent one.
    unreadable = alice("feedback", finance.core.id, "wrong", code=1)
    assert unreadable.stderr.splitlines() == [f"not found: {finance.core.id}"]
    absent = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    missing = alice("feedback", absent, "wrong", code=1)
    assert missing.stderr.splitlines() == [f"not found: {absent}"]
    assert store.list_votes(finance.core.id) == []


def test_remote_commands_without_a_session_say_kb_login_and_send_nothing(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    [alice] = persons(store, ALICE_PERSON)
    item = _seed(store, "Deploys happen on Tuesday.", PLATFORM)
    kb = MemberKb(member_directory(tmp_path, alice), client, recorded)

    for args in (
        ("search", "x"),
        ("brief", "--project", PROJECT),
        ("feedback", item.core.id, "wrong"),
    ):
        refused = kb(*args, code=1)
        assert refused.stderr.splitlines() == ["not signed in to testserver; run kb login"], args
        assert refused.stdout == ""
    assert kb.requests == []
    assert store.list_votes(item.core.id) == []
