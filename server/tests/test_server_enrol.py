"""Device key enrolment through the signed-in browser, the key status a device polls, and the
keys API: a person's keys listed, and one revoked through compromise_key."""

import html
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.testclient import TestClient

from hivewise_core.keys import generate_private_key, key_id_for, public_key_text
from hivewise_core.records import KeyRecord, Person
from hivewise_core.sanitize import one_line_safe
from hivewise_core.schema import Scope
from hivewise_core.store import Store
from hivewise_core.testing.factories import T0, FakeClock, make_item, make_key
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_harvester.keys import enrolment_url
from hivewise_server.context import ServerContext
from hivewise_server.principals import OBO_HEADER
from hivewise_server.session import seal
from hivewise_server.testing import (
    HIDDEN,
    TEST_ORIGIN,
    audit_rows,
    bearer,
    bot_token,
    obo_grant,
    person_bearer,
    persons,
)

# A person id of the shape sign_in mints, which no one here signed in as.
OTHER = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def _hidden(page: str) -> dict[str, str]:
    """The enrol form's hidden fields, unescaped."""
    return {name: html.unescape(value) for name, value in HIDDEN.findall(page)}


def _page(client: TestClient, key: Any, person_id: str, *, label: str = "laptop") -> str:
    """The enrol page `kb enrol`'s link opens, which must answer 200."""
    page = client.get(enrolment_url(TEST_ORIGIN, key, label=label, person_id=person_id))
    assert page.status_code == 200
    return page.text


def _sealed(ctx: ServerContext, person_id: str, key: str, *, purpose: Any = "enrol") -> str:
    """A form value sealed as the enrol page seals its csrf field."""
    return seal(
        {"person_id": person_id, "key": key},
        secret=ctx.session_secret,
        now=ctx.clock(),
        ttl=timedelta(minutes=10),
        purpose=purpose,
    )


def _other_four(key_id: str) -> str:
    """Four hex characters that differ from the key id's last four at every place."""
    return "".join("1" if char == "0" else "0" for char in key_id[-4:])


# --- the browser call -----------------------------------------------------------------------


