"""The Slack connector: one document per channel-day, read through a fake workspace. All
synthetic: no test calls Slack, and none opens a socket."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from hivewise_connectors import slack_channel
from hivewise_connectors.slack_channel import (
    SlackChannelConnector,
    build_slack,
    slack_plain,
)
from hivewise_core.config import SlackConfig
from hivewise_core.connectors import Document, FetchResult
from hivewise_core.errors import ConnectorError
from hivewise_core.identities import link_slack
from hivewise_core.models import OfflineCompleter
from hivewise_core.privacy import bounds
from hivewise_core.privacy.pipeline import PipelineConfig, run_team_document
from hivewise_core.privacy.speakers import SPEAKER_NAME_MAX
from hivewise_core.records import Person
from hivewise_core.schema import Scope
from hivewise_core.slack import MAX_WAITS, SlackClient
from hivewise_core.sources import SourceRun, harvest_source
from hivewise_core.testing.factories import FakeClock
from hivewise_core.testing.slack import FakeSlack
from hivewise_core.testing.sources import (
    MODELS,
    RecordingCompleter,
    graph_of,
    leaks,
    opted_in,
    source_config,
    speaker_persons,
    team_roles,
    team_store,
)

DAY = datetime(2026, 10, 1, tzinfo=UTC)
CHANNEL = "C0PLATFORM"
SKIPPED = "a day was skipped, DocumentTooLarge"


def at(h: int, m: int = 0) -> datetime:
    return DAY + timedelta(hours=h, minutes=m)


def workspace() -> FakeSlack:
    """U1 Priya Shah (display name "priya"), U2 Carol C., U9 a bot user, and CHANNEL created
    empty, so a channel nothing is said into is read, not channel_not_found."""
    fake = FakeSlack()
    fake.add_user("U1", "Priya Shah", display_name="priya")
    fake.add_user("U2", "Carol C.")
    fake.add_user("U9", "Deploy Bot", is_bot=True)
    fake.channels[CHANNEL] = []
    return fake


def cursor(day: str) -> str:
    return json.dumps({"day": day})


def methods(fake: FakeSlack) -> list[str]:
    return [method for method, _ in fake.calls]


def looked_up(fake: FakeSlack) -> list[str]:
    return [form["user"] for method, form in fake.calls if method == "users.info"]


def limited(retry_after: str = "120") -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": retry_after})


def fetch(
    fake: FakeSlack, *, now: datetime | None = None, limit: int = 5, backfill_days: int = 0
) -> FetchResult:
    """A fresh connector's first fetch, at `now` (25:00 on DAY when None)."""
    connector = SlackChannelConnector(fake.client(), CHANNEL, backfill_days=backfill_days)
    return connector.fetch_since(None, now=at(25) if now is None else now, limit=limit)


def harvest(fake: FakeSlack, *, now: datetime, backfill_days: int = 0) -> tuple[SourceRun, Any]:
    """One harvest run of a fresh connector into a fresh store, the standing source opted in."""
    store = team_store(FakeClock())
    config = source_config()
    opted_in(store, config)
    connector = SlackChannelConnector(fake.client(), CHANNEL, backfill_days=backfill_days)
    run = harvest_source(
        store,
        config,
        connector,
        models=MODELS,
        roles=team_roles(),
        pipeline=PipelineConfig(),
        graph=graph_of(store),
        now=now,
    )
    return run, store


def stored_cursor(store: Any) -> str | None:
    state = store.get_cursor("source:standup", "team:platform")
    return None if state is None else state.cursor


def claims(store: Any) -> list[str]:
    return [c.core.claim for c in store.list_candidates(None, harvester_ids=["source:standup"])]


def test_a_channel_day_is_one_document_of_its_messages_and_threads() -> None:
    fake = workspace()
    first = fake.say(CHANNEL, "U1", "We deploy on Tuesday, <@U2>.", at(9))
    fake.say(CHANNEL, "U2", "Agreed &amp; noted", at(9, 5), thread=first)
    fake.say(CHANNEL, "U2", "Standup moved to 10.", at(8))
    fake.say(CHANNEL, "U2", "Next day.", at(32))
    connector = SlackChannelConnector(fake.client(), CHANNEL)
    result = connector.fetch_since(None, now=at(25), limit=5)
    [doc] = result.documents
    assert doc.connector == "slack" and doc.kind == "slack" and doc.text == ""
    assert [(s.speaker, s.text) for s in doc.segments] == [
        ("Carol C.", "Standup moved to 10."),
        ("Priya Shah", "We deploy on Tuesday, [REDACTED:name]."),
        ("Carol C.", "Agreed & noted"),
    ]
    assert [s.slack_user for s in doc.segments] == ["U2", "U1", "U2"]
    assert set(doc.participants) == {"Priya Shah", "priya", "Carol C."}
    # The 08:00 message, the third said.
    assert doc.link == "https://acme-test.slack.com/archives/C0PLATFORM/p1790841600000003"
    assert doc.started_at == DAY and doc.captured_at == at(9, 5)
    assert doc.metadata == {"channel": CHANNEL, "day": "2026-10-01"}
    assert result.next_cursor == '{"day": "2026-10-01"}'

    fake.add_user("U2", "Carol Chen")  # a rename: a new run asks again
    later = connector.fetch_since(result.next_cursor, now=at(49), limit=5)
    [next_day] = later.documents
    assert [(s.speaker, s.text) for s in next_day.segments] == [("Carol Chen", "Next day.")]
    assert later.next_cursor == '{"day": "2026-10-02"}'


