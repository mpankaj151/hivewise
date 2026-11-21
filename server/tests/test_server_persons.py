"""Persons over HTTP: who sees whom, the admin API that alone sets teams, org and the admin
flag, a person's own linked identities, and speaker names linked only by a confirmation that
names them."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from starlette.testclient import TestClient

from hivewise_core.identities import slack_address
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.records import Person
from hivewise_core.schema import Author, Item, Kind, Scope
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock, make_dispute, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.scope_leaks import Seeded
from hivewise_core.testing.sources import addressed
from hivewise_server.context import ServerContext
from hivewise_server.principals import OBO_HEADER
from hivewise_server.routes.persons import SPEAKER_NAMES_MAX, TEXT_LIMIT
from hivewise_server.testing import (
    audit_rows,
    bearer,
    bot_token,
    obo_grant,
    person_bearer,
    persons,
    queued_ids,
)

PLATFORM = Scope(kind="team", id="platform")
PUBLIC_FIELDS = {"person_id", "display_name", "teams", "org", "admin"}
NUL_REFUSED = {"error": "ValueError", "detail": "persons API text must not contain U+0000"}
# The email the server's [server] admin_emails lists (conftest's server_config).
LISTED = "root@example.test"


def _agent(client: TestClient, issuer: FakeIssuer, person_id: str) -> tuple[dict[str, str], str]:
    """A token bound to the person, minted with their OIDC bearer: its header and its id."""
    response = client.post(
        "/v1/tokens",
        json={"label": "agent", "kind": "person"},
        headers=person_bearer(issuer, person_id),
    )
    assert response.status_code == 201, response.text
    return bearer(response.json()["token"]), response.json()["record"]["token_id"]


def _stored(store: Store, person_id: str) -> Person:
    person = store.get_person(person_id)
    assert person is not None
    return person


def _full(store: Store, person_id: str) -> dict[str, Any]:
    """The stored record as its person or an admin sees it."""
    dumped: dict[str, Any] = _stored(store, person_id).model_dump(mode="json")
    return dumped


def _public(store: Store, person_id: str) -> dict[str, Any]:
    """The stored record as a co-member sees it: no identities."""
    return {k: v for k, v in _full(store, person_id).items() if k in PUBLIC_FIELDS}


def _seed(store: Store, claim: str, scope: Scope, **core: Any) -> Item:
    """An active item, already in the store."""
    item = make_item(claim=claim, scope=scope, **core)
    store.insert([item], actor="test")
    return item


def _speak(
    client: TestClient, method: str, person_id: str, name: str, headers: dict[str, str]
) -> Any:
    """POST (confirm) or DELETE (unlink) one speaker name of `person_id`."""
    return client.request(
        method, f"/v1/persons/{person_id}/speaker-names", json={"name": name}, headers=headers
    )


def _ids(citations: list[dict[str, Any]]) -> list[str]:
    return [citation["id"] for citation in citations]


def test_persons_are_listed_only_to_co_members_and_admins(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1, p2, p4, root = (person_bearer(issuer, pid) for pid in ("p1", "p2", "p4", "p0"))
    seen = len(store.query_audit())

    # Bob (finance, acme) sees Alice, himself and Carol, who share org:acme; not Dave (no
    # team, no org) nor Root (none either).
    listed = client.get("/v1/persons", headers=p2)
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"data": [_public(store, pid) for pid in ("p1", "p2", "p3")]}
    # An admin sees everyone; a list never holds identities, even an admin's.
    everyone = client.get("/v1/persons", headers=root).json()["data"]
    assert everyone == [_public(store, pid) for pid in ("p0", "p1", "p2", "p3", "p4")]
    # Dave shares no scope but his own person scope: he sees only himself.
    assert client.get("/v1/persons", headers=p4).json() == {"data": [_public(store, "p4")]}

    # A person Bob cannot see answers exactly as an unknown id does.
    for unseen in ("p4", "p0", "nobody"):
        hidden = client.get(f"/v1/persons/{unseen}", headers=p2)
        assert (hidden.status_code, hidden.json()) == (404, {"error": "not found"}), unseen
    # To an admin, the full record with its identities.
    full = client.get("/v1/persons/p4", headers=root)
    assert full.status_code == 200, full.text
    assert full.json() == {"data": _full(store, "p4")}
    assert full.json()["data"]["identities"]["oidc_subject"] == "sub-p4"
    # To a co-member, the public view; to the person themself, their identities too.
    assert client.get("/v1/persons/p1", headers=p2).json() == {"data": _public(store, "p1")}
    own = client.get("/v1/persons/p1", headers=p1).json()
    assert own == {"data": _full(store, "p1")} and "identities" in own["data"]
    assert audit_rows(store, seen) == []  # a read is not audited


def test_admins_set_teams_org_and_admin_and_memberships_reroute_open_disputes(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    root, p2, p4 = (
        person_bearer(issuer, "p0"),
        person_bearer(issuer, "p2"),
        person_bearer(issuer, "p4"),
    )
    members = [
        _seed(store, f"Deploys run at {hour}.", PLATFORM, topics=["deploy"]) for hour in (9, 5)
    ]
    dispute = make_dispute([member.core.id for member in members], owner="p3")
    store.open_dispute(dispute, actor="test")

    # While Carol is in team:platform in acme, moving Alice to beta would put that team in
    # two orgs: refused, nothing written.
    alice = _stored(store, "p1")
    seen = len(store.query_audit())
    split = client.patch("/v1/persons/p1", json={"org": "beta"}, headers=root)
    assert (split.status_code, split.json()) == (
        400,
        {"error": "ValueError", "detail": "a team belongs to one org"},
    )
    assert _stored(store, "p1") == alice and audit_rows(store, seen) == []

    # Root takes Carol off team:platform: her open dispute is routed again at once.
    seen = len(store.query_audit())
    moved = client.patch("/v1/persons/p3", json={"teams": []}, headers=root)
    assert moved.status_code == 200, moved.text
    carol = _stored(store, "p3")
    assert carol.teams == [] and carol.org == "acme"
    assert moved.json() == {"data": _full(store, "p3")}
    rerouted = store.get_dispute(dispute.id)
    assert rerouted is not None and rerouted.owner != "p3"
    rows = audit_rows(store, seen)
    assert ("update_person", "p0", None, "p3") in rows
    assert ("update_dispute", "p0") in [(action, actor) for action, actor, _, _ in rows]

    # Bob is no admin: his PATCH answers as an unknown id's does, and is audited; so is
    # root's on an unknown id, which names no id.
    seen = len(store.query_audit())
    refused = client.patch("/v1/persons/p3", json={"teams": ["finance"]}, headers=p2)
    assert (refused.status_code, refused.json()) == (404, {"error": "not found"})
    unknown = client.patch("/v1/persons/nobody", json={"teams": ["finance"]}, headers=root)
    assert (unknown.status_code, unknown.json()) == (404, {"error": "not found"})
    assert audit_rows(store, seen) == [
        ("refused_update_person", "p2", None, "p3"),
        ("refused_update_person", "p0", None, None),
    ]
    assert _stored(store, "p3") == carol

    # The last admin cannot step down.
    stepped = client.patch("/v1/persons/p0", json={"admin": False}, headers=root)
    assert (stepped.status_code, stepped.json()) == (
        400,
        {"error": "ValueError", "detail": "the last admin cannot step down"},
    )
    assert _stored(store, "p0").admin

    # Root sets Dave's team, org and admin flag; then Root may step down, and Dave, now the
    # last admin, may not.
    granted = client.patch(
        "/v1/persons/p4", json={"teams": ["support"], "org": "acme", "admin": True}, headers=root
    )
    assert granted.status_code == 200, granted.text
    dave = _stored(store, "p4")
    assert (dave.teams, dave.org, dave.admin) == (["support"], "acme", True)
    down = client.patch("/v1/persons/p0", json={"admin": False}, headers=root)
    assert down.status_code == 200, down.text
    assert not _stored(store, "p0").admin
    last = client.patch("/v1/persons/p4", json={"admin": False}, headers=p4)
    assert (last.status_code, last.json()["detail"]) == (400, "the last admin cannot step down")
    # An org may be cleared with null.
    cleared = client.patch("/v1/persons/p2", json={"teams": [], "org": None}, headers=p4)
    assert cleared.status_code == 200, cleared.text
    assert (_stored(store, "p2").teams, _stored(store, "p2").org) == ([], None)


def test_a_persons_checks_read_the_store_under_the_writer_lock(
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persons(store)
    assert signed_in("sub-p0").admin  # Root's session: the PATCH below opens the only batch
    dave = _stored(store, "p4")
    original = store.batch

    @contextmanager
    def racing() -> Iterator[None]:
        """Another server puts team:support in org:beta and commits just before this
        request's batch takes the writer lock."""
        monkeypatch.setattr(store, "batch", original)
        store.put_person(dave.replace(teams=["support"], org="beta"), actor="other-server")
        with original():
            yield

    monkeypatch.setattr(store, "batch", racing)
    alice = _stored(store, "p1")
    joined = client.patch("/v1/persons/p1", json={"teams": ["platform", "support"]})
    assert (joined.status_code, joined.json()) == (
        400,
        {"error": "ValueError", "detail": "a team belongs to one org"},
    )
    assert _stored(store, "p1") == alice
    assert _stored(store, "p4").org == "beta"  # the other server's write stands
    ScopeGraph.from_persons(store.list_persons())  # no team is in two orgs


