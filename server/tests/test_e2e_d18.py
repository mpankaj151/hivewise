"""D18 end to end, offline, through the fake workspace: "A teammate's question in Slack gets a
cited answer harvested from someone else's session within one day of that session".

Carol asks in Slack before the answer exists and presses "Ask the team". Alice's member CLI
harvests a golden-corpus session that ended two hours ago, she accepts its candidate, and
`kb review accept` pushes it to the server, whose ingest proposes it for Carol's question. The
worker announces the proposal through the real `SlackTransport`, buttons on; Carol presses
Confirm, asks again, and gets the cited answer. The pilot's measure, `d18_observed`, reads it
from the audit rows the answer wrote.

The real member CLI, the real server app, the real `SlackTransport` and the Slack app's
routes, against `FakeSlack`; no network. The member's httpx.Client is the app's own
TestClient, and the classifier is scripted to match the question to the claim.

The module's `ctx` runs on the wall clock, as test_e2e_team_server.py's does: `kb push` signs
the real time, and the context's clock times the `slack_answer` rows and the question's
closing that D18 is measured by. Every Slack request is signed at the wall clock (ruling C9),
never the conftest's FakeClock. The staged session's timestamps are moved so it ended
`SESSION_AGE` before the run, since a native-mode session's `captured_at` is the time it ended.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from starlette.testclient import TestClient

from hivewise_core.classify import ClassifyRole
from hivewise_core.identities import slack_address
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.models import TokenBudget
from hivewise_core.records import Person
from hivewise_core.schema import Item, Status
from hivewise_core.store import Store
from hivewise_core.testing.oidc import FakeIssuer
from hivewise_core.testing.questions import Scripted
from hivewise_core.testing.slack import SIGNING_SECRET, FakeSlack, action_body, command_body
from hivewise_evals.corpus import CORPUS_DIR, load_corpus
from hivewise_harvester.solo import _write_table
from hivewise_server import context as server_context
from hivewise_server.context import ServerContext
from hivewise_server.pilot import d18_observed
from hivewise_server.testing import (
    SESSION_SECRET,
    TEST_ORIGIN,
    MemberKb,
    Recorded,
    UnclosedClient,
    bearer,
    cli_enrol,
    point_harvest_sources,
    slack_code,
    slack_post,
    with_slack,
)
from hivewise_server.transports.slack import SlackTransport, read_action
from hivewise_server.worker import tick

DOCUMENT = "claude/-Users-dev-acme-mobile/3f6a1c20-7b4e-4d2a-9c11-0a1b2c3d4e01.jsonl"
CLAIM = next(row.claim for row in load_corpus().expectations if row.document == DOCUMENT)
#   "User: The mobile app reads its API base URL from the remote config service at launch."
QUESTION = "Where does the mobile app read its API base URL from?"
SESSION_AGE = timedelta(hours=2)  # how long before the run the staged session ended

CHANNEL = "C0PLATFORM"
LOOKING_SENT = "Looking in the knowledge base…"
UNKNOWN_SENT = "Nothing in the knowledge base answers this."
CONFIRM_ACTION = "hw_confirm_answer"
# Variables a real shell may export: none reaches the server or the member CLI here.
SECRET_VARIABLES = (
    "HIVEWISE_MODEL_API_KEY",
    "HIVEWISE_EMBED_API_KEY",
    "HIVEWISE_SLACK_BOT_TOKEN",
    "HIVEWISE_SLACK_SIGNING_SECRET",
    "HIVEWISE_SMTP_PASSWORD",
    "ANTHROPIC_API_KEY",
)


def now() -> datetime:
    """The wall clock."""
    return datetime.now(UTC)


def _no_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("the offline D18 run opened a network connection")


@pytest.fixture
def ctx(
    kb_dir: Path, issuer: FakeIssuer, store: Store, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ServerContext]:
    """The conftest's server context, on the wall clock, with no secret variable of the
    shell set."""
    for name in SECRET_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HIVEWISE_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False)
    with httpx.Client(transport=issuer.transport()) as http:
        yield ServerContext.open(kb_dir, http=http, clock=now, store=store)


def _stage_session(root: Path, *, ended: datetime) -> None:
    """Copy the corpus session to `root / DOCUMENT` with each line's `timestamp` moved so the
    last one is `ended` (the gaps kept); nothing else in it changes."""
    lines = (CORPUS_DIR / DOCUMENT).read_text().splitlines()
    stamps = {i: json.loads(line).get("timestamp") for i, line in enumerate(lines)}
    times = {i: datetime.fromisoformat(stamp) for i, stamp in stamps.items() if stamp}
    shift = ended - max(times.values())
    for i, old in times.items():
        moved = (old + shift).astimezone(UTC).isoformat(timespec="milliseconds")
        new = moved.replace("+00:00", "Z")
        before = f'"timestamp": "{stamps[i]}"'
        assert lines[i].count(before) == 1
        lines[i] = lines[i].replace(before, f'"timestamp": "{new}"')
    staged = root / DOCUMENT
    staged.parent.mkdir(parents=True)
    staged.write_text("\n".join(lines) + "\n")


def _settle_at_once(directory: Path) -> None:
    """The member's kb.toml harvests a session as soon as it is found: the settle window and
    the facet grace are zero, as the corpus run's are."""
    path = directory / "kb.toml"
    text = path.read_text()
    for key in ("settle_hours", "facet_grace_hours"):
        [line] = [line for line in text.splitlines() if line.startswith(f"{key} = ")]
        text = text.replace(line, f"{key} = 0")
    path.write_text(text)