def test_a_day_is_read_only_once_it_has_settled() -> None:
    fake = workspace()
    fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
    connector = SlackChannelConnector(fake.client(), CHANNEL)
    early = connector.fetch_since(None, now=at(24, 59), limit=5)
    assert early.documents == [] and early.next_cursor == '{"day": "2026-09-30"}'
    settled = connector.fetch_since(early.next_cursor, now=at(25), limit=5)
    [doc] = settled.documents
    assert doc.metadata["day"] == "2026-10-01"


def test_a_reply_after_the_harvest_is_not_read_and_one_before_it_is() -> None:
    fake = workspace()
    first = fake.say(CHANNEL, "U1", "Late thread.", at(23, 50))
    fake.say(CHANNEL, "U2", "Reply after midnight.", at(24, 10), thread=first)
    connector = SlackChannelConnector(fake.client(), CHANNEL)
    result = connector.fetch_since(None, now=at(25), limit=5)
    [doc] = result.documents
    assert [s.text for s in doc.segments] == ["Late thread.", "Reply after midnight."]
    assert doc.metadata["day"] == "2026-10-01" and doc.captured_at == at(24, 10)

    fake.say(CHANNEL, "U2", "Too late.", at(30), thread=first)
    later = connector.fetch_since(result.next_cursor, now=at(49), limit=5)
    assert later.documents == [] and later.next_cursor == '{"day": "2026-10-02"}'


def test_bot_and_system_messages_are_never_harvested() -> None:  # Review Focus 3
    def noisy(fake: FakeSlack) -> None:
        fake.say(CHANNEL, "U9", "deploy finished", at(10), bot_id="B9")
        fake.say(CHANNEL, "U9", "deploy started", at(10, 1))  # a bot user, no bot_id
        fake.say(
            CHANNEL, None, "integration says hi", at(10, 2), subtype="bot_message", bot_id="B8"
        )
        fake.say(CHANNEL, "U2", "joined", at(10, 3), subtype="channel_join")
        # The app's own reply.
        fake.say(CHANNEL, fake.bot_user_id, "The billing service deploys on Tuesday.", at(10, 4))
        fake.say(CHANNEL, "U1", "   ", at(10, 5))
        # A human user's id on a message an app posted: its bot_id alone drops it.
        fake.say(CHANNEL, "U2", "relayed by a workflow", at(10, 6), bot_id="B7")
        # No user, and nothing else that marks a bot: the no-user check alone drops it.
        fake.say(CHANNEL, None, "anonymous words", at(10, 7))
        # A human's words in an event that is no message: the type check alone drops it.
        fake.say(CHANNEL, "U1", "typed otherwise", at(10, 8))
        fake.channels[CHANNEL][-1]["type"] = "reaction"

    fake = workspace()
    fake.say(CHANNEL, "U1", "Rollbacks need two approvals.", at(9))
    noisy(fake)
    [doc] = fetch(fake).documents
    assert len(doc.segments) == 1
    words = (
        "deploy finished",
        "deploy started",
        "says hi",
        "joined",
        "billing",
        "workflow",
        "anonymous",
        "otherwise",
    )
    harvested = any(word in s.text for s in doc.segments for word in words)
    assert not harvested

    quiet = workspace()
    noisy(quiet)
    result = fetch(quiet)
    assert result.documents == [] and result.next_cursor == '{"day": "2026-10-01"}'


def test_slack_markup_is_read_as_plain_text() -> None:
    text = (
        "hi <@U1> and <@U2|bob> and <@U3>, see <#C1|general> <#C2> <!here> <!channel> "
        "<!subteam^S1|@oncall> <https://x.test/a|the doc> <https://x.test/b> "
        "<https://x.test/c|https://x.test/c> 1 &lt; 2 &amp;&amp; 3 &gt; 2 &amp;lt;"
    )
    assert slack_plain(text) == (
        "hi [REDACTED:name] and [REDACTED:name] and [REDACTED:name], see #channel #channel "
        "@here @channel @group the doc (https://x.test/a) https://x.test/b https://x.test/c "
        "1 < 2 && 3 > 2 &lt;"
    )
    # Ruling RF1-1: no mention's label survives.
    labelled = any(word in slack_plain(text) for word in ("bob", "general", "oncall"))
    assert not labelled
    assert slack_plain("<!date^1790841600^{date}|Oct 1>") == "Oct 1"
    assert slack_plain("<!everyone>") == "@everyone"