def test_a_person_links_their_own_slack_and_git_identities_but_not_their_teams(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1 = person_bearer(issuer, "p1")
    linked = client.patch(
        "/v1/persons/p1",
        json={"slack_user_id": "U1", "git_email": "alice@example.test"},
        headers=p1,
    )
    assert linked.status_code == 200, linked.text
    alice = _stored(store, "p1")
    assert (alice.identities.slack_user_id, alice.identities.git_email) == (
        "U1",
        "alice@example.test",
    )
    assert alice.identities.oidc_subject == "sub-p1"  # set at sign-in, never here
    assert linked.json() == {"data": _full(store, "p1")}
    unlinked = client.patch("/v1/persons/p1", json={"git_email": None}, headers=p1)
    assert unlinked.status_code == 200, unlinked.text
    alice = _stored(store, "p1")
    assert (alice.identities.slack_user_id, alice.identities.git_email) == ("U1", None)

    # Her own teams, and another person's identities, are not hers to set.
    seen = len(store.query_audit())
    teams = client.patch("/v1/persons/p1", json={"teams": ["finance"]}, headers=p1)
    assert (teams.status_code, teams.json()) == (404, {"error": "not found"})
    other = client.patch("/v1/persons/p2", json={"slack_user_id": "U1"}, headers=p1)
    assert (other.status_code, other.json()) == (404, {"error": "not found"})
    assert audit_rows(store, seen) == [
        ("refused_update_person", "p1", None, "p1"),
        ("refused_update_person", "p1", None, "p2"),
    ]

    # A bot is refused humans_only on every route here, each refusal audited.
    text, record = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    calls: list[tuple[str, str, dict[str, Any] | None, str, str | None]] = [
        ("GET", "/v1/persons", None, "list_persons", None),
        ("GET", "/v1/persons/p1", None, "get_person", "p1"),
        ("PATCH", "/v1/persons/p1", {"slack_user_id": "U2"}, "update_person", "p1"),
        ("POST", "/v1/persons/p1/speaker-names", {"name": "A"}, "confirm_speaker_name", "p1"),
        ("DELETE", "/v1/persons/p1/speaker-names", {"name": "A"}, "unlink_speaker_name", "p1"),
    ]
    for method, path, body, action, related in calls:
        seen = len(store.query_audit())
        by_bot = client.request(method, path, json=body, headers=bearer(text))
        assert (by_bot.status_code, by_bot.json()) == (403, {"error": "humans_only"}), path
        assert audit_rows(store, seen) == [
            (f"refused_{action}", f"token:{record.token_id}", None, related)
        ], path

    # An agent reads as its person but administers nothing: Alice's own agent, and Bob's
    # agent acting for Alice under her grant, are each answered as an unknown id, audited.
    own, own_id = _agent(client, issuer, "p1")
    assert client.get("/v1/persons/p1", headers=own).json() == {"data": _full(store, "p1")}
    seen = len(store.query_audit())
    by_agent = client.patch("/v1/persons/p1", json={"slack_user_id": "U2"}, headers=own)
    assert (by_agent.status_code, by_agent.json()) == (404, {"error": "not found"})
    assert audit_rows(store, seen) == [("refused_update_person", f"token:{own_id}", None, "p1")]
    bobs, bobs_id = _agent(client, issuer, "p2")
    acting = {**bobs, OBO_HEADER: obo_grant(client, bobs_id, headers=p1)}
    assert client.get("/v1/persons/p1", headers=acting).json() == {"data": _full(store, "p1")}
    seen = len(store.query_audit())
    for response in (
        client.patch("/v1/persons/p1", json={"slack_user_id": "U2"}, headers=acting),
        _speak(client, "POST", "p1", "Alice W", acting),
        _speak(client, "DELETE", "p1", "Alice W", acting),
    ):
        assert (response.status_code, response.json()) == (404, {"error": "not found"})
    refusals = [e for e in store.query_audit()[seen:] if e.action.startswith("refused_")]
    assert [(e.action, e.actor, e.related_id, e.on_behalf_of) for e in refusals] == [
        (f"refused_{action}", f"token:{bobs_id}", "p1", "p1")
        for action in ("update_person", "confirm_speaker_name", "unlink_speaker_name")
    ]
    assert _stored(store, "p1") == alice


def test_speaker_names_are_confirmed_explicitly_and_never_matched(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1, p2, root = (
        person_bearer(issuer, "p1"),
        person_bearer(issuer, "p2"),
        person_bearer(issuer, "p0"),
    )
    author = Author(person_id=None, display_name="Alice W", harvester_id="h1")
    spoken = _seed(store, "Deploys happen on Tuesday.", PLATFORM, author=author)

    seen = len(store.query_audit())
    confirmed = _speak(client, "POST", "p1", "Alice W", p1)
    assert confirmed.status_code == 200, confirmed.text
    assert _stored(store, "p1").identities.speaker_names == ["Alice W"]
    assert confirmed.json() == {"data": _full(store, "p1")}
    assert audit_rows(store, seen) == [
        ("put_person", "p1", None, None),
        ("confirm_speaker_name", "p1", None, "p1"),
    ]
    # While the name is linked, no item is linked by its author's name: it stays unlinked.
    item = store.get(spoken.core.id, INGEST_READER)
    assert item is not None and item.core.author == author
    # Confirming it again changes nothing and writes nothing.
    seen = len(store.query_audit())
    again = _speak(client, "POST", "p1", "Alice W", p1)
    assert again.status_code == 200, again.text
    assert _stored(store, "p1").identities.speaker_names == ["Alice W"]
    assert audit_rows(store, seen) == []

    # Bob confirms no name for Alice, nor unlinks one; an admin does both.
    seen = len(store.query_audit())
    foreign = _speak(client, "POST", "p1", "Alice Wong", p2)
    assert (foreign.status_code, foreign.json()) == (404, {"error": "not found"})
    unlinking = _speak(client, "DELETE", "p1", "Alice W", p2)
    assert (unlinking.status_code, unlinking.json()) == (404, {"error": "not found"})
    assert audit_rows(store, seen) == [
        ("refused_confirm_speaker_name", "p2", None, "p1"),
        ("refused_unlink_speaker_name", "p2", None, "p1"),
    ]
    by_root = _speak(client, "POST", "p1", "A. Wong", root)
    assert by_root.status_code == 200, by_root.text
    assert _stored(store, "p1").identities.speaker_names == ["Alice W", "A. Wong"]

    # DELETE unlinks the name it names, audited; unlinking an absent one writes nothing.
    seen = len(store.query_audit())
    removed = _speak(client, "DELETE", "p1", "Alice W", p1)
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"data": _full(store, "p1")}
    assert _stored(store, "p1").identities.speaker_names == ["A. Wong"]
    assert audit_rows(store, seen) == [
        ("put_person", "p1", None, None),
        ("unlink_speaker_name", "p1", None, "p1"),
    ]
    seen = len(store.query_audit())
    assert _speak(client, "DELETE", "p1", "Alice W", p1).status_code == 200
    assert audit_rows(store, seen) == []
    assert _speak(client, "DELETE", "p1", "A. Wong", root).status_code == 200
    assert _stored(store, "p1").identities.speaker_names == []
    item = store.get(spoken.core.id, INGEST_READER)
    assert item is not None and item.core.author == author


def test_speaker_names_compare_as_the_push_binding_normalises_them(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1 = person_bearer(issuer, "p1")
    assert _speak(client, "POST", "p1", "Alice W", p1).status_code == 200
    # Another spelling of a linked name is that name: confirming it writes nothing.
    seen = len(store.query_audit())
    for spelling in ("alice w", " ALICE  W. "):
        again = _speak(client, "POST", "p1", spelling, p1)
        assert again.status_code == 200, again.text
    assert _stored(store, "p1").identities.speaker_names == ["Alice W"]
    assert audit_rows(store, seen) == []
    # Unlinking another spelling unlinks the linked name.
    removed = _speak(client, "DELETE", "p1", "alice w.", p1)
    assert removed.status_code == 200, removed.text
    assert _stored(store, "p1").identities.speaker_names == []
    assert ("unlink_speaker_name", "p1", None, "p1") in audit_rows(store, seen)


def test_person_identifiers_over_the_limit_are_refused_and_speaker_names_are_capped(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    root, p4 = person_bearer(issuer, "p0"), person_bearer(issuer, "p4")
    # An identifier of TEXT_LIMIT characters once one safe line is taken whole.
    whole = {
        "teams": ["t" * TEXT_LIMIT],
        "org": "o" * TEXT_LIMIT,
        "git_email": " " + "e" * TEXT_LIMIT + "\n",
    }
    patched = client.patch("/v1/persons/p4", json=whole, headers=root)
    assert patched.status_code == 200, patched.text
    # A Slack id of that length is no Slack user id to link, but a person's own claim of it
    # is stored whole, unlinked.
    claimed = client.patch("/v1/persons/p4", json={"slack_user_id": "U" * TEXT_LIMIT}, headers=p4)
    assert claimed.status_code == 200, claimed.text
    dave = _stored(store, "p4")
    assert (dave.teams, dave.org) == (["t" * TEXT_LIMIT], "o" * TEXT_LIMIT)
    assert dave.identities.git_email == "e" * TEXT_LIMIT
    assert dave.identities.slack_user_id == "U" * TEXT_LIMIT
    assert dave.identities.slack_linked_at is None
    # One character more is refused, audited on the person, and nothing is written: an
    # identifier is never cut, since two ids cut alike would be one (two teams one scope).
    seen = len(store.query_audit())
    for field, value, name in (
        ("teams", ["platform", "t" * (TEXT_LIMIT + 1)], "a team"),
        ("org", "o" * (TEXT_LIMIT + 1), "org"),
        ("slack_user_id", "U" * (TEXT_LIMIT + 1), "slack_user_id"),
        ("git_email", "e" * (TEXT_LIMIT + 1), "git_email"),
    ):
        refused = client.patch("/v1/persons/p4", json={field: value}, headers=root)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": f"{name} is longer than {TEXT_LIMIT} characters"},
        ), field
    for method in ("POST", "DELETE"):
        long = _speak(client, method, "p4", "N" * (TEXT_LIMIT + 1), p4)
        assert (long.status_code, long.json()) == (
            400,
            {"error": "ValueError", "detail": f"name is longer than {TEXT_LIMIT} characters"},
        ), method
    assert _stored(store, "p4") == dave
    assert audit_rows(store, seen) == [
        *[("refused_update_person", "p0", None, "p4")] * 4,
        ("refused_confirm_speaker_name", "p4", None, "p4"),
        ("refused_unlink_speaker_name", "p4", None, "p4"),
    ]
    named = _speak(client, "POST", "p4", "N" * TEXT_LIMIT, p4)
    assert named.status_code == 200, named.text
    assert _stored(store, "p4").identities.speaker_names == ["N" * TEXT_LIMIT]

    # A person holds at most SPEAKER_NAMES_MAX speaker names; one more is refused, audited,
    # for the person and for an admin alike.
    for n in range(1, SPEAKER_NAMES_MAX):
        assert _speak(client, "POST", "p4", f"Dave {n}", p4).status_code == 200, n
    full = _stored(store, "p4")
    assert len(full.identities.speaker_names) == SPEAKER_NAMES_MAX
    seen = len(store.query_audit())
    for headers in (p4, root):
        over = _speak(client, "POST", "p4", "Dave Extra", headers)
        assert (over.status_code, over.json()) == (
            400,
            {
                "error": "ValueError",
                "detail": f"a person has at most {SPEAKER_NAMES_MAX} speaker names",
            },
        )
    assert audit_rows(store, seen) == [
        ("refused_confirm_speaker_name", "p4", None, "p4"),
        ("refused_confirm_speaker_name", "p0", None, "p4"),
    ]
    assert _stored(store, "p4") == full
    # A name already linked is still confirmed at the cap: it writes nothing.
    assert _speak(client, "POST", "p4", "dave 1", p4).status_code == 200


def test_a_demoted_admin_stays_demoted_across_sign_in(
    client: TestClient,
    issuer: FakeIssuer,
    store: Store,
    signed_in: Callable[..., Person],
) -> None:
    persons(store)
    root = person_bearer(issuer, "p0")

    def alice() -> dict[str, str]:
        """Alice's bearer, carrying the listed admin email, verified."""
        return bearer(issuer.token("sub-p1", email=LISTED, email_verified=True))

    # A listed email, newly verified, makes Alice (never demoted) an admin on her next
    # request.
    assert client.get("/v1/persons/p1", headers=alice()).status_code == 200
    promoted = _stored(store, "p1")
    assert (promoted.admin, promoted.admin_demoted) == (True, False)

    # Root demotes her: the demotion sticks across her next bearer request and a browser
    # sign-in, though her email is still listed.
    demoted = client.patch("/v1/persons/p1", json={"admin": False}, headers=root)
    assert demoted.status_code == 200, demoted.text
    assert (demoted.json()["data"]["admin"], demoted.json()["data"]["admin_demoted"]) == (
        False,
        True,
    )
    own = client.get("/v1/persons/p1", headers=alice())
    assert own.status_code == 200, own.text
    assert (own.json()["data"]["admin"], own.json()["data"]["admin_demoted"]) == (False, True)
    assert not signed_in("sub-p1", email=LISTED).admin
    assert (_stored(store, "p1").admin, _stored(store, "p1").admin_demoted) == (False, True)
    # The flag is the full record's: a co-member's view never holds it.
    public = client.get("/v1/persons/p1", headers=person_bearer(issuer, "p2")).json()["data"]
    assert set(public) == PUBLIC_FIELDS

    # Root promotes her again, which clears the flag.
    again = client.patch("/v1/persons/p1", json={"admin": True}, headers=root)
    assert again.status_code == 200, again.text
    assert (_stored(store, "p1").admin, _stored(store, "p1").admin_demoted) == (True, False)


def test_a_speaker_name_another_person_holds_is_confirmed_only_by_an_admin(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1, p3, root = (
        person_bearer(issuer, "p1"),
        person_bearer(issuer, "p3"),
        person_bearer(issuer, "p0"),
    )
    # Bob's display name, however spelled, is Bob's (a push under it is refused as Alice's).
    seen = len(store.query_audit())
    taken = _speak(client, "POST", "p1", " BOB ", p1)
    assert (taken.status_code, taken.json()) == (
        400,
        {"error": "ValueError", "detail": "the speaker name is another person's"},
    )
    assert audit_rows(store, seen) == [("refused_confirm_speaker_name", "p1", None, "p1")]
    assert _stored(store, "p1").identities.speaker_names == []
    # So is a speaker name another person confirmed.
    assert _speak(client, "POST", "p1", "Alice W", p1).status_code == 200
    seen = len(store.query_audit())
    held = _speak(client, "POST", "p3", "alice w", p3)
    assert (held.status_code, held.json()["detail"]) == (
        400,
        "the speaker name is another person's",
    )
    assert audit_rows(store, seen) == [("refused_confirm_speaker_name", "p3", None, "p3")]
    assert _stored(store, "p3").identities.speaker_names == []
    # An admin may confirm it.
    by_root = _speak(client, "POST", "p1", "Bob", root)
    assert by_root.status_code == 200, by_root.text
    assert _stored(store, "p1").identities.speaker_names == ["Alice W", "Bob"]


def test_an_admin_cannot_rename_a_person_to_a_held_display_name(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    root, p1 = person_bearer(issuer, "p0"), person_bearer(issuer, "p1")
    assert _speak(client, "POST", "p1", "Alice W", p1).status_code == 200
    bob = _stored(store, "p2")
    seen = len(store.query_audit())
    # Alice's display name, however spelled, and her confirmed speaker name are hers.
    for held in ("alice", " ALICE. ", "alice w"):
        refused = client.patch("/v1/persons/p2", json={"display_name": held}, headers=root)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": "display name is held by another person"},
        ), held
    assert _stored(store, "p2") == bob and audit_rows(store, seen) == []

    # The positive controls: a name no one else holds, and Bob's own in another spelling.
    for name in ("Bobby", "BOB"):
        renamed = client.patch("/v1/persons/p2", json={"display_name": name}, headers=root)
        assert renamed.status_code == 200, renamed.text
        assert _stored(store, "p2").display_name == name
    assert [row[0] for row in audit_rows(store, seen)] == ["put_person", "update_person"] * 2


def test_person_text_fields_are_one_safe_line(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    root, p4 = person_bearer(issuer, "p0"), person_bearer(issuer, "p4")
    patched = client.patch(
        "/v1/persons/p4",
        json={
            "display_name": "  Dave\u202e\n Smith\t",
            "teams": [" support\n", "sup\u200bport", "on\tcall"],
            "org": "\u200bacme ",
            "slack_user_id": "\tU9\r\n",
            "git_email": " dave@example.test\u2066",
        },
        headers=root,
    )
    assert patched.status_code == 200, patched.text
    dave = _stored(store, "p4")
    assert (dave.display_name, dave.teams, dave.org) == (
        "Dave Smith",
        ["support", "on call"],
        "acme",
    )
    assert (dave.identities.slack_user_id, dave.identities.git_email) == ("U9", "dave@example.test")
    named = _speak(client, "POST", "p4", "Dave\u2066 S\r\n", p4)
    assert named.status_code == 200, named.text
    assert _stored(store, "p4").identities.speaker_names == ["Dave S"]
    # A display name is cut to sign-in's 80 characters.
    long = client.patch("/v1/persons/p4", json={"display_name": "D" * 100}, headers=root)
    assert long.status_code == 200, long.text
    assert _stored(store, "p4").display_name == "D" * 80

    # Text that cleans to nothing is refused, and nothing is written.
    dave = _stored(store, "p4")
    seen = len(store.query_audit())
    empties: list[tuple[dict[str, Any], str]] = [
        ({"display_name": "\u200b \n"}, "display_name is empty"),
        ({"teams": ["support", "\t"]}, "a team is empty"),
        ({"org": " "}, "org is empty"),
        ({"slack_user_id": "\u202e"}, "slack_user_id is empty"),
        ({"git_email": ""}, "git_email is empty"),
    ]
    for body, detail in empties:
        refused = client.patch("/v1/persons/p4", json=body, headers=root)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": detail},
        ), body
    for method in ("POST", "DELETE"):
        blank = _speak(client, method, "p4", "\r\n\u200b", p4)
        assert (blank.status_code, blank.json()) == (
            400,
            {"error": "ValueError", "detail": "name is empty"},
        ), method
    # A null display name, team list or admin flag is no value at all.
    for body in ({"display_name": None}, {"teams": None}, {"admin": None}, {"zebra": "z"}):
        invalid = client.patch("/v1/persons/p4", json=body, headers=root)
        assert (invalid.status_code, invalid.json()) == (400, {"error": "ValidationError"}), body
    assert _stored(store, "p4") == dave and audit_rows(store, seen) == []


def test_persons_routes_refuse_text_holding_nul(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    root = person_bearer(issuer, "p0")
    before = store.list_persons()
    seen = len(store.query_audit())
    bodies: list[dict[str, Any]] = [
        {"display_name": "Da\x00ve"},
        {"teams": ["support", "on\x00call"]},
        {"org": "ac\x00me"},
        {"slack_user_id": "U\x009"},
        {"git_email": "dave\x00@example.test"},
    ]
    for body in bodies:
        refused = client.patch("/v1/persons/p4", json=body, headers=root)
        assert (refused.status_code, refused.json()) == (400, NUL_REFUSED), body
    for method in ("POST", "DELETE"):
        named = _speak(client, method, "p4", "Da\x00ve", root)
        assert (named.status_code, named.json()) == (400, NUL_REFUSED), method
    # A path id holding U+0000 is refused before any store call reads it.
    for method, body in (("GET", None), ("PATCH", {"slack_user_id": "U9"})):
        path = client.request(method, "/v1/persons/p%004", json=body, headers=root)
        assert (path.status_code, path.json()) == (400, NUL_REFUSED), method
    named = _speak(client, "POST", "p%004", "Dave", root)
    assert (named.status_code, named.json()) == (400, NUL_REFUSED)
    assert store.list_persons() == before and audit_rows(store, seen) == []


def test_a_member_removed_from_a_team_reads_nothing_of_it_on_their_next_request(
    client: TestClient, issuer: FakeIssuer, store: Store
) -> None:
    persons(store)
    p1, root = person_bearer(issuer, "p1"), person_bearer(issuer, "p0")
    added = client.post(
        "/v1/add",
        json={
            "claim": "Rollbacks need a ticket.",
            "source_link": "https://wiki.example.test/rollbacks",
            "scope": "team:platform",
        },
        headers=p1,
    )
    assert added.status_code == 201, added.text
    candidate = added.json()["data"]["id"]
    decision = _seed(store, "We deploy with Argo.", PLATFORM, kind=Kind.DECISION)
    members = [
        _seed(store, f"Deploys run at {hour}.", PLATFORM, topics=["deploy"]) for hour in (9, 5)
    ]
    store.open_dispute(make_dispute([m.core.id for m in members], owner="p1"), actor="test")

    # The positive control: while Alice is in team:platform she reads all of it.
    assert queued_ids(client, p1) == [candidate]
    brief = client.post("/v1/brief", json={}, headers=p1)
    assert brief.status_code == 200, brief.text
    assert _ids(brief.json()["data"]["decisions"]) == [decision.core.id]
    assert sorted(_ids(brief.json()["data"]["disputes"])) == sorted(m.core.id for m in members)

    removed = client.patch("/v1/persons/p1", json={"teams": []}, headers=root)
    assert removed.status_code == 200, removed.text
    # Her very next requests read nothing of the team.
    assert queued_ids(client, p1) == []
    after = client.post("/v1/brief", json={}, headers=p1)
    assert (after.status_code, after.json()) == (
        200,
        {"data": {"decisions": [], "open_questions": [], "disputes": []}},
    )


def test_a_self_set_slack_id_is_a_claim_and_an_admins_is_a_link(
    client: TestClient, seeded: Seeded, issuer: FakeIssuer, ctx: ServerContext, clock: FakeClock
) -> None:
    p1, root = person_bearer(issuer, "p1"), person_bearer(issuer, "p0")

    def patch(body: dict[str, Any], headers: dict[str, str]) -> None:
        response = client.patch("/v1/persons/p1", json=body, headers=headers)
        assert response.status_code == 200, response.text

    # A person's own id is a claim: stored, but no address.
    patch({"slack_user_id": "U1"}, p1)
    assert ctx.person("p1").identities.slack_user_id == "U1"
    assert slack_address(ctx.person("p1")) is None
    # An admin's is a link, made now.
    patch({"slack_user_id": "U1"}, root)
    assert slack_address(ctx.person("p1")) == "U1"
    assert ctx.person("p1").identities.slack_linked_at == clock()
    # The person setting the linked id again keeps the link, and its time.
    linked_at = clock()
    clock.tick(hours=1)
    patch({"slack_user_id": "U1"}, p1)
    assert slack_address(ctx.person("p1")) == "U1"
    assert ctx.person("p1").identities.slack_linked_at == linked_at
    # Another id of their own is a claim again.
    patch({"slack_user_id": "U2"}, p1)
    assert slack_address(ctx.person("p1")) is None
    assert ctx.person("p1").identities.slack_user_id == "U2"
    # Null clears the id and its link.
    patch({"slack_user_id": "U2"}, root)
    assert slack_address(ctx.person("p1")) == "U2"
    patch({"slack_user_id": None}, p1)
    identities = ctx.person("p1").identities
    assert (identities.slack_user_id, identities.slack_linked_at) == (None, None)

    # No body sets the link time or the notice address, from the person or an admin.
    before = ctx.person("p1")
    for body in ({"slack_linked_at": "2026-10-01T09:00:00Z"}, {"notify_email": "a@x.test"}):
        for headers in (p1, root):
            refused = client.patch("/v1/persons/p1", json=body, headers=headers)
            assert (refused.status_code, refused.json()) == (400, {"error": "ValidationError"})
    assert ctx.person("p1") == before


def test_a_linked_slack_id_is_one_persons(
    client: TestClient, seeded: Seeded, issuer: FakeIssuer, ctx: ServerContext
) -> None:
    p3, root = person_bearer(issuer, "p3"), person_bearer(issuer, "p0")
    claimed = client.patch("/v1/persons/p3", json={"slack_user_id": "U1"}, headers=p3)
    assert claimed.status_code == 200, claimed.text
    assert slack_address(ctx.person("p3")) is None

    # Carol's claim does not block Alice's link: linking clears it.
    seen = len(ctx.store.query_audit())
    linked = client.patch("/v1/persons/p1", json={"slack_user_id": "U1"}, headers=root)
    assert linked.status_code == 200, linked.text
    assert slack_address(ctx.person("p1")) == "U1"
    assert ctx.person("p3").identities.slack_user_id is None
    assert audit_rows(ctx.store, seen) == [
        ("put_person", "p0", None, None),
        ("update_person", "p0", None, "p1"),
        ("put_person", "p0", None, None),
        ("unlink_slack", "p0", None, "p3"),
    ]

    # An id linked to one person is refused to another, and nothing is written.
    carol = ctx.person("p3")
    seen = len(ctx.store.query_audit())
    taken = client.patch("/v1/persons/p3", json={"slack_user_id": "U1"}, headers=root)
    assert (taken.status_code, taken.json()) == (
        400,
        {"error": "ValueError", "detail": "slack_user_id is linked to another person"},
    )
    assert ctx.person("p3") == carol and audit_rows(ctx.store, seen) == []
    # Carol may still claim it on her own record; Alice stays linked.
    again = client.patch("/v1/persons/p3", json={"slack_user_id": "U1"}, headers=p3)
    assert again.status_code == 200, again.text
    stored = ctx.person("p3").identities
    assert (stored.slack_user_id, stored.slack_linked_at) == ("U1", None)
    assert slack_address(ctx.person("p1")) == "U1"

    # Two ids, or anything not one Slack user id, are never linked.
    alice = ctx.person("p1")
    for bad in ("U1,U9", "U1 U9"):
        refused = client.patch("/v1/persons/p1", json={"slack_user_id": bad}, headers=root)
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "ValueError", "detail": "not a Slack user id"},
        ), bad
    assert ctx.person("p1") == alice and slack_address(alice) == "U1"


def test_a_co_member_never_sees_an_address(
    client: TestClient, seeded: Seeded, issuer: FakeIssuer, ctx: ServerContext
) -> None:
    addressed(ctx.store, "p1", slack="U1", email="alice@example.test")
    p1, p3 = person_bearer(issuer, "p1"), person_bearer(issuer, "p3")
    both = [client.get("/v1/persons", headers=p3), client.get("/v1/persons/p1", headers=p3)]
    assert all(r.status_code == 200 for r in both)
    shown = any("alice@example.test" in r.text or "U1" in r.text for r in both)
    assert not shown
    own = client.get("/v1/persons/p1", headers=p1)
    assert own.status_code == 200, own.text
    identities = own.json()["data"]["identities"]
    assert (identities["slack_user_id"], identities["notify_email"]) == (
        "U1",
        "alice@example.test",
    )
    assert identities["slack_linked_at"] is not None
