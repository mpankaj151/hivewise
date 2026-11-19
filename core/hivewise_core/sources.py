"""Team sources: the owner's opt-in and opt-out, the one readiness check, and who reviews.

A source named in `[[sources]]` runs only while the owner's opt-in stands (spec D24). The
opt-in is a stored `SourceState` holding a digest of what the owner saw: the source's table,
less its schedule, and where every model role that sees its text sends it. A change to
either voids the opt-in until the owner opts in again (`source_ready`).

Who reviews a source's candidates: a person both its stored state and its current
`[[sources]]` table name as owner or delegate, while they read its scope
(`sources_reviewed_by`). A linked speaker is a candidate's author, never its reviewer.

This module imports nothing from `ingest`, `review` or `serving`, which import it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from urllib.parse import urlsplit

from hivewise_core.config import ModelsConfig, SourceConfig
from hivewise_core.errors import NotAuthorised, NotFound, StoreError
from hivewise_core.ingest_context import audit, source_harvester_id, source_name
from hivewise_core.records import SourceState
from hivewise_core.schema import Item
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store

# Every model role that sees a team source's text: extract, redact and screen in the
# harvest, embed when a candidate is stored, classify at ingest, answer when an accepted item
# is cited.
SOURCE_TEXT_ROLES = ("extract", "redact", "screen", "embed", "classify", "answer")

# What a base URL urlsplit cannot read hashes as, so its text never enters the digest.
_INVALID_URL = "(invalid url)"

NOT_THE_OWNER = "not the source's owner"
SOURCE_CHANGED = "the source changed; read it again"


def _reduced_url(url: str) -> str:
    """Where `url` sends text: scheme, host, port and path, with no user info, query or
    fragment, so no credential a URL holds enters the digest."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return _INVALID_URL
    host = "" if parts.hostname is None else parts.hostname
    return f"{parts.scheme}://{host}:{'' if port is None else port}{parts.path}"