def test_a_mentioned_name_reaches_no_prompt() -> None:  # controller ruling RF1-1
    fake = workspace()
    fake.add_user("U6", "Dana Lee", display_name="dokafor")
    fake.users["U6"]["profile"]["real_name"] = "Danielle Okafor"
    # U8 is unknown to the fake: users.info answers user_not_found.
    fake.say(
        CHANNEL,
        "U1",
        "Rollbacks need two approvals from <@U6>, <@U6|Dana> and <@U8|Quillon>, as Danielle "
        "Okafor and dokafor said.",
        at(9),
    )
    [doc] = fetch(fake).documents
    assert [s.text for s in doc.segments] == [
        "Rollbacks need two approvals from [REDACTED:name], [REDACTED:name] and "
        "[REDACTED:name], as Danielle Okafor and dokafor said."
    ]
    assert set(doc.participants) == {
        "Priya Shah",
        "priya",
        "Dana Lee",
        "Danielle Okafor",
        "dokafor",
    }
    extract, screen = RecordingCompleter(OfflineCompleter()), RecordingCompleter(OfflineCompleter())
    result = run_team_document(
        doc,
        roles=team_roles(extract=extract, screen=screen),
        config=PipelineConfig(),
        scope=Scope.parse("team:platform"),
        harvester_id="source:chat",
        fallback_name="chat",
        persons=speaker_persons(),
        now=at(25),
    )
    assert len(result.candidates) == 1
    names = ("dana", "danielle", "okafor", "dokafor", "quillon")
    told = any(
        leaks(name, p.casefold()) for name in names for p in [*extract.prompts, *screen.prompts]
    )
    told = told or any(name in c.core.claim.casefold() for name in names for c in result.candidates)
    assert not told


def test_every_pattern_meets_its_hostile_input() -> None:  # ruling R7-1; no timing is asserted
    assert slack_channel.SLACK_TOKEN.pattern == r"<([^<>]*)>"
    assert slack_channel.CHANNEL_ID.pattern == r"[CG][A-Z0-9]{2,20}"
    assert slack_channel.MENTION_ID.pattern == r"[UW][A-Z0-9]{1,20}"
    assert slack_plain("<" * 100_000) == "<" * 100_000
    assert slack_plain("<@" * 50_000) == "<@" * 50_000
    assert slack_channel.CHANNEL_ID.fullmatch("C" + "A" * 100_000) is None
    assert slack_channel.MENTION_ID.fullmatch("U" + "A" * 100_000) is None
    assert slack_channel.MENTION_ID.fullmatch("W0" * 50_000) is None


def test_a_hostile_day_is_built_in_bounded_work() -> None:  # ruling RF4-1; no timing is asserted
    fake = workspace()
    fake.add_user("U5", "A" + "!" * 100_000 + "a", display_name=" " * 100_000 + "B" * 100_000)
    for i in range(5_000):
        fake.say(CHANNEL, "U5", "<" * 200 + "<@U5>" * 100, at(9) + timedelta(seconds=i))
    [doc] = fetch(fake).documents
    assert len(doc.segments) == 5_000  # exactly MAX_SEGMENTS: built, not refused
    assert doc.segments[0].text == "<" * 200 + "[REDACTED:name]" * 100
    name = ("A" + "!" * 100_000)[:SPEAKER_NAME_MAX]
    assert {s.speaker for s in doc.segments} == {name}
    # Every name is cut where it enters, before it is a speaker or a participant.
    assert set(doc.participants) == {name, "B" * SPEAKER_NAME_MAX}
    # The author once; its mention answered from the run's cache.
    assert methods(fake).count("users.info") == 1


def test_a_flood_of_mentions_never_stops_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Major, round fable-2; rulings RF5-2 and RF6-1
    text = (
        "Rollbacks need two approvals "
        + " ".join(f"<@U{n:07d}>" for n in range(1, 501))
        + " <@../x>"
    )

    def said() -> FakeSlack:
        # None of U0000001..U0000500 is known: each users.info answers user_not_found.
        fake = workspace()
        fake.say(CHANNEL, "U1", text, at(9))
        return fake

    fake = said()
    result = fetch(fake)  # fake.client()'s sleep raises: no wait is needed
    assert result.documents == [] and result.ignored == 1
    assert result.next_cursor == '{"day": "2026-10-01"}'  # 501 users: skipped, not stopped
    assert looked_up(fake) == ["U1"]

    monkeypatch.setattr(slack_channel, "MAX_USERS_PER_DAY", 1_000)
    fake = said()
    [doc] = fetch(fake).documents
    # The author and every id mentioned, each once: no run count leaves one unread.
    assert methods(fake).count("users.info") == 501
    asked = any("../x" in str(form) for method, form in fake.calls if method == "users.info")
    assert not asked
    assert doc.segments[0].text.count("[REDACTED:name]") == 501
    assert hasattr(slack_channel, "MAX_MENTION_LOOKUPS") is False


