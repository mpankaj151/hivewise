"""A member links their own Slack account: the signed-in `/slack/link` page shows a code, and
the Slack user who types `/kb link <code>` is linked to the page's person, once per code.

A code is a secret: no assertion here takes it as an argument or compares text holding it
except as a bare boolean computed first, so no failure prints it.
"""

import html
import json
import logging
import re
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from starlette.testclient import TestClient

from hivewise_core.identities import slack_address
from hivewise_core.records import Person
from hivewise_core.review_page import PAGE_CSP
from hivewise_core.serving import Answer
from hivewise_core.store import Store
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.slack import FakeSlack, command_body
from hivewise_core.testing.sources import RecordingCompleter, addressed
from hivewise_server import handlers
from hivewise_server.context import ServerContext
from hivewise_server.handlers import AnswerArgs
from hivewise_server.principals import Caller
from hivewise_server.session import SESSION_COOKIE, seal
from hivewise_server.slack.link import (
    CODE_MAC,
    CODE_PAYLOAD_MAX,
    LINK_CHANGES,
    SLACK_CODE_TTL,
    Codes,
    codes_in,
)
from hivewise_server.testing import (
    CLI_CODE,
    SESSION_SECRET,
    SLACK_CODE,
    bearer,
    person_bearer,
    persons,
    s256_challenge,
    slack_code,
    slack_post,
    with_slack,
)

REFUSED_TEXT = "That code was not accepted. Open https://testserver/slack/link for a new one."
TAKEN_TEXT = "This Slack account is linked to another person; an admin can change that."
ROOT = "p0"


def linked_text(person_id: str) -> str:
    return f"Linked. Hivewise now answers this Slack account as person {person_id}."


def _command(client: TestClient, clock: FakeClock, text: str, user: str) -> httpx2.Response:
    """`text` typed after the slash command by `user`, signed at the clock's time."""
    __tracebackhide__ = True  # a failure here must not print the code it was given
    return slack_post(client, "/slack/commands", command_body(text, user=user), at=clock.now)


def link(client: TestClient, clock: FakeClock, code: str, user: str) -> str:
    """The text Slack shows `user` after they type `/kb link <code>`."""
    __tracebackhide__ = True  # a failure here must not print the code it was given
    text: str = _command(client, clock, f"link {code}", user).json()["text"]
    return text


def _person(store: Store, person_id: str) -> Person:
    person = store.get_person(person_id)
    assert person is not None
    return person


def _holds(store: Store, slack_user_id: str) -> bool:
    """Whether any stored person holds the Slack id, linked or only claimed."""
    return any(p.identities.slack_user_id == slack_user_id for p in store.list_persons())


def _last(store: Store) -> tuple[str, str, str | None, str | None]:
    event = store.query_audit()[-1]
    return (event.action, event.actor, event.item_id, event.related_id)


def _patch(
    client: TestClient, issuer: FakeIssuer, person_id: str, body: dict[str, Any], *, by: str
) -> None:
    """PATCH /v1/persons/<person_id> with `by`'s OIDC bearer."""
    patched = client.patch(f"/v1/persons/{person_id}", json=body, headers=person_bearer(issuer, by))
    assert patched.status_code == 200, patched.text


def _sealed(fields: dict[str, Any], clock: FakeClock) -> str:
    """`fields` sealed for the purpose "slack" under the harness's session secret, as the
    link page seals a code."""
    __tracebackhide__ = True  # a failure here must not print the code it was given
    return seal(
        fields, secret=SESSION_SECRET.encode(), now=clock.now, ttl=SLACK_CODE_TTL, purpose="slack"
    )


def _page_lines(page: str) -> list[str]:
    """The page's lines of text: its tags dropped, its entities read, blank lines left out."""
    __tracebackhide__ = True  # a failure here must not print the code it was given
    text = html.unescape(re.sub(r"<[^>]*>", "", page))
    return [line.strip() for line in text.splitlines() if line.strip()]


