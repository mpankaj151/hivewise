"""The pilot's measure of D18: read from the `slack_answer` audit rows alone, ids and times."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import hivewise_server.pilot
from hivewise_core.config import CONFIG_FILENAME, Config, default_config_toml
from hivewise_core.errors import ConfigError
from hivewise_core.ingest_context import audit
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.schema import Author, Item, Source
from hivewise_core.store import Store
from hivewise_core.testing.factories import ALICE, T0, FakeClock, make_item
from hivewise_server.pilot import d18_observed, run
from hivewise_server.slack.answering import SLACK_ANSWER, SLACK_DISPUTED, SLACK_FLAGGED

NOTHING = {
    "suite": "pilot-d18",
    "since": None,
    "slack_answers": 0,
    "from_someone_elses_session": 0,
    "within_one_day": 0,
    "best_hours": None,
    "first_within_one_day_at": None,
    "observed": False,
}


def cited(
    store: Store, item: Item, actor: str, at: datetime, *, action: str = SLACK_ANSWER
) -> None:
    """One audit row as Task 7's `record_answer` writes it for a cited reply."""
    audit(store, action=action, item_id=item.core.id, actor=actor, now=at)


def session_item(
    store: Store, captured: datetime, *, author: Author = ALICE, source_type: str = "session"
) -> Item:
    """An active team:platform item whose one source was captured at `captured`, inserted."""
    source = Source(type=source_type, link="session://s", excerpt=None, captured_at=captured)
    item = make_item(author=author, sources=[source])
    store.insert([item], actor="seed")
    return item


def test_an_answer_from_someone_elses_session_within_a_day_is_observed(
    store: Store, clock: FakeClock
) -> None:
    item = session_item(store, T0)
    cited(store, item, "p3", T0 + timedelta(hours=23))
    assert d18_observed(store) == {
        "suite": "pilot-d18",
        "since": None,
        "slack_answers": 1,
        "from_someone_elses_session": 1,
        "within_one_day": 1,
        "best_hours": 23.0,
        "first_within_one_day_at": (T0 + timedelta(hours=23)).isoformat(),
        "observed": True,
    }


def _no_row(store: Store) -> None:
    pass


def _late(store: Store) -> None:
    cited(store, session_item(store, T0), "p3", T0 + timedelta(hours=25))


def _own(store: Store) -> None:
    cited(store, session_item(store, T0), "p1", T0 + timedelta(hours=1))


def _meeting(store: Store) -> None:
    cited(store, session_item(store, T0, source_type="meeting"), "p3", T0 + timedelta(hours=1))


def _no_person(store: Store) -> None:
    author = Author(person_id=None, display_name="Priya", harvester_id="source:standup")
    cited(store, session_item(store, T0, author=author), "p3", T0 + timedelta(hours=1))


def _forgotten(store: Store) -> None:
    item = session_item(store, T0)
    cited(store, item, "p3", T0 + timedelta(hours=1))
    store.forget(item.core.id, actor="test")


def _before_capture(store: Store) -> None:
    cited(store, session_item(store, T0), "p3", T0 - timedelta(hours=1))


def _disputed(store: Store) -> None:
    cited(store, session_item(store, T0), "p3", T0 + timedelta(hours=1), action=SLACK_DISPUTED)


def _flagged(store: Store) -> None:
    # Task 8's action for a reply whose answer was replaced because a citation is flagged.
    cited(store, session_item(store, T0), "p3", T0 + timedelta(hours=1), action=SLACK_FLAGGED)


@pytest.mark.parametrize(
    ("case", "counts"),
    [
        (_no_row, {}),  # never true on nothing
        (_late, {"slack_answers": 1, "from_someone_elses_session": 1}),
        (_own, {"slack_answers": 1}),
        (_meeting, {"slack_answers": 1}),
        (_no_person, {"slack_answers": 1}),
        (_forgotten, {"slack_answers": 1}),
        (_before_capture, {"slack_answers": 1, "from_someone_elses_session": 1}),
        (_disputed, {}),
        (_flagged, {}),
    ],
    ids=[
        "no-row",
        "late",
        "own",
        "meeting",
        "no-person",
        "forgotten",
        "before-capture",
        "disputed",
        "flagged",
    ],
)
def test_nothing_is_observed_without_such_an_answer(
    store: Store, clock: FakeClock, case: Callable[[Store], None], counts: dict[str, int]
) -> None:
    # Each of these alone leaves observed False, and every count it does not name 0.
    case(store)
    assert d18_observed(store) == NOTHING | counts