def test_empty_days_move_the_cursor_within_bounds() -> None:
    fake = workspace()
    result = fetch(fake, backfill_days=3)
    assert result.documents == [] and result.next_cursor == '{"day": "2026-10-01"}'
    assert methods(fake).count("conversations.history") == 4

    fake = workspace()
    connector = SlackChannelConnector(fake.client(), CHANNEL)
    result = connector.fetch_since(cursor("2026-07-01"), now=at(25), limit=5)
    assert methods(fake).count("conversations.history") == 31
    assert result.next_cursor == '{"day": "2026-08-01"}'

    fake = workspace()
    connector = SlackChannelConnector(fake.client(), CHANNEL)
    result = connector.fetch_since(cursor("2026-10-01"), now=at(25), limit=5)
    assert result.documents == [] and result.next_cursor == cursor("2026-10-01")
    assert "conversations.history" not in methods(fake)

    for bad in ("nonsense", "[]", '{"day": 1}', '{"day": "20261001"}', '{"days": "2026-10-01"}'):
        with pytest.raises(ConnectorError) as raised:
            connector.fetch_since(bad, now=at(25), limit=5)
        assert str(raised.value) == "slack:cursor"


def test_the_limit_resumes_and_a_refetch_serves_the_same_first_documents() -> None:
    fake = workspace()
    for day in (-2, -1, 0):
        fake.say(CHANNEL, "U1", f"Rollbacks need two approvals, day {day}.", at(24 * day + 9))
    two = fetch(fake, limit=2, backfill_days=2)
    assert [d.metadata["day"] for d in two.documents] == ["2026-09-29", "2026-09-30"]
    assert two.next_cursor == '{"day": "2026-09-30"}'
    one = fetch(fake, limit=1, backfill_days=2)
    assert [d.metadata["day"] for d in one.documents] == ["2026-09-29"]
    assert one.next_cursor == '{"day": "2026-09-29"}'
    assert one.documents[0].link == two.documents[0].link
    rest = SlackChannelConnector(fake.client(), CHANNEL).fetch_since(
        two.next_cursor, now=at(25), limit=5
    )
    assert [d.metadata["day"] for d in rest.documents] == ["2026-10-01"]


def test_rate_limits_are_waited_out_then_fail_the_source() -> None:  # Review Focus 5
    fake = workspace()
    fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
    slept: list[float] = []
    fake.fail["conversations.history"] = [limited("2")]
    connector = SlackChannelConnector(fake.client(sleep=slept.append), CHANNEL)
    [doc] = connector.fetch_since(None, now=at(25), limit=5).documents
    assert doc.metadata["day"] == "2026-10-01" and slept == [2]

    slept2: list[float] = []
    fake.fail["conversations.history"] = [limited() for _ in range(6)]
    connector = SlackChannelConnector(fake.client(sleep=slept2.append), CHANNEL)
    with pytest.raises(ConnectorError) as raised:
        connector.fetch_since(None, now=at(25), limit=5)
    assert str(raised.value) == "slack:conversations.history:ratelimited"
    assert slept2 == [30] * 5

    # Waits are per run: the fetches that share one `now`.
    fake = workspace()
    fake.say(CHANNEL, "U1", "Rollbacks need two approvals.", at(-15))  # 09-30
    fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
    slept3: list[float] = []
    connector = SlackChannelConnector(fake.client(sleep=slept3.append), CHANNEL, backfill_days=1)
    fake.fail["conversations.history"] = [limited() for _ in range(4)]
    first = connector.fetch_since(None, now=at(25), limit=1)
    assert [d.metadata["day"] for d in first.documents] == ["2026-09-30"]
    assert len(slept3) == 4
    fake.fail["conversations.history"] = [limited() for _ in range(4)]
    with pytest.raises(ConnectorError) as raised:
        connector.fetch_since(first.next_cursor, now=at(25), limit=1)  # the same run
    assert str(raised.value) == "slack:conversations.history:ratelimited"
    assert len(slept3) == MAX_WAITS
    # A new run: it waits out the two 429s left and serves the day.
    later = connector.fetch_since(first.next_cursor, now=at(26), limit=1)
    assert [d.metadata["day"] for d in later.documents] == ["2026-10-01"]
    assert len(slept3) == MAX_WAITS + 2


