"""The operator export of a whole store, and its restore into an empty one.

An operator archive is the layout's tree with a manifest of kind `operator`, MACed under the
store's KB secret. The secret never enters the archive (user decision U-1): it travels beside
it, and a restore takes it from the operator, refuses an archive whose MAC does not verify under
it, and makes it the target's secret, so every tombstone keeps blocking. A restore writes every
record as exported, in one store transaction, into a store that holds nothing yet (U-2); every
check runs before that write.
"""

from __future__ import annotations

import hmac
import os
import re
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel

from hivewise_core.errors import NotAuthorised, PortableError
from hivewise_core.ingest_context import audit, tombstoned
from hivewise_core.portable import layout
from hivewise_core.portable.layout import (
    LAYOUT,
    Manifest,
    file_hashes,
    manifest_mac,
    read_manifest,
    read_tree,
    record_json,
    snapshot_from,
    tree_files,
    write_tree,
)
from hivewise_core.sanitize import holds_unstorable
from hivewise_core.schema import SCHEMA_VERSION, Scope
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import KB_SECRET_PATTERN, Store, StoreSnapshot


class ExportReport(BaseModel):
    path: str
    items: int
    records: int  # every record that is not an item, audit rows included
    counts: dict[str, int]  # by StoreSnapshot field name


class RestoreReport(BaseModel):
    items: int
    records: int
    counts: dict[str, int]
    stone_matches: int  # restored items a restored tombstone matches (decision 4)


def _counts(snapshot: StoreSnapshot) -> dict[str, int]:
    """How many records each StoreSnapshot field holds, by field name."""
    return {name: len(getattr(snapshot, name)) for name in StoreSnapshot.model_fields}


def _records(counts: dict[str, int]) -> int:
    return sum(count for name, count in counts.items() if name != "items")


def export_store(
    store: Store, out: Path, *, runner: str, graph: ScopeGraph, now: datetime
) -> ExportReport:
    """Write the whole store to a new operator archive at `out`.

    NotAuthorised("only an admin exports a whole store") unless `graph.is_admin(runner)`,
    after an audit row `refused_export`. PortableError("the path exists") for an `out` that
    exists, and PortableError("the store is too large for one archive"), before anything is
    written, when the manifest or any file would exceed the layout's limits, which are read
    at call time. The manifest's `check` is the MAC under the store's KB secret; the secret
    itself is written nowhere. One audit row `export` follows the write, after the snapshot,
    so an archive never holds its own export row.
    """
    if not graph.is_admin(runner):
        audit(store, action="refused_export", item_id=None, actor=runner, now=now)
        raise NotAuthorised("only an admin exports a whole store")
    if os.path.lexists(out):
        raise PortableError("the path exists")
    snapshot = store.snapshot()
    files = tree_files(snapshot)
    counts = _counts(snapshot)
    unsealed = Manifest(
        format="hivewise-export",
        layout=LAYOUT,
        kind="operator",
        created_at=now,
        schema_version=SCHEMA_VERSION,
        counts=counts,
        files=file_hashes(files),
    )
    manifest = unsealed.model_copy(
        update={"check": manifest_mac(store.get_meta().secret, unsealed)}
    )
    if len(record_json(manifest).encode("utf-8")) > layout.MAX_MANIFEST_BYTES or any(
        len(text.encode("utf-8")) > layout.MAX_FILE_BYTES for text in files.values()
    ):
        raise PortableError("the store is too large for one archive")
    write_tree(out, files, manifest)
    audit(store, action="export", item_id=None, actor=runner, now=now)
    return ExportReport(
        path=str(out), items=counts["items"], records=_records(counts), counts=counts
    )


def _parses_unchanged(scope: str) -> bool:
    """Whether `scope` survives `Scope.parse` unchanged."""
    try:
        return str(Scope.parse(scope)) == scope
    except ValueError:
        return False


def _scopes(snapshot: StoreSnapshot) -> list[str]:
    """Every scope an item, dispute, source state, needs-review chunk or bot token names."""
    return [
        *(str(item.core.scope) for item in snapshot.items),
        *(dispute.scope for dispute in snapshot.disputes),
        *(state.scope for state in snapshot.source_states),
        *(chunk.scope for chunk in snapshot.needs_review),
        *(scope for token in snapshot.tokens for scope in token.scopes),
    ]


def _read_snapshot(source: Path, manifest: Manifest) -> StoreSnapshot:
    """The snapshot the archive's files hold. PortableError("the archive is damaged"), raised
    outside every handler, for a tree or a record that does not read."""
    try:
        snapshot: StoreSnapshot | None = snapshot_from(read_tree(source, manifest))
    except (PortableError, ValueError):
        snapshot = None
    if snapshot is None:
        raise PortableError("the archive is damaged")
    return snapshot


def restore_store(store: Store, source: Path, *, secret: str, actor: str) -> RestoreReport:
    """Restore the operator archive at `source` into `store`, which holds nothing yet, and make
    `secret` its KB secret.

    Every check runs before any write, each refusal a PortableError with a fixed phrase, in
    this order: a manifest that does not read; a kind other than `operator`; a secret that is
    not 64 hex digits; a `check` that is not the manifest's MAC under `secret`; another schema
    version; a tree or record that does not read; a string that cannot be stored; a scope
    that `Scope.parse` refuses or changes. Then `store.restore`, whose StoreError (a store
    that holds something) propagates. `stone_matches` counts the restored items a restored
    tombstone matches.
    """
    manifest = read_manifest(source)
    if manifest.kind != "operator":
        raise PortableError("not an operator archive")
    if re.fullmatch(KB_SECRET_PATTERN, secret) is None:
        raise PortableError("the KB secret is not 64 hex digits")
    if not hmac.compare_digest(manifest.check or "", manifest_mac(secret, manifest)):
        raise PortableError("the archive does not verify under this KB secret")
    if manifest.schema_version != SCHEMA_VERSION:
        raise PortableError("the archive is of another schema version")
    snapshot = _read_snapshot(source, manifest)
    if holds_unstorable(snapshot.model_dump(mode="json")):
        raise PortableError("the archive holds text that cannot be stored")
    if not all(_parses_unchanged(scope) for scope in _scopes(snapshot)):
        raise PortableError("the archive holds a scope that is not a scope")
    store.restore(snapshot, actor=actor, secret=secret)
    counts = _counts(snapshot)
    return RestoreReport(
        items=counts["items"],
        records=_records(counts),
        counts=counts,
        stone_matches=sum(tombstoned(store, item) for item in snapshot.items),
    )