def test_exactly_one_day_after_capture_is_within_one_day(store: Store, clock: FakeClock) -> None:
    cited(store, session_item(store, T0), "p3", T0 + timedelta(days=1))
    result = d18_observed(store)
    assert (result["within_one_day"], result["best_hours"], result["observed"]) == (1, 24.0, True)


def test_the_best_and_the_first_are_read_over_every_counted_answer(
    store: Store, clock: FakeClock
) -> None:
    # The quickest answer is not the earliest one; an answer outside the day is neither.
    early = session_item(store, T0)
    quick = session_item(store, T0 + timedelta(hours=10))
    cited(store, early, "p3", T0 + timedelta(hours=6))
    cited(store, quick, "p2", T0 + timedelta(hours=10, minutes=20))
    cited(store, early, "p2", T0 + timedelta(hours=30))
    result = d18_observed(store)
    assert result == NOTHING | {
        "slack_answers": 3,
        "from_someone_elses_session": 3,
        "within_one_day": 2,
        "best_hours": 0.33,
        "first_within_one_day_at": (T0 + timedelta(hours=6)).isoformat(),
        "observed": True,
    }


def test_since_leaves_earlier_answers_out(store: Store, clock: FakeClock) -> None:
    first = session_item(store, T0)
    cited(store, first, "p3", T0 + timedelta(hours=2))
    later = T0 + timedelta(days=7)
    second = session_item(store, later)
    cited(store, second, "p3", later + timedelta(hours=3))
    since = T0 + timedelta(days=3)
    assert d18_observed(store, since=since) == {
        "suite": "pilot-d18",
        "since": since.isoformat(),
        "slack_answers": 1,
        "from_someone_elses_session": 1,
        "within_one_day": 1,
        "best_hours": 3.0,
        "first_within_one_day_at": (later + timedelta(hours=3)).isoformat(),
        "observed": True,
    }
    assert d18_observed(store)["slack_answers"] == 2


def test_the_measure_holds_no_text(store: Store, clock: FakeClock) -> None:
    item = session_item(store, T0)
    cited(store, item, "p3", T0 + timedelta(hours=1))
    line = json.dumps(d18_observed(store))
    leaked = any(text in line for text in (item.core.claim, item.core.sources[0].link))
    assert not leaked


def _kb_dir(tmp_path: Path, adapter: str) -> Path:
    text = default_config_toml()
    assert 'adapter = "sqlite"' in text
    (tmp_path / CONFIG_FILENAME).write_text(
        text.replace('adapter = "sqlite"', f'adapter = "{adapter}"')
    )
    return tmp_path


def test_run_refuses_any_store_but_the_team_one(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as refused:
        run(_kb_dir(tmp_path, "sqlite"))
    assert str(refused.value) == 'kb pilot needs [store] adapter = "postgres"'


def test_run_measures_the_team_store_and_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    store = MemoryStore(FakeEmbedder(16), clock=clock)
    closed: list[bool] = []
    monkeypatch.setattr(store, "close", lambda: closed.append(True))
    opened: list[str] = []

    def open_pg_store(config: Config) -> Store:
        opened.append(config.store.adapter)
        return store

    monkeypatch.setattr(hivewise_server.pilot, "open_pg_store", open_pg_store)
    cited(store, session_item(store, T0), "p3", T0 + timedelta(hours=2))
    since = datetime(2026, 9, 1, tzinfo=UTC)
    result = run(_kb_dir(tmp_path, "postgres"), since=since)
    assert (result["observed"], result["since"], opened, closed) == (
        True,
        since.isoformat(),
        ["postgres"],
        [True],
    )