def test_a_rate_limit_after_a_built_day_keeps_that_day() -> None:  # ruling RF5-1, Review Focus 5
    def said(*, earlier: bool = True) -> FakeSlack:
        fake = workspace()
        if earlier:
            fake.say(
                CHANNEL,
                "U1",
                "Rollbacks need two approvals before the release branch is cut.",
                at(-15),
            )  # 09-30, no thread
        first = fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
        fake.say(CHANNEL, "U2", "Agreed.", at(9, 5), thread=first)  # 10-01, one thread
        fake.fail["conversations.replies"] = [limited() for _ in range(6)]
        return fake

    fake = said()
    slept: list[float] = []
    connector = SlackChannelConnector(fake.client(sleep=slept.append), CHANNEL, backfill_days=1)
    result = connector.fetch_since(None, now=at(25), limit=5)
    [doc] = result.documents
    assert doc.metadata["day"] == "2026-09-30"
    assert result.next_cursor == '{"day": "2026-09-30"}'
    assert slept == [30] * 5
    asked = len(fake.calls)
    with pytest.raises(ConnectorError) as raised:
        connector.fetch_since(result.next_cursor, now=at(25), limit=5)
    assert str(raised.value) == "slack:conversations.replies:ratelimited"
    assert len(fake.calls) == asked  # no Slack call
    # The kept error is the run's at that cursor alone: another cursor reads as usual.
    again = connector.fetch_since(None, now=at(25), limit=1)
    assert [d.metadata["day"] for d in again.documents] == ["2026-09-30"]

    fake = said()
    sleeps: list[float] = []
    connector = SlackChannelConnector(fake.client(sleep=sleeps.append), CHANNEL, backfill_days=1)
    store = team_store(FakeClock())
    config = source_config()
    opted_in(store, config)

    def harvested(now: datetime) -> SourceRun:
        return harvest_source(
            store,
            config,
            connector,
            models=MODELS,
            roles=team_roles(),
            pipeline=PipelineConfig(),
            graph=graph_of(store),
            now=now,
        )

    run = harvested(at(25))
    failed = "source:ConnectorError:slack:conversations.replies:ratelimited"  # I-2
    assert run.documents == 1 and run.stopped == failed
    assert stored_cursor(store) == '{"day": "2026-09-30"}'
    state = store.get_source_state("standup")
    assert state is not None and state.paused == failed and state.failures == 1
    run = harvested(at(26))  # the six 429s spent
    assert run.stopped is None and run.documents == 1
    assert stored_cursor(store) == '{"day": "2026-10-01"}'  # it started at 10-01

    # With no day built first, the failure raises: no partial result.
    fake = said(earlier=False)
    connector = SlackChannelConnector(fake.client(sleep=[].append), CHANNEL, backfill_days=1)
    with pytest.raises(ConnectorError) as raised:
        connector.fetch_since(None, now=at(25), limit=5)
    assert str(raised.value) == "slack:conversations.replies:ratelimited"


def test_a_day_is_captured_no_later_than_the_harvest() -> None:
    fake = workspace()
    first = fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
    # A reply whose time is past the harvest's `now` (a clock skewed, or a fake's own).
    fake.say(CHANNEL, "U2", "Agreed.", at(30), thread=first)
    [doc] = fetch(fake, now=at(25)).documents
    assert len(doc.segments) == 2 and doc.captured_at == at(25)


def test_only_a_thread_parent_has_its_replies_read() -> None:
    fake = workspace()
    fake.say(CHANNEL, "U1", "We deploy on Tuesday.", at(9))
    # A reply count on a message that names no thread of its own starts no thread read.
    fake.channels[CHANNEL][-1]["reply_count"] = 1
    [doc] = fetch(fake).documents
    assert len(doc.segments) == 1
    assert "conversations.replies" not in methods(fake)


def test_a_days_users_are_its_own_not_the_runs(monkeypatch: pytest.MonkeyPatch) -> None:  # RF5-2
    monkeypatch.setattr(slack_channel, "MAX_USERS_PER_DAY", 3)
    fake = workspace()
    fake.add_user("U6", "Dana Lee")
    fake.add_user("U7", "Erin Moss")
    fake.say(CHANNEL, "U1", "Rollbacks need <@U2> and <@U6>.", at(-15))  # 09-30: 3 users
    # 10-01, in the same run: 4 users, though the run already knows three of them.
    fake.say(CHANNEL, "U1", "Rollbacks need <@U2>, <@U6> and <@U7>.", at(9))
    result = fetch(fake, backfill_days=1)
    assert [d.metadata["day"] for d in result.documents] == ["2026-09-30"]
    assert result.ignored == 1 and result.next_cursor == '{"day": "2026-10-01"}'


def test_an_author_past_the_users_cap_is_never_looked_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # RF5-2: the author is counted before its own lookup
    monkeypatch.setattr(slack_channel, "MAX_USERS_PER_DAY", 2)
    fake = workspace()
    fake.add_user("U6", "Dana Lee")
    # History is read newest first: U1 and its mention U6 are the day's two users, then the
    # earlier message's author U2 is the third.
    fake.say(CHANNEL, "U2", "Standup moved to 10.", at(8))
    fake.say(CHANNEL, "U1", "Rollbacks need <@U6>.", at(9))
    result = fetch(fake)
    assert result.documents == [] and result.ignored == 1
    assert looked_up(fake) == ["U1", "U6"]


