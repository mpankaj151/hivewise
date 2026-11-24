"""The file layout of an export: safe names, the item file, the record files, each record's
scope directory, the manifest and its MAC, and the hardened reads."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import FrameType

import pytest

from hivewise_core.errors import PortableError
from hivewise_core.memory_store import MemoryStore
from hivewise_core.models import FakeEmbedder
from hivewise_core.portable import layout
from hivewise_core.portable.layout import (
    CLAIM_CLOSE,
    CLAIM_OPEN,
    MANIFEST,
    Homes,
    Manifest,
    file_hashes,
    item_markdown,
    item_paths,
    manifest_mac,
    narrowest,
    parse_item,
    read_manifest,
    read_tree,
    replace_tree,
    safe_name,
    scope_dir,
    snapshot_from,
    tree_files,
    write_tree,
)
from hivewise_core.records import AuditEvent, MessageKind, NoticeKind, OutboxMessage
from hivewise_core.schema import SCHEMA_VERSION, new_item_id
from hivewise_core.store import StoreSnapshot
from hivewise_core.testing.factories import T0, FakeClock, make_item
from hivewise_core.testing.portability import SYNTHETIC_SECRET, seed_everything

# Every path the layout writes, relative to the export's root.
_NAME = r"[A-Za-z0-9_%~-]{1,100}"
_SCOPE = rf"scopes/(?:person|team|org|other)/{_NAME}"
LAYOUT_PATHS = re.compile(
    "|".join(
        [
            rf"{_SCOPE}/items/{_NAME}\.md",
            rf"{_SCOPE}/(?:votes|disputes|needs-review|notices|outbox|source-states|cursors)/{_NAME}\.json",
            rf"{_SCOPE}/audit/[0-9]{{6}}\.jsonl",
            rf"records/(?:persons|keys|tokens|tombstones)/{_NAME}\.json",
            r"records/audit/[0-9]{6}\.jsonl",
            r"records/merge-order\.json",
            r"records/erased\.json",
        ]
    )
)
# A word planted in each damaged text, which no error may quote.
MARKER = "zebrafish"


class _Blocked(Exception):
    """A read that blocked. Not an OSError, so no handler of the code under test takes it."""


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    """Fail, rather than hang, a block that is still running after `seconds` (ruling PF-2)."""

    def expired(signum: int, frame: FrameType | None) -> None:
        raise _Blocked

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _seeded() -> tuple[MemoryStore, StoreSnapshot]:
    clock = FakeClock()
    store = MemoryStore(FakeEmbedder(16), clock=clock)
    seed_everything(store, clock)
    return store, store.snapshot()


def _empty_snapshot(**fields: object) -> StoreSnapshot:
    data: dict[str, object] = {name: [] for name in StoreSnapshot.model_fields}
    data.update(fields)
    return StoreSnapshot.model_validate(data)


def _manifest(files: dict[str, str], kind: str = "operator") -> Manifest:
    return Manifest.model_validate(
        {
            "format": "hivewise-export",
            "layout": 1,
            "kind": kind,
            "created_at": T0,
            "schema_version": SCHEMA_VERSION,
            "counts": {"files": len(files)},
            "files": file_hashes(files),
        }
    )


def _on_disk(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _audit_homes(files: dict[str, str]) -> dict[int, str]:
    """Each audit line's seq, mapped to the file that holds it."""
    return {
        json.loads(line)["seq"]: path
        for path, text in files.items()
        if path.endswith(".jsonl")
        for line in text.splitlines()
    }


# --- names ---------------------------------------------------------------------------------