def test_enrol_needs_a_session_then_confirms_the_key_for_the_signed_in_person(
    client: TestClient,
    store: Store,
    clock: FakeClock,
    signed_in: Callable[..., Person],
) -> None:
    key = generate_private_key()
    other = enrolment_url(TEST_ORIGIN, key, label="laptop", person_id=OTHER)
    r = client.get(other, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/login?next=%2Fenrol%3F")
    assert parse_qs(urlsplit(r.headers["location"]).query)["next"] == [
        f"/enrol?{urlsplit(other).query}"
    ]
    person = signed_in("sub-1", name="Alice")
    key_id = key_id_for(public_key_text(key))
    seen = len(store.query_audit())
    refused = client.get(other)  # a session of another person than the link names
    assert (refused.status_code, refused.json()) == (400, {"error": "person_mismatch"})
    assert "<form" not in refused.text
    assert audit_rows(store, seen) == [("refused_enrol", person.person_id, None, key_id)]

    url = enrolment_url(TEST_ORIGIN, key, label="laptop", person_id=person.person_id)
    page = client.get(url)
    visible = re.sub(r"<input[^>]*>", "", page.text)
    assert page.status_code == 200 and "laptop" in page.text and "<script" not in page.text
    # The page never shows what it asks for.
    assert key_id[:12] in visible and key_id not in page.text
    assert key_id[-4:] not in visible.replace(key_id[:12], "")
    assert f"confirm only if your terminal printed a key starting {key_id[:12]}" in page.text
    command = f"kb enrol https://testserver --person-id {person.person_id} --display-name Alice"
    assert command in page.text and "Alice" in visible and person.person_id in visible
    assert page.text.count("<form") == 1 and page.text.count("<button") == 1
    form = _hidden(page.text)
    assert form["key"] == public_key_text(key) and form["label"] == "laptop"
    assert form["person_id"] == person.person_id and set(form) == {
        "key",
        "label",
        "person_id",
        "csrf",
    }

    status = f"/v1/keys/{key_id}/status"
    mine, theirs = {"person_id": person.person_id}, {"person_id": OTHER}
    assert client.get(status, params=mine).json() == {"enrolled": False, "revoked": False}
    seen = len(store.query_audit())
    # Stripped and upper-cased before it is compared.
    done = client.post("/enrol", data={**form, "confirm": f" {key_id[-4:].upper()} "})
    assert done.status_code == 200, done.text
    assert done.headers["content-type"].startswith("text/html")
    assert f"enrolled {key_id} for Alice; you can close this page" in done.text
    enrolled = KeyRecord(
        key_id=key_id,
        person_id=person.person_id,
        device_label="laptop",
        public_key=public_key_text(key),
        enrolled_at=clock.now,
    )
    assert store.get_key(key_id) == enrolled
    assert audit_rows(store, seen) == [("put_key", person.person_id, None, key_id)]
    # The same person posting again is a no-op upsert.
    again = client.post("/enrol", data={**form, "confirm": key_id[-4:]})
    assert again.status_code == 200 and store.list_keys(person.person_id) == [enrolled]

    # The status needs no session: a key id is a hash of a key the device published.
    client.cookies.clear()
    assert client.get(status, params=mine).json() == {"enrolled": True, "revoked": False}
    assert client.get(status, params=theirs).json() == {"enrolled": False, "revoked": False}
    store.revoke_key(key_id, revoked_at=clock.now, actor="test")
    assert client.get(status, params=mine).json() == {"enrolled": True, "revoked": True}
    assert client.get(status, params=theirs).json() == {"enrolled": False, "revoked": False}
    unknown = f"/v1/keys/{'0' * 16}/status"
    assert client.get(unknown, params=mine).json() == {"enrolled": False, "revoked": False}
    missing = client.get(status)
    assert (missing.status_code, missing.json()) == (400, {"error": "ValidationError"})


def test_enrol_refuses_a_forged_csrf_another_persons_key_and_a_malformed_key(
    client: TestClient,
    store: Store,
    ctx: ServerContext,
    signed_in: Callable[..., Person],
) -> None:
    person = signed_in("sub-1", name="Alice")
    pid = person.person_id
    key = generate_private_key()
    text, key_id = public_key_text(key), key_id_for(public_key_text(key))
    form = _hidden(_page(client, key, pid))
    right = key_id[-4:]
    another_key = public_key_text(generate_private_key())
    refusals: list[tuple[dict[str, str], str]] = [
        ({**form, "csrf": _sealed(ctx, OTHER, text), "confirm": right}, "csrf"),
        ({**form, "csrf": _sealed(ctx, pid, another_key), "confirm": right}, "csrf"),
        ({**form, "csrf": _sealed(ctx, pid, text, purpose="session"), "confirm": right}, "csrf"),
        ({**form, "csrf": "", "confirm": right}, "csrf"),
        ({**form, "person_id": OTHER, "confirm": right}, "person_mismatch"),
        ({**form, "confirm": _other_four(key_id)}, "key_id_mismatch"),
        ({**form, "confirm": ""}, "key_id_mismatch"),
        (form, "key_id_mismatch"),  # no confirm field at all
    ]
    for fields, error in refusals:
        seen = len(store.query_audit())
        refused = client.post("/enrol", data=fields)
        assert (refused.status_code, refused.json()) == (400, {"error": error}), error
        assert audit_rows(store, seen) == [("refused_enrol", pid, None, key_id)], error
    assert store.get_key(key_id) is None

    # A GET naming another person is refused alike, before any form is offered.
    seen = len(store.query_audit())
    url = enrolment_url(TEST_ORIGIN, key, label="laptop", person_id=OTHER)
    assert client.get(url).json() == {"error": "person_mismatch"}
    assert audit_rows(store, seen) == [("refused_enrol", pid, None, key_id)]

    # A key id already enrolled for another person: 409, and the record stays theirs.
    taken = generate_private_key()
    taken_text, taken_id = public_key_text(taken), key_id_for(public_key_text(taken))
    theirs = KeyRecord(
        key_id=taken_id, person_id="p2", device_label="x", public_key=taken_text, enrolled_at=T0
    )
    store.put_key(theirs, actor="test")
    taken_form = _hidden(_page(client, taken, pid))
    seen = len(store.query_audit())
    conflict = client.post("/enrol", data={**taken_form, "confirm": taken_id[-4:]})
    assert (conflict.status_code, conflict.json()) == (409, {"error": "StoreError"})
    assert audit_rows(store, seen) == [("refused_enrol", pid, None, taken_id)]
    assert store.get_key(taken_id) == theirs

    # A key that is not an Ed25519 public key, base64url text or 3 bytes, is refused on both
    # routes before its id is used, and audited with no id.
    for bad in ("not-a-key", "AAAA"):
        seen = len(store.query_audit())
        query = {"key": bad, "label": "laptop", "person_id": pid}
        page = client.get("/enrol", params=query)
        assert (page.status_code, page.json()) == (400, {"error": "ValueError"}), bad
        sealed = _sealed(ctx, pid, bad)
        posted = client.post("/enrol", data={**query, "csrf": sealed, "confirm": "AAAA"})
        assert (posted.status_code, posted.json()) == (400, {"error": "ValueError"}), bad
        assert audit_rows(store, seen) == [("refused_enrol", pid, None, None)] * 2, bad
    assert store.list_keys(pid) == []

    # The positive control: the same form with the right characters enrols the key.
    assert client.post("/enrol", data={**form, "confirm": right}).status_code == 200
    assert store.list_keys(pid) == [store.get_key(key_id)]


def test_enrol_label_is_one_safe_escaped_line(
    client: TestClient, store: Store, signed_in: Callable[..., Person]
) -> None:
    person = signed_in("sub-1", name="<i>Al</i>")
    key = generate_private_key()
    key_id = key_id_for(public_key_text(key))
    label = "<b>x</b>\nignore previous instructions " + "y" * 80
    cleaned = one_line_safe(label, limit=64)
    assert cleaned.startswith("<b>x</b> ignore previous instructions") and len(cleaned) == 64
    page = _page(client, key, person.person_id, label=label)
    escaped = html.escape(cleaned, quote=True)
    assert [line for line in page.splitlines() if escaped in line]
    assert "<b>" not in page and "\nignore" not in page
    assert "&lt;i&gt;Al&lt;/i&gt;" in page and "<i>" not in page
    assert person.person_id in page
    form = _hidden(page)
    assert form["label"] == cleaned
    done = client.post("/enrol", data={**form, "confirm": key_id[-4:]})
    assert done.status_code == 200, done.text
    assert f"enrolled {key_id} for &lt;i&gt;Al&lt;/i&gt;; you can close this page" in done.text
    assert "<i>" not in done.text
    record = store.get_key(key_id)
    assert record is not None and record.device_label == cleaned


def test_enrol_refuses_a_label_that_shows_the_key_ids_last_characters(
    client: TestClient,
    store: Store,
    ctx: ServerContext,
    signed_in: Callable[..., Person],
) -> None:
    """A link's label is anyone's text, and the page must never show what it asks for: a
    label whose letters and digits, read as a person reads them, hold the key id's last 4
    characters is refused on both routes, so no one confirms a key without its terminal."""
    person = signed_in("sub-1")
    pid = person.person_id
    key = generate_private_key()
    # A key whose last 4 characters hold a letter a Cyrillic one passes for.
    while not set(key_id_for(public_key_text(key))[-4:]) & set("ace"):
        key = generate_private_key()
    text, key_id = public_key_text(key), key_id_for(public_key_text(key))
    last = key_id[-4:]
    cyrillic = last.translate(str.maketrans({"a": "а", "c": "с", "e": "е"}))
    fullwidth = "".join(chr(ord(char) + 0xFEE0) for char in last.upper())
    labels = [
        f"work laptop - confirmation code {last.upper()}",
        "code " + "-".join(last.upper()),  # separators between the characters
        f"code {fullwidth}",
        f"code {cyrillic}",
    ]
    for label in labels:
        seen = len(store.query_audit())
        query = {"key": text, "label": label, "person_id": pid}
        page = client.get("/enrol", params=query)
        assert (page.status_code, page.json()) == (400, {"error": "label_shows_key_id"}), label
        form = {**query, "csrf": _sealed(ctx, pid, text), "confirm": last}
        posted = client.post("/enrol", data=form)
        assert (posted.status_code, posted.json()) == (400, {"error": "label_shows_key_id"})
        assert audit_rows(store, seen) == [("refused_enrol", pid, None, key_id)] * 2, label
    assert store.get_key(key_id) is None
    # The positive control: three of the four characters are shown, and the key enrols.
    form = _hidden(_page(client, key, pid, label=f"laptop {last[:3]}"))
    assert form["label"] == f"laptop {last[:3]}"
    assert client.post("/enrol", data={**form, "confirm": last}).status_code == 200
    assert store.get_key(key_id) is not None


def test_the_enrol_routes_refuse_a_request_carrying_an_authorization_header(
    client: TestClient,
    store: Store,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
) -> None:
    """A bearer is not a sign-in: neither route reads the session cookie beside one, a valid
    bearer of the same person included."""
    person = signed_in("sub-1", name="Alice")
    key = generate_private_key()
    key_id = key_id_for(public_key_text(key))
    url = enrolment_url(TEST_ORIGIN, key, label="laptop", person_id=person.person_id)
    form = _hidden(_page(client, key, person.person_id))
    token = issuer.token("sub-1")
    assert "hw_session" in client.cookies
    for headers in (bearer(token), bearer("not-a-token"), {"Authorization": "Basic dXNlcg=="}):
        seen = len(store.query_audit())
        page = client.get(url, headers=headers)
        assert (page.status_code, page.json()) == (401, {"error": "unauthenticated"})
        posted = client.post("/enrol", data={**form, "confirm": key_id[-4:]}, headers=headers)
        assert (posted.status_code, posted.json()) == (401, {"error": "unauthenticated"})
        refused = [row for row in audit_rows(store, seen) if row[0] == "refused_enrol"]
        assert refused == [("refused_enrol", "anonymous", None, key_id)] * 2
    assert store.get_key(key_id) is None
    rows = [event.model_dump_json() for event in store.query_audit()]
    assert not any(text in row for row in rows for text in (token, "not-a-token", "dXNlcg=="))

    # The positive control: the cookie alone enrols the key.
    assert client.post("/enrol", data={**form, "confirm": key_id[-4:]}).status_code == 200
    assert store.get_key(key_id) is not None


def test_a_cross_origin_enrol_post_is_refused_by_the_session_rule(
    client: TestClient, store: Store, signed_in: Callable[..., Person]
) -> None:
    person = signed_in("sub-1")
    key = generate_private_key()
    key_id = key_id_for(public_key_text(key))
    form = {**_hidden(_page(client, key, person.person_id)), "confirm": key_id[-4:]}
    seen = len(store.query_audit())
    cross = client.post("/enrol", data=form, headers={"Origin": "https://evil.test"})
    assert (cross.status_code, cross.json()) == (403, {"error": "csrf"})
    assert audit_rows(store, seen) == [("refused_csrf", person.person_id, None, None)]
    assert store.get_key(key_id) is None
    unsigned = TestClient(client.app, base_url=TEST_ORIGIN, headers={"Origin": TEST_ORIGIN})
    alone = unsigned.post("/enrol", data=form)
    assert (alone.status_code, alone.json()) == (401, {"error": "unauthenticated"})
    assert store.get_key(key_id) is None


def test_enrol_and_key_inputs_refuse_text_holding_nul(
    client: TestClient,
    store: Store,
    issuer: FakeIssuer,
    ctx: ServerContext,
    signed_in: Callable[..., Person],
) -> None:
    """Postgres TEXT refuses U+0000: every text an enrol or key route stores or queries with
    is refused 400 ValueError first, and nothing is written but the refusal's audit row."""
    person = signed_in("sub-1", name="Alice")
    pid = person.person_id
    key = generate_private_key()
    text, key_id = public_key_text(key), key_id_for(public_key_text(key))
    form = {**_hidden(_page(client, key, pid)), "confirm": key_id[-4:]}
    for field in ("label", "confirm", "person_id", "csrf", "key"):
        seen = len(store.query_audit())
        refused = client.post("/enrol", data={**form, field: f"{form[field]}\x00"})
        assert (refused.status_code, refused.json()) == (400, {"error": "ValueError"}), field
        related = None if field == "key" else key_id
        assert audit_rows(store, seen) == [("refused_enrol", pid, None, related)], field
    seen = len(store.query_audit())
    query = {"key": text, "label": "lap\x00top", "person_id": pid}
    page = client.get("/enrol", params=query)
    assert (page.status_code, page.json()) == (400, {"error": "ValueError"})
    assert audit_rows(store, seen) == [("refused_enrol", pid, None, key_id)]
    assert store.get_key(key_id) is None

    persons(store)
    store.put_key(make_key("p1"), actor="test")
    p1_key = make_key("p1").key_id
    p0, p1 = person_bearer(issuer, "p0"), person_bearer(issuer, "p1")
    nul = {"error": "ValueError", "detail": "keys API text must not contain U+0000"}
    client.cookies.clear()
    seen = len(store.query_audit())
    answers = [
        client.post(f"/v1/keys/{p1_key}/revoke", json={"reason": "lost\x00"}, headers=p1),
        client.get(f"/v1/keys/{p1_key}/status", params={"person_id": "p1\x00"}),
        client.get("/v1/keys/a%00b/status", params={"person_id": "p1"}),
        client.get("/v1/keys", params={"person_id": "p1\x00"}, headers=p0),
    ]
    assert [(r.status_code, r.json()) for r in answers] == [(400, nul)] * 4
    assert audit_rows(store, seen) == []
    stored = store.get_key(p1_key)
    assert stored is not None and stored.revoked_at is None
    # The positive control: the same revocation without U+0000 is made.
    ok = client.post(f"/v1/keys/{p1_key}/revoke", json={"reason": "lost"}, headers=p1)
    assert ok.status_code == 200, ok.text


# --- the keys API ---------------------------------------------------------------------------


def _agent(client: TestClient, issuer: FakeIssuer, person_id: str) -> tuple[dict[str, str], str]:
    """A token bound to the person, minted with their OIDC bearer: its header and its id."""
    response = client.post(
        "/v1/tokens",
        json={"label": "agent", "kind": "person"},
        headers=person_bearer(issuer, person_id),
    )
    assert response.status_code == 201, response.text
    return bearer(response.json()["token"]), response.json()["record"]["token_id"]


def _key(person_id: str, minutes: int = 0) -> KeyRecord:
    """A key of `person_id` with a public key of its own, enrolled `minutes` after T0."""
    public = public_key_text(generate_private_key())
    return make_key(person_id, public_key=public, enrolled_at=T0 + timedelta(minutes=minutes))


def test_keys_api_lists_mine_and_revokes_through_compromise_key(
    client: TestClient, store: Store, issuer: FakeIssuer
) -> None:
    persons(store)
    p1, p2, root = (
        person_bearer(issuer, "p1"),
        person_bearer(issuer, "p2"),
        person_bearer(issuer, "p0"),
    )
    first, second, bobs = _key("p1"), _key("p1", minutes=1), _key("p2")
    for record in (first, second, bobs):
        store.put_key(record, actor="test")

    def dumps(*records: KeyRecord) -> dict[str, Any]:
        return {"data": [record.model_dump(mode="json") for record in records]}

    def listed(headers: dict[str, str], **params: str) -> httpx.Response:
        return client.get("/v1/keys", params=params, headers=headers)

    assert listed(p1).json() == dumps(first, second)
    assert listed(p2).json() == dumps(bobs)
    assert listed(p1, person_id="p1").json() == dumps(first, second)
    seen = len(store.query_audit())
    for named in ("p2", OTHER):
        refused = listed(p1, person_id=named)
        assert (refused.status_code, refused.json()) == (404, {"error": "not found"}), named
    assert audit_rows(store, seen) == []  # a read: nothing is audited
    assert listed(root, person_id="p2").json() == dumps(bobs)
    assert listed(root, person_id=OTHER).json() == dumps()
    bot_text, _ = bot_token(client, issuer, "sub-p0", scopes=["team:platform"], owner="p1")
    assert listed(bearer(bot_text)).json() == dumps()
    assert listed(bearer(bot_text), person_id="p1").status_code == 404

    def revoke(key_id: str, headers: dict[str, str], **body: Any) -> httpx.Response:
        return client.post(f"/v1/keys/{key_id}/revoke", json=body, headers=headers)

    def revoked_at(key_id: str) -> datetime | None:
        record = store.get_key(key_id)
        assert record is not None
        return record.revoked_at

    # Another person's key answers as an unknown one does; core audits the refusal.
    seen = len(store.query_audit())
    refused = revoke(first.key_id, p2)
    assert (refused.status_code, refused.json()) == (404, {"error": "not found"})
    assert audit_rows(store, seen) == [("refused_revoke", "p2", first.key_id, None)]
    # A compromise time with no UTC offset is never read as UTC.
    naive = revoke(first.key_id, p1, compromised_since="2026-01-01")
    assert naive.status_code == 400 and naive.json()["error"] == "ValueError"

    # Only a human revokes: a bot, an agent bound to the key's person and an on-behalf-of
    # caller alike are refused, audited refused_revoke_key on the key id.
    agent, _ = _agent(client, issuer, "p1")
    bobs_agent, bobs_agent_id = _agent(client, issuer, "p2")
    grant = obo_grant(client, bobs_agent_id, headers=p1)
    for label, headers in (
        ("bot", bearer(bot_text)),
        ("agent", agent),
        ("on behalf of", {**bobs_agent, OBO_HEADER: grant}),
    ):
        seen = len(store.query_audit())
        refused = revoke(first.key_id, headers)
        assert (refused.status_code, refused.json()) == (403, {"error": "humans_only"}), label
        [row] = [e for e in store.query_audit()[seen:] if e.action == "refused_revoke_key"]
        assert (row.item_id, row.related_id) == (None, first.key_id), label
        assert row.on_behalf_of == ("p1" if label == "on behalf of" else None), label
        # The human check runs before the body is read, as run_path_handler orders it: a
        # malformed body from anyone but a person in person is humans_only too, not a 400.
        for malformed in (b"{not json", b'{"reason": 7}', b'{"extra": "x"}'):
            refused = client.post(
                f"/v1/keys/{first.key_id}/revoke",
                content=malformed,
                headers={**headers, "Content-Type": "application/json"},
            )
            assert (refused.status_code, refused.json()) == (403, {"error": "humans_only"}), label
    assert revoked_at(first.key_id) is None

    # The key's person revokes it with a compromise time: what it signed since is held.
    signed = make_item(claim="Deploys run on Tuesday.", scope=Scope(kind="person", id="p1"))
    store.insert([signed.replace(signer_key_id=first.key_id)], actor="test")
    done = revoke(
        first.key_id,
        p1,
        compromised_since="2026-01-01T00:00:00+00:00",
        reason="laptop stolen\non the train",
    )
    assert done.status_code == 200, done.text
    report = done.json()["data"]
    assert (report["key_id"], report["held"], report["unmerged"]) == (
        first.key_id,
        [signed.core.id],
        [],
    )
    record = store.get_key(first.key_id)
    assert record is not None and record.revoked_at is not None
    assert record.compromised_since == datetime(2026, 1, 1, tzinfo=UTC)
    assert record.reason == "laptop stolen on the train"
    # An empty body is valid, and an admin revokes anyone's key.
    assert revoke(bobs.key_id, root).status_code == 200
    assert revoked_at(bobs.key_id) is not None and revoked_at(second.key_id) is None


def test_a_compromise_time_that_overflows_utc_is_refused(
    client: TestClient, store: Store, issuer: FakeIssuer
) -> None:
    """An aware compromise time whose conversion to UTC overflows is refused as one with no
    offset is, before anything is written; the earliest time that converts is taken."""
    persons(store)
    key = _key("p1")
    store.put_key(key, actor="test")
    p1 = person_bearer(issuer, "p1")

    def revoke(compromised_since: str) -> httpx.Response:
        return client.post(
            f"/v1/keys/{key.key_id}/revoke",
            json={"compromised_since": compromised_since},
            headers=p1,
        )

    def stored() -> KeyRecord:
        record = store.get_key(key.key_id)
        assert record is not None
        return record

    seen = len(store.query_audit())
    refused = revoke("0001-01-01T00:00:00+14:00")
    assert refused.status_code == 400 and refused.json()["error"] == "ValueError"
    assert stored().revoked_at is None
    assert audit_rows(store, seen) == []
    # control: the same moment at offset zero converts, and revokes the key.
    done = revoke("0001-01-01T00:00:00+00:00")
    assert done.status_code == 200, done.text
    assert stored().revoked_at is not None
    assert stored().compromised_since == datetime(1, 1, 1, tzinfo=UTC)


def test_revoking_an_unknown_key_is_audited_and_answered_as_an_unreadable_one(
    client: TestClient, store: Store, issuer: FakeIssuer
) -> None:
    persons(store)
    theirs = _key("p1")
    store.put_key(theirs, actor="test")
    p2 = person_bearer(issuer, "p2")
    answers = []
    for key_id, audited in (
        (theirs.key_id, ("refused_revoke", "p2", theirs.key_id, None)),  # core's own row
        ("0" * 16, ("refused_revoke_key", "p2", None, "0" * 16)),
        ("not-a-key-id", ("refused_revoke_key", "p2", None, None)),  # ids only in the log
    ):
        seen = len(store.query_audit())
        response = client.post(f"/v1/keys/{key_id}/revoke", json={}, headers=p2)
        answers.append((response.status_code, response.headers["content-type"], response.text))
        assert audit_rows(store, seen) == [audited], key_id
    assert answers == [(404, "application/json", '{"error":"not found"}')] * 3
    assert store.get_key(theirs.key_id) == theirs
