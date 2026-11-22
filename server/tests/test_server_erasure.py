"""Erasure over HTTP (spec Erasure): POST /v1/items/{id}/forget answers the erasure report,
POST /v1/persons/{id}/forget erases a person, and GET /v1/items/{id}/erasure and
/v1/persons/{id}/erasure read an erasure's messages again later (decision 11), on both stores.

Authority is core's: a runner core refuses and an id no one holds answer the same 404. Once
a person is erased, each of their credentials stops, and a key or token written across the
erasure is refused by the store (ruling R10-1), answered 409 `StoreError`.
"""

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

import httpx
import pytest
from starlette.testclient import TestClient

from hivewise_core import erasure
from hivewise_core.erasure import forget_person
from hivewise_core.errors import StoreError
from hivewise_core.ingest_context import INGEST_READER, notice_for_item
from hivewise_core.keys import (
    generate_private_key,
    key_id_for,
    public_key_text,
    sign_items,
    sign_payload,
)
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.notifier import Action
from hivewise_core.records import (
    MessageKind,
    MessageState,
    NoticeKind,
    OutboxMessage,
    Person,
)
from hivewise_core.schema import Author, Item, Scope, Status, new_item_id
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, T0, FakeClock, make_item
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.questions import make_question, propose
from hivewise_core.testing.scope_leaks import CAROL, Seeded
from hivewise_core.testing.slack import FakeSlack, action_body
from hivewise_core.wire import WithdrawalSummary
from hivewise_harvester import cli
from hivewise_harvester.harvest import (
    NEEDS_REVIEW_DIR,
    HarvestStatus,
    load_status,
    save_status,
)
from hivewise_harvester.keys import DEVICE_KEY_FILENAME, enrolment_url, ensure_device_key
from hivewise_harvester.push import (
    REFUSED_DIR,
    REJECTED_DIR,
    PushBatch,
    enqueue,
    payload,
    queued,
    refused_ids,
    rejected_ids,
)
from hivewise_harvester.remote import PendingLogin, load_pending, load_session, save_pending
from hivewise_harvester.solo import PUSH_QUEUE_DIR, open_solo
from hivewise_server.context import ServerContext
from hivewise_server.routes import enrol, tokens
from hivewise_server.testing import (
    HIDDEN,
    TEST_ORIGIN,
    MemberKb,
    Recorded,
    UnclosedClient,
    agent_token,
    audit_rows,
    bearer,
    bot_token,
    cli_login,
    link_team,
    member_directory,
    person_bearer,
    slack_facts,
    slack_post,
    with_slack,
)
from hivewise_server.transports.slack import action_value

NOT_FOUND = (404, {"error": "not found"})
HUMANS_ONLY = (403, {"error": "humans_only"})
STORE_ERROR = (409, {"error": "StoreError"})
PLATFORM = Scope(kind="team", id="platform")
NOT_LINKED_SENT = (
    "Your Slack account is not linked to Hivewise. Open "
    "https://testserver/slack/link signed in, then type /kb link &lt;code&gt; here."
)


def _answer(response: Any) -> tuple[int, Any]:
    return response.status_code, response.json()


def _forget_person(
    client: TestClient, person_id: str, headers: dict[str, str] | None = None
) -> Any:
    return client.post(f"/v1/persons/{person_id}/forget", json={}, headers=headers)