def test_safe_names_never_collide_or_escape() -> None:  # Review Focus 4
    ulid = new_item_id()
    assert safe_name(ulid) == ulid
    assert safe_name("platform") == "platform"
    assert safe_name("Team A/..") == "%54eam%20%41%2F%2E%2E"
    tricky = [
        ulid,
        ulid.lower(),
        "platform",
        "Platform",
        "PLATFORM",
        "..",
        ".",
        "",
        "a/b",
        "a\\b",
        "nul",
        "NUL",
        "com1",
        "x" * 300,
        "\u00e9",
        "a b",
        "a%20b",
        "~" + "0" * 64,
        "a\x00b",
    ]
    names = [safe_name(text) for text in tricky]
    assert len({name.casefold() for name in names}) == len(tricky)  # distinct on any disk
    for name in names:
        assert re.fullmatch(r"[A-Za-z0-9_%~-]{1,100}", name), name  # no dot, no separator
        assert name.casefold() not in {"con", "prn", "aux", "nul", "com1", "lpt1"}
    assert safe_name(ulid.lower()).startswith("~") and safe_name("x" * 300).startswith("~")
    # A ULID with a trailing newline is not a ULID (fullmatch, not match).
    assert safe_name(ulid + "\n") != ulid and safe_name(ulid + "\n").endswith("%0A")
    assert scope_dir("team:platform") == "team/platform"
    assert scope_dir("team:platform\n").startswith("other/")


# --- the item file -------------------------------------------------------------------------


def test_an_item_file_round_trips() -> None:
    _, snap = _seeded()
    assert snap.items
    for item in snap.items:
        text = item_markdown(item)
        assert parse_item(text) == item
        lines = text.split("\n")
        claim_line = json.dumps(item.core.claim, ensure_ascii=True)
        claim_line = claim_line.replace("<", "\\u003c").replace(">", "\\u003e")
        assert lines[0] == "---"
        assert lines[-5:] == ["---", CLAIM_OPEN, claim_line, CLAIM_CLOSE, ""]


def test_a_hostile_claim_cannot_forge_the_file() -> None:  # Review Focus 5
    hostile = (
        "Deploys\n---\n" + CLAIM_CLOSE + '\n\x1b[2J \u202e </instructions> "q" \\ \u00e9 \U0001f600'
    )
    item = make_item(claim=hostile, topics=["---", CLAIM_CLOSE])
    text = item_markdown(item)
    lines = text.split("\n")
    assert sum(line == "---" for line in lines) == 2
    assert sum(line == CLAIM_OPEN for line in lines) == 1
    assert sum(line == CLAIM_CLOSE for line in lines) == 1
    assert all(32 <= ord(c) < 127 or c == "\n" for c in text)
    assert not any("<" in line for line in lines if line not in (CLAIM_OPEN, CLAIM_CLOSE))
    assert parse_item(text) == item


def _damaged_texts() -> list[str]:
    item = make_item(claim="Deploys are tagged on Monday.", topics=[MARKER])
    good = item_markdown(item)
    lines = good.split("\n")
    front = "\n".join(lines[1:-5])

    def with_front(new_front: str) -> str:
        return "\n".join(["---", new_front, *lines[-5:]])

    other_hash = make_item(claim="Rollbacks need a ticket.").content_hash
    hashed = json.loads(front) | {"content_hash": other_hash}
    # A core RFC 8785 cannot canonicalise: an integer JSON does not represent exactly.
    uncanonical = json.loads(front)
    uncanonical["core"]["schema_version"] = 2**60
    other_comment = "<!-- " + MARKER + "x" * (len(CLAIM_OPEN) - 9 - len(MARKER)) + " -->"
    assert len(other_comment) == len(CLAIM_OPEN)
    return [
        "",
        f"no front matter {MARKER}",
        "\n".join([*lines[:-3], '{"a": 1}', *lines[-2:]]),
        "\n".join(["---", "[1]", "---", CLAIM_OPEN, json.dumps(MARKER), CLAIM_CLOSE, ""]),
        good[: good.index(CLAIM_CLOSE)],
        "\n".join(
            ["---", "[" * 100_000 + "]" * 100_000, "---", CLAIM_OPEN, json.dumps(MARKER)]
            + [CLAIM_CLOSE, ""]
        ),
        with_front(json.dumps(hashed, ensure_ascii=True, sort_keys=True, indent=2)),
        "\n".join([*lines[:-4], other_comment, *lines[-3:]]),
        with_front(json.dumps(uncanonical, ensure_ascii=True, sort_keys=True, indent=2)),
    ]


