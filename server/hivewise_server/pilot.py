"""The live pilot's measure of D18: "A teammate's question in Slack gets a cited answer
harvested from someone else's session within one day of that session".

Read from the `slack_answer` audit rows a posted Slack answer writes, one per citation shown,
and from the cited items as stored now. Nothing new is stored, no person record and no Slack
link is read, and the result holds ids' counts and times only, never an item's text.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from hivewise_core.config import load_config
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import INGEST_READER
from hivewise_core.privacy.pipeline import SESSION_SOURCE
from hivewise_core.schema import Item
from hivewise_core.store import Store
from hivewise_postgres import open_pg_store
from hivewise_server.slack.answering import SLACK_ANSWER

SUITE = "pilot-d18"
ONE_DAY = timedelta(days=1)
NOT_THE_TEAM_STORE = 'kb pilot needs [store] adapter = "postgres"'


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def d18_observed(store: Store, *, since: datetime | None = None) -> dict[str, object]:
    """Whether some `slack_answer` row (from `since`, when given) cites an item harvested from
    someone else's session within one day of that session.

    A row counts when its item is stored now, the item's first source is a `session`, and the
    item's author names a person other than the row's actor (the asker). Its delay is the
    row's time less that source's `captured_at`; it is within one day from zero to one day,
    both included. A disputed or flagged reply writes another action and is never read.

    For a session session-browser summarised, `captured_at` is the summary's time, which is
    at or after the session's end, so the measured delay can be under a day when the real one
    is over: `"observed": true` then meets D18 only when the recorded session end and
    question times are within 24 hours of each other (final review M-1).
    """
    rows = [
        (event, item_id)
        for event in store.query_audit(since=since)
        if event.action == SLACK_ANSWER and (item_id := event.item_id) is not None
    ]
    items: dict[str, Item | None] = {}
    counted = 0
    within: list[tuple[datetime, timedelta]] = []  # (the row's time, its delay)
    for event, item_id in rows:
        if item_id not in items:
            items[item_id] = store.get(item_id, INGEST_READER)
        item = items[item_id]
        if item is None:
            continue
        source = item.core.sources[0]
        author = item.core.author.person_id
        if source.type != SESSION_SOURCE or author is None or author == event.actor:
            continue
        counted += 1
        delay = event.time - source.captured_at
        if timedelta(0) <= delay <= ONE_DAY:
            within.append((event.time, delay))
    best = min((delay for _, delay in within), default=None)
    first = min((time for time, _ in within), default=None)
    return {
        "suite": SUITE,
        "since": None if since is None else since.isoformat(),
        "slack_answers": len(rows),
        "from_someone_elses_session": counted,
        "within_one_day": len(within),
        "best_hours": None if best is None else round(best.total_seconds() / 3600, 2),
        "first_within_one_day_at": None if first is None else _iso(first),
        "observed": len(within) > 0,
    }


def run(directory: Path, *, since: datetime | None = None) -> dict[str, object]:
    """`d18_observed` over the team store whose kb.toml is in `directory`, closed after.

    `ConfigError` for any store adapter but Postgres: the pilot is a team's live server.
    """
    config = load_config(directory)
    if config.store.adapter != "postgres":
        raise ConfigError(NOT_THE_TEAM_STORE)
    store = open_pg_store(config)
    try:
        return d18_observed(store, since=since)
    finally:
        store.close()