def source_digest(config: SourceConfig, models: ModelsConfig) -> str:
    """The SHA-256 hex of what an owner opts in to: the source's table less its schedule,
    and each text role's provider, model and reduced base URL.

    A schedule change, a key's env var name, a URL's user info, query or fragment, or an
    output limit voids nothing; any other change to the table, or a role's provider, model,
    host, port or path, does.
    """
    roles = {}
    for role in SOURCE_TEXT_ROLES:
        settings = getattr(models, role)
        roles[role] = {
            "provider": settings.provider,
            "model": settings.model,
            "base_url": _reduced_url(settings.base_url),
        }
    seen = {"source": config.model_dump(exclude={"every_minutes"}), "models": roles}
    text = json.dumps(seen, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def opt_in(
    store: Store,
    config: SourceConfig,
    *,
    models: ModelsConfig,
    person_id: str,
    graph: ScopeGraph,
    now: datetime,
    actor: str,
    digest: str | None = None,
) -> SourceState:
    """Opt the source in as its owner, who must read its scope; the state as stored.

    Anyone else is audited `refused_opt_in`, outside any batch, then refused
    (`NotAuthorised`). A `digest` the owner read that is no longer the source's raises
    `StoreError` before anything is written. One batch then writes the state, its run counts
    kept and its schedule and failures reset, deletes every needs-review chunk of the source
    harvested under another scope, and audits `source_opted_in`. Both audit rows name the
    source as their related_id, never an item.
    """
    if person_id != config.owner or person_id not in graph.readers_of(config.scope):
        audit(
            store,
            action="refused_opt_in",
            item_id=None,
            related_id=config.name,
            actor=actor,
            now=now,
        )
        raise NotAuthorised(NOT_THE_OWNER)
    current = source_digest(config, models)
    if digest is not None and digest != current:
        raise StoreError(SOURCE_CHANGED)
    opted = {
        "scope": config.scope,
        "owner": config.owner,
        "delegate": config.delegate,
        "digest": current,
        "opted_in_at": now,
        "paused": None,
        "failures": 0,
        "next_run": None,
    }
    with store.batch():
        stored = store.get_source_state(config.name)
        state = (
            SourceState.build(name=config.name, **opted)
            if stored is None
            else stored.replace(**opted)
        )
        store.put_source_state(state, actor=actor)
        for chunk in store.list_needs_review(config.name):
            if chunk.scope != config.scope:
                store.delete_needs_review(chunk.id, actor=actor)
        audit(
            store,
            action="source_opted_in",
            item_id=None,
            related_id=config.name,
            actor=actor,
            now=now,
        )
    return state


def opt_out(
    store: Store,
    name: str,
    *,
    person_id: str,
    graph: ScopeGraph,
    now: datetime,
    actor: str,
) -> SourceState:
    """Withdraw the source's opt-in as its stored owner or an admin; the state as stored.

    No stored state is `NotFound`. Anyone else is audited `refused_opt_out`, outside any
    batch, then refused (`NotAuthorised`). One batch then clears the opt-in and the next
    run, discards every candidate of the source not yet written, approved or not, deletes
    every expired item of it and every needs-review chunk of it in any scope, and audits
    `source_opted_out`, both audit rows naming the source as their related_id. Items already
    accepted stay served.
    """
    state = store.get_source_state(name)
    if state is None:
        raise NotFound(name)
    if person_id != state.owner and not graph.is_admin(person_id):
        audit(store, action="refused_opt_out", item_id=None, related_id=name, actor=actor, now=now)
        raise NotAuthorised(NOT_THE_OWNER)
    harvester_ids = [source_harvester_id(name)]
    with store.batch():
        current = store.get_source_state(name)
        if current is None:
            raise NotFound(name)
        withdrawn = current.replace(opted_in_at=None, next_run=None)
        store.put_source_state(withdrawn, actor=actor)
        # Core checks that serve nothing list with reader=None: these rows are discarded.
        for candidate in store.list_candidates(None, harvester_ids=harvester_ids):
            store.discard_candidate(candidate.core.id, actor=actor)
        for item in store.list_expired(harvester_ids, reader=None):
            store.delete_item(item.core.id, actor=actor)
        for chunk in store.list_needs_review(name):
            store.delete_needs_review(chunk.id, actor=actor)
        audit(store, action="source_opted_out", item_id=None, related_id=name, actor=actor, now=now)
    return withdrawn


def source_ready(
    config: SourceConfig,
    state: SourceState | None,
    *,
    models: ModelsConfig,
    graph: ScopeGraph,
) -> str | None:
    """Why the source may not send its text to a model now, or None when it may: the first
    of `not_opted_in`, `config_changed` (the digest differs) and `owner_cannot_read_scope`."""
    if state is None or state.opted_in_at is None:
        return "not_opted_in"
    if state.digest != source_digest(config, models):
        return "config_changed"
    if config.owner not in graph.readers_of(config.scope):
        return "owner_cannot_read_scope"
    return None


def source_consent(
    store: Store,
    name: str,
    *,
    configs: Sequence[SourceConfig],
    models: ModelsConfig,
    graph: ScopeGraph,
) -> str | None:
    """`source_ready` for the source by name: `not_configured` when no config has it. The
    one readiness check for ingest's step 1 and an accept."""
    config = next((each for each in configs if each.name == name), None)
    if config is None:
        return "not_configured"
    return source_ready(config, store.get_source_state(name), models=models, graph=graph)


def sources_reviewed_by(
    store: Store,
    person_id: str,
    *,
    configs: Sequence[SourceConfig],
    graph: ScopeGraph,
) -> list[SourceState]:
    """The opted-in sources the person reviews, by name: both the stored state and the
    config of the same name name them as owner or delegate, and they read its scope.

    A state no config names gives no reviewer. Digests are not compared: a queue whose
    opt-in is void is still listed to a person the config still names.
    """
    by_name = {config.name: config for config in configs}
    reviewed = []
    for state in store.list_source_states():
        config = by_name.get(state.name)
        if state.opted_in_at is None or config is None:
            continue
        named = person_id in (state.owner, state.delegate)
        configured = person_id in (config.owner, config.delegate)
        if named and configured and person_id in graph.readers_of(state.scope):
            reviewed.append(state)
    return reviewed


def reviews_candidate(item: Item, states: Sequence[SourceState]) -> bool:
    """Whether the item is a team-source candidate of one of `states`, in its scope."""
    name = source_name(item)
    if name is None:
        return False
    scope = str(item.core.scope)
    return any(state.name == name and state.scope == scope for state in states)
