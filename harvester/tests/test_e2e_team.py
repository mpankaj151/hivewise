"""The M3a exit, end to end and offline through the kb CLI: two contradicting claims are
disputed and ruled, the ruling is served, voted on and retracted, and the two claims fall
back into a dispute; the device key signs what `kb add` writes and never leaves device.key.
It runs on each store kb.toml can name: the SQLite file and the Postgres team store.
"""

from __future__ import annotations

import base64
import os
import re
import socket
import stat
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from typer.testing import CliRunner

from hivewise_core.classify import ClassifyRole
from hivewise_core.config import load_config
from hivewise_core.keys import key_id_for, load_private_key_pem, public_key_text, verify_core
from hivewise_core.models import Completion, TokenBudget, Usage
from hivewise_core.records import Dispute
from hivewise_core.schema import Item, Kind, LinkType, Status
from hivewise_harvester.cli import _common, app
from hivewise_harvester.keys import DEVICE_KEY_FILENAME
from hivewise_harvester.solo import open_solo

runner = CliRunner()

FIRST = "The cache TTL is 60 seconds."
SECOND = "The cache TTL is 300 seconds."
RULING = "The cache TTL is 120 seconds."
# One `kb search` line: score, status padded to ten, id, claim.
_HIT = re.compile(r"^ *-?\d+\.\d{3}  (\S+) +(\S+)  (.*)$")


def _no_network(*args: object, **kwargs: object) -> None:
    raise AssertionError("the offline team loop opened a network connection")


class _Contradicts:
    """A classify completer that labels every pair it is asked about `contradicts`, at no
    cost: the offline classifier calls every pair unrelated."""

    model_id = "scripted-classify"

    def complete_json(self, prompt: str, schema: dict[str, Any]) -> Completion:
        return Completion(data={"label": "contradicts"}, usage=Usage())