def _blocks(params: dict[str, str]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = json.loads(params.get("blocks", "[]"))
    return blocks


def _buttons(params: dict[str, str]) -> list[dict[str, Any]]:
    """Every button of a message's actions blocks, in order."""
    return [e for b in _blocks(params) if b["type"] == "actions" for e in b["elements"]]


def _stored(store: Store, item_id: str) -> Item:
    item = store.get(item_id, INGEST_READER)
    assert item is not None
    return item


def test_a_question_in_slack_is_answered_from_a_teammates_session_within_a_day(
    client: TestClient,
    ctx: ServerContext,
    store: Store,
    issuer: FakeIssuer,
    signed_in: Callable[..., Person],
    slack: FakeSlack,
    recorded: Recorded,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(
        server_context,
        "build_classifier",
        lambda config: ClassifyRole(
            Scripted(answers={(QUESTION, CLAIM): 0.9}), TokenBudget("classify", None)
        ),
    )
    with_slack(ctx, slack)
    # Built before step 4 patches httpx.Client, so it keeps FakeSlack's own client.
    transport = SlackTransport(slack.client(), store, buttons=True)
    # Every response to a Slack request (never GET /slack/link's page, which shows the code).
    responses: list[httpx2.Response] = []

    def from_slack(path: str, body: bytes) -> httpx2.Response:
        """`body` posted to `path` as Slack would now; its response is kept."""
        __tracebackhide__ = True  # a failure here must not print the code a body may hold
        response = slack_post(client, path, body, at=now())
        responses.append(response)
        return response

    # 1. Root, alice and carol sign in, each a fresh person; root puts alice and carol in
    # team:platform, in org:acme.
    root = signed_in("sub-root", email="root@example.test", name="Root")
    alice = signed_in("sub-alice", name="Alice")
    carol = signed_in("sub-carol", name="Carol")
    assert len({root.person_id, alice.person_id, carol.person_id}) == 3
    assert (root.admin, alice.admin, carol.admin) == (True, False, False)
    for person in (alice, carol):
        moved = client.patch(
            f"/v1/persons/{person.person_id}",
            json={"teams": ["platform"], "org": "acme"},
            headers=bearer(issuer.token("sub-root")),
        )
        assert moved.status_code == 200, moved.text

    # 2. Carol links her Slack account herself: the page she opens signed in shows a code,
    # which she types after /kb link as U3.
    signed_in("sub-carol")
    code = slack_code(client)
    linking = from_slack("/slack/commands", command_body(f"link {code}", user="U3"))
    assert linking.status_code == 200
    assert linking.json()["text"] == (
        f"Linked. Hivewise now answers this Slack account as person {carol.person_id}."
    )
    linked = store.get_person(carol.person_id)
    assert linked is not None and slack_address(linked) == "U3"

    # 3. Carol asks in Slack before the answer exists: nothing answers it, and she presses
    # "Ask the team", which opens the question in her one team as her.
    looking = from_slack("/slack/commands", command_body(QUESTION, user="U3", channel=CHANNEL))
    assert (looking.status_code, looking.json()["text"]) == (200, LOOKING_SENT)
    [unknown] = slack.ephemeral
    assert (unknown.channel, unknown.params["user"]) == (CHANNEL, "U3")
    assert unknown.params["text"] == UNKNOWN_SENT
    [ask] = _buttons(unknown.params)
    assert ask["action_id"] == "hw_ask"
    pressed = from_slack(
        "/slack/interactions",
        action_body(ask["value"], user="U3", channel=CHANNEL, action_id=ask["action_id"]),
    )
    assert (pressed.status_code, pressed.content) == (200, b"")
    [question] = store.list_questions(scopes=["team:platform"])
    qid = question.core.id
    assert question.core.claim == QUESTION and question.status is Status.ACTIVE
    assert question.core.question is not None
    assert question.core.question.asked_by == carol.person_id
    assert slack.ephemeral[-1].params["text"] == f"Asked the team: question {qid} is open."

    # 4. Alice's machine: kb init, its harvest sources away from ~, sessions harvested at
    # once, kb enrol confirmed in her browser, her [solo] scope team:platform, and the corpus
    # session staged as having ended SESSION_AGE ago. No FakeSlack client is built after this.
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client))
    member = tmp_path / "member"
    sources = tmp_path / "sources"
    sources.mkdir()
    kb = MemberKb(member, client, recorded)
    kb("init")
    point_harvest_sources(member, sources)
    _settle_at_once(member)
    who = ("--person-id", alice.person_id, "--display-name", alice.display_name)
    cli_enrol(kb, client, signed_in, "sub-alice", first=(TEST_ORIGIN, *who))
    _write_table(member, "solo", {"scope": "team:platform"})
    ended = now() - SESSION_AGE
    _stage_session(sources, ended=ended)
    harvested = kb("harvest", "--source", "sessions")
    assert harvested.stdout.splitlines() == [
        "sessions: 1 documents, 1 candidates queued, 0 already known, 0 waiting"
    ]
    [document] = json.loads(kb("review", "list", "--json").stdout)
    [candidate] = document["items"]
    item_id = candidate["core"]["id"]
    assert candidate["core"]["claim"] == CLAIM
    accepted = kb("review", "accept", document["key"])
    assert accepted.stdout.splitlines() == [
        f"queued {item_id}",
        "pushed 1 batches: written 1, merged 0, noop 0, rejected 0, blocked 0; 0 left",
    ]
    item = _stored(store, item_id)
    source = item.core.sources[0]
    assert (item.status, str(item.core.scope), source.type) == (
        Status.ACTIVE,
        "team:platform",
        "session",
    )
    assert item.core.author.person_id == alice.person_id != carol.person_id
    assert timedelta(0) <= now() - source.captured_at <= SESSION_AGE + timedelta(minutes=5)
    # The item is captured when the staged session ended: its last timestamp, which
    # `_stage_session` writes to the millisecond (truncated), never the harvest or push time.
    assert timedelta(0) <= ended - source.captured_at < timedelta(milliseconds=1)

    # 5. Ingest proposed it for carol's question.
    state = _stored(store, qid).question_state
    assert state is not None and list(state.proposed_answers) == [item_id]

    # 6. The worker announces it through the real Slack transport, buttons on: a direct
    # message to carol alone, its Confirm button naming the question and the item.
    report = tick(ctx, connectors={}, transport=transport)
    assert report.errors == [] and report.delivered is not None and report.delivered.sent
    [announced] = [
        posted
        for posted in slack.posted
        if any(e["action_id"].startswith(CONFIRM_ACTION) for e in _buttons(posted.params))
    ]
    assert slack.conversations[announced.channel] == ["U3"]
    [button] = [e for e in _buttons(announced.params) if e["action_id"].startswith(CONFIRM_ACTION)]
    confirm = read_action(button["value"])
    assert confirm is not None
    assert (confirm.question_id, confirm.answer_id) == (qid, item_id)

    # 7. Carol presses Confirm: the question is answered.
    confirmed = from_slack(
        "/slack/interactions",
        action_body(
            button["value"], user="U3", channel=announced.channel, action_id=button["action_id"]
        ),
    )
    assert (confirmed.status_code, confirmed.content) == (200, b"")
    assert _stored(store, qid).status is Status.ANSWERED
    assert slack.posted[-1].channel == announced.channel
    assert slack.posted[-1].params["text"] == (
        f"Confirmed: question {qid} is answered by {item_id}."
    )

    # 8. Carol asks again in Slack: the answer is alice's claim, cited to its session, within
    # a day of that session (D18), and the pilot's measure observes it.
    again = from_slack("/slack/commands", command_body(QUESTION, user="U3", channel=CHANNEL))
    assert (again.status_code, again.json()["text"]) == (200, LOOKING_SENT)
    answered = slack.ephemeral[-1]
    assert (answered.channel, answered.params["user"]) == (CHANNEL, "U3")
    assert answered.params["text"].split("\n") == [
        CLAIM,
        "Sources:",
        f"[1] {CLAIM} (session, {source.captured_at:%Y-%m-%d}, {item_id})",
    ]
    [row] = [r for r in store.query_audit(item_id=item_id) if r.action == "slack_answer"]
    assert row.actor == carol.person_id
    assert row.time - source.captured_at <= timedelta(days=1)  # D18
    closed = _stored(store, qid).question_state
    assert closed is not None and closed.closed_at is not None
    assert timedelta(0) <= closed.closed_at - source.captured_at <= timedelta(days=1)
    measure = d18_observed(store)
    assert (
        measure["observed"],
        measure["slack_answers"],
        measure["within_one_day"],
        measure["from_someone_elses_session"],
    ) == (True, 1, 1, 1)

    # 9. Nothing secret travelled where it should not: no response to a Slack request, no
    # call the app or the transport made to Slack, and no line the member's CLI printed holds
    # the signing secret, the bot token or carol's link code.
    assert len(responses) == 5  # steps 2, 3 (the question and the press), 7 and 8
    texts = [response.content.decode() for response in responses]
    texts += [json.dumps(form) for _, form in slack.calls]
    texts += kb.printed
    leaked = any(
        secret in text for secret in (SIGNING_SECRET, FakeSlack.token, code) for text in texts
    )
    # The positive control: the code is found where it was sent, in the link command's body.
    typed = any(code.encode() in body for body in recorded.request_bodies)
    assert typed
    assert not leaked