def test_a_capped_read_that_reports_more_only_by_has_more_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # ruling RF6-1: `has_more` alone still means more
    monkeypatch.setattr(slack_channel, "PAGE", 2)
    monkeypatch.setattr(slack_channel, "MAX_PAGES", 2)
    fake = workspace()
    for i in range(5):
        fake.say(CHANNEL, "U1", f"Rollbacks need two approvals, message {i}.", at(9, i))

    def handler(request: httpx.Request) -> httpx.Response:
        """FakeSlack's answer, with the cursor dropped from every history page after the
        first, so a page that has more says so by `has_more` alone."""
        response = fake.handler(request)
        method = request.url.path.rsplit("/", 1)[-1]
        if method != "conversations.history" or b"cursor=" not in request.content:
            return response
        answer = json.loads(response.content)
        answer["response_metadata"] = {"next_cursor": ""}
        return httpx.Response(200, content=json.dumps(answer))

    def client() -> SlackClient:
        return SlackClient(fake.token, client=httpx.Client(transport=httpx.MockTransport(handler)))

    connector = SlackChannelConnector(client(), CHANNEL)
    result = connector.fetch_since(None, now=at(25), limit=5)
    assert result.documents == [] and result.ignored == 1  # the second page, the last, has more
    assert result.next_cursor == '{"day": "2026-10-01"}'

    # Before the last page, `has_more` with no cursor to follow is a bad answer.
    monkeypatch.setattr(slack_channel, "MAX_PAGES", 3)
    with pytest.raises(ConnectorError) as raised:
        SlackChannelConnector(client(), CHANNEL).fetch_since(None, now=at(25), limit=5)
    assert str(raised.value) == "slack:conversations.history:bad_response"


def _next_day(fake: FakeSlack) -> None:
    fake.say(CHANNEL, "U2", "Hotfixes are cut from the release branch.", at(33))  # 10-02