def test_the_link_page_shows_a_code_to_the_signed_in_person_only(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
) -> None:
    with_slack(ctx, slack)
    # No session: the browser signs in and comes back here.
    away = client.get("/slack/link", follow_redirects=False)
    assert (away.status_code, away.headers["location"]) == (
        302,
        "/auth/login?next=%2Fslack%2Flink",
    )
    person = signed_in("sub-esc", name="<i>Al</i>")
    # A bearer is no sign-in: refused, the cookie unread.
    with_bearer = client.get("/slack/link", headers=bearer("hwt_synthetic"))
    assert (with_bearer.status_code, with_bearer.json()) == (400, {"error": "session_only"})

    seen = len(store.query_audit())
    page = client.get("/slack/link")
    assert page.status_code == 200
    assert page.headers["content-security-policy"] == PAGE_CSP
    assert page.headers["cache-control"] == "no-store"
    found = SLACK_CODE.findall(page.text)
    one = len(found) == 1
    assert one
    code = html.unescape(found[0])
    scripted = "<script" in page.text
    assert not scripted
    escaped = "&lt;i&gt;Al&lt;/i&gt;" in page.text and "<i>Al</i>" not in page.text
    assert escaped
    expected = [
        "Link your Slack account",
        "Link your Slack account",
        f"signed in as <i>Al</i> ({person.person_id})",
        "linked Slack account: none",
        f"Your link code, valid for 10 minutes: {code}",
        f"in Slack, type: /kb link {code}",
        "if you did not open this page to link Slack, close it",
    ]
    exact = _page_lines(page.text) == expected
    assert exact  # a bare boolean: a failure never prints the code
    typed = "in Slack, type: /kb link " in page.text
    assert typed
    # One issue_slack_code row for the person, holding no part of the code.
    rows = store.query_audit()[seen:]
    assert [(e.action, e.actor, e.item_id, e.related_id) for e in rows] == [
        ("issue_slack_code", person.person_id, None, None)
    ]
    leaked = any(code in e.model_dump_json() for e in rows)
    assert not leaked

    ctx.slack = None
    off = client.get("/slack/link")
    assert (off.status_code, off.json()) == (404, {"error": "not found"})


