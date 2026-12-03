"""What every request handler shares: the config, the team store, the OIDC client, the session
secret, the serving roles, the owners file as last loaded, the review queue's expiry sweep and
the open questions' reroute and escalation sweep."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx

from hivewise_core.config import (
    CONFIG_FILENAME,
    Config,
    ServerConfig,
    build_answerer,
    build_classifier,
    build_completer,
    load_config,
)
from hivewise_core.disputes import reroute_open_disputes
from hivewise_core.errors import ConfigError, HivewiseError, NotFound
from hivewise_core.ingest_context import (
    KB_ASK_HARVESTER_ID,
    IngestContext,
    is_kb_add,
    is_kb_ask,
    is_team_source,
    source_harvester_id,
)
from hivewise_core.models import Completer, TokenBudget
from hivewise_core.owners import OwnersFile
from hivewise_core.questions import escalate_due, reroute_open_questions
from hivewise_core.records import Person
from hivewise_core.review import expire_candidates
from hivewise_core.scopes import ScopeGraph
from hivewise_core.store import Store
from hivewise_postgres import open_pg_store
from hivewise_server.oidc import OidcClient
from hivewise_server.slack.app import SlackApp

OWNERS_FILENAME = "owners.toml"
# Every session and grant is an HMAC-SHA256 under the session secret.
SESSION_SECRET_MIN_BYTES = 32
# How long each phase of a call to the issuer may take: shorter than httpx's 5-second default,
# because a failed discovery or first JWKS load is neither cached nor rate-limited, and the
# server's one event-loop thread waits on each.
ISSUER_TIMEOUT = httpx.Timeout(3.0)
# How long after one sweep of the kb_add queue for expired candidates the next waits: the
# expiry window is days, so a sweep every ten minutes is soon enough, and it reads every
# person's queue.
EXPIRY_SWEEP_EVERY = timedelta(minutes=10)
# How long after one sweep of the open questions (reroute, then escalation) the next waits:
# the escalation window is days, so every ten minutes is soon enough, and it reads every open
# question's audit rows.
QUESTION_SWEEP_EVERY = timedelta(minutes=10)
# kb server's and kb worker's refusal of each store but Postgres (user decision U2-2), after
# kb.toml's path: a fixed line for each adapter `[store] adapter` accepts.
_NOT_POSTGRES: dict[Literal["sqlite", "git"], str] = {
    "sqlite": 'kb server needs [store] adapter = "postgres"; SQLite serves a single user',
    "git": (
        'kb server needs [store] adapter = "postgres"; the git store serves the kb on one machine'
    ),
}

logger = logging.getLogger("hivewise_server")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _mtime(path: Path) -> int | None:
    """The file's modification time in nanoseconds; None when it is absent."""
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