def test_a_day_past_a_call_cap_is_skipped_and_the_next_served(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # controller ruling RF5-2, Review Focus 5
    assert (slack_channel.MAX_THREADS_PER_DAY, slack_channel.MAX_USERS_PER_DAY) == (50, 100)

    with monkeypatch.context() as patched:
        patched.setattr(slack_channel, "MAX_THREADS_PER_DAY", 2)
        fake = workspace()
        for i in range(3):
            first = fake.say(CHANNEL, "U1", f"Rollbacks need two approvals, thread {i}.", at(9 + i))
            fake.say(CHANNEL, "U2", "Agreed.", at(9 + i, 5), thread=first)
        _next_day(fake)
        run, store = harvest(fake, now=at(49), backfill_days=1)
        assert run.stopped is None and run.documents == 1 and run.ignored == 1
        assert stored_cursor(store) == '{"day": "2026-10-02"}'
        assert methods(fake).count("conversations.replies") == 2  # the third never asked
        harvested_10_01 = any("Rollbacks" in claim for claim in claims(store))
        assert not harvested_10_01
        assert SKIPPED in caplog.text
        told = any(w in caplog.text for w in ("Rollbacks", "U1"))
        assert not told

    # Users, at the real cap: U1 and 100 mentioned ids are 101 users.
    fake = workspace()
    mentions = " ".join(f"<@U{n:07d}>" for n in range(1, 101))
    fake.say(CHANNEL, "U1", "Rollbacks need " + mentions, at(9))
    _next_day(fake)
    run, store = harvest(fake, now=at(49), backfill_days=1)
    assert run.stopped is None and run.documents == 1 and run.ignored == 1
    assert stored_cursor(store) == '{"day": "2026-10-02"}'
    assert looked_up(fake) == ["U1", "U2"]  # no mention looked up

    # 100 users, at the cap: the day is served.
    fake = workspace()
    mentions = " ".join(f"<@U{n:07d}>" for n in range(1, 100))
    fake.say(CHANNEL, "U1", "Rollbacks need " + mentions, at(9))
    _next_day(fake)
    run, _ = harvest(fake, now=at(49), backfill_days=1)
    assert run.stopped is None and run.documents == 2 and run.ignored == 0


def test_a_day_past_its_page_cap_is_skipped_and_the_next_served(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # controller ruling RF6-1, Review Focus 5
    monkeypatch.setattr(slack_channel, "PAGE", 2)
    monkeypatch.setattr(slack_channel, "MAX_PAGES", 2)

    # History: PAGE * MAX_PAGES + 1 messages.
    fake = workspace()
    for i in range(5):
        fake.say(CHANNEL, "U1", f"Rollbacks need two approvals, message {i}.", at(9, i))
    _next_day(fake)
    run, store = harvest(fake, now=at(49), backfill_days=1)
    assert run.stopped is None and run.documents == 1 and run.ignored == 1
    assert stored_cursor(store) == '{"day": "2026-10-02"}'
    # Two for 10-01, none past the cap, one for 10-02.
    assert methods(fake).count("conversations.history") == 3
    harvested_10_01 = any("Rollbacks" in claim for claim in claims(store))
    assert not harvested_10_01
    assert SKIPPED in caplog.text

    # Replies: five messages in one thread are three replies pages, one more than MAX_PAGES.
    fake = workspace()
    first = fake.say(CHANNEL, "U1", "Rollbacks need two approvals.", at(9))
    for i in range(4):
        fake.say(CHANNEL, "U2", f"Agreed, {i}.", at(9, 5 + i), thread=first)
    _next_day(fake)
    run, store = harvest(fake, now=at(49), backfill_days=1)
    assert run.stopped is None and run.documents == 1 and run.ignored == 1
    assert stored_cursor(store) == '{"day": "2026-10-02"}'
    assert methods(fake).count("conversations.replies") == 2
    harvested_10_01 = any("Rollbacks" in claim for claim in claims(store))
    assert not harvested_10_01

    # At the cap: PAGE * MAX_PAGES messages; the second page names no cursor.
    fake = workspace()
    for i in range(4):
        fake.say(CHANNEL, "U1", f"Rollbacks need two approvals, message {i}.", at(9, i))
    _next_day(fake)
    run, _ = harvest(fake, now=at(49), backfill_days=1)
    assert run.stopped is None and run.documents == 2 and run.ignored == 0


def test_a_slack_failure_names_the_method_and_the_word() -> None:
    fake = workspace()
    connector = SlackChannelConnector(fake.client(), "C0GONE")
    with pytest.raises(ConnectorError) as raised:
        connector.fetch_since(None, now=at(25), limit=5)
    assert str(raised.value) == "slack:conversations.history:channel_not_found"

    fake.say(CHANNEL, "U404", "Rollbacks need two approvals.", at(9))
    [doc] = fetch(fake).documents
    assert [(s.speaker, s.slack_user) for s in doc.segments] == [(None, "U404")]

    # Final review M-5: linked, the nameless author is still its person's.
    [p3] = [p for p in speaker_persons() if p.person_id == "p3"]
    p3_linked, _ = link_slack(p3, [], "U404", now=DAY)
    persons = [p3_linked if p.person_id == "p3" else p for p in speaker_persons()]
    result = run_team_document(
        doc,
        roles=team_roles(),
        config=PipelineConfig(),
        scope=Scope.parse("team:platform"),
        harvester_id="source:chat",
        fallback_name="chat",
        persons=persons,
        now=at(49),
    )
    assert [c.core.author.person_id for c in result.candidates] == ["p3"]


def test_a_renamed_member_is_never_attributed_as_a_colleague() -> None:  # ruling R2-1
    fake = workspace()
    # An unlinked member who renamed themselves to p3's confirmed speaker name.
    fake.add_user("U7", "Carol C.")
    fake.say(CHANNEL, "U7", "Rollbacks need two approvals, Carol.", at(9))
    fake.say(CHANNEL, "U2", "Hotfixes are cut from release.", at(33))
    [p3] = [p for p in speaker_persons() if p.person_id == "p3"]
    p3_linked, _ = link_slack(p3, [], "U2", now=DAY)
    persons = [p3_linked if p.person_id == "p3" else p for p in speaker_persons()]
    extract = RecordingCompleter(OfflineCompleter())

    def run(doc: Document, persons: list[Person]) -> Any:
        return run_team_document(
            doc,
            roles=team_roles(extract=extract),
            config=PipelineConfig(),
            scope=Scope.parse("team:platform"),
            harvester_id="source:chat",
            fallback_name="chat",
            persons=persons,
            now=at(49),
        )

    connector = SlackChannelConnector(fake.client(), CHANNEL)
    first = connector.fetch_since(None, now=at(25), limit=5)
    [day1] = first.documents
    # U7 is not p3, whatever its name.
    assert [c.core.author.person_id for c in run(day1, persons).candidates] == [None]
    masked = not any(leaks("Carol", p) for p in extract.prompts)
    assert masked
    [day2] = connector.fetch_since(first.next_cursor, now=at(49), limit=5).documents
    assert [
        (c.core.author.person_id, c.core.author.display_name) for c in run(day2, persons).candidates
    ] == [("p3", p3.display_name)]
    # A confirmed name never links a Slack author.
    assert [c.core.author.person_id for c in run(day2, speaker_persons()).candidates] == [None]


def test_build_slack_reads_its_options_and_the_token_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = workspace()
    errors: list[ConnectorError] = []

    def refused(options: dict[str, str], **kw: Any) -> str:
        with pytest.raises(ConnectorError) as raised:
            build_slack(source_config(connector="slack", options=options), client=fake.http(), **kw)
        errors.append(raised.value)
        return str(raised.value)

    channel = {"channel": CHANNEL}
    monkeypatch.setenv("HIVEWISE_SLACK_BOT_TOKEN", fake.token)
    connector = build_slack(source_config(connector="slack", options=channel), client=fake.http())
    assert connector.name == "slack"
    assert (
        build_slack(
            source_config(connector="slack", options={**channel, "backfill_days": "90"}),
            client=fake.http(),
        ).name
        == "slack"
    )
    for options in ({}, {"channel": "general"}, {"channel": CHANNEL + "\n"}):
        assert refused(options) == "slack:channel"
    for days in ("91", "x", "0091", "9" * 5000, "", "-1", "١"):
        assert refused({**channel, "backfill_days": days}) == "slack:backfill_days"
    assert refused({**channel, "chanel": "x"}) == "slack:option"
    assert fake.calls == []  # building makes no Slack call

    monkeypatch.delenv("HIVEWISE_SLACK_BOT_TOKEN")
    # Final review I-2: a fixed word, never the variable a config names.
    assert refused(channel) == "slack:token_unset"
    monkeypatch.delenv("OTHER", raising=False)
    assert refused({**channel, "token_env": "OTHER"}) == "slack:token_unset"
    assert refused(channel, slack=SlackConfig(bot_token_env="OTHER")) == "slack:token_unset"
    monkeypatch.setenv("OTHER", fake.token)
    config = source_config(connector="slack", options=channel)
    built = build_slack(config, slack=SlackConfig(bot_token_env="OTHER"), client=fake.http())
    assert built.name == "slack"
    told = [fake.token in str(error) for error in errors]
    assert not any(told)


def test_one_failing_message_never_stops_the_source(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # ruling R9-2
    fake = workspace()
    fake.say(
        CHANNEL,
        "U1",
        "Rollbacks need two approvals before the release branch is cut on Monday.",
        at(9),
    )
    fake.say(CHANNEL, "U2", "The offsite is in Lisbon this year.", at(10))
    real = slack_channel.slack_plain

    def failing(when: Callable[[str], bool]) -> Callable[[str], str]:
        def plain(text: str) -> str:
            if when(text):
                raise RuntimeError("Lisbon")
            return real(text)

        return plain

    monkeypatch.setattr(slack_channel, "slack_plain", failing(lambda text: "Lisbon" in text))
    result = fetch(fake)
    [doc] = result.documents
    assert [s.slack_user for s in doc.segments] == ["U1"]
    assert result.ignored == 1 and result.next_cursor == '{"day": "2026-10-01"}'

    run, store = harvest(fake, now=at(25))
    assert run.stopped is None and run.documents == 1
    assert stored_cursor(store) == '{"day": "2026-10-01"}'
    assert "RuntimeError" in caplog.text
    told = any(word in caplog.text for word in ("Lisbon", "offsite", "U2"))
    assert not told

    monkeypatch.setattr(slack_channel, "slack_plain", failing(lambda text: True))
    result = fetch(fake)
    assert result.documents == [] and result.ignored == 2
    assert result.next_cursor == '{"day": "2026-10-01"}'


def test_a_day_past_a_bound_is_skipped_and_the_next_served(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:  # ruling RF3-1
    monkeypatch.setattr(bounds, "MAX_SEGMENTS", 2)
    fake = workspace()
    fake.say(CHANNEL, "U1", "Rollbacks need two approvals.", at(9))
    fake.say(CHANNEL, "U2", "Agreed.", at(10))
    fake.say(CHANNEL, "U1", "The offsite is in Lisbon this year.", at(11))
    fake.say(CHANNEL, "U2", "Next day.", at(33))
    result = fetch(fake, now=at(49), backfill_days=1)
    [doc] = result.documents
    assert doc.metadata["day"] == "2026-10-02"
    assert result.ignored == 1 and result.next_cursor == '{"day": "2026-10-02"}'
    assert SKIPPED in caplog.text
    told = any(w in caplog.text for w in ("Lisbon", "Rollbacks", "U1"))
    assert not told

    monkeypatch.setattr(bounds, "MAX_SEGMENTS", 5_000)
    monkeypatch.setattr(bounds, "MAX_SPEAKERS", 1)
    result = fetch(fake, now=at(49), backfill_days=1)
    [doc] = result.documents  # 10-01 has two authors; 10-02 one
    assert doc.metadata["day"] == "2026-10-02" and result.ignored == 1


def test_a_nul_in_a_slack_message_is_removed_and_the_source_moves_on() -> None:  # R8-1, RF2-1
    fake = workspace()
    # The fake's JSON carries each lone surrogate as a "\ud83d" escape, which the client's
    # json.loads turns back into one.
    fake.add_user("U3", "Dana\x00 Lee\ud83d")
    fake.say(
        CHANNEL,
        "U3",
        "We deploy\x00 on Tuesday\ud83d at nine for the platform team every week.",
        at(9),
    )
    run, store = harvest(fake, now=at(25))
    assert run.stopped is None and run.queued == 1
    assert stored_cursor(store) == '{"day": "2026-10-01"}'
    [c] = store.list_candidates(None, harvester_ids=["source:standup"])
    assert c.core.author.display_name == "Dana Lee�"
    nul = "\x00" in c.core.claim or "\\u0000" in c.model_dump_json()
    assert not nul
    c.core.claim.encode("utf-8")
    c.model_dump_json().encode("utf-8")
