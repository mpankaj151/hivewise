"""The scope graph: who reads which scope, and which scopes are wider or narrower."""

import pytest

from hivewise_core.errors import ConfigError
from hivewise_core.records import Person
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Reader
from hivewise_core.testing.factories import ALICE_PERSON, BOB_PERSON, team_graph


def test_reader_scopes_follow_memberships_and_unknown_person_reads_only_itself() -> None:
    dana = Person(person_id="p4", display_name="Dana", teams=["ops", "infra"])  # no org
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, dana])
    assert g.reader("p1") == Reader(
        person_id="p1", scopes=frozenset({"person:p1", "team:platform", "org:acme"})
    )
    assert g.reader("p4") == Reader(
        person_id="p4", scopes=frozenset({"person:p4", "team:ops", "team:infra"})
    )
    assert g.reader("zed") == Reader(person_id="zed", scopes=frozenset({"person:zed"}))
    assert g.readers_of("org:acme") == frozenset({"p1", "p2"})
    assert g.readers_of("team:platform") == frozenset({"p1"})
    assert g.readers_of("person:p2") == frozenset({"p2"})
    assert g.readers_of("person:zed") == frozenset()  # an unknown person is no reader
    assert g.can_read("p1", "org:acme") and not g.can_read("p1", "team:finance")
    assert g.can_read("zed", "person:zed") and not g.can_read("zed", "org:acme")


def test_extra_scopes_are_read_by_that_person_only() -> None:
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON], extra={"p1": ["person:alice"]})
    assert g.can_read("p1", "person:alice") and not g.can_read("p2", "person:alice")
    assert g.readers_of("person:alice") == frozenset({"p1"})
    assert g.reader("p1").scopes == frozenset(
        {"person:p1", "team:platform", "org:acme", "person:alice"}
    )
    assert not g.is_wider("person:p1", "person:alice")  # extra grants reading, not width


def test_wider_narrower_and_unrelated_teams() -> None:
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON])  # alice platform/acme, bob finance/acme
    assert g.is_wider("org:acme", "team:platform") and g.is_wider("team:platform", "person:p1")
    assert not g.is_wider("team:platform", "team:finance")
    assert not g.is_wider("team:finance", "team:platform")
    assert g.is_wider("org:acme", "person:p2") and not g.is_wider("team:platform", "person:p2")
    assert not g.is_wider("team:platform", "org:acme") and not g.is_wider("person:p1", "org:acme")
    assert not g.is_wider("org:acme", "org:acme") and not g.is_wider("org:beta", "team:platform")
    assert g.related("person:p1") == ["person:p1", "team:platform", "org:acme"]
    assert g.related("team:platform") == ["team:platform", "org:acme", "person:p1"]
    assert g.related("org:acme") == [
        "org:acme",
        "team:finance",
        "team:platform",
        "person:p1",
        "person:p2",
    ]
    assert g.related("person:zed") == ["person:zed"]


def test_wider_lists_teams_then_the_org_and_narrower_teams_then_persons() -> None:
    carol = Person(person_id="p3", display_name="Carol", teams=["web", "platform"], org="acme")
    g = ScopeGraph.from_persons([ALICE_PERSON, BOB_PERSON, carol])
    assert g.wider("person:p3") == ["team:platform", "team:web", "org:acme"]
    assert g.wider("team:web") == ["org:acme"]
    assert g.wider("org:acme") == []
    assert g.narrower("org:acme") == [
        "team:finance",
        "team:platform",
        "team:web",
        "person:p1",
        "person:p2",
        "person:p3",
    ]
    assert g.narrower("team:platform") == ["person:p1", "person:p3"]
    assert g.narrower("person:p1") == []
    assert g.related("team:web") == ["team:web", "org:acme", "person:p3"]


def test_a_team_without_an_org_has_no_wider_scope() -> None:
    dana = Person(person_id="p4", display_name="Dana", teams=["ops"])
    erin = Person(person_id="p5", display_name="Erin", teams=["ops"])
    g = ScopeGraph.from_persons([dana, erin])  # both agree: team ops has no org
    assert g.wider("team:ops") == []
    assert g.related("team:ops") == ["team:ops", "person:p4", "person:p5"]


@pytest.mark.parametrize("other_org", ["beta", None], ids=["two_orgs", "org_and_none"])
def test_persons_who_disagree_on_a_teams_org_are_a_config_error(other_org: str | None) -> None:
    carol = Person(person_id="p3", display_name="Carol", teams=["platform"], org=other_org)
    for persons in ([ALICE_PERSON, carol], [carol, ALICE_PERSON]):
        with pytest.raises(ConfigError, match="team:platform") as excinfo:
            ScopeGraph.from_persons(persons)
        assert str(excinfo.value) == "persons disagree on the org of team:platform"


def test_a_single_person_never_disagrees() -> None:
    solo = Person(person_id="solo", display_name="solo", teams=["platform", "web"])
    g = ScopeGraph.from_persons([solo])
    assert g.readers_of("team:platform") == g.readers_of("team:web") == frozenset({"solo"})


def test_is_admin_reads_the_person_record() -> None:
    root = Person(person_id="p9", display_name="Root", org="acme", admin=True)
    g = ScopeGraph.from_persons([ALICE_PERSON, root])
    assert g.is_admin("p9")
    assert not g.is_admin("p1")
    assert not g.is_admin("zed")


def test_without_removes_a_person_from_every_scope() -> None:
    graph = team_graph().without("p1")
    assert graph.readers_of("team:platform") == {"p3"}
    assert not graph.can_read("p1", "team:platform") and not team_graph().without("p0").is_admin(
        "p0"
    )
    assert team_graph().without("ghost").readers_of("org:acme") == {"p1", "p2", "p3"}


def test_a_removed_person_reads_no_scope_not_even_their_own() -> None:
    graph = team_graph().without("p3")
    assert graph.reader("p3") == Reader(person_id="p3", scopes=frozenset())
    assert not graph.can_read("p3", "person:p3") and graph.readers_of("person:p3") == set()
    assert graph.can_read("p1", "person:p1") and graph.can_read("zed", "person:zed")
    assert not team_graph().without("p1").without("p3").can_read("p1", "person:p1")
