"""POST /v1/push: a member's batch, signed as a whole by an enrolled device key, ingested item by
item as the key's person; every refusal is audited and leaves the store unchanged.

The member side is built in-test: each member's device key is enrolled on the server store,
and its items are queued, approved and signed on a store of its own, as kb review accept does
on the member's machine. Nothing is put_candidate on the server store, as a real push never
does.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import CONFIG_FILENAME, default_config_toml
from hivewise_core.errors import CandidateError, StoreError
from hivewise_core.ingest_context import (
    INGEST_READER,
    KB_ADD_HARVESTER_ID,
    KB_ASK_HARVESTER_ID,
    KB_RULE_HARVESTER_ID,
)
from hivewise_core.keys import (
    generate_private_key,
    key_id_for,
    public_key_text,
    sign_items,
    sign_payload,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import Completion, FakeEmbedder, TokenBudget, Usage
from hivewise_core.privacy.pipeline import INJECTION_SUSPECT, PIPELINE_FLAGS
from hivewise_core.records import Person
from hivewise_core.schema import (
    Author,
    Corroboration,
    Item,
    Kind,
    Link,
    LinkType,
    MergedSource,
    QuestionCore,
    QuestionState,
    Scope,
    Source,
    Status,
    new_item_id,
)
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item, make_key
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.sources import source_config
from hivewise_harvester.cli import app as cli_app
from hivewise_harvester.keys import ensure_device_key, record_enrolment
from hivewise_harvester.push import PushBatch, payload
from hivewise_harvester.solo import open_solo
from hivewise_server import context as server_context
from hivewise_server.context import ServerContext
from hivewise_server.testing import TEST_ORIGIN, audit_rows, bearer, persons

PLATFORM = Scope(kind="team", id="platform")
FINANCE = Scope(kind="team", id="finance")


class _Member:
    """A member's machine: a device key enrolled on the server store for `person_id`, and a
    store of its own where its candidates are queued and approved."""

    def __init__(self, server: Store, clock: FakeClock, person_id: str, name: str) -> None:
        self.person_id = person_id
        self.key = generate_private_key()
        self.record = make_key(person_id, public_key=public_key_text(self.key))
        server.put_key(self.record, actor=person_id)
        self.author = Author(person_id=person_id, display_name=name, harvester_id="laptop")
        self.store = MemoryStore(FakeEmbedder(16), clock=clock)

    def approved(
        self, claim: str = "Deploys happen on Tuesday.", *, approve: bool = True, **core: Any
    ) -> Item:
        """A candidate queued here and, unless `approve` is false, approved by this person."""
        core.setdefault("author", self.author)
        core.setdefault("scope", PLATFORM)
        candidate = make_item(Status.CANDIDATE, claim=claim, **core)
        self.store.put_candidate(candidate)
        if not approve:
            return candidate
        return self.store.approve(candidate.core.id, self.person_id)

    def signed(self, claim: str = "Deploys happen on Tuesday.", **core: Any) -> Item:
        """An approved candidate signed by this device's key, as kb review accept queues it."""
        return self.sign(self.approved(claim, **core))

    def sign(self, item: Item) -> Item:
        [signed] = sign_items([item], self.key, self.record)
        return signed

    def body(self, items: Sequence[Item], *, sent_at: datetime) -> dict[str, Any]:
        """The payload kb push signs, naming this device's key."""
        batch = PushBatch(
            id=new_item_id(), key_id=self.record.key_id, created_at=T0, items=list(items)
        )
        return payload(batch, key_id=self.record.key_id, sent_at=sent_at)

    def push(
        self,
        client: TestClient,
        items: Sequence[Item],
        *,
        sent_at: datetime,
        signer: Ed25519PrivateKey | None = None,
    ) -> httpx.Response:
        """POST /v1/push of `items`, signed by this device's key unless `signer` is given."""
        return _post(client, self.body(items, sent_at=sent_at), signer or self.key)


def _post(client: TestClient, body: dict[str, Any], key: Ed25519PrivateKey) -> httpx.Response:
    """POST /v1/push of `body`, signed by `key` over the body as sent."""
    return client.post("/v1/push", json={**body, "signature": sign_payload(body, key)})