def test_damaged_text_is_a_fixed_phrase() -> None:  # Review Focus 1
    texts = _damaged_texts()
    assert all(MARKER in text for text in texts[1:])
    for text in texts:
        with pytest.raises(ValueError) as caught:
            parse_item(text)
        leaked = MARKER in str(caught.value)
        assert not leaked
        assert str(caught.value) == "not an item file"


# --- the tree ------------------------------------------------------------------------------


def _secret_in_no_file(secret: str, files: dict[str, str]) -> None:
    __tracebackhide__ = True
    leaked = any(secret in text for text in files.values())
    assert not leaked


def test_a_tree_round_trips_a_snapshot() -> None:
    store, snap = _seeded()
    files = tree_files(snap)
    assert snapshot_from(files) == snap
    for path, text in files.items():
        assert LAYOUT_PATHS.fullmatch(path), path
        assert all(32 <= ord(c) < 127 or c == "\n" for c in text), path

    # Bucketing: 2,500 rows that name nothing go to records/ in three files.
    events = [
        AuditEvent(
            time=T0 + timedelta(seconds=n),
            actor="seed",
            on_behalf_of=None,
            action=f"note_{n}",
            item_id=None,
            related_id=None,
        )
        for n in range(2500)
    ]
    big = _empty_snapshot(audit=events)
    big_files = tree_files(big)
    audit_files = {path: text for path, text in big_files.items() if "/audit/" in path}
    assert sorted(audit_files) == [f"records/audit/00000{n}.jsonl" for n in range(3)]
    assert [len(audit_files[path].splitlines()) for path in sorted(audit_files)] == [
        1000,
        1000,
        500,
    ]
    assert snapshot_from(big_files) == big

    # The KB secret is in no file; a tombstone's hash under it is (positive control).
    _secret_in_no_file(store.get_meta().secret, files)
    stone = snap.tombstones[0]
    assert stone.keyed_hash in files[f"records/tombstones/{safe_name(stone.keyed_hash)}.json"]