def test_typing_the_code_in_slack_links_the_typist(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    carol = signed_in("sub-carol", name="Carol")
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text(carol.person_id)
    stored = _person(store, carol.person_id)
    assert slack_address(stored) == "U3"
    assert stored.identities.slack_linked_at == clock.now
    assert _last(store) == ("link_slack", carol.person_id, None, carol.person_id)
    page = client.get("/slack/link")
    shown = f"linked Slack account: U3 since {clock.now.isoformat()}" in page.text
    assert shown

    # The first word is a command in any case: redeemed, not asked (a question answers LOOKING).
    clock.tick(minutes=1)
    code = slack_code(client)
    answer = _command(client, clock, "Link " + code, "U3").json()["text"]
    assert answer == linked_text(carol.person_id)
    # The first word is taken from the cleaned text: a zero-width space before it is dropped.
    clock.tick(minutes=1)
    code = slack_code(client)
    answer = _command(client, clock, chr(0x200B) + "link " + code, "U3").json()["text"]
    assert answer == linked_text(carol.person_id)
    assert _person(store, carol.person_id).identities.slack_linked_at == clock.now
    assert slack.calls == []


def test_a_code_links_once(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    issuer: FakeIssuer,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    signed_in("sub-p3")
    # Carol's code links U3; typed again, by anyone, it is refused.
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")
    for user in ("U9", "U3"):
        answer = link(client, clock, code, user)
        assert answer == REFUSED_TEXT, user
    assert _person(store, "p3").identities.slack_user_id == "U3"
    assert not _holds(store, "U9")

    # A code issued and typed at the instant of the link it seals is refused.
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == REFUSED_TEXT

    # Carol already holds U3 linked: a new code typed as U3 links it again and moves the
    # link time, so the code is dead after its one use even though the id is unchanged.
    addressed(store, "p3", slack="U3", now=clock.now)
    clock.tick(minutes=1)
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")
    assert _person(store, "p3").identities.slack_linked_at == clock.now
    answer = link(client, clock, code, "U9")
    assert answer == REFUSED_TEXT
    assert slack_address(_person(store, "p3")) == "U3"

    # A used code stays dead after an admin clears the link it made, even though the person
    # is back in the state the code sealed (ruling R5-2).
    clock.tick(minutes=1)
    _patch(client, issuer, "p3", {"slack_user_id": None}, by=ROOT)
    clock.tick(minutes=1)
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")
    _patch(client, issuer, "p3", {"slack_user_id": None}, by=ROOT)
    answer = link(client, clock, code, "U9")
    assert answer == REFUSED_TEXT
    assert _person(store, "p3").identities.slack_user_id is None
    assert not _holds(store, "U9")
    assert _last(store) == ("refused_link_slack", "anonymous", None, None)

    # A code issued before an admin linked another id and then cleared it is dead too.
    clock.tick(minutes=1)
    code = slack_code(client)
    _patch(client, issuer, "p3", {"slack_user_id": "U5"}, by=ROOT)
    _patch(client, issuer, "p3", {"slack_user_id": None}, by=ROOT)
    answer = link(client, clock, code, "U9")
    assert answer == REFUSED_TEXT
    assert _person(store, "p3").identities.slack_user_id is None
    assert not _holds(store, "U9")

    # A link made with no audit row (seeded) at this instant, and a code issued and typed at
    # the same instant: only the code's link time being now refuses it, since no LINK_CHANGES
    # row is at or after its issue time.
    clock.tick(minutes=1)
    addressed(store, "p3", slack="U3", now=clock.now)
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == REFUSED_TEXT
    carol = _person(store, "p3")
    assert (slack_address(carol), carol.identities.slack_linked_at) == ("U3", clock.now)
    assert _last(store) == ("refused_link_slack", "anonymous", None, None)
    assert slack.calls == []


def test_a_code_that_is_not_one_is_refused_alike(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    issuer: FakeIssuer,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    signed_in("sub-p3")

    def refused_alike(text: str, case: str) -> None:
        """`text` typed as U9 is refused, writes no person and audits one anonymous
        `refused_link_slack` row holding no id."""
        __tracebackhide__ = True  # a failure here must not print the code it was given
        before = store.list_persons()
        seen = len(store.query_audit())
        answer = _command(client, clock, text, "U9").json()["text"]
        assert answer == REFUSED_TEXT, case
        assert store.list_persons() == before, case
        rows = [(e.action, e.actor, e.item_id, e.related_id) for e in store.query_audit()[seen:]]
        assert rows == [("refused_link_slack", "anonymous", None, None)], case

    # A code past its ten minutes.
    code = slack_code(client)
    clock.tick(minutes=11)
    refused_alike(f"link {code}", "expired")
    # Another purpose's seal: the CLI sign-in page's code, and the session cookie's value.
    challenge = s256_challenge("v" * 43)
    page = client.get("/auth/cli", params={"challenge": challenge})
    assert page.status_code == 200
    found = CLI_CODE.search(page.text)
    assert found is not None
    refused_alike(f"link {html.unescape(found.group(1))}", "cli code")
    refused_alike(f"link {client.cookies[SESSION_COOKIE]}", "session")
    # Text that is no seal, ASCII or not.
    refused_alike("link abc", "abc")
    refused_alike("link é", "not ascii")
    # A code whose person an admin gave another Slack id since it was issued.
    code = slack_code(client)
    clock.tick(minutes=1)
    _patch(client, issuer, "p3", {"slack_user_id": "U5"}, by=ROOT)
    refused_alike(f"link {code}", "relinked by an admin")
    # A code naming no stored person.
    sealed = seal(
        {"person_id": "p-none", "sid": "", "at": "", "iat": clock.now.isoformat()},
        secret=SESSION_SECRET.encode(),
        now=clock.now,
        ttl=SLACK_CODE_TTL,
        purpose="slack",
    )
    refused_alike(f"link {sealed}", "no person")
    # A code sealing fields of another type, an iat that is no aware time, or an id or link
    # time that is not the person's now: each otherwise seals the person's state now, as the
    # control below shows.
    clock.tick(minutes=1)
    linked_at = _person(store, "p3").identities.slack_linked_at
    assert linked_at is not None
    valid = {"person_id": "p3", "sid": "U5", "at": linked_at.isoformat()}
    valid["iat"] = clock.now.isoformat()
    changes: list[tuple[str, dict[str, Any]]] = [
        ("person_id", {"person_id": 3}),
        ("sid", {"sid": None}),
        ("at", {"at": None}),
        ("iat", {"iat": int(clock.now.timestamp())}),
        ("naive iat", {"iat": clock.now.replace(tzinfo=None).isoformat()}),
        ("unreadable iat", {"iat": "yesterday"}),
        ("another sid", {"sid": "U3"}),
        ("another at", {"at": ""}),
    ]
    for case, changed in changes:
        refused_alike(f"link {_sealed({**valid, **changed}, clock)}", case)
    missing = {name: value for name, value in valid.items() if name != "iat"}
    refused_alike(f"link {_sealed(missing, clock)}", "no iat")
    # No code in the text: never redeemed. (A code among other words is a link attempt:
    # `test_a_code_anywhere_in_a_command_links_and_is_never_asked`.)
    refused_alike("link", "link alone")
    refused_alike("link a b", "two words")
    # The control: the same fields, sealed as the page seals them, link the typist.
    answer = link(client, clock, _sealed(valid, clock), "U9")
    assert answer == linked_text("p3")
    assert slack.calls == []


def test_the_check_is_made_again_on_the_persons_the_batch_reads(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    signed_in("sub-p3")
    code = slack_code(client)
    # Another server links Carol after the first read (no audit row of this process's) and
    # before the batch: the first read still sees her as the code sealed her.
    stale = _person(store, "p3")
    addressed(store, "p3", slack="U5", now=clock.now)
    read = store.get_person
    monkeypatch.setattr(store, "get_person", lambda pid: stale if pid == "p3" else read(pid))
    answer = link(client, clock, code, "U9")
    assert answer == REFUSED_TEXT
    carol = read("p3")
    assert carol is not None and slack_address(carol) == "U5"
    assert not _holds(store, "U9")
    assert _last(store) == ("refused_link_slack", "anonymous", None, None)


def test_a_slack_account_linked_to_another_person_is_refused(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    signed_in("sub-p1")
    alice_code = slack_code(client)
    answer = link(client, clock, alice_code, "U1")
    assert answer == linked_text("p1")
    clock.tick(minutes=1)
    signed_in("sub-p3")
    code = slack_code(client)
    answer = link(client, clock, code, "U1")
    assert answer == TAKEN_TEXT
    assert slack_address(_person(store, "p1")) == "U1"
    assert _person(store, "p3").identities.slack_user_id is None
    assert _last(store) == ("refused_link_slack", "p3", None, None)
    # A taken result spends nothing (ruling R2-3): the code still links its own typist.
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")


def test_linking_clears_the_id_where_others_only_claim_it(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    issuer: FakeIssuer,
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    _patch(client, issuer, "p2", {"slack_user_id": "U3"}, by="p2")  # Bob's claim
    assert _person(store, "p2").identities.slack_user_id == "U3"
    clock.tick(minutes=1)
    signed_in("sub-p3")
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")
    assert slack_address(_person(store, "p3")) == "U3"
    assert _person(store, "p2").identities.slack_user_id is None
    rows = [(e.action, e.actor, e.item_id, e.related_id) for e in store.query_audit()]
    assert ("unlink_slack", "p3", None, "p2") in rows


def test_a_person_links_again_from_another_account(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
) -> None:
    with_slack(ctx, slack)
    persons(store)
    signed_in("sub-p3")
    code = slack_code(client)
    answer = link(client, clock, code, "U3")
    assert answer == linked_text("p3")
    clock.tick(minutes=1)
    code = slack_code(client)
    answer = link(client, clock, code, "U9")
    assert answer == linked_text("p3")
    assert slack_address(_person(store, "p3")) == "U9"
    assert not _holds(store, "U3")


def test_the_code_reaches_no_log_audit_row_or_slack_answer(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with_slack(ctx, slack)
    persons(store)
    kept: list[httpx2.Response] = []

    def typed(text: str, user: str) -> str:
        """`text` typed as `user`; its response is kept."""
        __tracebackhide__ = True  # a failure here must not print the code it was given
        response = _command(client, clock, text, user)
        kept.append(response)
        answer: str = response.json()["text"]
        return answer

    signed_in("sub-p1")
    alice_code = slack_code(client)
    linking = typed(f"link {alice_code}", "U1")
    refusal = typed(f"link {alice_code}", "U9")
    clock.tick(minutes=1)
    signed_in("sub-p3")
    carol_code = slack_code(client)
    taken = typed(f"link {carol_code}", "U1")
    # A real code with one word too many is still a link attempt (ruling T8-2): redeemed.
    extra = typed(f"link {carol_code} again", "U3")
    codes = [alice_code, carol_code]
    # Each whole code, and each half of it (the sealed payload and its MAC), on its own.
    secrets = [*codes, *(half for code in codes for half in code.split("."))]
    texts = [caplog.text]
    texts += [event.model_dump_json() for event in store.query_audit()]
    texts += [response.content.decode() for response in kept]
    texts += [json.dumps(form) for _, form in slack.calls]
    leaked = any(secret in text for secret in secrets for text in texts)
    halved = all(len(code.split(".")) == 2 for code in codes)
    assert halved
    assert not leaked
    assert linking == linked_text("p1")
    assert refusal == REFUSED_TEXT
    assert taken == TAKEN_TEXT
    assert extra == linked_text("p3")
    assert _last(store) == ("link_slack", "p3", None, "p3")
    assert slack_address(_person(store, "p3")) == "U3"


@pytest.mark.parametrize(
    "typed",
    [
        "what is {code}",
        "link {code} please",
        "is {code}, mine?",
        "\x00 {code}",
        "{code}" + " too long" * 60,
        # Final re-review G-1: the same helper as a mention's, on a command's raw and cleaned
        # text alike.
        "link {old} did not work, so {code}",
        "old abc." + "0" * 64 + " new {code}",
        "my code is _{code}_",
        "link -{code}",
        "code\u200b{code}",
    ],
)
def test_a_code_anywhere_in_a_command_links_and_is_never_asked(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    slack: FakeSlack,
    signed_in: Callable[..., Person],
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    typed: str,
) -> None:
    # Ruling T8-2, final review C-1: a command holding a code anywhere is a link attempt.
    # It is redeemed for the typist and never reaches `handlers.answer`, the answer model,
    # an "Ask the team" value, a log or an audit row.
    caplog.set_level(logging.DEBUG)
    with_slack(ctx, slack)
    persons(store)
    addressed(store, "p1", slack="U1", now=clock.now)  # alice's U1 linked
    spy = RecordingCompleter(ctx.answerer)
    ctx.answerer = spy
    answered: list[AnswerArgs] = []
    real = handlers.answer

    def counted(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer:
        answered.append(args)
        return real(ctx, caller, args)

    monkeypatch.setattr(handlers, "answer", counted)
    clock.tick(minutes=1)
    signed_in("sub-p1")
    old = slack_code(client)
    clock.tick(minutes=11)  # `old` is expired, and still a code's shape
    code = slack_code(client)
    seen = len(store.query_audit())
    response = _command(client, clock, typed.format(code=code, old=old), "U1")
    linked = response.json()["text"] == linked_text("p1")
    assert linked
    never_asked = answered == [] and spy.prompts == [] and slack.calls == []
    assert never_asked
    actions = [e.action for e in store.query_audit()[seen:]]
    assert actions.count("link_slack") == 1
    assert set(actions) <= {"put_person", "link_slack", "refused_link_slack"}
    # Spent: U9 typing it is refused, and alice keeps U1.
    refusal = _command(client, clock, f"link {code}", "U9")
    refused_text = refusal.json()["text"] == REFUSED_TEXT
    assert refused_text
    alice = _person(store, "p1")
    assert (slack_address(alice), alice.identities.slack_linked_at) == ("U1", clock.now)
    assert not _holds(store, "U9")

    secrets = [code, *code.split("."), old, *old.split(".")]
    texts = [*spy.prompts, caplog.text, response.content.decode(), refusal.content.decode()]
    texts += [event.model_dump_json() for event in store.query_audit()]
    texts += [json.dumps(form) for _, form in slack.calls]
    leaked = any(secret in text for secret in secrets for text in texts)
    halved = len(code.split(".")) == 2
    assert halved
    assert not leaked


def _scan(ctx: ServerContext, *texts: str) -> Codes:
    """`codes_in`, which on any Exception raises AssertionError naming its type alone, with
    no frame below: a raising frame's arguments, the texts, would hold the code."""
    __tracebackhide__ = True
    try:
        return codes_in(ctx, *texts)
    except Exception as exc:
        raise AssertionError(f"codes_in raised {type(exc).__name__}") from None


def test_codes_in_finds_every_code_whatever_is_glued_to_it(
    ctx: ServerContext, clock: FakeClock
) -> None:
    __tracebackhide__ = True  # a failure here must not print the code it was given
    code = _sealed({"person_id": "p3", "sid": "", "at": "", "iat": clock.now.isoformat()}, clock)
    other = _sealed({"person_id": "p1", "sid": "", "at": "", "iat": clock.now.isoformat()}, clock)
    glued = (
        code,
        f"link {code}",
        f"a b {code} c",
        f"({code}).",
        f'"{code}"',
        f"x\n{code}",
        f"_{code}_",
        f"-{code}",
        f"word{code}",
        f"abc.{'0' * 64} {code}",
        code + "abc",  # hex past the 64 digits is not the code's
        other.split(".")[1] + code,  # another MAC glued on
    )
    for typed in glued:
        found = _scan(ctx, typed)
        each = found.seen and found.codes == (code,)
        assert each
    # Every code, in order, from every text, each once.
    both = _scan(ctx, f"{code} and {other}", f"again {code}")
    every = both.codes == (code, other)
    assert every
    # A MAC's shape is seen though nothing unseals: expired, another purpose, or garbage.
    clock.tick(minutes=11)
    for typed in (code, "abc." + "0" * 64, "." + "f" * 64):
        dead = _scan(ctx, typed)
        refused = dead.seen and dead.codes == ()
        assert refused
    for typed in ("", "link", "link abc", "a.b", "abc." + "0" * 63, "abc." + "G" * 64, "0" * 64):
        assert not _scan(ctx, typed).seen, typed
    # Bounded: long runs and many marks are searched at once.
    assert not _scan(ctx, ("z" * 4000 + ".") * 10).seen
    assert _scan(ctx, ("z" * 600 + "." + "0" * 64 + " ") * 60).codes == ()
    # The longest code the page can issue fits the bound: an 80-character person id, a
    # 21-character Slack id and two ISO times with microseconds and an offset.
    at = clock.now.isoformat(timespec="microseconds")
    longest = _sealed({"person_id": "p" * 80, "sid": "U" + "A" * 20, "at": at, "iat": at}, clock)
    fits = len(longest.split(".")[0]) < CODE_PAYLOAD_MAX
    assert fits
    assert CODE_MAC.pattern == "[0-9a-f]{64}"


def test_link_changes_name_every_action_that_moves_a_link() -> None:
    assert frozenset({"link_slack", "unlink_slack", "update_person"}) == LINK_CHANGES