def _results(response: httpx.Response) -> list[tuple[str, str, str | None]]:
    """(id, outcome, reason) of each result of a 200."""
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"results"}
    return [(r["id"], r["outcome"], r["reason"]) for r in response.json()["results"]]


def _absent(store: Store, *items: Item) -> bool:
    return all(store.get(item.core.id, INGEST_READER) is None for item in items)


def test_a_signed_push_is_ingested_as_the_keys_person(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    item = alice.signed()
    response = alice.push(client, [item], sent_at=clock.now)
    assert response.json() == {
        "results": [{"id": item.core.id, "outcome": "written", "target_id": None, "reason": None}]
    }
    stored = store.get(item.core.id, INGEST_READER)
    assert stored is not None and stored.status is Status.ACTIVE
    assert str(stored.core.scope) == "team:platform"
    assert (stored.signature, stored.signer_key_id) == (item.signature, alice.record.key_id)
    [insert] = [e for e in store.query_audit(item_id=item.core.id) if e.action == "insert"]
    assert (insert.actor, insert.on_behalf_of) == ("p1", None)

    # The same batch again is a no-op: nothing is written, nothing audited.
    count = len(store.query_audit())
    assert _results(alice.push(client, [item], sent_at=clock.now)) == [(item.core.id, "noop", None)]
    assert len(store.query_audit()) == count
    assert store.get(item.core.id, INGEST_READER) == stored

    # The signature is checked over the body as it was sent, never over a re-dumped model: a
    # member whose encoder writes times with +00:00 and leaves defaulted fields out verifies.
    other = alice.signed("Builds run nightly.")
    body = alice.body([other], sent_at=clock.now)
    sent = body["items"][0]
    for defaulted in ("links", "merged_sources", "corroborated_by", "flags", "valid_to"):
        del sent[defaulted]
    assert sent["core"]["valid_from"].endswith("Z")
    sent["core"]["valid_from"] = sent["core"]["valid_from"].removesuffix("Z") + "+00:00"
    assert _results(_post(client, body, alice.key)) == [(other.core.id, "written", None)]


def test_an_exact_duplicate_push_from_a_second_member_merges_once(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    carol = _Member(store, clock, "p3", "Carol")
    first = alice.signed("Deploys happen on Tuesday.")
    assert _results(alice.push(client, [first], sent_at=clock.now)) == [
        (first.core.id, "written", None)
    ]
    copy = carol.signed("deploys happen on TUESDAY")  # its own id, the same claim
    merged = {"id": copy.core.id, "outcome": "merged", "target_id": first.core.id, "reason": None}
    assert carol.push(client, [copy], sent_at=clock.now).json() == {"results": [merged]}
    resent = carol.push(client, [copy], sent_at=clock.now).json()
    assert resent == {"results": [{**merged, "outcome": "noop"}]}
    target = store.get(first.core.id, INGEST_READER)
    assert target is not None
    assert [m.item_id for m in target.merged_sources] == [copy.core.id]
    assert [(c.person_id, c.signer_key_id) for c in target.corroborated_by] == [
        ("p3", carol.record.key_id)
    ]
    assert _absent(store, copy)

    # An id merged into an item answers noop for anyone, naming the item only to a reader of
    # its scope: Bob, in finance, learns nothing of the platform item.
    bob = _Member(store, clock, "p2", "Bob")
    probe = bob.signed("Invoices go out monthly.", id=copy.core.id, scope=FINANCE)
    noop = {"id": copy.core.id, "outcome": "noop", "target_id": None, "reason": None}
    assert bob.push(client, [probe], sent_at=clock.now).json() == {"results": [noop]}


def test_push_refuses_revoked_unknown_and_mismatched_keys(  # Review Focus 3
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    bob = _Member(store, clock, "p2", "Bob")
    retired = _Member(store, clock, "p1", "Alice")
    item = alice.signed()
    now = clock.now
    store.revoke_key(retired.record.key_id, revoked_at=now, actor="p1")

    def refused(response: httpx.Response, code: str) -> None:
        assert (response.status_code, response.json()) == (401, {"error": code})

    since = len(store.query_audit())
    # An unknown key, and a revoked one.
    stranger = generate_private_key()
    unknown = key_id_for(public_key_text(stranger))
    body = {**alice.body([item], sent_at=now), "key_id": unknown}
    refused(_post(client, body, stranger), "unknown_key")
    refused(retired.push(client, [retired.signed()], sent_at=now), "revoked_key")
    # A body signed by Bob's key naming Alice's, and one whose items changed after signing:
    # a signature that does not verify under the named key is answered as an unknown key,
    # so only a key's holder learns that it is enrolled; a revoked key's and a stale batch's
    # alike.
    refused(alice.push(client, [item], sent_at=now, signer=bob.key), "unknown_key")
    body = alice.body([item], sent_at=now)
    signature = sign_payload(body, alice.key)
    body["items"][0]["core"]["claim"] = "Deploys happen on Monday."
    response = client.post("/v1/push", json={**body, "signature": signature})
    refused(response, "unknown_key")
    refused(retired.push(client, [retired.signed()], sent_at=now, signer=bob.key), "unknown_key")
    stale = now - timedelta(hours=2)
    refused(alice.push(client, [item], sent_at=stale, signer=bob.key), "unknown_key")
    # A batch the key signed, sent more than an hour from the server's clock, either way.
    refused(alice.push(client, [item], sent_at=stale), "stale_push")
    refused(alice.push(client, [item], sent_at=now + timedelta(minutes=61)), "stale_push")
    assert alice.push(client, [], sent_at=now - timedelta(minutes=59)).json() == {"results": []}
    alice_key, retired_key = alice.record.key_id, retired.record.key_id
    assert audit_rows(store, since) == [
        ("refused_push", f"key:{unknown}", None, unknown),
        ("refused_push", f"key:{retired_key}", None, retired_key),
        ("refused_push", f"key:{alice_key}", None, alice_key),
        ("refused_push", f"key:{alice_key}", None, alice_key),
        ("refused_push", f"key:{retired_key}", None, retired_key),
        ("refused_push", f"key:{alice_key}", None, alice_key),
        ("refused_push", f"key:{alice_key}", None, alice_key),
        ("refused_push", f"key:{alice_key}", None, alice_key),
    ]
    assert store.counts_by_status() == {}

    # A key id or sent_at of the wrong shape is a bad body: 400, before any store call.
    since = len(store.query_audit())
    for key_id, sent_at in (
        ("../x", now.isoformat()),
        (alice_key[:-1], now.isoformat()),
        (alice_key, "2026-10-01T09:00:00"),  # no UTC offset
        (alice_key, "yesterday"),
    ):
        body = {**alice.body([item], sent_at=now), "key_id": key_id, "sent_at": sent_at}
        response = _post(client, body, alice.key)
        assert (response.status_code, response.json()) == (400, {"error": "ValidationError"})
    assert audit_rows(store, since) == [] and store.counts_by_status() == {}

    # Inside a batch Alice's key signed: an item another key signed, though she approved it
    # (ingest's step 1), and one authored under another person's id.
    since = len(store.query_audit())
    by_bob_key = bob.sign(alice.approved("Deploys need two reviewers."))
    as_carol = alice.signed(
        "Deploys need a green build.",
        author=Author(person_id="p3", display_name="Carol", harvester_id="laptop"),
    )
    assert _results(alice.push(client, [by_bob_key, as_carol], sent_at=now)) == [
        (by_bob_key.core.id, "rejected", "approver_not_key_person"),
        (as_carol.core.id, "rejected", "author_not_key_person"),
    ]
    # Inside a batch Bob's key signed: an item Alice approved and signed (the batch binds
    # every item to its key's person).
    alices = alice.signed("Deploys need a change ticket.")
    assert _results(bob.push(client, [alices], sent_at=now)) == [
        (alices.core.id, "rejected", "approver_not_key_person")
    ]
    assert audit_rows(store, since) == [
        ("reject_approver_not_key_person", "p1", by_bob_key.core.id, None),
        ("reject_author_not_key_person", "p1", as_carol.core.id, None),
        ("reject_approver_not_key_person", "p2", alices.core.id, None),
    ]
    assert _absent(store, by_bob_key, as_carol, alices)

    # Authored under no person, or under another person's name; her own name passes.
    since = len(store.query_audit())

    def by(name: str, person_id: str | None = "p1") -> Author:
        return Author(person_id=person_id, display_name=name, harvester_id="laptop")

    nobody = alice.signed("Rollbacks need a ticket.", author=by("Alice", None))
    as_bob = alice.signed("Canaries run first.", author=by("Bob"))
    own = alice.signed("Hotfixes skip the queue.", author=by("Alice"))
    assert _results(alice.push(client, [nobody, as_bob, own], sent_at=now)) == [
        (nobody.core.id, "rejected", "author_not_key_person"),
        (as_bob.core.id, "rejected", "author_name_not_key_person"),
        (own.core.id, "written", None),
    ]
    # A speaker name she confirmed for herself passes only while no other person holds it as
    # a display or speaker name; her own display name passes though another person shares it.
    for person_id, speaker_names in (("p1", ["Bob", "Alice W"]), ("p2", ["Robert"])):
        stored = store.get_person(person_id)
        assert stored is not None
        names = stored.identities.replace(speaker_names=speaker_names)
        store.put_person(stored.replace(identities=names), actor=person_id)
    store.put_person(Person(person_id="p5", display_name="ALICE"), actor="p5")
    as_bob_again = alice.signed("Canaries run on Mondays.", author=by(" bob "))
    as_robert = alice.signed("Canaries run on Fridays.", author=by("Robert"))
    as_speaker = alice.signed("Releases are tagged.", author=by("Alice W"))
    own_again = alice.signed("Releases are signed.", author=by("Alice"))
    pushed = [as_bob_again, as_robert, as_speaker, own_again]
    assert _results(alice.push(client, pushed, sent_at=now)) == [
        (as_bob_again.core.id, "rejected", "author_name_not_key_person"),
        (as_robert.core.id, "rejected", "author_name_not_key_person"),
        (as_speaker.core.id, "written", None),
        (own_again.core.id, "written", None),
    ]
    assert [row for row in audit_rows(store, since) if row[0].startswith("reject_")] == [
        ("reject_author_not_key_person", "p1", nobody.core.id, None),
        ("reject_author_name_not_key_person", "p1", as_bob.core.id, None),
        ("reject_author_name_not_key_person", "p1", as_bob_again.core.id, None),
        ("reject_author_name_not_key_person", "p1", as_robert.core.id, None),
    ]
    assert _absent(store, nobody, as_bob, as_bob_again, as_robert)
    assert store.counts_by_status() == {"active": 3}


def test_push_refuses_the_kb_add_marker(  # Review Focus 3
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    now = clock.now

    def marked(harvester_id: str, claim: str) -> Item:
        author = Author(person_id="p1", display_name="Alice", harvester_id=harvester_id)
        return alice.signed(claim, author=author)

    session = Source(type="session", link="session://1", excerpt="deploys", captured_at=T0)
    manual = Source(type="manual", link="manual://kb-add", excerpt="deploys", captured_at=T0)
    ruling = Source(type="ruling", link="dispute://1", excerpt="deploys", captured_at=T0)
    question = QuestionCore(asked_by="p1", asked_at=T0, origin_link="session://q")
    entry = MergedSource(
        entry_id=new_item_id(),
        item_id=new_item_id(),
        author=alice.author,
        content_hash="0" * 64,
        signer_key_id=None,
        ingested_at=T0,
        source=session,
    )
    corroboration = Corroboration(
        entry_id=new_item_id(), person_id="p3", signer_key_id=None, ingested_at=T0
    )
    link = Link(type=LinkType.RELATED, to_id=new_item_id())
    refused = {
        "kb_add_marker": marked(KB_ADD_HARVESTER_ID, "Deploys happen on Monday."),
        "kb_ask_marker": marked(KB_ASK_HARVESTER_ID, "Deploys happen at noon."),
        "kb_rule_marker": marked(KB_RULE_HARVESTER_ID, "Deploys happen on Wednesday."),
        "ruling_source": alice.signed("Deploys happen on Thursday.", sources=[manual, ruling]),
        "open_question": alice.signed(
            "Who owns deploys?", kind=Kind.OPEN_QUESTION, question=question
        ),
        "links": alice.signed("Builds run nightly.").model_copy(update={"links": [link]}),
        "merged_sources": alice.signed("Builds run hourly.").model_copy(
            update={"merged_sources": [entry]}
        ),
        "corroborated_by": alice.signed("Builds run daily.").model_copy(
            update={"corroborated_by": [corroboration]}
        ),
        "nul_claim": alice.signed("Deploys happen\x00 on Friday."),
        "nul_excerpt": alice.signed(
            "Deploys happen on Saturday.",
            sources=[session.model_copy(update={"excerpt": "deploys \x00 saturday"})],
        ),
    }
    reasons = {
        "links": "managed_fields",
        "merged_sources": "managed_fields",
        "corroborated_by": "managed_fields",
        "nul_claim": "nul_character",
        "nul_excerpt": "nul_character",
    }
    good = alice.signed("Deploys happen on Tuesday.")
    since = len(store.query_audit())
    results = _results(alice.push(client, [*refused.values(), good], sent_at=now))
    expected = [
        (item.core.id, "rejected", reasons.get(name, name)) for name, item in refused.items()
    ]
    assert results == [*expected, (good.core.id, "written", None)]
    assert audit_rows(store, since)[: len(refused)] == [
        (f"reject_{reasons.get(name, name)}", "p1", item.core.id, None)
        for name, item in refused.items()
    ]
    assert _absent(store, *refused.values())
    assert store.counts_by_status() == {"active": 1}

    # An id that itself holds U+0000 is refused with an audit row naming no item.
    since = len(store.query_audit())
    body = alice.body([alice.signed("Deploys happen on Sunday.")], sent_at=now)
    nul_id = "\x00" + body["items"][0]["core"]["id"][1:]
    body["items"][0]["core"]["id"] = nul_id
    assert _results(_post(client, body, alice.key)) == [(nul_id, "rejected", "nul_character")]
    assert audit_rows(store, since) == [("reject_nul_character", "p1", None, None)]

    # An item dict that is no Item: 400 with no detail, echoing none of its text, auditing and
    # writing nothing, even for the valid item ahead of it.
    distinctive = Source(
        type="session",
        link="https://wiki.example.test/zanzibar-runbook",
        excerpt="quokka excerpt text",
        captured_at=T0,
    )
    for field, value in (("status", "nonsense"), ("claim", None)):
        since = len(store.query_audit())
        ahead = alice.signed("Deploys pause in December.")
        broken = alice.signed("Zanzibar deploys at dawn.", sources=[distinctive])
        body = alice.body([ahead, broken], sent_at=now)
        if value is None:
            del body["items"][1]["core"][field]
        else:
            body["items"][1][field] = value
        response = _post(client, body, alice.key)  # signed over the object as received
        assert (response.status_code, response.json()) == (400, {"error": "ValidationError"})
        for text in ("Zanzibar", "zanzibar", "quokka", "wiki.example", "nonsense", "dawn"):
            assert text not in response.text, (field, text)
        assert audit_rows(store, since) == []
        assert _absent(store, ahead, broken)
    assert store.counts_by_status() == {"active": 1}


def test_a_push_refuses_the_source_marker_and_a_sources_name(
    client: TestClient, ctx: ServerContext, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    now = clock.now

    def by(name: str, harvester_id: str = "laptop") -> Author:
        return Author(person_id="p1", display_name=name, harvester_id=harvester_id)

    since = len(store.query_audit())
    marked = alice.signed("Deploys happen on Monday.", author=by("Alice", "source:standup"))
    assert _results(alice.push(client, [marked], sent_at=now)) == [
        (marked.core.id, "rejected", "source_marker")
    ]

    # Every unattributed team-source item carries its source's name as its author's name.
    ctx.config = ctx.config.model_copy(update={"sources": [source_config()]})
    as_source = alice.signed("Deploys happen at noon.", author=by("Standup"))
    own = alice.signed("Deploys happen at noon.", author=by("Alice"))
    assert _results(alice.push(client, [as_source, own], sent_at=now)) == [
        (as_source.core.id, "rejected", "author_name_not_key_person"),
        (own.core.id, "written", None),
    ]
    assert audit_rows(store, since)[:1] == [("reject_source_marker", "p1", marked.core.id, None)]
    assert ("reject_author_name_not_key_person", "p1", as_source.core.id, None) in audit_rows(
        store, since
    )
    assert _absent(store, marked, as_source)
    assert store.counts_by_status() == {"active": 1}


def test_push_refuses_an_item_id_not_of_the_item_id_shape(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    """An id no route could name (every route answers a non-ITEM_ID_PATTERN path id 404) is
    refused `id_shape`, audited naming no item, and stored nowhere; a well-formed id beside it
    is written."""
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    real = new_item_id()
    malformed = [
        "\x1b[2J\x1b[31mFAKE" + "A" * 13,  # 26 characters, an ANSI escape among them
        real.lower(),  # Crockford base32 is upper case
        "U" + real[1:],  # U is not a Crockford digit
    ]
    assert all(len(bad) == 26 for bad in malformed)
    claims = ("Deploys happen on Monday.", "Deploys happen on Friday.", "Builds run nightly.")
    # Each is signed over its own id, so only the id's shape can refuse it.
    shaped = [alice.signed(claim, id=bad) for claim, bad in zip(claims, malformed, strict=True)]
    good = alice.signed("Deploys happen on Tuesday.")
    since = len(store.query_audit())
    results = _results(alice.push(client, [*shaped, good], sent_at=clock.now))
    assert results == [
        *[(bad, "rejected", "id_shape") for bad in malformed],
        (good.core.id, "written", None),
    ]
    assert audit_rows(store, since)[: len(malformed)] == [
        ("reject_id_shape", "p1", None, None) for _ in malformed
    ]
    assert all(store.get(bad, INGEST_READER) is None for bad in malformed)
    assert store.counts_by_status() == {"active": 1}


def test_a_pushed_item_whose_time_overflows_utc_is_refused(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    """An aware time that passes validation but overflows on conversion to UTC is one no
    adapter can hold: it is refused `time_range`, audited, and stored nowhere; an ordinary
    item beside it is written."""
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    early = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14)))
    overflowing = alice.signed("Deploys happen on Monday.", valid_from=early)
    assert overflowing.core.valid_from == early
    good = alice.signed("Deploys happen on Tuesday.")
    since = len(store.query_audit())
    results = _results(alice.push(client, [overflowing, good], sent_at=clock.now))
    assert results == [
        (overflowing.core.id, "rejected", "time_range"),
        (good.core.id, "written", None),
    ]
    assert audit_rows(store, since)[0] == ("reject_time_range", "p1", overflowing.core.id, None)
    assert _absent(store, overflowing)
    assert store.get(good.core.id, INGEST_READER) is not None
    assert store.counts_by_status() == {"active": 1}


def test_push_refuses_every_managed_field_but_the_member_pipeline_flags(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    now = clock.now

    def carrying(claim: str, **managed: Any) -> Item:
        return alice.signed(claim).model_copy(update=managed)

    # Outside the signed core a member sets only what its own pipeline flags: every other
    # field must be as its accept path leaves an approved candidate, whatever ingest would
    # then set.
    refused = [
        carrying("Deploys happen on Monday.", flags=["wider_conflict"]),
        carrying("Deploys happen on Wednesday.", flags=["key_compromised"]),
        carrying("Deploys happen on Thursday.", flags=["disagreement"]),
        carrying("Deploys happen on Friday.", flags=[INJECTION_SUSPECT, "contested"]),
        carrying("Deploys happen on Saturday.", question_state=QuestionState()),
        carrying("Deploys happen on Sunday.", status=Status.ACTIVE),
        carrying("Builds run nightly.", trust=0.9),
        carrying("Builds run hourly.", valid_to=T0 + timedelta(days=1)),
        carrying("Builds run daily.", ingested_at=T0),
    ]
    flagged = carrying("Deploys happen on Tuesday.", flags=sorted(PIPELINE_FLAGS))
    plain = alice.signed("Releases are tagged.")
    since = len(store.query_audit())
    results = _results(alice.push(client, [*refused, flagged, plain], sent_at=now))
    assert results == [
        *[(item.core.id, "rejected", "managed_fields") for item in refused],
        (flagged.core.id, "written", None),
        (plain.core.id, "written", None),
    ]
    assert audit_rows(store, since)[: len(refused)] == [
        ("reject_managed_fields", "p1", item.core.id, None) for item in refused
    ]
    assert _absent(store, *refused)
    stored = store.get(flagged.core.id, INGEST_READER)
    assert stored is not None and stored.flags == sorted(PIPELINE_FLAGS)
    assert store.counts_by_status() == {"active": 2}


def test_push_refuses_a_source_type_no_member_path_writes(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")

    def sourced(claim: str, *types: str) -> Item:
        sources = [
            Source(type=kind, link=f"{kind}://{n}", excerpt=claim, captured_at=T0)
            for n, kind in enumerate(types)
        ]
        return alice.signed(claim, sources=sources)

    # A meeting source would start the item at 0.7, above a session's 0.5, with no meeting
    # connector on any member's machine.
    refused = [
        sourced("Deploys happen on Monday.", "meeting"),
        sourced("Deploys happen on Wednesday.", "session", "slack"),
    ]
    landed = [
        sourced("Deploys happen on Tuesday.", "session"),
        sourced("Builds run nightly.", "memory"),
        sourced("Releases are tagged.", "manual", "session"),
    ]
    since = len(store.query_audit())
    assert _results(alice.push(client, [*refused, *landed], sent_at=clock.now)) == [
        *[(item.core.id, "rejected", "source_type") for item in refused],
        *[(item.core.id, "written", None) for item in landed],
    ]
    assert audit_rows(store, since)[: len(refused)] == [
        ("reject_source_type", "p1", item.core.id, None) for item in refused
    ]
    assert _absent(store, *refused) and store.counts_by_status() == {"active": 3}


class _Billed:
    """A classify completer that costs tokens, so a budget of none runs out on its first call."""

    model_id = "billed"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        return Completion(
            data={"label": "unrelated"}, usage=Usage(prompt_tokens=10, completion_tokens=1)
        )


@pytest.mark.parametrize("failure", [StoreError, CandidateError])
def test_a_store_failure_mid_batch_answers_409_and_a_resend_finishes_it(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[StoreError],
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    first = alice.signed("Deploys happen on Tuesday.")
    second = alice.signed("Builds run nightly.")
    insert = store.insert

    def failing(items: Sequence[Item], *, actor: str) -> Any:
        if any(item.core.id == second.core.id for item in items):
            raise failure("lost the connection")
        return insert(items, actor=actor)

    # Any store failure inside ingest may be transient: the whole request is 409, never a
    # per-item rejection (a CandidateError included), so the member keeps its only copy.
    monkeypatch.setattr(store, "insert", failing)
    response = alice.push(client, [first, second], sent_at=clock.now)
    assert (response.status_code, response.json()) == (409, {"error": "StoreError"})
    assert "lost the connection" not in response.text
    assert not any(e.action == "reject_unapproved" for e in store.query_audit())
    monkeypatch.undo()
    assert _results(alice.push(client, [first, second], sent_at=clock.now)) == [
        (first.core.id, "noop", None),
        (second.core.id, "written", None),
    ]


def test_a_spent_classify_budget_answers_503_and_a_resend_finishes_it(
    client: TestClient, store: Store, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    first = alice.signed("Deploys happen on Tuesday.")
    second = alice.signed("Deploys happen every Tuesday.")  # first is its neighbour
    monkeypatch.setattr(
        server_context,
        "build_classifier",
        lambda config: ClassifyRole(_Billed(), TokenBudget("classify", 0)),
    )
    response = alice.push(client, [first, second], sent_at=clock.now)
    assert (response.status_code, response.json()) == (503, {"error": "BudgetExhausted"})
    assert store.get(first.core.id, INGEST_READER) is not None  # written before the budget ran out
    assert _absent(store, second)
    monkeypatch.undo()
    assert _results(alice.push(client, [first, second], sent_at=clock.now)) == [
        (first.core.id, "noop", None),
        (second.core.id, "written", None),
    ]


def test_a_member_push_from_kb_review_accept_lands(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The member's own path, end to end: kb review accept on its SQLite store queues and
    pushes, through the CLI's httpx client, to this server's route."""
    persons(store)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # no real ~ path is read
    member = tmp_path / "member"
    member.mkdir()
    text = default_config_toml()
    for old, new in (
        ('person_id = "solo"', 'person_id = "p1"'),
        ('display_name = "Me"', 'display_name = "Alice"'),
        ('scope = "person:solo"', 'scope = "team:platform"'),
        ('# server_url = "https://kb.example.com"', 'server_url = "https://testserver" #'),
    ):
        assert old in text
        text = text.replace(old, new)
    (member / CONFIG_FILENAME).write_text(text)
    link = "session://member/deploys"
    solo = open_solo(member)
    try:
        _, record = ensure_device_key(solo)
        record_enrolment(solo, server_url=TEST_ORIGIN, key_id=record.key_id)
        ids = []
        for claim, flags in (
            ("Deploys happen on Tuesday.", []),
            ("Builds run nightly.", [INJECTION_SUSPECT]),
        ):
            source = Source(type="session", link=link, excerpt=claim, captured_at=T0)
            candidate = make_item(
                Status.CANDIDATE,
                claim=claim,
                author=solo.author,
                scope=solo.scope,
                sources=[source],
            )
            solo.store.put_candidate(candidate.model_copy(update={"flags": flags}))
            ids.append(candidate.core.id)
    finally:
        solo.store.close()
    store.put_key(record, actor="p1")  # the server enrolled the same public key for p1
    clock.now = datetime.now(UTC)  # the member signs its sent_at by the wall clock

    def forward(request: httpx.Request) -> httpx.Response:
        answer = client.post(
            request.url.path,
            content=request.content,
            headers={"Content-Type": request.headers["content-type"]},
        )
        return httpx.Response(answer.status_code, content=answer.content)

    real_client = httpx.Client
    transport = httpx.MockTransport(forward)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=transport, **kw))
    result = CliRunner().invoke(
        cli_app, ["review", "accept", link, "--include-flagged", "--dir", str(member)]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        *(f"queued {item_id}" for item_id in sorted(ids)),
        "pushed 1 batches: written 2, merged 0, noop 0, rejected 0, blocked 0; 0 left",
    ]
    for item_id, flags in zip(ids, ([], [INJECTION_SUSPECT]), strict=True):
        stored = store.get(item_id, INGEST_READER)
        assert stored is not None and stored.status is Status.ACTIVE and stored.flags == flags
        assert stored.signer_key_id == record.key_id


def test_push_needs_no_bearer_and_an_unapproved_item_is_rejected_not_fatal(
    client: TestClient, store: Store, clock: FakeClock
) -> None:
    persons(store)
    alice = _Member(store, clock, "p1", "Alice")
    unapproved = alice.sign(alice.approved("Builds run nightly.", approve=False))
    good = alice.signed("Deploys happen on Tuesday.")
    since = len(store.query_audit())
    response = alice.push(client, [unapproved, good], sent_at=clock.now)
    # No bearer and no session: the device key's signature is the only credential.
    assert "authorization" not in response.request.headers and not client.cookies
    assert _results(response) == [
        (unapproved.core.id, "rejected", "unapproved"),
        (good.core.id, "written", None),
    ]
    rows = audit_rows(store, since)
    assert rows[0] == ("reject_unapproved", "p1", unapproved.core.id, None)
    assert [row[0] for row in rows if row[2] == unapproved.core.id] == ["reject_unapproved"]
    assert _absent(store, unapproved)
    written = store.get(good.core.id, INGEST_READER)
    assert written is not None and written.status is Status.ACTIVE
    # The body is JSON, as on every /v1 POST.
    text = client.post("/v1/push", content="{}", headers={"Content-Type": "text/plain"})
    assert (text.status_code, text.json()) == (415, {"error": "content_type"})


def test_a_push_never_discards_a_queued_kb_add_candidate(
    client: TestClient, store: Store, clock: FakeClock, issuer: FakeIssuer
) -> None:
    persons(store)
    p1 = bearer(issuer.token("sub-p1"))
    added = client.post(
        "/v1/add",
        json={"claim": "Deploys happen on Tuesday.", "source_link": "manual://notes"},
        headers=p1,
    )
    assert added.status_code == 201, added.text
    candidate_id = added.json()["data"]["id"]
    carol = _Member(store, clock, "p3", "Carol")
    unsigned = carol.approved("Deploys happen on Wednesday.", id=candidate_id)
    since = len(store.query_audit())
    for pushed in (unsigned, carol.sign(unsigned)):
        # Refused id_conflict, and answered as any id held in a scope carol cannot read is
        # (person:p1 here): noop, naming nothing.
        assert _results(carol.push(client, [pushed], sent_at=clock.now)) == [
            (candidate_id, "noop", None)
        ]
    assert audit_rows(store, since) == [("reject_id_conflict", "p3", candidate_id, None)] * 2
    assert "discard_candidate" not in [e.action for e in store.query_audit()]
    queue = client.get("/v1/review", headers=p1)
    assert queue.status_code == 200, queue.text
    assert [i["core"]["id"] for doc in queue.json()["data"] for i in doc["items"]] == [candidate_id]