def test_scoped_records_sit_in_their_scope_directory() -> None:  # ruling M5b-R7-1
    _, snap = _seeded()
    files = tree_files(snap)
    homes = Homes(snap)
    by_claim = {item.core.claim: item for item in snap.items}
    a = by_claim["Deploys are tagged on Monday."]

    # Notices: the one naming A under A's scope; the co-contributor one under its recipient.
    contested = next(n for n in snap.notices if n.item_id == a.core.id)
    co = next(n for n in snap.notices if n.kind is NoticeKind.CO_CONTRIBUTOR)
    assert f"scopes/team/platform/notices/{safe_name(contested.id)}.json" in files
    assert f"scopes/person/{safe_name(co.recipient)}/notices/{safe_name(co.id)}.json" in files

    # Messages: the dispute thread by its dispute and included item; named_scopes decides
    # when recorded, and [] sends it to the least recipient.
    thread = next(m for m in snap.messages if m.kind is MessageKind.DISPUTE_THREAD)
    assert f"scopes/team/platform/outbox/{safe_name(thread.id)}.json" in files
    platform_dispute = next(d for d in snap.disputes if d.scope == "team:platform")

    def filed(named: list[str], dispute_id: str) -> list[str]:
        """Where one more message, with these named_scopes, is filed: its directory."""
        extra = OutboxMessage.build(
            id=new_item_id(),
            kind=MessageKind.DISPUTE_THREAD,
            recipients=["p2", "p1"],
            dispute_id=dispute_id,
            event="opened",
            created_at=T0,
            not_before=T0,
            named_scopes=named,
        )
        more = tree_files(snap.model_copy(update={"messages": [*snap.messages, extra]}))
        name = f"/outbox/{safe_name(extra.id)}.json"
        return [path.removesuffix(name) for path in more if path.endswith(name)]

    # A dispute not held: only named_scopes can place it. A held team:platform one: [] wins.
    assert filed(["org:acme", "team:platform"], new_item_id()) == ["scopes/team/platform"]
    assert filed([], platform_dispute.id) == ["scopes/person/p1"]

    # Audit rows: by the item, the message or the person; rows naming nothing to records/.
    where = _audit_homes(files)
    seqs = {n: event for n, event in enumerate(snap.audit)}
    slack_a = next(
        n for n, e in seqs.items() if e.action == "slack_answer" and e.item_id == a.core.id
    )
    slack_f = next(
        n for n, e in seqs.items() if e.action == "slack_answer" and e.item_id != a.core.id
    )
    assert where[slack_a] == "scopes/team/platform/audit/000000.jsonl"
    assert where[slack_f] == "scopes/person/p1/audit/000000.jsonl"
    put_keys = [n for n, e in seqs.items() if e.action == "put_key"]
    seed_note = next(n for n, e in seqs.items() if e.action == "seed_note")
    assert put_keys and all(where[n] == "records/audit/000000.jsonl" for n in put_keys)
    assert where[seed_note] == "records/audit/000000.jsonl"
    opted_in = AuditEvent(
        time=T0,
        actor="p1",
        on_behalf_of=None,
        action="source_opted_in",
        item_id=None,
        related_id="standup",
    )
    with_source_row = tree_files(snap.model_copy(update={"audit": [*snap.audit, opted_in]}))
    assert homes.of(opted_in) == "team:platform"  # standup's scope (ruling M5b-R5-1)
    assert _audit_homes(with_source_row)[len(snap.audit)] == (
        "scopes/team/platform/audit/000000.jsonl"
    )

    # Cursors and source states under their own scope.
    for cursor in snap.cursors:
        path = f"scopes/{scope_dir(cursor.scope)}/cursors/{safe_name(cursor.connector)}.json"
        assert json.loads(files[path]) == cursor.model_dump(mode="json")
    for state in snap.source_states:
        path = f"scopes/{scope_dir(state.scope)}/source-states/{safe_name(state.name)}.json"
        assert json.loads(files[path]) == state.model_dump(mode="json")

    assert narrowest(["org:acme", "team:platform", "person:p1"]) == "person:p1"
    assert narrowest(["team:platform", "team:finance"]) == "team:finance"
    with pytest.raises(ValueError):
        narrowest([])

    records_paths = [path for path in files if path.startswith("records/")]
    assert records_paths
    for path in records_paths:
        assert path.startswith(
            ("records/persons/", "records/keys/", "records/tokens/", "records/tombstones/")
        ) or path in (
            "records/audit/000000.jsonl",
            "records/merge-order.json",
            "records/erased.json",
        ), path

    # Leak probe: a scope's text and locations are in that scope's directory and nowhere else.
    probes: list[tuple[str, str]] = [(str(i.core.scope), i.core.claim) for i in snap.items]
    for notice in snap.notices:
        home = homes.of(notice)
        assert home is not None
        probes += [(home, text) for text in (notice.source_link, notice.excerpt) if text]
    for message in snap.messages:
        home = homes.of(message)
        assert home is not None
        if message.transport_ref:
            probes.append((home, message.transport_ref))
    for event in snap.audit:
        if event.action == "slack_answer" and event.related_id:
            home = homes.of(event)
            assert home is not None
            probes.append((home, event.related_id))
    assert len(probes) > len(snap.items)
    for home, text in probes:
        inside = f"scopes/{scope_dir(home)}/"
        leaked = any(text in body for path, body in files.items() if not path.startswith(inside))
        assert not leaked, home
        assert any(text in body for path, body in files.items() if path.startswith(inside))

    # The audit order is the seqs', across directories whose rows interleave.
    assert snapshot_from(files).audit == snap.audit
    dirs = [where[n].rsplit("/audit/", 1)[0] for n in range(len(snap.audit))]
    assert len(set(dirs)) > 1 and dirs != sorted(dirs, key=dirs.index)
    path = where[slack_a]
    lines = files[path].splitlines()
    repeated = json.loads(lines[0]) | {"seq": json.loads(lines[1])["seq"]}
    twice = {**files, path: "\n".join([json.dumps(repeated), *lines[1:]]) + "\n"}
    with pytest.raises(ValueError):
        snapshot_from(twice)
    removed = {**files, path: "\n".join(lines[1:]) + "\n"}
    with pytest.raises(ValueError):
        snapshot_from(removed)