class _Kb:
    """The kb CLI over one directory, keeping every line it prints to stdout or stderr."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.printed: list[str] = []

    def __call__(self, *args: str) -> list[str]:
        """Run `kb ARGS --dir DIR`, which must exit 0 and print nothing to stderr; its stdout
        lines."""
        result = runner.invoke(app, [*args, "--dir", str(self.directory)])
        self.printed.extend([result.stdout, result.stderr])
        assert (result.exit_code, result.stderr) == (0, ""), result.output
        return result.stdout.splitlines()

    def item(self, item_id: str) -> Item:
        solo = open_solo(self.directory)
        try:
            item = solo.store.get(item_id, solo.reader)
        finally:
            solo.store.close()
        assert item is not None, item_id
        return item

    def disputes(self) -> list[Dispute]:
        solo = open_solo(self.directory)
        try:
            return solo.store.list_disputes(open_only=False)
        finally:
            solo.store.close()

    def hits(self, query: str) -> list[tuple[str, str, str]]:
        """What `kb search QUERY` prints: (status, id, claim) per line, best first."""
        found: list[tuple[str, str, str]] = []
        for line in self("search", query):
            match = _HIT.match(line)
            assert match is not None, line
            found.append((match[1], match[2], match[3]))
        return found


def _member_line(item: Item) -> str:
    """The line `kb disputes` prints for a member `kb add` wrote with its defaults."""
    core = item.core
    return (
        f"  {core.id}  {item.status.value}  {core.valid_from.date().isoformat()}  "
        f"manual  manual://kb-add  {core.claim}"
    )


def _key_forms(path: Path) -> dict[str, bytes]:
    """The private key in `path` in each form a leak could take, by a name that is safe to
    print in a failure, since the forms themselves never are."""
    pem = path.read_bytes()
    raw = load_private_key_pem(pem).private_bytes_raw()
    return {
        "pem": pem,
        "pem body": b"".join(pem.splitlines()[1:-1]),
        "pem label": b"PRIVATE KEY",
        "raw": raw,
        "raw base64url": base64.urlsafe_b64encode(raw).rstrip(b"="),
        "raw hex": raw.hex().encode(),
    }


def _team_store_rows() -> dict[str, list[str]]:
    """Every row of items, keys and audit as text, read on the schema DSN adapter_dir set as
    the DSN's user, with no SET ROLE, under the store's own '*' setting: through the store's
    role without it every table reads empty, and a check over the rows would pass on none."""
    tables = ("items", "keys", "audit")
    conn = psycopg.connect(os.environ["HIVEWISE_PG_DSN"], autocommit=True)
    with conn, conn.transaction():
        conn.execute("SELECT set_config('hivewise.scopes', '*', true)")
        return {
            table: [
                str(row[0])
                for row in conn.execute(
                    sql.SQL("SELECT t::text FROM {} t").format(sql.Identifier(table))
                )
            ]
            for table in tables
        }


@pytest.mark.parametrize("adapter_dir", ["sqlite", "postgres"], indirect=True)
def test_two_contradicting_claims_are_disputed_ruled_and_the_ruling_is_served(
    adapter_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = adapter_dir
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    # The binding `_classifier` and `_withdrawal_classifier` read, so `kb add` and `kb retract`
    # classify through it; `kb rule` and `kb feedback` classify nothing.
    monkeypatch.setattr(
        _common,
        "build_classifier",
        lambda config: ClassifyRole(_Contradicts(), TokenBudget("classify", None)),
    )
    kb = _Kb(directory)

    # kb init (adapter_dir ran it) wrote a kb.toml whose classify role is the offline one,
    # and the device key.
    key_path = directory / DEVICE_KEY_FILENAME
    key_id = key_id_for(public_key_text(load_private_key_pem(key_path.read_bytes())))
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    config = load_config(directory)
    assert config.models.classify.provider == "fake"

    # Two claims that contradict: both disputed, in one dispute the solo person owns.
    [added] = kb("add", FIRST)
    first = added.removeprefix("added ")
    [added] = kb("add", SECOND)
    second = added.removeprefix("added ")
    assert added == f"added {second}" and first != second
    [dispute] = kb.disputes()
    assert sorted(dispute.item_ids) == sorted([first, second])
    assert (dispute.scope, dispute.owner, dispute.closed_at) == ("person:solo", "solo", None)
    members = {item_id: kb.item(item_id) for item_id in dispute.item_ids}
    assert {item.status for item in members.values()} == {Status.DISPUTED}
    assert kb("disputes") == [
        f"dispute {dispute.id}  scope person:solo  owner solo",
        *(_member_line(members[item_id]) for item_id in dispute.item_ids),
    ]
    assert sorted(kb.hits("cache TTL")) == sorted(
        [("disputed", first, FIRST), ("disputed", second, SECOND)]
    )

    # The owner rules with a new claim: it supersedes both and is the one live answer.
    [ruled] = kb("rule", dispute.id, "--replace", RULING)
    [closed] = kb.disputes()
    ruling_id = closed.ruling_id
    assert ruling_id is not None and closed.closed_at is not None
    assert ruled == f"ruled {dispute.id}: replace, ruling {ruling_id}, superseded 2"
    ruling = kb.item(ruling_id)
    assert (ruling.status, ruling.core.kind, ruling.core.claim) == (
        Status.ACTIVE,
        Kind.DECISION,
        RULING,
    )
    assert ruling.core.approval is not None and ruling.core.approval.approver == "solo"
    [source] = ruling.core.sources
    assert (source.type, source.link) == ("ruling", f"dispute://{dispute.id}")
    superseded = [link.to_id for link in ruling.links if link.type is LinkType.SUPERSEDES]
    assert sorted(superseded) == sorted([first, second])
    assert {kb.item(item_id).status for item_id in (first, second)} == {Status.SUPERSEDED}
    assert kb.hits("cache TTL") == [("active", ruling_id, RULING)]
    assert kb("disputes") == []

    # One person's "wrong" vote moves the ruling's trust from 0.9 and leaves it active.
    assert kb("feedback", ruling_id, "wrong") == [f"voted {ruling_id}: wrong, trust 0.75, active"]
    voted = kb.item(ruling_id)
    assert (voted.status, voted.trust) == (Status.ACTIVE, 0.75)
    solo = open_solo(directory)
    try:
        [vote] = solo.store.list_votes(ruling_id)
    finally:
        solo.store.close()
    assert (vote.principal.id, vote.principal.kind, vote.value) == ("solo", "human", "wrong")

    # Retracting the ruling restores the two claims, and their re-check disputes them again.
    assert kb("retract", ruling_id) == [
        f"retracted {ruling_id}: 2 links removed, restored {superseded}, rechecked 2, notified 0"
    ]
    assert kb.item(ruling_id).status is Status.RETRACTED
    [again] = [each for each in kb.disputes() if each.closed_at is None]
    assert again.id != dispute.id and sorted(again.item_ids) == sorted([first, second])
    assert (again.scope, again.owner) == ("person:solo", "solo")
    members = {item_id: kb.item(item_id) for item_id in again.item_ids}
    assert {(item.status, item.valid_to) for item in members.values()} == {(Status.DISPUTED, None)}
    assert kb("disputes") == [
        f"dispute {again.id}  scope person:solo  owner solo",
        *(_member_line(members[item_id]) for item_id in again.item_ids),
    ]
    assert sorted(kb.hits("cache TTL")) == sorted(
        [("disputed", first, FIRST), ("disputed", second, SECOND)]
    )

    # One key, this device's (kb init enrolled it in kb.sqlite, the first kb add on the team
    # store): it signed both claims kb add wrote, and not the ruling.
    solo = open_solo(directory)
    try:
        [record] = solo.store.list_keys("solo")
    finally:
        solo.store.close()
    assert record.key_id == key_id
    assert kb("key", "list") == [
        f"{key_id}  kb-cli  enrolled {record.enrolled_at.isoformat()}  "
        "revoked -  compromised-since -"
    ]
    for item in members.values():
        assert item.signer_key_id == key_id and item.signature is not None
        assert verify_core(item.core, item.signature, record.public_key)
    # The ruling is a server-side approval, as written and as it stands now.
    assert (ruling.signature, ruling.signer_key_id) == (None, None)
    retracted = kb.item(ruling_id)
    assert (retracted.signature, retracted.signer_key_id) == (None, None)

    # The private key never left device.key: no output, no other file and no store row holds
    # it. A failure names the form and the file or table, never the key.
    forms = _key_forms(key_path)
    printed = "".join(kb.printed).encode()
    assert printed.strip()
    assert [name for name, form in forms.items() if form in printed] == []
    stored = [path for path in directory.iterdir() if path.is_file() and path != key_path]
    for path in stored:
        content = path.read_bytes()
        assert [name for name, form in forms.items() if form in content] == [], path.name
    if config.store.adapter == "sqlite":
        assert directory / "kb.sqlite" in stored
    else:
        for table, rows in _team_store_rows().items():
            assert rows, table  # each table holds rows, so the check reads something
            content = "\n".join(rows).encode()
            assert [name for name, form in forms.items() if form in content] == [], table