@dataclass
class ServerContext:
    """One server's shared state. Open it with `ServerContext.open`."""

    directory: Path
    config: Config
    store: Store
    clock: Callable[[], datetime]
    http: httpx.Client
    oidc: OidcClient
    # Never in a repr: a pytest assertion or a log line may print the context.
    session_secret: bytes = field(repr=False)
    answerer: Completer
    screener: Completer
    screen_budget: TokenBudget
    # The Slack app, which only `kb server` opens (`main.run`): `open` leaves it None, so `kb
    # worker`, which opens the same context, holds neither the signing secret nor a client.
    slack: SlackApp | None = field(default=None, repr=False)
    _owners: OwnersFile = field(default_factory=OwnersFile.empty, init=False, repr=False)
    _owners_mtime: int | None = field(default=None, init=False, repr=False)
    _swept_at: datetime | None = field(default=None, init=False, repr=False)
    _questions_swept_at: datetime | None = field(default=None, init=False, repr=False)

    @classmethod
    def open(
        cls,
        directory: Path,
        *,
        http: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
        store: Store | None = None,
    ) -> ServerContext:
        """The context of the server whose kb.toml is in `directory`.

        `[server]` and `[oidc]` are required, and, unless a store is injected, `[store]
        adapter = "postgres"`: SQLite serves a single user, the git store the kb on one
        machine (user decision U2-2), and only Postgres enforces the scope filter a second
        time. That is checked before the session secret is read and before any store opens.
        The secret must hold at least 32 bytes. Each error names a section or a variable,
        never a value. The owners file is loaded once, without a reroute; at startup a
        malformed one is a ConfigError naming its path and error type.
        """
        config = load_config(directory)
        path = directory / CONFIG_FILENAME
        server, oidc = config.server, config.oidc
        if server is None or oidc is None:
            raise ConfigError(f"{path}: [server] and [oidc] are required by kb server")
        if store is None and config.store.adapter != "postgres":
            raise ConfigError(f"{path}: {_NOT_POSTGRES[config.store.adapter]}")
        name = server.session_secret_env
        secret = os.environ.get(name)
        if not secret:
            raise ConfigError(f"{name} is not set")
        session_secret = secret.encode("utf-8")
        if len(session_secret) < SESSION_SECRET_MIN_BYTES:
            raise ConfigError(f"{name} must hold at least {SESSION_SECRET_MIN_BYTES} bytes")
        client_secret = os.environ.get(oidc.client_secret_env) or None
        owners_path = directory / OWNERS_FILENAME
        owners_mtime = _mtime(owners_path)
        owners = OwnersFile.load(owners_path)
        clock = clock or _utc_now
        if store is None:
            store = open_pg_store(config)
        http = http or httpx.Client(timeout=ISSUER_TIMEOUT)
        screen = config.models.screen
        # One screen budget for the server's life, by kb serve's rule: unlimited when fake.
        limit = None if screen.provider == "fake" else config.harvest.budget_tokens.screen
        context = cls(
            directory=directory,
            config=config,
            store=store,
            clock=clock,
            http=http,
            oidc=OidcClient(oidc, http=http, client_secret=client_secret, now=clock),
            session_secret=session_secret,
            answerer=build_answerer(config),
            screener=build_completer(screen),
            screen_budget=TokenBudget("screen", limit),
        )
        context._owners, context._owners_mtime = owners, owners_mtime
        return context

    @property
    def server(self) -> ServerConfig:
        """`[server]`, which `open` requires."""
        if self.config.server is None:
            raise ConfigError("[server] is required by kb server")
        return self.config.server

    @property
    def public_url(self) -> str:
        """`[server] public_url` without a trailing "/"."""
        return self.server.public_url.rstrip("/")

    def graph(self) -> ScopeGraph:
        """The scope graph of the stored persons, read fresh."""
        return ScopeGraph.from_persons(self.store.list_persons())

    def owners(self) -> OwnersFile:
        """The owners file as last loaded; this never reads the disk."""
        return self._owners

    def refresh_owners(self) -> None:
        """Load owners.toml again when its mtime, or its absence, changed since the last load,
        then route again every open dispute without an eligible owner and every open or flagged
        question without an eligible expert, with one ingest context.

        The mtime is recorded only once the reroute returns, so a reroute that raises runs
        again on the next refresh. A malformed or unreadable file (a ConfigError, or an
        OSError such as a directory in its place or a file that vanished before its read)
        keeps the last good one, runs no reroute, and is logged by type once: it is not read
        again until it changes. `resolve_caller` runs this first on every request, before any
        acting block and never inside a batch, so such a file fails no request.
        """
        path = self.directory / OWNERS_FILENAME
        mtime = _mtime(path)
        if mtime == self._owners_mtime:
            return
        try:
            owners = OwnersFile.load(path)
        except (ConfigError, OSError) as exc:
            logger.warning("owners.toml not reloaded: %s", type(exc).__name__)
            self._owners_mtime = mtime
            return
        self._owners = owners
        context = self.ingest_context()
        reroute_open_disputes(self.store, context=context, actor="server")
        reroute_open_questions(self.store, context=context, actor="server")
        self._owners_mtime = mtime

    def expire_review_queue(self) -> list[str]:
        """Expire every person's unapproved kb_add candidates, every flagged kb_ask
        question, and every unapproved team-source candidate, that have waited past
        `[harvest] review_expiry_days` (spec Architecture > Review); the ids moved.

        It sweeps at most once per EXPIRY_SWEEP_EVERY of the server's clock, answering []
        between sweeps. Only kb_add candidates, flagged questions and team-source candidates
        are swept: one the operator's CLI harvested onto the team store is that CLI's to
        expire. The flagged questions are swept after the per-person loop, in one call over
        the kb_ask harvester id with no reviewer and no reader: a core sweep that serves
        nothing, so a flagged question expires unapproved whoever its reviewer is. The
        team-source candidates are swept the same way, in one more call over the harvester id
        of every stored source state, made only when one is stored. A HivewiseError (a StoreError
        among them) is logged by type once and leaves the last sweep's time, so the next
        request sweeps again. Any other exception is a bug, which a retry would only repeat: it
        is logged once at ERROR by its type alone, the sweep's time is recorded, and the ids
        moved before it are returned. It never raises. `resolve_caller` runs this right after
        `refresh_owners`, before any acting block and never inside a batch, so its audit rows
        carry the actor "server" and no on-behalf-of, and a failure fails no request.
        """
        now = self.clock()
        if self._swept_at is not None and now - self._swept_at < EXPIRY_SWEEP_EVERY:
            return []
        window = timedelta(days=self.config.harvest.review_expiry_days)
        expired: list[str] = []
        try:
            for person in self.store.list_persons():
                expired += expire_candidates(
                    self.store,
                    reviewer=person.person_id,
                    now=now,
                    window=window,
                    actor="server",
                    only=is_kb_add,
                )
            expired += expire_candidates(
                self.store,
                reviewer=None,
                harvester_ids=[KB_ASK_HARVESTER_ID],
                now=now,
                window=window,
                actor="server",
                only=is_kb_ask,
            )
            states = self.store.list_source_states()
            if states:
                expired += expire_candidates(
                    self.store,
                    reviewer=None,
                    harvester_ids=[source_harvester_id(state.name) for state in states],
                    now=now,
                    window=window,
                    actor="server",
                    only=is_team_source,
                )
        except HivewiseError as exc:
            logger.warning("review queue not swept: %s", type(exc).__name__)
            return expired
        except Exception as exc:  # a bug: logged by type, never retried on every request
            logger.error("review queue sweep failed: %s", type(exc).__name__)
        self._swept_at = now
        return expired

    def sweep_questions(self) -> None:
        """Route again every open or flagged question whose expert can no longer read its
        scope (`reroute_open_questions`) and every open dispute that has no owner or whose
        owner can no longer read its scope (`reroute_open_disputes`, which makes no model
        call), then escalate
        every open question left with its expert past `[questions] escalate_days`
        (`escalate_due`), with one ingest context. So a reroute an erasure deferred is done
        by the next sweep.

        The order is reroute, then escalate, but it does not matter: the two act on disjoint
        questions. The reroute takes those whose expert is none or can no longer read the
        scope, and the escalation only those whose expert still reads it (ruling T9-1), so a
        question whose expert lost the scope is rerouted and never escalated, whichever runs
        first, and a reroute restarts the escalation window.

        It sweeps at most once per QUESTION_SWEEP_EVERY of the server's clock. A
        HivewiseError is logged by type once and leaves the last sweep's time, so the next
        request sweeps again. Any other exception is a bug, which a retry would only repeat:
        it is logged once at ERROR by its type alone and the sweep's time is recorded.
        It never raises. `resolve_caller` runs this right after `expire_review_queue`,
        before any acting block and never inside a batch, so its audit rows carry the actor
        "server" and no on-behalf-of, and a failure fails no request.
        """
        now = self.clock()
        swept = self._questions_swept_at
        if swept is not None and now - swept < QUESTION_SWEEP_EVERY:
            return
        try:
            context = self.ingest_context()
            reroute_open_questions(self.store, context=context, actor="server")
            reroute_open_disputes(self.store, context=context, actor="server")
            escalate_due(self.store, context=context, actor="server")
        except HivewiseError as exc:
            logger.warning("questions not swept: %s", type(exc).__name__)
            return
        except Exception as exc:  # a bug: logged by type, never retried on every request
            logger.error("question sweep failed: %s", type(exc).__name__)
        self._questions_swept_at = now

    def ingest_context(self, *, server_side: bool = False) -> IngestContext:
        """What ingest needs: a classify role with a fresh budget, the graph read now, the
        owners file as last loaded, `[ingest]`, `[questions]`, the server's clock, and the
        `[[sources]]` and `[models]` it runs with, against which a team source's item is
        checked for its opt-in."""
        settings, questions = self.config.ingest, self.config.questions
        return IngestContext(
            classifier=build_classifier(self.config),
            shortlist_k=settings.shortlist_k,
            graph=self.graph(),
            owners=self.owners(),
            server_side=server_side,
            contested_threshold=settings.contested_threshold,
            source_authority=settings.source_authority,
            now=self.clock,
            escalate_after=timedelta(days=questions.escalate_days),
            auto_close_confidence=questions.auto_close_confidence,
            sources=self.config.sources,
            models=self.config.models,
        )

    def person(self, person_id: str) -> Person:
        """The stored person; NotFound when absent."""
        person = self.store.get_person(person_id)
        if person is None:
            raise NotFound(person_id)
        return person

    def close(self) -> None:
        """Close the Slack app when it is open, the store and the issuer client."""
        try:
            if self.slack is not None:
                self.slack.close()
        finally:
            try:
                self.store.close()
            finally:
                self.http.close()