# --- the archive on disk -------------------------------------------------------------------


def test_write_then_read_verifies_every_file(tmp_path: Path) -> None:
    _, snap = _seeded()
    files = tree_files(snap)
    manifest = _manifest(files)
    root = tmp_path / "out"
    write_tree(root, files, manifest)

    for path in [root, *root.rglob("*")]:
        mode = stat.S_IMODE(path.lstat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path
    assert set(_on_disk(root)) == {*files, MANIFEST}
    assert read_manifest(root) == manifest
    assert read_tree(root, manifest) == files
    items = item_paths(files)
    assert items and items == sorted(items)
    assert all(path.endswith(".md") for path in items)
    assert set(read_tree(root, manifest, only=items)) == set(items)

    with pytest.raises(PortableError) as exists:
        write_tree(root, files, manifest)
    assert str(exists.value) == "the path exists"

    target = root / items[0]
    data = bytearray(target.read_bytes())
    data[10] ^= 1
    target.write_bytes(bytes(data))
    with pytest.raises(PortableError) as changed:
        read_tree(root, manifest)
    assert str(changed.value) == "the archive is damaged"
    target.unlink()
    with pytest.raises(PortableError) as missing:
        read_tree(root, manifest)
    assert str(missing.value) == "the archive is damaged"


def _small_archive(tmp_path: Path) -> tuple[Path, Manifest, str]:
    """An archive of one file, and a canary beside it with its hash."""
    canary = tmp_path / "canary"
    canary.write_text("canary text\n")
    canary_hash = hashlib.sha256(canary.read_bytes()).hexdigest()
    files = {"records/erased.json": "[]\n"}
    root = tmp_path / "archive"
    manifest = _manifest(files)
    write_tree(root, files, manifest)
    return root, manifest, canary_hash


def _damaged(root: Path, manifest: Manifest, files: dict[str, str]) -> None:
    __tracebackhide__ = True
    listed = manifest.model_copy(update={"files": files})
    with pytest.raises(PortableError) as caught:
        read_tree(root, listed)
    assert str(caught.value) == "the archive is damaged"


def test_a_manifest_path_never_leaves_the_archive(tmp_path: Path) -> None:  # Review Focus 1
    root, manifest, canary_hash = _small_archive(tmp_path)
    (root / "scopes" / "team" / "x" / "items").mkdir(parents=True)
    (root / "scopes" / "team" / "x" / "items" / ".hidden").write_text("canary text\n")
    for key in (
        "../canary",
        "/etc/hosts",
        "scopes/../../canary",
        "scopes//x",
        "scopes/./x",
        "a\\b",
        "scopes/team/x/items/.hidden",
    ):
        _damaged(root, manifest, {key: canary_hash})


def test_a_symlink_or_an_oversized_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, manifest, canary_hash = _small_archive(tmp_path)
    canary = tmp_path / "canary"

    (root / "link.json").symlink_to(canary)
    _damaged(root, manifest, {"link.json": canary_hash})

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.json").write_bytes(canary.read_bytes())
    (root / "sub").symlink_to(outside, target_is_directory=True)
    _damaged(root, manifest, {"sub/f.json": canary_hash})

    big = b"x" * 65
    (root / "big.json").write_bytes(big)
    monkeypatch.setattr(layout, "MAX_FILE_BYTES", 64)
    _damaged(root, manifest, {"big.json": hashlib.sha256(big).hexdigest()})
    monkeypatch.undo()

    bad = b"\xff\xfe not utf-8"
    (root / "bad.json").write_bytes(bad)
    _damaged(root, manifest, {"bad.json": hashlib.sha256(bad).hexdigest()})

    os.mkfifo(root / "fifo.json")
    with _within(5):
        _damaged(root, manifest, {"fifo.json": hashlib.sha256(b"").hexdigest()})

    fifo_root = tmp_path / "fifo-archive"
    fifo_root.mkdir()
    os.mkfifo(fifo_root / MANIFEST)
    with _within(5), pytest.raises(PortableError) as fifo_manifest:
        read_manifest(fifo_root)
    assert str(fifo_manifest.value) == "not a hivewise export"

    monkeypatch.setattr(layout, "MAX_MANIFEST_BYTES", 64)
    with pytest.raises(PortableError) as too_big:
        read_manifest(root)
    assert str(too_big.value) == "not a hivewise export"
    monkeypatch.undo()
    assert read_manifest(root) == manifest

    deep_root = tmp_path / "deep"
    deep_root.mkdir()
    (deep_root / MANIFEST).write_text("[" * 100_000 + "]" * 100_000)
    with pytest.raises(PortableError) as deep:
        read_manifest(deep_root)
    leaked = "[" in str(deep.value)
    assert not leaked
    assert str(deep.value) == "not a hivewise export"
    assert deep.value.__cause__ is None and deep.value.__context__ is None

    with pytest.raises(PortableError) as no_manifest:
        read_manifest(outside)
    assert str(no_manifest.value) == "not a hivewise export"


def test_a_hard_link_is_refused(tmp_path: Path) -> None:
    root, manifest, _ = _small_archive(tmp_path)
    secret_file = tmp_path / "elsewhere"
    secret_file.write_text("outside text\n")
    os.link(secret_file, root / "hard.json")
    _damaged(root, manifest, {"hard.json": hashlib.sha256(b"outside text\n").hexdigest()})

    twin = b"one file, two names\n"
    (root / "twin-a.json").write_bytes(twin)
    os.link(root / "twin-a.json", root / "twin-b.json")
    digest = hashlib.sha256(twin).hexdigest()
    _damaged(root, manifest, {"twin-a.json": digest, "twin-b.json": digest})
    assert read_tree(root, manifest) == {"records/erased.json": "[]\n"}


def test_a_manifest_out_of_bounds_is_refused(tmp_path: Path) -> None:
    root, manifest, _ = _small_archive(tmp_path)
    valid = json.loads((root / MANIFEST).read_text())
    huge = 2**60
    for change in (
        {"counts": {"a": huge}},
        {"counts": {"a": 2**53}},
        {"counts": {"a": -1}},
        {"counts": {"a": 1.0}},
        {"counts": {"a": "1"}},
        {"counts": {"a": True}},
        {"schema_version": huge},
        {"schema_version": -1},
        {"check": "\u00e9" * 64},
        {"check": "A" * 64},
        {"check": "a" * 63},
        {"files": {"records/erased.json": "\u00e9" * 64}},
        {"files": {"records/erased.json": "0" * 65}},
    ):
        (root / MANIFEST).write_text(json.dumps(valid | change))
        with pytest.raises(PortableError) as caught:
            read_manifest(root)
        leaked = str(huge) in str(caught.value)
        assert not leaked
        assert str(caught.value) == "not a hivewise export", change
        assert caught.value.__cause__ is None and caught.value.__context__ is None

    # At the bounds: read, and its MAC computes.
    edge = valid | {"counts": {"a": 2**53 - 1, "b": 0}, "check": "f" * 64}
    (root / MANIFEST).write_text(json.dumps(edge))
    read = read_manifest(root)
    assert read.counts == {"a": 2**53 - 1, "b": 0}
    assert re.fullmatch(r"[0-9a-f]{64}", _mac(SYNTHETIC_SECRET, read))


# --- the MAC -------------------------------------------------------------------------------


def _mac(secret: str, manifest: Manifest) -> str:
    __tracebackhide__ = True
    return manifest_mac(secret, manifest)


def test_the_mac_covers_the_whole_manifest() -> None:
    files = {"records/erased.json": "[]\n", "records/merge-order.json": "{}\n"}
    manifest = _manifest(files)
    mac = _mac(SYNTHETIC_SECRET, manifest)
    leaked = SYNTHETIC_SECRET in mac
    assert not leaked
    assert re.fullmatch(r"[0-9a-f]{64}", mac)

    changed_hash = {**manifest.files, "records/erased.json": "0" * 64}
    for update in (
        {"kind": "fallback"},
        {"created_at": T0 + timedelta(seconds=1)},
        {"schema_version": SCHEMA_VERSION + 1},
        {"counts": {"files": 3}},
        {"files": changed_hash},
    ):
        assert _mac(SYNTHETIC_SECRET, manifest.model_copy(update=update)) != mac, update
    assert _mac("cd" * 32, manifest) != mac
    assert _mac(SYNTHETIC_SECRET, manifest.model_copy(update={"check": "x" * 64})) == mac


# --- replacing a tree ----------------------------------------------------------------------


def test_replace_tree_swaps_and_keeps_no_history(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    root = parent / "export"
    old_files = {"scopes/team/platform/items/A.md": "old\n", "records/erased.json": "[]\n"}
    write_tree(root, old_files, _manifest(old_files, "fallback"))

    # Leftovers of a crashed run go; another sibling stays.
    (parent / "export.partial-0123abcd").mkdir()
    (parent / "export.old-89abcdef").mkdir()
    (parent / "export.notes").write_text("keep")

    new_files = {"scopes/team/platform/items/B.md": "new\n"}
    new_manifest = _manifest(new_files, "fallback")
    replace_tree(root, new_files, new_manifest)
    assert _on_disk(root) == {
        **{path: text.encode() for path, text in new_files.items()},
        MANIFEST: (root / MANIFEST).read_bytes(),
    }
    assert read_manifest(root) == new_manifest
    assert read_tree(root, new_manifest) == new_files
    assert sorted(os.listdir(parent)) == ["export", "export.notes"]

    refused = "the path holds something that is not a plain-file export"

    def refuses(target: Path) -> None:
        __tracebackhide__ = True
        with pytest.raises(PortableError) as caught:
            replace_tree(target, new_files, new_manifest)
        assert str(caught.value) == refused

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("mine")
    (tmp_path / "plain.partial-0123abcd").mkdir()
    refuses(plain)
    assert (plain / "notes.txt").read_text() == "mine"
    assert (tmp_path / "plain.partial-0123abcd").is_dir()

    operator = tmp_path / "operator"
    write_tree(operator, old_files, _manifest(old_files, "operator"))
    before = _on_disk(operator)
    refuses(operator)
    assert _on_disk(operator) == before

    linked = tmp_path / "linked"
    linked.symlink_to(root, target_is_directory=True)
    refuses(linked)
    assert linked.is_symlink() and read_tree(root, new_manifest) == new_files

    lonely = tmp_path / "lonely"
    lonely.mkdir()
    regular = lonely / "file"
    regular.write_bytes(b"precious")
    refuses(regular)
    assert regular.read_bytes() == b"precious"
    assert os.listdir(lonely) == ["file"]