def test_forget_answers_the_report(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    mine = seeded.items["person:p1"]
    answer = client.post(
        f"/v1/items/{mine.core.id}/forget", json={}, headers=person_bearer(issuer, "p1")
    )
    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert data["command"] == "forget" and data["subject"] == mine.core.id
    assert data["summary"]["tombstones"] == 2 and data["items"][0]["claim"] == mine.core.claim
    assert data["person"] is None
    assert store.get(mine.core.id, INGEST_READER) is None


def test_a_person_erases_themself(
    client: TestClient, store: Store, seeded: Seeded, signed_in: Callable[..., Person]
) -> None:
    org = seeded.items["org:acme"]
    assert org.core.author.person_id == "p3"
    signed_in("sub-p3")  # carol, by her session cookie
    answer = _forget_person(client, "p3")
    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert (data["command"], data["subject"], data["summary"]) == ("forget_person", "p3", None)
    assert data["person"] is not None
    assert store.get_person("p3") is None
    assert store.get(org.core.id, INGEST_READER) is None


def test_only_the_person_or_an_admin_and_a_stranger_learns_nothing(
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
) -> None:
    bob = person_bearer(issuer, "p2")
    root = person_bearer(issuer, "p0")

    # Bob is neither carol nor an admin: answered as a person no one holds, audited.
    since = len(store.query_audit())
    assert _answer(_forget_person(client, "p3", bob)) == NOT_FOUND
    assert _answer(_forget_person(client, "ghost", bob)) == NOT_FOUND
    assert audit_rows(store, since) == [
        ("refused_forget_person", "p2", None, "p3"),
        ("refused_forget_person", "p2", None, None),
    ]
    assert store.get_person("p3") is not None

    # Carol's own agent is not carol in person, and a bot is no one: humans_only.
    agent, agent_record = agent_token(client, signed_in, "sub-p3")
    bot, bot_record = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    since = len(store.query_audit())
    assert _answer(_forget_person(client, "p3", bearer(agent))) == HUMANS_ONLY
    assert _answer(_forget_person(client, "p3", bearer(bot))) == HUMANS_ONLY
    assert audit_rows(store, since) == [
        ("refused_forget_person", f"token:{agent_record.token_id}", None, "p3"),
        ("refused_forget_person", f"token:{bot_record.token_id}", None, "p3"),
    ]
    assert store.get_person("p3") is not None

    # A person id holding U+0000 is refused before any store call.
    since = len(store.query_audit())
    refused = client.post("/v1/persons/p%003/forget", json={}, headers=root)
    assert refused.status_code == 400
    assert audit_rows(store, since) == []

    # Root, the admin: an unknown person is unknown to them too; carol is erased.
    assert _answer(_forget_person(client, "ghost", root)) == NOT_FOUND
    erased = _forget_person(client, "p3", root)
    assert erased.status_code == 200, erased.text
    assert store.get_person("p3") is None


def test_an_admin_outside_every_scope_gets_ids_only(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer, recorded: Recorded
) -> None:
    # Root, an admin in no team, erases alice, whose items are in person:p1 and team:platform.
    answer = _forget_person(client, "p1", person_bearer(issuer, "p0"))
    assert answer.status_code == 200, answer.text
    items = answer.json()["data"]["items"]
    assert items and all(view["shown"] is False for view in items)
    leaked = any(
        text.encode() in body
        for body in recorded.bodies
        for text in ("Tuesday", "release branch", "team:platform")
    )
    assert not leaked


def _push_body(item: Item, key: Any, key_id: str, *, sent_at: datetime) -> dict[str, Any]:
    """The push of `item` sent at `sent_at`, signed by `key` over the body as sent."""
    batch = PushBatch(id=new_item_id(), key_id=key_id, created_at=T0, items=[item])
    body = payload(batch, key_id=key_id, sent_at=sent_at)
    return {**body, "signature": sign_payload(body, key)}


def test_an_erased_persons_credentials_all_stop(  # Review Focus 1
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    ctx: ServerContext,
    slack: FakeSlack,
    clock: FakeClock,
) -> None:
    # Carol holds a session cookie (agent_token signs her in), an agent token, the key the
    # seed enrolled and the Slack id U3.
    agent, agent_record = agent_token(client, signed_in, "sub-p3")
    with_slack(ctx, slack)
    link_team(store)
    question = make_question(asker=ALICE, status=Status.ACTIVE)
    store.insert([question], actor="seed")
    fact = slack_facts(store)["platform"]
    propose(store, question.core.id, fact.core.id, now=clock.now)
    press = action_body(
        action_value(
            Action(
                kind="confirm_answer",
                question_id=question.core.id,
                answer_id=fact.core.id,
                label="x",
            )
        ),
        user="U3",
        channel="D0A1",
    )
    before = store.get(question.core.id, INGEST_READER)
    # The positive controls: her cookie and her token work, and U3 is hers.
    assert client.get("/v1/status").status_code == 200
    searched = client.post("/v1/search", json={"query": "deploys"}, headers=bearer(agent))
    assert searched.status_code == 200, searched.text
    assert slack_post(client, "/slack/interactions", press, at=clock.now).status_code == 200
    assert slack.posted[-1].params["text"] != NOT_LINKED_SENT

    assert store.list_keys("p3") != []

    erased = _forget_person(client, "p3", person_bearer(issuer, "p0"))
    assert erased.status_code == 200, erased.text

    # Her cookie is no session.
    assert client.get("/v1/status").status_code == 401
    # Her token is revoked.
    since = len(store.query_audit())
    refused = client.post("/v1/search", json={"query": "deploys"}, headers=bearer(agent))
    assert refused.status_code == 401
    token_id = agent_record.token_id
    assert audit_rows(store, since) == [("refused_token", f"token:{token_id}", None, token_id)]
    # A push signed by her key is an unknown key's, and writes nothing of hers.
    key, record = seeded.keys["p3"]
    member = MemoryStore(FakeEmbedder(16), clock=clock)
    candidate = make_item(
        Status.CANDIDATE, claim="Carol's builds pin go.", scope=PLATFORM, author=CAROL
    )
    member.put_candidate(candidate)
    [signed] = sign_items([member.approve(candidate.core.id, "p3")], key, record)
    pushed = client.post("/v1/push", json=_push_body(signed, key, record.key_id, sent_at=clock.now))
    assert _answer(pushed) == (401, {"error": "unknown_key"})
    assert store.get(signed.core.id, INGEST_READER) is None
    assert store.list_keys("p3") == []
    # A button pressed as U3 acts for no one.
    assert slack_post(client, "/slack/interactions", press, at=clock.now).status_code == 200
    assert slack.posted[-1].params["text"] == NOT_LINKED_SENT
    assert store.get(question.core.id, INGEST_READER) == before


@pytest.mark.parametrize("path", ["enrol", "issue", "patch"])
def test_a_key_or_token_made_across_the_erasure_is_not_stored(  # Review Focus 1
    client: TestClient,
    store: Store,
    seeded: Seeded,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    ctx: ServerContext,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    ran: list[bool] = []

    def erase() -> None:
        if not ran:
            ran.append(True)
            forget_person(store, "p3", runner="p0", context=ctx.ingest_context(), actor="p0")

    if path == "enrol":
        signed_in("sub-p3")
        key = generate_private_key()
        page = client.get(enrolment_url(TEST_ORIGIN, key, label="laptop", person_id="p3"))
        assert page.status_code == 200
        form = {name: html.unescape(value) for name, value in HIDDEN.findall(page.text)}
        read_form = enrol._form

        async def form_then_erase(request: Any) -> dict[str, str]:
            erase()
            return await read_form(request)

        monkeypatch.setattr(enrol, "_form", form_then_erase)
        confirm = key_id_for(public_key_text(key))[-4:]
        answer = client.post("/enrol", data={**form, "confirm": confirm})
        assert ran and answer.status_code == 409
        assert store.list_keys("p3") == []
    elif path == "issue":
        signed_in("sub-p3")
        read_body = tokens.json_body

        async def body_then_erase(request: Any, model: Any) -> Any:
            erase()
            return await read_body(request, model)

        monkeypatch.setattr(tokens, "json_body", body_then_erase)
        answer = client.post("/v1/tokens", json={"kind": "person", "label": "x"})
        # A bare boolean: a 201 would hold the token's text.
        refused = _answer(answer) == STORE_ERROR
        assert ran and refused
        assert all(token.revoked_at is not None for token in store.list_tokens("p3"))
    else:
        _, bot = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
        check = tokens._owner_reads_every_scope

        def check_then_erase(ctx: ServerContext, owner: str, scopes: list[str]) -> None:
            check(ctx, owner, scopes)
            erase()  # a second process erasing between the check and the batch

        monkeypatch.setattr(tokens, "_owner_reads_every_scope", check_then_erase)
        answer = client.patch(
            f"/v1/tokens/{bot.token_id}", json={"owner": "p3"}, headers=person_bearer(issuer, "p0")
        )
        refused = _answer(answer) == STORE_ERROR
        assert ran and refused
        stored = store.get_token(bot.token_id)
        assert stored is not None and stored.owner == "p1"
    assert store.get_person("p3") is None


def test_one_sweep_reroutes_a_dispute_the_erasure_left(  # final review M-2
    ctx: ServerContext,
    store: Store,
    seeded: Seeded,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasure's own dispute reroute fails, so the dispute still names Carol's erased
    id; the next question sweep routes it again, with no model call."""
    dispute = seeded.disputes["platform"]
    store.update_dispute(dispute.id, owner="p3", actor="test")

    def down(*args: object, **kwargs: object) -> list[object]:
        raise StoreError("x")

    monkeypatch.setattr(erasure, "reroute_open_disputes", down)
    done = forget_person(store, "p3", runner="p0", context=ctx.ingest_context(), actor="p0")
    assert done.reroute_deferred
    left = store.get_dispute(dispute.id)
    assert left is not None and left.closed_at is None and left.owner == "p3"

    clock.tick(minutes=11)
    ctx.sweep_questions()

    rerouted = store.get_dispute(dispute.id)
    assert rerouted is not None and rerouted.owner not in (None, "p3")
    assert ctx._questions_swept_at == clock.now


def test_the_later_read_is_for_the_eraser_or_an_admin(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    alice = person_bearer(issuer, "p1")
    root = person_bearer(issuer, "p0")
    carol = person_bearer(issuer, "p3")
    mine = seeded.items["person:p1"].core.id
    forgot = client.post(f"/v1/items/{mine}/forget", json={}, headers=alice)
    assert forgot.status_code == 200, forgot.text
    path = f"/v1/items/{mine}/erasure"

    for headers in (alice, root):
        read = client.get(path, headers=headers)
        assert read.status_code == 200, read.text
        assert isinstance(read.json()["data"], list)

    since = len(store.query_audit())
    assert _answer(client.get(path, headers=carol)) == NOT_FOUND
    assert audit_rows(store, since) == [("refused_erasure_status", "p3", None, None)]
    since = len(store.query_audit())
    assert _answer(client.get("/v1/items/not-an-item/erasure", headers=alice)) == NOT_FOUND
    assert audit_rows(store, since) == []

    # The messages addressed to a person are an admin's alone to read again.
    read = client.get("/v1/persons/p3/erasure", headers=root)
    assert read.status_code == 200, read.text
    assert isinstance(read.json()["data"], list)
    for headers in (alice, carol):
        assert _answer(client.get("/v1/persons/p3/erasure", headers=headers)) == NOT_FOUND


def test_retract_still_answers_a_summary(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer
) -> None:
    item = make_item(
        claim="Alice reviews on Fridays.", scope=Scope(kind="person", id="p1"), author=ALICE
    )
    store.insert([item], actor="test")
    answer = client.post(
        f"/v1/items/{item.core.id}/retract", json={}, headers=person_bearer(issuer, "p1")
    )
    assert answer.status_code == 200, answer.text
    data = answer.json()["data"]
    assert set(data) == set(WithdrawalSummary.model_fields)
    assert WithdrawalSummary.model_validate(data).item_id == item.core.id


def test_the_later_read_lists_the_messages_of_the_erasure(
    client: TestClient, store: Store, seeded: Seeded, issuer: FakeIssuer, clock: FakeClock
) -> None:
    # A SENT notice and an UNDELETABLE one name alice's platform item; she forgets it.
    item = seeded.items["team:platform"]
    notice = notice_for_item(item, kind=NoticeKind.WIDER_CONFLICT, recipient="p1", now=clock.now)
    store.put_notice(notice, actor="seed")

    def message(state: MessageState, ref: str, **fields: Any) -> OutboxMessage:
        built = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.NOTICE,
            recipients=["p1"],
            notice_id=notice.id,
            item_id=item.core.id,
            state=state,
            attempts=1,
            sent_at=clock.now,
            transport_ref=ref,
            created_at=clock.now,
            not_before=clock.now,
            **fields,
        )
        store.put_message(built, actor="seed")
        return built

    sent = message(MessageState.SENT, "fake-1")
    kept = message(
        MessageState.UNDELETABLE, "C0123:1700000000.000100", named_scopes=["team:platform"]
    )
    alice = person_bearer(issuer, "p1")
    forgot = client.post(f"/v1/items/{item.core.id}/forget", json={}, headers=alice)
    assert forgot.status_code == 200, forgot.text

    path = f"/v1/items/{item.core.id}/erasure"
    read: dict[str, dict[str, Any]] = {}
    for runner, headers in (("alice", alice), ("root", person_bearer(issuer, "p0"))):
        answer = client.get(path, headers=headers)
        assert answer.status_code == 200, answer.text
        read[runner] = {line["id"]: line for line in answer.json()["data"]}
    for lines in read.values():
        assert set(lines) == {sent.id, kept.id}
        assert (lines[sent.id]["state"], lines[sent.id]["pending"]) == ("recall", True)
        assert (lines[kept.id]["state"], lines[kept.id]["pending"]) == ("undeletable", False)
    # The ref only to a reader of every scope the message named (rulings R3-1 and R4-1).
    assert read["alice"][kept.id]["ref"] == "C0123:1700000000.000100"
    assert read["root"][kept.id]["ref"] is None


def test_the_printed_report_holds_no_unreadable_text(  # Review Focus 4
    client: TestClient,
    store: Store,
    seeded: Seeded,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Dave erases himself from his member install; his one item is in team:platform, which
    # he does not read.
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    daves = seeded.members["platform"][1]
    assert daves.core.author.person_id == "p4"
    dave = store.get_person("p4")
    assert dave is not None
    kb = MemberKb(member_directory(tmp_path, dave), client, recorded)
    cli_login(kb, client, signed_in, "sub-p4")
    kb("forget", "--person", "p4", "--yes")
    assert store.get(daves.core.id, INGEST_READER) is None
    leaked = any(
        text in line for line in kb.printed for text in ("Thursday", "team:platform", "session://")
    )
    assert not leaked
    printed = [line for output in kb.printed for line in output.splitlines()]
    assert f"  {daves.core.id} erased: not readable here" in printed


def _member_with_copies(
    client: TestClient,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
) -> tuple[MemberKb, Person, list[Item]]:
    """Alice's member install, signed in, holding a copy of her items in every place decision
    10 names: two local rows, one queued batch (whose item is no local row), one refused and
    one rejected batch; and what stays: the device key, a needs-review record and the harvest
    status with its tombstone cursor. Her kb, her person and the two rows."""
    alice = signed_in("sub-alice", name="Alice")
    directory = member_directory(tmp_path, alice)
    kb = MemberKb(directory, client, recorded)
    cli_login(kb, client, signed_in, "sub-alice")
    author = Author(person_id=alice.person_id, display_name="Alice", harvester_id="h-alice")
    scope = Scope(kind="person", id=alice.person_id)
    rows = [
        make_item(Status.ACTIVE, claim=claim, scope=scope, author=author)
        for claim in ("Alice's laptop runs the nightly build.", "Alice pairs on Tuesdays.")
    ]
    queued_item, refused_item, rejected_item = (
        make_item(Status.ACTIVE, claim=claim, scope=scope, author=author)
        for claim in ("Alice reviews on Fridays.", "Alice ships on Mondays.", "Alice pins go.")
    )
    local = open_solo(directory)
    try:
        local.store.insert(rows, actor="test")
        ensure_device_key(local)
        enqueue(local, [queued_item], key_id="k-alice")  # its only copy: no local row
        for folder, item in ((REFUSED_DIR, refused_item), (REJECTED_DIR, rejected_item)):
            kept = directory / PUSH_QUEUE_DIR / folder
            kept.mkdir()
            batch = PushBatch(id=new_item_id(), key_id="k-alice", created_at=T0, items=[item])
            (kept / f"{batch.id}.json").write_text(batch.model_dump_json())
        assert len(queued(local)) == 1 and refused_ids(local) == [refused_item.core.id]
        assert rejected_ids(local) == [rejected_item.core.id]
    finally:
        local.store.close()
    (directory / NEEDS_REVIEW_DIR).mkdir()
    (directory / NEEDS_REVIEW_DIR / "chunk-0.json").write_text("{}")
    save_status(directory, HarvestStatus(tombstones_until=T0))
    return kb, alice, rows


def test_a_member_who_erases_themself_cleans_this_machine(  # decision 10
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    kb, alice, rows = _member_with_copies(client, signed_in, recorded, tmp_path)
    directory = kb.directory

    out = kb("forget", "--person", alice.person_id, "--yes")
    assert out.stderr.splitlines()[-1] == (
        "this machine: 5 local copies removed and signed out; kb.toml, the device key, the "
        "needs-review records and the harvest cursors remain; delete this directory to "
        "remove them"
    )
    assert store.get_person(alice.person_id) is None
    local = open_solo(directory)
    try:
        assert [local.store.get(row.core.id, INGEST_READER) for row in rows] == [None, None]
        assert (queued(local), refused_ids(local), rejected_ids(local)) == ([], [], [])
    finally:
        local.store.close()
    assert load_session(directory) is None
    # What decision 10 leaves, named in the line.
    assert (directory / "kb.toml").exists()
    assert (directory / DEVICE_KEY_FILENAME).exists()
    assert (directory / NEEDS_REVIEW_DIR / "chunk-0.json").exists()
    assert load_status(directory).tombstones_until == T0


def test_an_unreadable_kept_batch_is_named_in_the_line(  # final review M-4
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    kb, alice, _ = _member_with_copies(client, signed_in, recorded, tmp_path)
    rejected = kb.directory / PUSH_QUEUE_DIR / REJECTED_DIR
    [whole] = rejected.glob("*.json")
    truncated = rejected / f"{new_item_id()}.json"
    truncated.write_bytes(whole.read_bytes()[:40])

    out = kb("forget", "--person", alice.person_id, "--yes")
    assert out.stderr.splitlines()[-1] == (
        "this machine: 5 local copies removed and signed out, and 1 batch files could not be "
        "read; kb.toml, the device key, the needs-review records and the harvest cursors "
        "remain; delete this directory to remove them"
    )
    assert store.get_person(alice.person_id) is None
    assert truncated.exists() and not whole.exists()
    assert load_session(kb.directory) is None


def test_a_failed_local_erasure_still_signs_out(  # ruling T9-1
    client: TestClient,
    store: Store,
    signed_in: Callable[..., Person],
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    kb, alice, _ = _member_with_copies(client, signed_in, recorded, tmp_path)
    directory = kb.directory
    save_pending(directory, PendingLogin(server_url=TEST_ORIGIN, created_at=T0, verifier="v" * 43))

    def fails(solo: Any, item_ids: Any) -> NoReturn:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "drop_copies", fails)
    out = kb("forget", "--person", alice.person_id, "--yes", code=1)
    assert out.stderr.splitlines()[-1] == (
        "this machine's copies not all removed (OSError); delete this directory to remove them"
    )
    # The server's erasure stands, and no rerun could reach this step: signed out anyway.
    assert store.get_person(alice.person_id) is None
    assert (load_session(directory), load_pending(directory)) == (None, None)
