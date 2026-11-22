"""Who reads which scope, and which scopes are wider or narrower (spec Identity and scopes)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from hivewise_core.errors import ConfigError
from hivewise_core.records import Person
from hivewise_core.store import Reader


class ScopeGraph:
    """The scope relations person records imply.

    A reader reads their own person scope, every team they belong to and their org, plus any
    `extra` scopes granted to them. An org is wider than its teams and than its members'
    person scopes; a team is wider than its members' person scopes; nothing else is related.
    """

    def __init__(self, persons: Mapping[str, Person], extra: Mapping[str, frozenset[str]]) -> None:
        self._persons = dict(persons)
        self._scopes = {
            pid: frozenset(
                {f"person:{pid}"}
                | {f"team:{t}" for t in p.teams}
                | ({f"org:{p.org}"} if p.org is not None else set())
                | extra.get(pid, frozenset())
            )
            for pid, p in self._persons.items()
        }
        # Ids `without` removed: each reads no scope at all, not even its own person scope.
        self._removed: frozenset[str] = frozenset()

    @classmethod
    def from_persons(
        cls, persons: Iterable[Person], *, extra: Mapping[str, Iterable[str]] | None = None
    ) -> ScopeGraph:
        """The graph of `persons`; ConfigError when two of them put one team in different orgs.

        The error names the team and no person. `extra` maps a person id to scopes that person
        reads beyond their memberships.
        """
        by_id: dict[str, Person] = {}
        team_org: dict[str, str | None] = {}
        for person in persons:
            by_id[person.person_id] = person
            for team in person.teams:
                if team in team_org and team_org[team] != person.org:
                    raise ConfigError(f"persons disagree on the org of team:{team}")
                team_org[team] = person.org
        granted = {pid: frozenset(scopes) for pid, scopes in (extra or {}).items()}
        return cls(by_id, granted)

    def without(self, person_id: str) -> ScopeGraph:
        """The same graph with that person in no scope and no longer known: not an admin, no
        reader of any scope, their own person scope included, and no member making a scope
        wider or narrower. For an unknown id every known person reads as before, and the id
        itself reads nothing (fail closed: an erased person is never a reader)."""
        graph = ScopeGraph({}, {})
        graph._persons = {pid: p for pid, p in self._persons.items() if pid != person_id}
        graph._scopes = {pid: s for pid, s in self._scopes.items() if pid != person_id}
        graph._removed = self._removed | {person_id}
        return graph

    def reader(self, person_id: str) -> Reader:
        """The person's reader; an unknown person reads only their own person scope, and one
        `without` removed reads none."""
        if person_id in self._removed:
            return Reader(person_id=person_id, scopes=frozenset())
        scopes = self._scopes.get(person_id, frozenset({f"person:{person_id}"}))
        return Reader(person_id=person_id, scopes=scopes)

    def readers_of(self, scope: str) -> frozenset[str]:
        """The ids of the known persons who read `scope`."""
        return frozenset(pid for pid, scopes in self._scopes.items() if scope in scopes)

    def can_read(self, person_id: str, scope: str) -> bool:
        return self.reader(person_id).can_read(scope)

    def is_admin(self, person_id: str) -> bool:
        person = self._persons.get(person_id)
        return person is not None and person.admin

    def is_wider(self, a: str, b: str) -> bool:
        a_kind, _, a_id = a.partition(":")
        b_kind, _, b_id = b.partition(":")
        if a_kind == "org" and b_kind == "team":
            return any(b_id in p.teams and p.org == a_id for p in self._persons.values())
        member = self._persons.get(b_id) if b_kind == "person" else None
        if member is None:
            return False
        if a_kind == "org":
            return member.org == a_id
        return a_kind == "team" and a_id in member.teams

    def wider(self, scope: str) -> list[str]:
        """The scopes wider than `scope`: teams (sorted), then the org."""
        return [s for s in [*self._teams(), *self._orgs()] if self.is_wider(s, scope)]

    def narrower(self, scope: str) -> list[str]:
        """The scopes narrower than `scope`: teams (sorted), then persons (sorted)."""
        return [s for s in [*self._teams(), *self._members()] if self.is_wider(scope, s)]

    def related(self, scope: str) -> list[str]:
        """`scope`, then the scopes wider than it, then those narrower, each once."""
        return list(dict.fromkeys([scope, *self.wider(scope), *self.narrower(scope)]))

    def _teams(self) -> list[str]:
        return sorted({f"team:{t}" for p in self._persons.values() for t in p.teams})

    def _orgs(self) -> list[str]:
        return sorted({f"org:{p.org}" for p in self._persons.values() if p.org is not None})

    def _members(self) -> list[str]:
        return sorted(f"person:{pid}" for pid in self._persons)
