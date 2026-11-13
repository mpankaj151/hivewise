# Hivewise M3b-2 Remote Team Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A member with no database access runs every remaining `kb` command against `kb server` over HTTP, as themself, signed in through the browser. The server expires and requeues its `kb_add` queue, shows an admin the held items no one else can settle, and syncs tombstones to members. The team tier runs under Docker Compose end to end, and the M3 exit is checked again over every new route.

**Architecture:** One credential carries every remote command: the signed-in session M3b-1 built. `kb login` gets it through a browser handoff. The CLI prints a link to `/auth/cli` carrying a PKCE-style challenge. The person, signed in in the browser, is shown a one-time code sealed to that challenge, and the CLI exchanges the code and its verifier at `POST /auth/cli/token` for a sealed `"session"` value. The CLI stores that value 0600 and sends it as the `hw_session` cookie, with the `Origin` the server names. So every remote call is the person in person (`caller.is_human`), through the unchanged `resolve_caller`.

On a member machine in team mode ("remote mode": `[team] server_url` set and the store not Postgres), each remaining command calls a JSON route instead of the local store. The new routes run the same core functions the CLI runs locally: `rule`, `confirm`, `forget_item`, `retract`, `reapprove`, `decline`, `dismiss`, `requeue`, `held`, `flagged_notes`, `counts_by_status(reader)` and `tombstones_since`. They run as the caller's `Reader`, keep the M3b-1 route order and existence-oracle rule, and answer core models or the small wire models in `hivewise_core.wire`, which both sides import.

An operator whose `kb.toml` opens the Postgres store keeps running every command directly, as M3b-1 left it. The Compose tier packages `kb server` with the pgvector image. Its end-to-end run is a CI job, driving a fake OIDC issuer served from the same image.

**Tech Stack:** Python 3.12 (uv-managed), the uv workspace, pydantic 2, httpx, typer, `mcp>=2.3,<3`, starlette, uvicorn, PyJWT, psycopg 3 + pgvector, pytest, ruff, mypy, all as M3b-1 pinned them. **No new Python dependency.** What this plan adds and names was verified 2026-11-12:
- The Docker image `python:3.12.16-slim-bookworm`. Docker Hub's tag API answers it, last updated 2026-11-05T17:07:40Z.
- The image `ghcr.io/astral-sh/uv:0.9.30`. GHCR's manifest endpoint answers 200 for the tag. 0.9.30 is the uv the workspace runs locally (`uv --version`: `uv 0.9.30 (ea4560831 2026-02-04)`). The Dockerfile copies `/uv` and `/uvx` from it.
- The image `pgvector/pgvector:0.8.7-pg17`. Docker Hub last updated it 2026-10-31T10:03:35Z. CI already runs it.
- `uv sync --locked --no-dev --package <name> --extra <extra>`: each flag appears in uv 0.9.30's `uv sync --help` (`--package` syncs a specific workspace package; `--extra` includes that package's optional dependencies).
- `docker compose up --build --wait --wait-timeout <s>` and `docker compose down -v`: each flag appears in the local Compose v5.1.1's `docker compose up --help`.
- From the installed packages: starlette 1.10.0's `HTMLResponse` (`starlette/responses.py:178`), and httpx 0.28.1's `Client.request(method, url, *, params=..., json=..., headers=...)` (`httpx/_client.py:771`). mcp 2.3.0's `streamable_http_client(url, *, http_client=...)` (`mcp/client/streamable_http.py:713`) with `mcp.client.Client`, as M3b-1 used them. click 8.5.0's `CliRunner` result has separate `stdout` and `stderr`, which the M3b-1 e2e relies on.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Identity and scopes": People, Principals and D27; Harvester keys.
- "Architecture": the Review row, on expiry and requeue.
- "Status lifecycle": the `held` and `expired` rows.
- "Withdrawal": a held item.
- "Store adapter interface": `tombstones_since`, and the RLS sentence.
- "Privacy pipeline": text that enters through tools, and where text leaves the machine.
- "Security > Erasure": the Member-local queues row, and Keyed hashes.
- "Serving", "Data flows" (Cold start, Feedback), "Topic owners", "Error handling", "Evaluation and testing" (End to end, the release gates), "Repo layout" (`deploy/`), and "Milestones > M3" and D8.

The plan builds on `docs/superpowers/plans/2026-10-28-hivewise-m3b-team-substrate.md`, whose "Second part (M3b-2)" paragraph is this plan's scope. It decides on every open carry in `docs/superpowers/followups/2026-10-28-m3b-deferred.md`.

## Scope

One plan, fifteen tasks, so no split. Every item in M3b-1's "Second part (M3b-2)" is here:
- the remote commands (Tasks 5 to 12);
- held-item discoverability for an admin (Tasks 2 and 9);
- member tombstone sync (Task 12);
- server-side expiry and requeue of the `kb_add` queue (Task 10);
- the Docker Compose tier and its end-to-end run (Task 14).

The open carries are decided below in Global Constraints and built in Tasks 1, 3, 4 and 8. The M3 exit is re-checked in Tasks 13 and 15.

Out, as the brief and the spec say: `kb_ask`, question matching, the notifier, Slack, team sources, Helm, the git adapter, `kb forget --person`, erasure reports, and export/import.

## Global Constraints

### Inherited

Everything in the M1, M2a, M2b, M3a and M3b-1 plans' Global Constraints still binds. That includes:
- secrets never in logs, exceptions, status output, responses, audit rows or test assertions;
- synthetic fixtures; API keys only from the env var the config names; error messages naming exception types or status codes only;
- the scope filter inside every retrieval query, with RLS as a second enforcement and never a replacement;
- approval always human, and `HIVEWISE_TEST=1` enabling nothing new;
- tests never reading real `~` paths, and every mutating store call audit-logged;
- the existence-oracle rule, the one `Caller` resolution, the cookie and CSRF rules, the no-`await`-inside-an-acting-block route order, and the U+0000 refusal on every route that writes caller text or hands it to Postgres;
- shared test helpers in `hivewise_server.testing` (M3b-1 pre-flight ruling 1), and a full-suite PASS gate (ruling 12).

The M3b-1 rulings stand unchanged:
- on-behalf-of is the sealed `POST /v1/obo` grant, and the `hivewise_app` grant guard stays;
- a per-item `StoreError` on push answers 409, and a refused bearer is audited with at most its token id;
- team-mode `kb review accept` and `kb add` refuse until `enrolment.json` records enrolment, and `revoked_key` items return to review unapproved;
- the server lists and accepts only `kb_add` candidates;
- every MCP vote is an agent vote, and `/mcp` advertises no OAuth flow;
- `NotAuthorised` answers exactly as `NotFound`, unknown push keys verify against a dummy key, and a lost Postgres connection answers `StoreError` once, then reopens.

The constraints restated below are the ones this plan's tasks touch, or new ones.

### Remote mode and the CLI credential

- **Remote mode** is `remote_mode(config) = config.team.server_url is not None and config.store.adapter != "postgres"` (`hivewise_harvester.remote`). In it, `kb search`, `kb brief`, `kb hook session-start`, `kb disputes`, `kb rule`, `kb feedback`, `kb confirm`, `kb retract`, `kb forget`, `kb key list`, `kb key revoke`, `kb review held`, `reapprove`, `decline` and `dismiss`, the server sections of `kb review list` and `kb status`, and `kb review show`, `accept`, `reject` and `requeue` with `--server` all call the server and never the local store's copy of the team state.
  - `kb add`, `kb review accept` without `--server` and `kb enrol` keep their M3b-1 behaviour; `kb push` and `kb harvest` keep theirs except for the best-effort tombstone sync Task 12 adds in remote mode.
  - An operator whose `kb.toml` says `[store] adapter = "postgres"` is never in remote mode. Every command runs on the team store, as M3b-1 built it.
  - M3b-1's team-mode refusal of `kb key revoke` (`_revoke_on_the_server`) is replaced by the remote revoke (Task 8).
- **The CLI credential is the signed-in session, and nothing else** (spec Identity and scopes > Principals: people sign in with OIDC; D27).
  - The session is a `seal({"person_id": P}, purpose="session", ttl=[server] session_hours)`, minted only by `POST /auth/cli/token`. It is sent only as the `hw_session` cookie, with the `Origin` header the token response named (`ctx.public_url`), to `[team] server_url` and no other host.
  - So a remote command runs as the person in person: `caller.is_human`, through the unchanged `resolve_caller` and `session_person`, CSRF rule included.
  - An agent token is not a human and could not review, rule, forget or revoke. A device key is a push credential. Neither ever authenticates a remote command.
  - `kb login` refuses a session whose person is not `[solo] person_id`. `open_remote` refuses one saved for another server URL or another person, with no request sent. The CLI never judges expiry itself, since the server's clock decides: a 401 says to run `kb login`.
  - **No `session.json` is a normal state, not a failure,** for the three commands a member in team mode runs before ever signing in: `kb status` (Tasks 5 and 11), `kb review list` (Tasks 9 and 10) and the tombstone sync inside `kb push` and `kb harvest` (Task 12). Each treats `RemoteError("not_signed_in")` as "no server part": it prints only its local output, writes nothing to stderr and keeps its exit code. Every other `RemoteError`, raised once a session file exists, keeps the failure line and exit each task names. Every other remote command still exits 1 with `not signed in to <host>; run kb login`.
- **CLI credentials on disk.** `<dir>/session.json` and `<dir>/login.json` are written through `harvest._write_atomically` (created 0600). Their secret fields (`session`, `verifier`) are pydantic `Field(repr=False)`, never printed, never in `--json` output, an exception, a log line or a test assertion.
  - Every test check of a session, CLI code or verifier against printed output, audit rows or request bodies is a bare boolean computed first, as `test_server_tokens.py` does: `leaked = any(session in text for text in kb.printed)` then `assert not leaked`, so no failure message can print the value (Tasks 5 and 13).
  - The one-time code and the verifier are never logged, echoed or audited by the server.
  - The CLI's own requests set the `Cookie` header themselves. Tests isolate the browser's cookie jar from the CLI (`MemberKb`).
- **Free text is redacted before it leaves the machine.** Every free-text argument a remote command sends passes `redact_text(..., blocklist=solo.config.privacy.blocklist)` on the member's machine first: a search query, a project, a feedback note, a ruling claim, a revocation reason. The server redacts again with its own blocklist. A `RedactionError` stops the command with exit 1 and nothing sent.
  - `_text_leaves_machine(config)` gains, in remote mode, the line `f"kb's remote commands send their arguments (search queries, projects, feedback notes, ruling claims, revocation reasons) to {_host(server_url)}"`.

### The new routes

- **Human-only routes.** These need `caller.is_human`: every new write route (rule, confirm, forget, retract, reapprove, decline, dismiss, requeue), every private read (held, notices, flagged notes, status, tombstones, the expired queue). Anyone else goes through `forbid(ctx, caller, "humans_only", action=<the route's action>, related_id=<the path id or None>)`, which answers 403 `{"error": "humans_only"}`, audited `refused_<action>`. The CLI sign-in routes are outside this rule: `GET /auth/cli` takes only the browser session (400 `session_only` for any `Authorization` header), and `POST /auth/cli/token` is unauthenticated, its code and verifier being the proof.
  - Review is human, and so are approval and erasure. A ruling is an approval, and a confirm, a forget or a retract is a governance act a person answers for.
  - `GET /v1/disputes` is a read for any caller, as `kb_brief`'s disputes are: it lists what the caller's `Reader` reads, so a bot sees only its bound scopes.
  - `human_person` runs first, right after `resolve_caller` and before any path id, query parameter or body is read, in its own `with caller.acting(ctx.store):` block that holds no `await`. So a non-human caller gets 403 `humans_only` on a human-only route whatever its id, `since` or body. The route helpers do this for every human-only POST: `run_path_handler(..., human_action=...)` and `run_handler(..., human_action=...)` (Task 7). A refusal's `related_id` is the path id only when it matches `ITEM_ID_PATTERN`, else `None`, so no raw path text reaches the ids-only audit log (keys' `_key_shaped` is the precedent).
- **The existence-oracle rule on every new route.** A path id that is not 26 Crockford base32 characters (`ITEM_ID_PATTERN`) answers 404 `{"error": "not found"}` before any store call (`path_id`, Task 7). A `NotFound` and a `NotAuthorised` answer identically, 404 `{"error": "not found"}`, through `http_error`. Core still audits `refused_<action>` before it raises.
  - A response names an id only when the caller reads its scope. Counts are counted over those filtered lists, as the M3b-1 final review ruled for the key-revoke response (I1).
- **No route reroutes disputes.** Routing already runs where eligibility changes: `refresh_owners` on an `owners.toml` reload, and the persons PATCH on a membership change. So the new disputes, rule and status routes read the stored owner and write nothing they do not need to. The local CLI keeps its pre-command reroute, because it has no such hook.

### Decided carries

- **Reader-scoped aggregates (the M3b-1 Task 4 carry).** `Store.counts_by_status(reader)` counts only rows in scopes the reader reads, and never a `candidate` or `expired` row, because another person's review queue is private. The caller's own queue is counted by the queue section instead.
  - Remote `kb status` and the operator's team-store `kb status` both use it.
  - Neither prints `last_activity` (`null` in `--json`). The newest audit row on a team store is any scope's activity.
- **`slack_user_id` and `git_email` stay inert labels until M4 (the M3b-1 Task 11 carry, deferred).** No code in this plan reads either field to attribute an author, route a notice or authorise a call. M4's Slack app is the first consumer (spec Serving > Slack app: "as the person linked to the invoking Slack user"), and its OAuth install is the first place a link can be proved. So uniqueness and proof of ownership land there, before the first read. The field stays self-settable as M3b-1 built it.
- **Display names are unique at sign-in (final review M4, decided: disambiguate at sign-in).** A person created by `sign_in` whose cleaned display name another stored person already holds is created as `unique_display_name(name, person_id, others)` (Task 3). "Holds" means another person's normalised display name or confirmed speaker name.
  - An admin's `PATCH` to a held display name is refused 400.
  - Tombstone keys stay as the spec writes them (spec Erasure > Keyed hashes: under the person id and the normalised display name). One person's name stone then never blocks a namesake who signed in later.
- **Per-deployment Postgres role (final review I4, built).** `[store] app_role` (default `"hivewise_app"`) names the role the store runs as. On every open, the store grants that role on its schema and revokes the cluster-wide `hivewise_app`'s privileges there when the names differ (Task 4). `0001_init.sql` is applied history and stays unchanged.
  - Two deployments on one cluster are isolated only when they differ in both of these:
    1. their `[store] app_role`;
    2. their DSN login user: a distinct, non-superuser login that owns its own schema and is granted only its own app role.

    `grant_app_role` grants the role `TO current_user`, so one login shared by two deployments owns both schemas and holds both roles, and can `SET ROLE` or `RESET ROLE` into the other's rows. A shared login is not isolated, and no setting makes it so.
  - `0001_init.sql` still creates `hivewise_app` and grants it to every migrating owner, a custom-role deployment's owner included. So a deployment left on the default role is readable by every other deployment's owner on the cluster through `SET ROLE hivewise_app`. On a shared cluster every deployment, the first included, must set a non-default `[store] app_role`. A deployment that keeps the default needs a cluster of its own, as M3b-1 said.

### Environment, tests and commits

- **Postgres in tests:** every Postgres test calls `hivewise_postgres.testing.require_dsn()`. Without `HIVEWISE_PG_DSN` it `pytest.skip`s with the reason `HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md`, and never errors. CI runs it against `pgvector/pgvector:0.8.7-pg17`. The server tests' `store` fixture already runs every server test on memory and Postgres.
- **Docker in tests:** the Compose end-to-end module skips unless `HIVEWISE_COMPOSE_URL` is set, with the reason `HIVEWISE_COMPOSE_URL is not set; the compose-e2e CI job runs it`. Only the `compose-e2e` CI job sets it. Every image is pinned by exact tag.
- **OIDC in tests:** offline, through `hivewise_core.testing.oidc.FakeIssuer`. In the Compose job the same class is served over HTTP inside the Compose network by the test-only module `hivewise_server.testing_issuer`. `kb server` never imports that module, and it is never in the production Compose file.
- **No model API key exists here.** The 85% real-model conflict-accuracy exit is a controller step, recorded "not measured (no key)" when none is present (Task 15).
- **Run steps:** every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b2-venv` and runs each tool through `uv run --project .`. "Run → FAIL" means `uv run --project . pytest <the task's test files> -q`. The **PASS gate** of every task is the full gate, which every task's last run step names:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b2-venv && uv run --project . pytest -q && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check .
  ```
- **Test module basenames stay unique** across the workspace: no `tests/__init__.py`, default import mode. The new modules are:
  - `adapters/postgres/tests/test_pg_roles.py`;
  - `harvester/tests/test_remote.py`;
  - `server/tests/test_display_names.py`, `test_server_cli_auth.py`, `test_remote_reads.py`, `test_server_disputes.py`, `test_server_items.py`, `test_server_held.py`, `test_server_queue.py`, `test_server_status.py`, `test_server_tombstones.py`, `test_server_leaks_remote.py` and `test_compose_e2e.py`.
- **Commits:** commit after every task, one `git` command per Bash call (the worktree guard refuses chained git), with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push.

## Review Focus

1. **A CLI code or session that authenticates the wrong party.** Each of these must answer 400 `{"error": "cli_code"}`, audited `refused_cli_sign_in`, and mint nothing:
   - a code exchanged with another verifier;
   - a code past its 5 minutes;
   - a session, OIDC, enrol or obo seal presented as a code;
   - a code minted for a person no longer stored.

   `session.json` must be 0600 and its value must appear in no CLI output, and a session saved for another server URL or person must send no request. Pinned in Task 5 (`test_cli_code_exchange_refuses_foreign_and_stale_codes`, `test_kb_login_keeps_the_session_private_and_bound`).
2. **An unreadable id answered differently from an absent one, on a new route.** Rule, confirm, forget, retract, reapprove, decline and dismiss must answer an id in a scope the caller cannot read exactly as an absent id and a malformed one: 404 `{"error": "not found"}`. Pinned in Task 13 (`test_every_new_route_answers_unreadable_absent_and_malformed_ids_alike`).
3. **Aggregates that count other scopes or other people's queues.** Remote `kb status` and the operator's team-store `kb status` must count only rows the reader reads, and no other person's candidates or expired rows. Pinned in Task 1 (`test_counts_by_status_for_a_reader_counts_only_its_scopes`, `test_counts_by_status_sets_the_readers_scopes`) and Task 11 (`test_status_counts_only_what_the_caller_reads`).
4. **The server's expiry sweep or requeue touching the wrong rows.** The sweep must expire only unapproved `kb_add` candidates past the window. It must spare a pending-write one, one requeued within the window and a harvested one. Requeue must revive only the caller's own expired `kb_add` candidates. Pinned in Task 10 (`test_the_sweep_expires_only_stale_unapproved_kb_add_candidates`, `test_requeue_and_the_expired_list_are_the_callers_own`).
5. **A session-start hook that fails or hangs a session.** With the server down, the session gone or rejected, or a body that is not a brief, `kb hook session-start` must exit 0, with each connect, write and read wait bounded by `HOOK_TIMEOUT` (5 s; `httpx.Timeout(5.0)` is a per-phase limit, not a total deadline), and print nothing to stdout. Pinned in Task 6 (`test_hook_session_start_never_fails_in_remote_mode`).

---

## File Structure

```
core/hivewise_core/store.py                       Store.counts_by_status(reader=None)
core/hivewise_core/memory_store.py                counts_by_status(reader)
core/hivewise_core/testing/contract.py            counts-by-reader contract test
core/hivewise_core/withdrawal.py                  key_person (public), orphaned_held, decline lets an admin settle an orphaned hold
core/hivewise_core/review.py                      expired_documents / find_document / requeue take only= (Task 1); expire_candidates too (Task 10)
core/hivewise_core/privacy/redact.py              redact_line (the one revocation-reason rule; deferred minor folded)
core/hivewise_core/wire.py                        NEW: response models both sides import (DisputeView, WithdrawalSummary, HeldView, HeldOutcome, FlaggedNote, QueueCounts, TeamStatus, TombstoneEntry, TombstonePage)
core/hivewise_core/config.py                      StoreConfig.app_role
adapters/sqlite/hivewise_sqlite/store.py          counts_by_status(reader)
adapters/postgres/hivewise_postgres/store.py      counts_by_status(reader); PgStore(app_role=...)
adapters/postgres/hivewise_postgres/connection.py set_role(conn, role), grant_app_role(conn, role), HIVEWISE_WRITE_LOCK; ensure_meta(..., app_role) grants items_vec to the configured role
adapters/postgres/hivewise_postgres/__init__.py   open_pg_store passes [store] app_role
server/hivewise_server/identity.py                name_held, unique_display_name; sign_in disambiguates
server/hivewise_server/session.py                 Purpose gains "cli"
server/hivewise_server/context.py                 expire_review_queue
server/hivewise_server/principals.py              resolve_caller sweeps the queue after refresh_owners
server/hivewise_server/handlers.py                human_person; review_expired, review_requeue; RequeueArgs, RuleArgs, ForgetArgs, EmptyArgs
server/hivewise_server/routes/__init__.py         path_id, run_path_handler(human_action=); run_handler(human_action=None)
server/hivewise_server/routes/cli.py              NEW: GET /auth/cli, POST /auth/cli/token
server/hivewise_server/routes/disputes.py         NEW: GET /v1/disputes, POST /v1/disputes/{id}/rule
server/hivewise_server/routes/items.py            NEW: POST /v1/items/{id}/confirm, /forget, /retract
server/hivewise_server/routes/held.py             NEW: GET /v1/review/held, POST /v1/review/held/{id}/reapprove, /decline, GET /v1/review/notes
server/hivewise_server/routes/notices.py          NEW: GET /v1/notices, POST /v1/notices/{id}/dismiss
server/hivewise_server/routes/review.py           + GET /v1/review/expired, POST /v1/review/requeue
server/hivewise_server/routes/status.py           NEW: GET /v1/status
server/hivewise_server/routes/tombstones.py       NEW: GET /v1/tombstones
server/hivewise_server/routes/persons.py          _holds -> identity.name_held; PATCH refuses a held display name
server/hivewise_server/routes/keys.py             reason through redact_line
server/hivewise_server/app.py                     registers the new ROUTES
server/hivewise_server/testing.py                 UnclosedClient, Recorded, Recording (moved from the e2e), MemberKb, member_directory, cli_login
server/hivewise_server/testing_issuer.py          NEW: FakeIssuer served over HTTP for the Compose e2e (test-only)
harvester/hivewise_harvester/remote.py            NEW: CliSession, PendingLogin, CliToken, remote_mode, RemoteError, Remote, segment, open_remote, model, models, sync_tombstones
harvester/hivewise_harvester/team.py              own_rows
harvester/hivewise_harvester/push.py              drop_tombstoned
harvester/hivewise_harvester/harvest.py           HarvestStatus.tombstones_until
harvester/hivewise_harvester/hook.py              session_start briefs from the server in remote mode
harvester/hivewise_harvester/keys.py              enrolled_key_id
harvester/hivewise_harvester/cli/_common.py       _with_remote, _remote_failure, the remote text-leaves line
harvester/hivewise_harvester/cli/__init__.py      kb login, kb logout; remote search, brief, status, forget; push/harvest sync tombstones
harvester/hivewise_harvester/cli/team_cmd.py      remote disputes, rule, feedback, confirm, retract, key list, key revoke
harvester/hivewise_harvester/cli/review_cmd.py    remote held, reapprove, decline, dismiss; list's server sections; show/accept/reject/requeue --server; admin's orphaned held (local)
deploy/compose/{Dockerfile,docker-compose.yml,docker-compose.e2e.yml,kb.toml,e2e/kb.toml,.env.example}  NEW
.dockerignore                                     NEW
.github/workflows/ci.yml                          compose-e2e job
README.md, CONTRIBUTING.md, docs/superpowers/followups/2026-10-28-m3b-deferred.md (marks)
```

---

### Task 1: Reader-scoped status counts

The M3b-1 Task 4 carry. `kb status` on the team store prints counts and the last activity across scopes the operator may not read. After this task, a reader's counts cover only its scopes, on every adapter, and on Postgres inside the reader's `hivewise.scopes` setting too. On the team store the operator's expired queue and rejections are their own, since the server's sweep (Task 10) expires other members' `kb_add` candidates into scopes the operator reads.

**Files:**
- Modify: `core/hivewise_core/store.py` (the protocol), `core/hivewise_core/memory_store.py`, `adapters/sqlite/hivewise_sqlite/store.py:962`, `adapters/postgres/hivewise_postgres/store.py:1034`, `core/hivewise_core/testing/contract.py`, `core/hivewise_core/review.py` (`expired_documents`, `find_document`, `requeue` take `only`), `harvester/hivewise_harvester/team.py` (`own_rows`), `harvester/hivewise_harvester/cli/__init__.py` (`status`), `harvester/hivewise_harvester/cli/review_cmd.py` (`review_list`, `review_show`, `review_requeue`)
- Test: the contract, through `core/tests/test_memory_store.py`, `adapters/sqlite/tests/test_sqlite_store.py` and `adapters/postgres/tests/test_pg_store.py`; `adapters/postgres/tests/test_pg_rls.py`; `harvester/tests/test_review.py`; and `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `Reader`, `Status`, `SqliteStore.counts_by_status`, `PgStore._scoped(reader)`, `_tx(write=False)`, and the harvester test fixture `adapter_dir(request, tmp_path, monkeypatch)`.
- Produces: `Store.counts_by_status(self, reader: Reader | None = None) -> dict[str, int]`. With `None` it is unchanged: every row, keyed by status value, sorted, and a status no row has is absent. With a reader it counts only rows whose scope `reader.can_read`, and leaves out every `candidate` and `expired` row. `reader.scopes is None` means every scope, still without those two statuses. An empty `reader.scopes` returns `{}`.
  - SQLite adds `WHERE status NOT IN ('candidate', 'expired') AND scope IN (...)`, the latter only when the reader is restricted.
  - Postgres runs the same SQL inside `self._scoped(reader)`, so RLS enforces it a second time.
  - Memory filters its rows.
- Produces, in `review.py`, an `only: Callable[[Item], bool] | None = None` keyword:
  - `expired_documents(store, *, reader, only=None)` keeps only the expired items `only` passes.
  - `find_document(store, target, *, reviewer, reader, only=None)` passes `only` to its expired lookup.
  - `requeue(store, target, *, reader, actor, only=None)` resolves `target` among `expired_documents(store, reader=reader, only=only)`, so any other item is `NotFound`.
- Produces, in `harvester/hivewise_harvester/team.py`: `own_rows(solo: Solo) -> Callable[[Item], bool] | None` is `None` off the team store, else a predicate passing an item whose `core.author.person_id == solo.person_id`.
- Produces, on the team store (`solo.on_team_store`), the operator's own queue only:
  - `kb status` computes `counts` as `solo.store.counts_by_status(solo.reader if solo.on_team_store else None)`. `last_activity` is `None` when `solo.on_team_store`. The text line for it is unchanged, since `status` prints no `last_activity` line today; only `--json` carries it.
  - `queue["expired"]` counts `review.expired_documents(..., only=team.own_rows(solo))`.
  - `rejections` counts only the audit rows whose `actor == solo.person_id`.
  - `kb review list`'s expired section, `kb review show` and `kb review requeue` pass `only=team.own_rows(solo)`. Off the team store every one of these is unchanged.

- [ ] **Step 1: Failing tests**

```python
# core/hivewise_core/testing/contract.py (StoreContract)
def test_counts_by_status_for_a_reader_counts_only_its_scopes(self, store) -> None:
    # ACTIVE in team:platform and team:finance, HELD in team:platform, CANDIDATE and EXPIRED in team:platform
    # (make_item(..., scope=...), insert / put_candidate / update_state)
    # positive control: store.counts_by_status() == {"active": 2, "candidate": 1, "expired": 1, "held": 1}
    # store.counts_by_status(Reader(person_id="p1", scopes=frozenset({"team:platform"}))) == {"active": 1, "held": 1}
    # store.counts_by_status(Reader(person_id="p2", scopes=frozenset({"team:finance"}))) == {"active": 1}
    # store.counts_by_status(Reader(person_id="x", scopes=frozenset())) == {}
    # store.counts_by_status(Reader(person_id="solo", scopes=None)) == {"active": 2, "held": 1}

# adapters/postgres/tests/test_pg_rls.py
def test_counts_by_status_sets_the_readers_scopes(store, monkeypatch) -> None:  # Review Focus 3
    # _seed(store); wrap store._scoped (monkeypatch.setattr on the instance) to record each reader it is given and delegate;
    # _tx enters _scoped(None) itself around every transaction, so a correct call records None too: compare only the non-None readers;
    # store.counts_by_status(FINANCE) counts no platform row ({"active": 2}: the finance and org items) and [r for r in recorded if r is not None] == [FINANCE];
    # clear recorded; positive control: store.counts_by_status(SOLO) == {"active": 4} and [r for r in recorded if r is not None] == [SOLO]

# harvester/tests/test_review.py
def test_expired_documents_find_document_and_requeue_honour_only(store) -> None:
    # two EXPIRED items of two authors in one readable scope: expired_documents(..., only=<author A>) lists only A's;
    # find_document(<B's id>, ..., only=<author A>) -> NotFound; requeue(<B's id>, ..., only=<author A>) -> NotFound and B stays EXPIRED; requeue of A's id -> [A's id]

# harvester/tests/test_cli.py
def test_team_store_status_counts_only_the_operators_scopes(adapter_dir) -> None:
    # parametrised by adapter_dir: on "sqlite" kb status --json counts every row as before and last_activity is a string;
    # on "postgres" (skips without the DSN): first re-put the operator through a short-lived PgStore on the schema DSN (os.environ["HIVEWISE_PG_DSN"], as adapter_dir builds it) as
    #   Person.build(person_id="solo", display_name="Me", teams=["platform"], org="acme", admin=True), since adapter_dir stores solo with no team and the CLI never writes persons there;
    #   then seed an ACTIVE team:finance item the operator (platform) cannot read and an ACTIVE team:platform one,
    #   an EXPIRED kb_add item another person authored in team:platform, and a reject_<reason> audit row with another person as actor;
    # kb status --json -> counts == {"active": 1}, last_activity is None, queue["expired"] == 0 and rejections holds nothing of the other actor's row;
    # the text output names no finance count; kb review list prints no expired section; kb review requeue <the other's id> exits 1 "not found: <id>"
    # positive control: an EXPIRED item the operator authored -> queue["expired"] == 1 and kb review list lists it
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `counts_by_status(reader)` on the protocol, memory, SQLite and Postgres, the `only` keywords, `own_rows`, and the team-store `kb status` and `kb review` changes.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/store.py core/hivewise_core/memory_store.py adapters/sqlite/hivewise_sqlite/store.py adapters/postgres/hivewise_postgres/store.py core/hivewise_core/testing/contract.py core/hivewise_core/review.py harvester/hivewise_harvester/team.py harvester/hivewise_harvester/cli/__init__.py harvester/hivewise_harvester/cli/review_cmd.py adapters/postgres/tests/test_pg_rls.py harvester/tests/test_review.py harvester/tests/test_cli.py`
  - `git commit -m "feat(store): status counts scoped to a reader" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 2: Held items no reader can settle are an admin's to find and decline

This is the M3a carry, reached through M3b-1. Under a restricted reader, a held item whose key's person can no longer read its scope is neither listed nor counted by `review.held`. It waits forever, since only that person may settle it, and re-approval would fail its read check anyway (spec Withdrawal: a failed check counts as a decline).

This task makes such an item discoverable to an admin who reads its scope, and lets that admin decline it. Re-approval stays the key's person's alone, because approval is human and the approver must read the scope (spec Ingest step 1).

**Files:**
- Modify: `core/hivewise_core/withdrawal.py` (`_key_person` → `key_person`, `_check_signer`, `decline`, new `orphaned_held`), `harvester/hivewise_harvester/cli/review_cmd.py` (`review_held`, local), `harvester/hivewise_harvester/cli/__init__.py` (`status`)
- Test: `core/tests/test_withdrawal.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `ScopeGraph.can_read`, `ScopeGraph.is_admin`, `Store.search(SearchQuery(statuses={Status.HELD}, k=SEARCH_MAX), reader)`, `_decline`, `_refuse`, `_NOT_THE_SIGNER`, `team.ingest_context`.
- Produces, in `withdrawal.py`:
  - `key_person(store: Store, item: Item) -> str | None` is the existing `_key_person` made public. Every call site is updated.
  - `orphaned_held(store: Store, *, graph: ScopeGraph, reader: Reader) -> list[Item]`: the HELD items `reader` reads whose `key_person` is `None`, or is a person `graph.can_read(person, str(item.core.scope))` is False for. Sorted by id.
  - `decline(store, item_id, *, person_id, context, actor)` keeps its signature. Its `_check_signer` call now passes `admin_orphan=True`.
  - `_check_signer(..., admin_orphan: bool = False)`, when `admin_orphan` is set, also passes a runner who meets all of these:
    - `context.graph.is_admin(person_id)`;
    - `context.graph.can_read(person_id, scope)`;
    - the item is HELD;
    - its `key_person` is `None` or cannot read the scope now.

    Every other refusal and its order are unchanged. The decline itself is `_decline` as today: withdrawn, row removed, no tombstone, co-contributors notified, audited `delete_item` with the admin as actor, as `_decline_writes` writes it through `store.delete_item` (no action named `decline` is written). `reapprove` never passes `admin_orphan`.
- Produces, CLI (local and team store):
  - `kb review held`, when `team.ingest_context(...).graph.is_admin(solo.person_id)`, prints after its own lines `held whose key's person cannot read them:` and one `  <id>  <claim>` line per `orphaned_held(...)` item. The section is omitted when empty.
  - `kb status` gains `"held_orphaned": [ids]` in `--json`. It is `[]` for a non-admin, and is always present after `"held"`. The text line `held without a reader to re-approve: <ids>` is omitted when empty.

- [ ] **Step 1: Failing tests**

```python
# core/tests/test_withdrawal.py
def test_orphaned_held_lists_held_items_whose_key_person_cannot_read_them(store, clock) -> None:
    # bob (p2) signs and pushes a team:platform item, then is moved out of team platform (graph without it); his key is revoked compromised_since before it -> HELD
    # orphaned_held(store, graph=<new graph, root's Person with teams=["platform"], org="acme">, reader=<root's reader in it>) == [the item]; for alice (platform, not admin) reading it the call still lists it
    # (orphaned_held is the listing; the admin gate is the CLI's and the route's); an item whose key person reads its scope is absent;
    # an item whose key record is gone (store has no key) is listed
def test_an_admin_declines_an_orphaned_held_item_but_not_one_its_key_person_reads(store, clock) -> None:
    # every refusal runs first, the orphaned item still HELD after each (decline removes the row, so a later refusal would be NotFound):
    # root's reapprove of the orphaned item -> NotAuthorised, audited refused_reapprove (reapprove stays the key person's); an admin who cannot read the scope declining it -> NotAuthorised;
    # root declining a held item whose key's person still reads the scope -> NotAuthorised, audited refused_decline;
    # then root (admin, reads platform) declines the orphaned item -> WithdrawalReport; the row is gone, no tombstone written (has_tombstone for every key is None), an audit row action "delete_item" with actor root and item_id the held id

# harvester/tests/test_cli.py
def test_kb_review_held_and_status_show_an_admin_the_orphaned_held_items(tmp_path) -> None:
    # kb init; the [solo] person is the admin of a team store graph (persons written through open_solo(tmp_path).store, as the M3a CLI tests do);
    # a held item whose signer's person is outside its scope -> kb review held prints "held whose key's person cannot read them:" then "  <id>  <claim>";
    # kb status prints "held without a reader to re-approve: <id>" and --json held_orphaned == [<id>]; with admin removed both are absent and held_orphaned == []
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `key_person`, `orphaned_held`, `_check_signer(admin_orphan=...)`, and the two CLI outputs.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/withdrawal.py core/tests/test_withdrawal.py harvester/hivewise_harvester/cli/review_cmd.py harvester/hivewise_harvester/cli/__init__.py harvester/tests/test_cli.py`
  - `git commit -m "feat(withdrawal): an admin finds and declines held items no reader can settle" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 3: Display names unique at sign-in

This decides final review M4: disambiguate at sign-in. Tombstones are keyed under `person:<id>` and `name:<normalised display name>` (spec Erasure > Keyed hashes). Two people with one display name would therefore block each other's copies of a claim one of them forgot. Keying name stones only for unlinked authors would contradict the spec's "every author key of the forgotten author", so the names are made unique instead.

**Files:**
- Create: `server/tests/test_display_names.py`
- Modify: `server/hivewise_server/identity.py`, `server/hivewise_server/routes/persons.py` (`_holds` moves to `identity.name_held`; `_update` refuses a held display name)
- Test: `server/tests/test_display_names.py`, `server/tests/test_identity.py`, `server/tests/test_server_persons.py`

**Interfaces:**
- Consumes: `display_name_from(claims)`, `DISPLAY_NAME_LIMIT = 80`, `one_line_safe`, `normalise_claim`, `Store.list_persons`, `sign_in`'s batch, and `persons._update` / `_fresh`.
- Produces, in `identity.py`:
  - `name_held(persons: Sequence[Person], normalised: str) -> bool`: the body of `persons._holds`, unchanged. `persons.py` imports it, and `_holds` is removed.
  - `unique_display_name(name: str, person_id: str, others: Sequence[Person]) -> str`. It returns `name` when `not name_held(others, normalise_claim(name))`. Otherwise it returns `f"{one_line_safe(name, limit=DISPLAY_NAME_LIMIT - 9)} ({person_id[-6:]})"`, and when that is held too, `f"{one_line_safe(name, limit=DISPLAY_NAME_LIMIT - 29)} ({person_id})"`. The result is always at most 80 characters.
- Produces: `sign_in` creates a new person with `display_name=unique_display_name(display_name_from(claims), person_id, store.list_persons())`, inside its existing batch. On Postgres the writer lock then serialises two concurrent namesakes. A later sign-in still changes nothing but `admin`.
- Produces: `PATCH /v1/persons/{id}` with `display_name` set raises `ValueError("display name is held by another person")` → 400, writing nothing, when `name_held(others, normalise_claim(new.display_name))`. The check runs inside the batch after `_fresh`. It is admin-only already (`ADMIN_FIELDS`).
- A non-admin's speaker-name confirmation refuses a name another person holds (M3b-1 Task 11, now through `name_held`); an admin's is unchanged and may link one. A confirmed speaker name is not a tombstone key in M3 (`author_keys` keys only `person:<id>` and the item author's display name; `kb forget --person` is out of scope), so this does not reopen the final-review M4 collision.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_display_names.py
def test_a_namesake_is_created_with_a_distinct_display_name(store, clock) -> None:
    # put_person(Person(person_id=A, display_name="Alex Kim", ...)); p = sign_in(store, Claims(sub="sub-b", name="alex  KIM", ...), admin_emails=[], now=...)
    # normalise_claim(p.display_name) != normalise_claim("Alex Kim") and p.display_name.endswith(f"({p.person_id[-6:]})") and len(p.display_name) <= 80
    # a name held as A's confirmed speaker name ("A. Kim") is disambiguated alike; a fresh name ("Blair Lee") is kept verbatim; an 80-character held name stays <= 80;
    # sign_in again for sub-b returns the same display name
def test_namesakes_share_no_tombstone_key(store, clock) -> None:
    # after the namesake sign-in above: set(author_keys(Author(person_id=A, display_name="Alex Kim", harvester_id="h"))) &
    #   set(author_keys(Author(person_id=p.person_id, display_name=p.display_name, harvester_id="h"))) == set()
# server/tests/test_server_persons.py
def test_an_admin_cannot_rename_a_person_to_a_held_display_name(client, store) -> None:
    # root PATCH /v1/persons/p2 {"display_name": "alice"} (p1 is "Alice") -> 400 {"error": "ValueError", "detail": "display name is held by another person"}; p2 unchanged; no update_person audit row
    # positive control: {"display_name": "Bobby"} -> 200
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `name_held`, `unique_display_name`, the `sign_in` change and the PATCH refusal.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add server/hivewise_server/identity.py server/hivewise_server/routes/persons.py server/tests/test_display_names.py server/tests/test_identity.py server/tests/test_server_persons.py`
  - `git commit -m "feat(identity): display names unique at sign-in so name tombstones never block a namesake" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 4: A per-deployment Postgres role

Final review I4. Every deployment's store runs as the one cluster-wide role `hivewise_app`, so one deployment's owner, a member of that role, can `SET ROLE hivewise_app` and read another deployment's schema. The policy setting is the session's own, so RLS does not stop it.

`[store] app_role` names a per-deployment role. The store grants it on its own schema on every open, and takes `hivewise_app`'s privileges away there when the names differ.

**Files:**
- Create: `adapters/postgres/tests/test_pg_roles.py`
- Modify: `core/hivewise_core/config.py` (`StoreConfig.app_role`; `default_config_toml` gains the commented line `# app_role = "hivewise_app"  # one role per deployment when several share a Postgres cluster` under `[store]`), `adapters/postgres/hivewise_postgres/connection.py` (`set_role`, `grant_app_role`, `ensure_meta`, `HIVEWISE_WRITE_LOCK`), `adapters/postgres/hivewise_postgres/store.py` (`PgStore.__init__`, `_reopen_if_broken`, imports `HIVEWISE_WRITE_LOCK`), `adapters/postgres/hivewise_postgres/__init__.py` (`open_pg_store`)
- Test: `adapters/postgres/tests/test_pg_roles.py`, `core/tests/test_config.py`, `adapters/postgres/tests/test_pg_connection.py` (existing, must stay green)

**Interfaces:**
- Consumes: `open_connection`, `apply_migrations`, `ensure_meta`, `_PIN_SEARCH_PATH`, `_error`, `require_dsn`, `fresh_schema`, and `psycopg.sql.Identifier`.
- Produces:
  - `APP_ROLE = "hivewise_app"` in `connection.py`.
  - `StoreConfig.app_role: str = Field(default="hivewise_app", pattern=r"^[a-z_][a-z0-9_]{0,62}$")`, plus a `@field_validator("app_role")` classmethod that raises `ValueError` for a value starting `pg_`. Pydantic's default Rust regex engine has no look-around, so the `pg_` refusal cannot live in the pattern. Any other value is a `ConfigError` naming `store.app_role`, through config validation.
- Produces, in `connection.py`:
  - `grant_app_role(conn: Connection, role: str) -> None` runs as the DSN user in one transaction that first takes `SELECT pg_advisory_xact_lock(HIVEWISE_WRITE_LOCK)` and sets `hivewise.scopes` to `*`. Every open now re-runs these grants, and two opens at once (`kb server` restarting while the operator runs `kb`) would otherwise race on the same catalog rows (`tuple concurrently updated`). `HIVEWISE_WRITE_LOCK` moves to `connection.py`, and `store.py` imports it from there. It does, in order:
    1. `CREATE ROLE <role> NOLOGIN` when `pg_roles` has none, checked after the lock. The CREATE runs in a savepoint, and a `DuplicateObject` (an open in another database of the cluster created it first; advisory locks are per database) counts as the role present.
    2. `GRANT USAGE ON SCHEMA <current_schema()>`, `GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ...` and `GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ...` to the role.
    3. `GRANT <role> TO current_user` unless `pg_has_role(current_user, <role>, CASE WHEN server_version_num >= 160000 THEN 'SET' ELSE 'MEMBER' END)`. This is the M3b-1 grant guard, moved to Python with the role as a parameter.
    4. When `role != APP_ROLE` and `hivewise_app` exists: `REVOKE ALL ON ALL TABLES IN SCHEMA ...`, `REVOKE ALL ON ALL SEQUENCES IN SCHEMA ...` and `REVOKE USAGE ON SCHEMA ... FROM hivewise_app`.

    Every identifier goes through `sql.Identifier`, never string formatting, and a `psycopg.Error` becomes `_error(exc)`.
  - `ensure_meta(conn: Connection, embedder: Embedder, *, app_role: str = APP_ROLE) -> KBMeta` no longer grants `items_vec` to `hivewise_app`. When it creates `items_vec` it grants `SELECT, INSERT, UPDATE, DELETE` on it to `app_role` (through `sql.Identifier`), since `grant_app_role`, which now runs before it, found no `items_vec` on a first open. On later opens `grant_app_role`'s ALL TABLES grant covers the table.
  - `set_role(conn: Connection, role: str = APP_ROLE) -> None` is today's body with the role a bound parameter in the `pg_roles` check, refused `StoreError(f"postgres: {role} bypasses row security")`, then `SET ROLE` through `sql.Identifier(role)`.
- Produces:
  - `PgStore.__init__(self, dsn, embedder, *, clock=None, app_role: str = APP_ROLE)` runs, in this order, `apply_migrations`, `grant_app_role(conn, app_role)`, `ensure_meta(conn, embedder, app_role=app_role)` and `set_role(conn, app_role)`, and keeps `self._app_role`. The secret is written only after `hivewise_app` has lost the schema (0001_init.sql grants it SELECT on `meta`, and any member of it can set `hivewise.scopes` to `*`), and never when `grant_app_role` fails.
  - `_reopen_if_broken` calls `set_role(conn, self._app_role)`.
  - `open_pg_store(config)` passes `app_role=config.store.app_role`.
  - `0001_init.sql` is unchanged. It is applied history, and the role it creates is revoked from a schema whose deployment names another.

- [ ] **Step 1: Failing tests**

```python
# adapters/postgres/tests/test_pg_roles.py (each test: require_dsn(); pytest.skip unless the DSN user may CREATE ROLE; roles hw_app_<hex> dropped in teardown with DROP OWNED BY + DROP ROLE after the schemas)
def test_two_deployments_with_their_own_roles_cannot_read_each_other(pg_dsn) -> None:
    # two test-created LOGIN roles hw_owner_<hex>a and hw_owner_<hex>b, neither superuser nor CREATEROLE, each with a synthetic password (secrets.token_hex(16)),
    # each owning its own schema, as test_pg_connection._owner builds one; the admin connection creates hw_app_<hex>a and hw_app_<hex>b NOLOGIN and grants each
    # only to its own owner (a non-CREATEROLE owner cannot create its role); every role and schema is dropped in teardown.
    # (Both logins are test-created because a superuser DSN user can SET ROLE to any role: the shared-cluster rule needs a distinct non-superuser login per deployment.)
    # PgStore(<A owner's DSN>, FakeEmbedder(16), app_role="hw_app_<hex>a"), PgStore(<B owner's DSN>, ..., app_role="hw_app_<hex>b"); one item in each;
    # through store A's connection (SELECT current_user == "hw_app_<hex>a"), inside an outer `conn.transaction(force_rollback=True)` that runs set_config('hivewise.scopes', '*', true) first:
    #   positive control first: its own items count == 1;
    #   each expected failure runs in its own savepoint, `with pytest.raises(InsufficientPrivilege): with conn.transaction(): ...`, so the outer transaction stays usable (a bare failure aborts it, and every later statement raises InFailedSqlTransaction):
    #   SELECT count(*) FROM <B schema>.items raises psycopg.errors.InsufficientPrivilege; SET ROLE hw_app_<hex>b raises InsufficientPrivilege;
    #   RESET ROLE runs in the outer transaction, outside any savepoint (now hw_owner_<hex>a), then the B select, in its own savepoint, still raises InsufficientPrivilege; the forced rollback undoes the RESET ROLE;
    # the same three assertions through store B's connection against A
    # has_table_privilege('hivewise_app', '<A schema>.items', 'SELECT') is false; has_schema_privilege('hivewise_app', '<A schema>', 'USAGE') is false
def test_the_default_role_is_unchanged_and_a_reopen_keeps_the_configured_role(pg_dsn, pg_schema_dsn) -> None:
    # PgStore(pg_schema_dsn, FakeEmbedder(16)) runs as hivewise_app (as test_the_store_runs_as_hivewise_app);
    # with fresh_schema(pg_dsn) as dsn2: PgStore(dsn2, ..., app_role="hw_app_<hex>"): its connection is broken (pg_terminate_backend from an admin connection on pg_dsn), the next call raises StoreError, the call after succeeds and SELECT current_user == "hw_app_<hex>"
def test_a_failed_role_grant_writes_no_secret(pg_dsn) -> None:
    # a non-CREATEROLE owner (as test_pg_connection._owner builds one, a member of hivewise_app) with its own schema; app_role="hw_app_<hex>" not pre-created:
    # PgStore(<owner's DSN>, FakeEmbedder(16), app_role="hw_app_<hex>") raises StoreError; then, on an admin connection, inside one `with admin.transaction():`, SET LOCAL ROLE hivewise_app and set_config('hivewise.scopes', '*', true):
    #   positive control first: SELECT count(*) FROM <schema>.meta WHERE key = 'db_version' == 1 (the migration wrote it; grant_app_role failed at step 1, so hivewise_app keeps the 0001 grants);
    #   then SELECT count(*) FROM <schema>.meta WHERE key = 'secret' == 0
def test_a_role_that_bypasses_row_security_is_refused(pg_schema_dsn) -> None:
    # superuser DSN only (skip otherwise): CREATE ROLE hw_app_<hex> NOLOGIN BYPASSRLS; PgStore(..., app_role=...) raises StoreError("postgres: hw_app_<hex> bypasses row security")
# core/tests/test_config.py
def test_store_app_role_defaults_and_refuses_unsafe_names(tmp_path) -> None:
    # default load_config -> store.app_role == "hivewise_app"; "hw_kb_a" accepted; "pg_admin", "Robert'); drop", "a" * 64 and "" each raise ConfigError naming app_role
```

- [ ] **Step 2:** Run → FAIL. The Postgres tests skip without the DSN; the controller or CI runs them.
- [ ] **Step 3:** Implement the config field, `grant_app_role`, `set_role(conn, role)`, the `ensure_meta` change, and the `PgStore` and `open_pg_store` wiring.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/config.py core/tests/test_config.py adapters/postgres/hivewise_postgres/connection.py adapters/postgres/hivewise_postgres/store.py adapters/postgres/hivewise_postgres/__init__.py adapters/postgres/tests/test_pg_roles.py`
  - `git commit -m "feat(postgres): a per-deployment app role, revoking hivewise_app from its schema" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 5: The CLI sign-in handoff and the remote client

The credential every later task uses (Global Constraints > Remote mode and the CLI credential). This task builds:
- the server half: a page that shows a signed-in person a one-time code sealed to the CLI's challenge, and an exchange that turns the code and its verifier into a session;
- the member half: `kb login`, `kb logout`, the session file, and one client every remote command goes through.

**Files:**
- Create: `server/hivewise_server/routes/cli.py`, `harvester/hivewise_harvester/remote.py`, `server/tests/test_server_cli_auth.py`, `harvester/tests/test_remote.py`
- Modify: `server/hivewise_server/session.py` (`Purpose`), `server/hivewise_server/app.py` (register `cli.ROUTES`), `server/hivewise_server/testing.py` (`UnclosedClient`, `MemberKb`, `member_directory`, `cli_login`), `server/tests/test_e2e_team_server.py` (uses `UnclosedClient` and `MemberKb` from testing instead of its `_Unclosed` and `_Kb`; its exact-line assertion at `:417-420` on `"text leaves this machine: approved items ... are pushed to testserver by kb push"` becomes: the one line starting `text leaves this machine: ` holds both that push clause and the remote-commands clause, since the member is in remote mode and the clauses are joined with "; "), `harvester/hivewise_harvester/cli/__init__.py` (`kb login`, `kb logout`, the `status` "signed in" line), `harvester/hivewise_harvester/cli/_common.py` (`_with_remote`, `_remote_failure`, `_text_leaves_machine`)
- Test: `server/tests/test_server_cli_auth.py`, `harvester/tests/test_remote.py`, `harvester/tests/test_cli.py` (the text-leaves line)

**Interfaces:**
- Consumes: `seal`/`unseal`, `session_person`, `json_body`, `ctx_of`, `audit`, `routes.auth._local_next`'s rule (the redirect to `/auth/login?next=<path and query>`, as `GET /enrol` builds it), `enrol._escape`, `enrol._HEADERS` (the CSP), `s256_challenge` (`hivewise_server.testing`), `harvest._write_atomically`, `open_solo`, `load_config`, `set_team_server_url`, `rewrite_solo_identity`, and the `signed_in` fixture.
- Produces, in `session.py`: `Purpose = Literal["session", "oidc", "enrol", "obo", "cli"]`.
- Produces, in `routes/cli.py`:
  - `CLI_CODE_TTL = timedelta(minutes=5)` and `CHALLENGE_PATTERN = r"^[A-Za-z0-9_-]{43}$"`, the S256 output shape.
  - **`GET /auth/cli?challenge=<c>`**:
    - A challenge not matching the pattern → 400 `{"error": "ValidationError"}`.
    - A request carrying `Authorization` → 400 `{"error": "session_only"}`, since a bearer is not a sign-in.
    - No session → 302 to `/auth/login?next=<urlencoded /auth/cli?challenge=c>`.
    - With `session_person(request, ctx)` = P → 200 `HTMLResponse(page, headers={**enrol._HEADERS, "Cache-Control": "no-store"})`. The page shows:
      - `signed in as <escaped display name> (<person id>)`;
      - the code as `<code id="cli-code">{code}</code>`, with the sentence `paste it into the terminal where you ran kb login: kb login --code <the code>`;
      - `if you did not just run kb login, close this page`.

      It carries no script. The code is `seal({"person_id": P, "challenge": c}, secret=ctx.session_secret, now=ctx.clock(), ttl=CLI_CODE_TTL, purpose="cli")`. It is audited `issue_cli_code` (`actor=P`, `item_id=None`, `related_id=None`), with no part of the code or challenge in the row.
  - **`POST /auth/cli/token`** takes `class CliTokenBody(BaseModel, extra="forbid"): code: str; verifier: str` through `json_body`, and needs no auth.
    - The code must unseal with `purpose="cli"`. `hmac.compare_digest(s256(verifier), payload["challenge"])` must hold, where `s256` is the server-side function `routes.cli.s256(verifier: str) -> str` (base64url without padding of SHA-256). `ctx.store.get_person(payload["person_id"])` must be a stored person.
    - Any failure → audit `refused_cli_sign_in` (`actor="anonymous"`, `item_id=None`, `related_id=None`), then 400 `{"error": "cli_code"}`.
    - Else 200 `JSONResponse({"session": <the session seal>, "expires_at": <iso>, "person_id": P, "origin": ctx.public_url}, headers={"Cache-Control": "no-store"})`, audited `cli_sign_in` (`actor=P`, `related_id=P`). The session seal is `seal({"person_id": P}, ..., ttl=timedelta(hours=ctx.server.session_hours), purpose="session")`.
  - `ROUTES = [("/auth/cli", ["GET"], cli_page), ("/auth/cli/token", ["POST"], cli_token)]`.
- Produces, in `harvester/hivewise_harvester/remote.py`:
  - **Constants:** `SESSION_FILE = "session.json"`, `LOGIN_FILE = "login.json"`, `LOGIN_WAIT = timedelta(minutes=10)`, `REMOTE_TIMEOUT = 30.0`, `HOOK_TIMEOUT = 5.0`.
  - **Models:** `class CliSession(BaseModel): server_url: str; person_id: str; origin: str; expires_at: AwareDatetime; session: str = Field(repr=False)` and `class PendingLogin(BaseModel): server_url: str; created_at: AwareDatetime; verifier: str = Field(repr=False)`.
  - `remote_mode(config: Config) -> bool`, as Global Constraints define it.
  - **The session file:** `load_session(directory: Path) -> CliSession | None` returns None for no file or a malformed one. `save_session(directory: Path, session: CliSession) -> None` writes through `_write_atomically`. `forget_session(directory: Path) -> bool` unlinks and reports whether a file was there. `load_pending(directory: Path) -> PendingLogin | None` reads `login.json` and returns None for no file or a malformed one, exactly as `load_session` does, so no pydantic `ValidationError` (whose message quotes the input, verifier included) escapes.
  - **`class RemoteError(Exception)`**, built as `RemoteError(code: str, *, status: int | None = None, detail: str | None = None)` with attributes `code`, `status` and `detail`. `str(exc) == code`. The codes are:
    - `"not_signed_in"`, `"other_server"` and `"other_person"`, raised before any request;
    - `"unauthenticated"` (401);
    - the server's `error` value for any other non-2xx answer, `"bad_response"` when the body is not the expected JSON, and the transport exception's type name.
  - **`class Remote`**: `__init__(self, *, server_url: str, session: CliSession, client: httpx.Client) -> None`, `get(self, path: str, *, params: Mapping[str, str] | None = None) -> Any` and `post(self, path: str, body: Mapping[str, Any]) -> Any`.
    - Each call is `client.request(method, server_url + path, params=..., json=..., headers={"Cookie": f"hw_session={session.session}", "Origin": session.origin})` (the POST adds `"Content-Type": "application/json"`).
    - It returns `response.json()["data"]` when the body is a dict holding `"data"`, else the JSON body. An `httpx.HTTPError` or an `httpx.InvalidURL` (which subclasses `Exception`, not `HTTPError`, in httpx 0.28.1; a hand-edited `server_url` such as `http://kb.test:abc` raises it) raises `RemoteError(type(exc).__name__)`, as `_common._key_status` catches it, and a non-2xx answer raises `RemoteError(code, status=status, detail=detail)`, where `code` is `body.get("error")` when that is a non-empty `str`, else `f"HTTP {status}"`, and `detail` is `body.get("detail")` only when that is a `str`, else `None`. A non-2xx answer whose body is not a JSON object (Starlette's own plain-text 404 or 405) raises `RemoteError(f"HTTP {status}", status=status)`.
    - Every caller-given path segment (an ITEM, KEY, DISPUTE or NOTICE argument) goes into the path through `remote.segment(value: str) -> str`, which is `urllib.parse.quote(value, safe="")`, so a `/` never retargets the request. httpx removes dot segments, so `segment` raises `RemoteError("not found", status=404)` for a value equal to `.` or `..`, before any request: the command prints `not found: <arg>` and exits 1.
  - **`open_remote(solo: Solo, *, timeout: float = REMOTE_TIMEOUT) -> Iterator[Remote]`** (a contextmanager):
    - `server_url = solo.config.team.server_url.rstrip("/")`;
    - `load_session(solo.directory)` must exist (else `RemoteError("not_signed_in")`), with `.server_url == server_url` (else `"other_server"`) and `.person_id == solo.person_id` (else `"other_person"`);
    - then `with httpx.Client(timeout=timeout) as client: yield Remote(...)`.
  - **`model[M](data: Any, cls: type[M]) -> M`**: `cls.model_validate(data)`, a `ValidationError` raising `RemoteError("bad_response") from None`, so the pydantic message (which quotes the input, a `CliToken`'s session included) is never the cause. Every remote command parses a single object through it.
  - **`models[M](data: Any, cls: type[M]) -> list[M]`**: `RemoteError("bad_response") from None` unless `data` is a list whose every entry validates through `model`. Every list answer (`/v1/search`, `/v1/disputes`, `/v1/review`, `/v1/review/expired`, `/v1/review/notes`, `/v1/notices`, `/v1/keys`) parses through it.
  - **`class CliToken(BaseModel): session: str = Field(repr=False); expires_at: AwareDatetime; person_id: str; origin: str`**: the `POST /auth/cli/token` answer, parsed through `model`.
- Produces, in `cli/_common.py`:
  - **`_with_remote(directory: Path, body: Callable[[Solo, Remote], int], *, not_found: str | None = None) -> bool`**:
    - It loads the config, reporting a `HivewiseError` as `_with_solo` does, and returns False unless `remote_mode(config)`.
    - Otherwise it runs `body(solo, remote)` inside `open_solo(directory)` (closed in `finally`) and `open_remote(solo)`.
    - A `RemoteError` prints `_remote_failure(exc, server_url, not_found=not_found)` on stderr and exits with that code. A `RedactionError` prints its type name and exits 1.
    - A non-zero code raises `typer.Exit(code)`. Otherwise it returns True.
  - **`_remote_failure(exc: RemoteError, server_url: str, *, not_found: str | None) -> tuple[str, int]`**:

    | When | Line | Exit |
    | --- | --- | --- |
    | `not_signed_in` | `not signed in to <host>; run kb login` | 1 |
    | `other_server`, `other_person`, or status 401 | `your sign-in to <host> is no longer valid; run kb login` | 1 |
    | status 404 | `not found: <not_found>` (or `not found`) | 1 |
    | status 403 | `not allowed: <code>` | 1 |
    | status 400 | `<detail or code>` | 2 |
    | status 409 | `server refused: <code>` | 1 |
    | status 503 | `server unavailable: <code>` | 1 |
    | any other status | `server answered <status>` | 1 |
    | no status | `server unreachable (<code>)` | 1 |

    `<host>` is `_host(server_url)`. Every interpolated value goes through `one_line_safe`.
  - `_text_leaves_machine` gains the remote line in remote mode.
- Produces, CLI:
  - **`kb login [--code CODE] [--dir]`**:
    - Without `[team] server_url`: exit 2 with `kb login needs [team] server_url`.
    - `server_url` below is `config.team.server_url.rstrip("/")`, the form `open_remote` compares: the link is built from it, `PendingLogin.server_url` and `CliSession.server_url` store it, and `login.json` is compared against it.
    - Without `--code`: it writes `login.json` (`PendingLogin` with `verifier = secrets.token_urlsafe(32)`), prints `open this link signed in, then run kb login --code <the code it shows>:` and, on its own line, `f"{server_url}/auth/cli?challenge={challenge_for(verifier)}"`, and exits 0. `remote.challenge_for(verifier: str) -> str` is the S256 (base64url without padding of SHA-256), computed in `remote.py` and never imported from the server.
    - With `--code`: a missing or malformed `login.json` (`load_pending` is None), one older than `LOGIN_WAIT`, or one for another server URL → exit 1 `no sign-in in progress; run kb login`. Otherwise it POSTs `/auth/cli/token`:
      - A 400 removes `login.json` and exits 1 with `the code was not accepted; run kb login again`.
      - A 200 body is parsed through `model(body, CliToken)`; a malformed one is `bad_response`. It and every other non-2xx answer print `_remote_failure(...)` and exit with its code.
      - A 200 whose `person_id` is not `solo.person_id` exits 1 with `signed in as <P>, but [solo] person_id is <Q>; run the kb enrol line /me shows, then kb login`, and writes no session.
      - Otherwise `save_session`, remove `login.json`, print `signed in to <host> as <P> until <expires_at>`, exit 0.
      - Transport failures, and an `httpx.InvalidURL`, exit 1 with `server unreachable (<type>)`.
  - **`kb logout [--dir]`**: `forget_session` → `signed out of <host>`, or `not signed in`. Exit 0 either way, with no request.
  - **`kb status`** in remote mode prints, after the `text leaves this machine:` line, `signed in: <host> as <P> until <iso>` or `signed in: no (run kb login)`, and exits 0 either way. `--json` gains `"signed_in": {"server": <host>, "person_id": P, "expires_at": iso} | null`. The session value is never printed.
- Produces, in `hivewise_server/testing.py` (test helpers, fully annotated). hivewise-server declares neither harvester, typer nor click, and harvester depends on server through its `server` extra, so every import of `hivewise_harvester`, `typer.testing` or `click` is made inside the helper that needs it, never at module level (`click.testing.Result` is named under `TYPE_CHECKING`):
  - `UnclosedClient`, moved verbatim from the e2e module's `_Unclosed`.
  - `Recorded` and `Recording`, moved from the e2e module's `_Recorded` and `_Recording` (the request-recording ASGI middleware), with one addition: `Recorded` gains `request_bodies: list[bytes]`, which `Recording` fills by wrapping `receive` and appending each `http.request` message's `body`. Its `requests` and `bodies` are unchanged.
  - `MemberKb(directory: Path, client: TestClient, recorded: Recorded | None = None)`: `__call__(*args: str, code: int = 0) -> click.testing.Result` runs `kb <args> --dir <directory>` through `typer.testing.CliRunner` after clearing the TestClient's cookie jar and popping its `Origin` header (restored after), and asserts the exit code, as the e2e's `_Kb` does. `printed` keeps every stdout and stderr, and `requests` every request `recorded` saw during the call (empty without `recorded`).
  - `member_directory(root: Path, person: Person) -> Path`: `kb init` into `root / f"member-{person.person_id[-6:]}"`, then `set_team_server_url(directory, "http://testserver")`, then `solo._write_table(directory, "solo", {"person_id": person.person_id, "display_name": person.display_name, "scope": f"person:{person.person_id}"})`. It bypasses `rewrite_solo_identity`'s ULID check on purpose, so the seeded persons `p0` to `p4` get member directories.
  - `cli_login(kb: MemberKb, client: TestClient, signed_in: Callable[..., Person], sub: str, *, code: int = 0) -> None`: runs `kb("login")`, takes the link line, calls `signed_in(sub)` (the browser's jar now holds that session), `client.get(<the link's path and query>)`, reads the code with `re.search(r'id="cli-code">([^<]+)<', page.text)`, then `kb("login", "--code", <the code>, code=code)`.
  - Tests patch the CLI's client with `monkeypatch.setattr(httpx, "Client", lambda *a, **k: UnclosedClient(client))`, as the M3b-1 e2e does.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_cli_auth.py
def test_the_cli_page_needs_a_session_and_shows_a_code_bound_to_the_challenge(client, store, signed_in) -> None:
    # challenge = s256_challenge(<verifier>); GET /auth/cli?challenge=... without a session -> 302 whose location starts "/auth/login?next=%2Fauth%2Fcli%3Fchallenge%3D";
    # "x" as the challenge -> 400 {"error": "ValidationError"}; with bearer(...) -> 400 {"error": "session_only"};
    # signed_in("sub-1", name="<i>Al</i>") -> 200; "<script" not in page; "&lt;i&gt;Al&lt;/i&gt;" in page; response.headers["cache-control"] == "no-store"; the code matches id="cli-code";
    # an issue_cli_code audit row with actor the person and no field holding the code or the challenge
def test_the_code_and_its_verifier_buy_a_session_that_reads_as_the_person(client, store, signed_in) -> None:
    # POST /auth/cli/token {"code": code, "verifier": verifier} -> 200 with keys {"session", "expires_at", "person_id", "origin"}, origin == "http://testserver", cache-control no-store;
    # a fresh TestClient-free request (client.cookies.clear(), headers {"Cookie": f"hw_session={session}", "Origin": origin}) GET /me -> that person, admin False, enrol_command present (is_human);
    # POST /v1/search {"query": "x"} with the same headers -> 200; without Origin -> 403 {"error": "csrf"};
    # a cli_sign_in audit row; no audit row's model_dump_json() holds the code, the verifier or the session (a bare boolean `leaked`, then `assert not leaked`)
def test_cli_code_exchange_refuses_foreign_and_stale_codes(client, store, signed_in, clock) -> None:  # Review Focus 1
    # each -> 400 {"error": "cli_code"} with one refused_cli_sign_in row (actor "anonymous") and no session minted:
    #   the right code with another verifier; the code after clock.tick(minutes=6); the browser's hw_session value as the code; an obo grant (obo_grant) as the code;
    #   the hw_oidc cookie value GET /auth/login sets, as the code; an enrol page's sealed hidden csrf value, as the code;
    #   seal({"person_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "challenge": c}, purpose="cli", ...) for an unstored person; a code with one character flipped;
    # {"code": "x"} with an extra field -> 400 {"error": "ValidationError"}; text/plain -> 415

# harvester/tests/test_remote.py (no server: an httpx.MockTransport stands in)
def test_session_files_are_private_and_never_shown(tmp_path) -> None:
    # save_session(tmp_path, CliSession(..., session="SESSIONVALUE")); stat mode & 0o777 == 0o600; repr(load_session(tmp_path)) has no "SESSIONVALUE"; a malformed file loads as None
def test_open_remote_refuses_before_any_request(tmp_path, monkeypatch) -> None:
    # kb init; [team] server_url = "http://kb.test"; a MockTransport recording requests:
    # no session -> RemoteError "not_signed_in"; a session for "http://other.test" -> "other_server"; for another person -> "other_person"; no request recorded in any case
    # positive control: [team] server_url = "http://kb.test/" (trailing slash) with a session saved for "http://kb.test" opens a Remote
def test_remote_maps_answers_to_errors_and_lines(tmp_path, monkeypatch) -> None:
    # 404 {"error": "not found"} -> _remote_failure(..., not_found="01X") == ("not found: 01X", 1); 403 {"error": "humans_only"} -> ("not allowed: humans_only", 1);
    # 400 {"error": "ValueError", "detail": "give exactly one"} -> ("give exactly one", 2); 401 -> ("your sign-in to kb.test is no longer valid; run kb login", 1);
    # 409 -> ("server refused: StoreError", 1); 503 -> ("server unavailable: BudgetExhausted", 1); httpx.ConnectError -> ("server unreachable (ConnectError)", 1);
    # [team] server_url = "http://kb.test:abc" -> Remote.get("/me") raises RemoteError "InvalidURL" -> ("server unreachable (InvalidURL)", 1), no request recorded;
    # a 200 {"data": [1]} parsed with model(..., Brief) -> RemoteError "bad_response"; models(None, Citation), models(3, Citation) and models([{}], Citation) -> RemoteError "bad_response" (never TypeError);
    # a 200 /auth/cli/token body holding "session" but no "origin", parsed with model(..., CliToken) -> RemoteError "bad_response"; assert (err.__cause__ is None and err.__suppress_context__) as one bare boolean, so the session value never appears in an assertion;
    # every request carried Cookie "hw_session=..." and Origin "http://kb.test";
    # a 405 text/plain body -> RemoteError "HTTP 405" with status 405 -> ("server answered 405", 1); a 502 {"detail": "x"} (no "error" key) -> RemoteError "HTTP 502" with status 502 -> ("server answered 502", 1);
    # Remote.post(f"/v1/items/{segment('../x')}/confirm", {}) sends the raw path "/v1/items/..%2Fx/confirm";
    # segment(".") and segment("..") each raise RemoteError with status 404, and _remote_failure(that, ..., not_found="..") == ("not found: ..", 1); no request recorded for either
def test_remote_mode_needs_a_server_url_and_a_store_that_is_not_postgres(tmp_path) -> None: ...

# server/tests/test_server_cli_auth.py (the CLI end to end against the app)
def test_kb_login_keeps_the_session_private_and_bound(client, store, signed_in, tmp_path, monkeypatch) -> None:  # Review Focus 1
    # alice = signed_in("sub-1", name="Alice"); directory = member_directory(tmp_path, alice); kb = MemberKb(directory, client); httpx.Client patched to UnclosedClient(client);
    # member_directory for the seeded p1 (persons(store)) loads with [solo] person_id "p1" and scope "person:p1";
    # kb("login", "--code", "x", code=1) prints "no sign-in in progress; run kb login"; so does a login.json written as {"server_url": "http://testserver", "verifier": "PLANTEDVERIFIER"} (no created_at), and "PLANTEDVERIFIER" appears in no kb.printed text;
    # set_team_server_url(directory, "http://testserver/") first: the link line starts "http://testserver/auth/cli?" (one slash) and load_session(directory).server_url == "http://testserver";
    # cli_login(kb, client, signed_in, "sub-1"); session.json mode 0o600; its session value appears in no kb.printed text (a bare boolean `leaked`, then `assert not leaked`); login.json is gone; the last line starts "signed in to testserver as <alice id> until ";
    # kb("status") prints "signed in: testserver as <alice id> until "; with remote.open_remote, Remote.get("/me")["person"]["person_id"] == alice id;
    # a second member directory for bob logging in through alice's browser session (cli_login with sub-1, code=1) -> exit 1 "signed in as <alice id>, but [solo] person_id is <bob id>; ..." and no session.json;
    # a stale code -> exit 1 "the code was not accepted; run kb login again" and login.json removed; kb("logout") -> "signed out of testserver", session.json gone, kb("logout") again -> "not signed in"
# harvester/tests/test_cli.py
def test_text_leaves_machine_names_the_remote_commands_in_remote_mode(tmp_path) -> None:
    # kb init (SQLite); [team] server_url = "https://kb.example.com" -> kb status --json text_leaves_machine holds "kb's remote commands send their arguments (search queries, projects, feedback notes, ruling claims, revocation reasons) to kb.example.com"; absent without server_url;
    # the postgres case on the pure function, with no store opened: kb.toml's [store] adapter rewritten to "postgres" with server_url still set -> no line of _text_leaves_machine(load_config(tmp_path)) starts "kb's remote commands"
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `routes/cli.py` and register it. Implement `remote.py`, the two commands, `_with_remote`, `_remote_failure`, the status line and the test helpers. Move `_Unclosed`, `_Kb`, `_Recorded` and `_Recording` into `testing.py`, and keep the e2e green.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add server/hivewise_server/routes/cli.py server/hivewise_server/session.py server/hivewise_server/app.py server/hivewise_server/testing.py server/tests/test_server_cli_auth.py server/tests/test_e2e_team_server.py harvester/hivewise_harvester/remote.py harvester/hivewise_harvester/cli/__init__.py harvester/hivewise_harvester/cli/_common.py harvester/tests/test_remote.py harvester/tests/test_cli.py`
  - `git commit -m "feat(cli,server): kb login through a browser-sealed code; the remote client" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 6: Remote reads and votes: `kb search`, `kb brief`, `kb hook session-start`, `kb feedback`

These four already have routes (M3b-1 Task 8). In remote mode each command calls its route as the signed-in person. The hook never fails the session it runs in (spec Data flows > Cold start).

**Files:**
- Create: `server/tests/test_remote_reads.py`
- Modify: `harvester/hivewise_harvester/cli/__init__.py` (`search`, `brief`), `harvester/hivewise_harvester/hook.py` (`session_start`), `harvester/hivewise_harvester/cli/team_cmd.py` (`kb_feedback`)
- Test: `server/tests/test_remote_reads.py`, `harvester/tests/test_hook.py`

**Interfaces:**
- Consumes: `_with_remote`, `Remote.post`, `model`, `open_remote(solo, timeout=HOOK_TIMEOUT)`, `remote_mode`, `redact_text`, `Recorded`, `Recording` and `MemberKb(..., recorded=...)` (Task 5), `render_brief`, `project_for_cwd`, `serving.Citation`, `Brief`, `FeedbackResult`, and the routes `POST /v1/search`, `/v1/brief` and `/v1/feedback`.
- Produces:
  - **`kb search TEXT [--k] [--as-of] [--json]`** in remote mode POSTs `/v1/search {"query": <redacted TEXT>, "k": k, "as_of": <iso or null>}`.
    - Text output: `no results`, or one line per `Citation` as `f"{c.status.value:<10} {c.id}  {one_line_safe(c.claim)}"`. Citations carry no score.
    - `--json`: the citation list dumps.
  - **`kb brief [--project] [--json]`** in remote mode POSTs `/v1/brief {"project": <redacted project>}`, with the project as today's default, and prints `render_brief(brief)` or its JSON.
  - **`hook.session_start(stdin, *, directory)`** keeps its signature. When `remote_mode(load_config(directory))`, it gets the brief from `POST /v1/brief {"project": redact_text(<the cwd's project>, blocklist=solo.config.privacy.blocklist).text}` through `open_remote(solo, timeout=HOOK_TIMEOUT)` instead of `kb_brief`, so each connect, write and read wait is bounded by 5 s. A `RedactionError` sends nothing and reaches the CLI wrapper as a `RemoteError` does. A `HivewiseError` from `load_config` or `open_solo` returns "" as before; only a `RemoteError` or a `RedactionError` reaches the wrapper. Every other rule of the function is unchanged. A `RemoteError` propagates to the CLI wrapper, which already prints `kb hook session-start: no brief (<type>)` to stderr and exits 0.
  - **`kb feedback ITEM VALUE [--note]`** in remote mode POSTs `/v1/feedback {"item_id", "value", "note": <redacted note or null>}`. It prints `voted <id>: <value>, trust <t>, <status>`, with `not_found=ITEM`. A vote through the session is a human vote, as the local CLI's is.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_remote_reads.py (persons stored with oidc subjects; members built with member_directory + cli_login; the module's app fixture adds Recording(recorded=...))
def test_remote_search_and_brief_read_as_the_signed_in_person(client, store, signed_in, tmp_path, monkeypatch) -> None:
    # a team:platform decision and a team:finance decision inserted; alice (platform) logged in through her member CLI:
    # kb search "deploys" prints one line whose id is the platform item and no finance id; --json is a list of Citation dumps;
    # kb brief --project <its project> --json -> decisions == [platform id]; a query holding a planted AKIA-shaped key reaches the server redacted (no entry of `recorded.request_bodies` holds the key text; positive control: the /v1/search body was recorded)
def test_remote_feedback_is_a_human_vote(client, store, signed_in, tmp_path, monkeypatch) -> None:
    # voters stored by persons(store, ALICE_PERSON, BOB_PERSON.replace(teams=["platform"]), Person(person_id="p3", display_name="Carol", teams=["platform"], org="acme")), each signed in as sub-<id> with their own member directory (no finance bob here);
    # alice, bob and carol (all platform), each from their own member directory, kb feedback <id> wrong -> the item is CONTESTED (human votes count); each vote's principal.kind == "human";
    # alice's vote carries --note "see AKIA<planted key>": no entry of `recorded.request_bodies` holds the key text; positive control: the /v1/feedback body was recorded;
    # kb feedback <a finance id> wrong from alice -> exit 1 "not found: <id>"; an absent id prints the same
def test_remote_commands_without_a_session_say_kb_login_and_send_nothing(client, store, signed_in, tmp_path, monkeypatch) -> None:
    # member directory with no session.json: kb search x -> exit 1 "not signed in to testserver; run kb login"; no request reached the app
# harvester/tests/test_hook.py
def test_hook_session_start_never_fails_in_remote_mode(tmp_path, monkeypatch) -> None:  # Review Focus 5
    # kb init; [team] server_url = "http://kb.test"; a saved CliSession; stdin {"cwd": str(tmp_path)}; a MockTransport answering in turn:
    #   httpx.ConnectError; httpx.ReadTimeout; 401; 200 {"data": {"decisions": "x"}}; 200 with a valid Brief holding one decision
    #   (the cwd's project name holds a blocklisted word: the /v1/brief body the MockTransport saw never holds it)
    # the first four: kb hook session-start exits 0, stdout "", stderr starts "kb hook session-start: no brief ("; the last prints the SessionStart JSON whose additionalContext holds the decision's claim;
    # the client was built with timeout 5.0 (record httpx.Client's kwargs); without session.json -> exit 0, stdout "", no request
    # a kb.toml that does not parse -> exit 0, stdout "", stderr "", no request
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the four remote paths.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add harvester/hivewise_harvester/cli/__init__.py harvester/hivewise_harvester/hook.py harvester/hivewise_harvester/cli/team_cmd.py server/tests/test_remote_reads.py harvester/tests/test_hook.py`
  - `git commit -m "feat(cli): remote search, brief, session-start hook and feedback" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 7: Disputes, rulings and confirmation over HTTP

Spec Disputes and rulings, and Data flows > Feedback. A reader lists the open disputes they can read. The topic owner rules on one, or confirms a contested item. This task also adds the shared path-id route helper, and the first wire models.

**Files:**
- Create: `core/hivewise_core/wire.py`, `server/hivewise_server/routes/disputes.py`, `server/hivewise_server/routes/items.py`, `server/tests/test_server_disputes.py`
- Modify: `server/hivewise_server/routes/__init__.py` (`path_id`, `run_path_handler`, `run_handler`'s `human_action`), `server/hivewise_server/handlers.py` (`human_person`, `EmptyArgs`, `RuleArgs`; `_reviewer` delegates to `human_person`), `server/hivewise_server/app.py`, `harvester/hivewise_harvester/cli/team_cmd.py` (`disputes`, `kb_rule`, `kb_confirm`)
- Test: `server/tests/test_server_disputes.py`

**Interfaces:**
- Consumes: `rule(store, dispute_id, *, outcome, owner, claim, keep_id, context, blocklist, actor) -> RulingResult`, `RulingOutcome`, `confirm(store, item_id, *, person_id, context, actor) -> Item`, `Store.list_disputes(scopes=...)`, `serving._citation`, `refuse_nul`, `forbid`, `run_handler`, `resolve_caller`, `json_body`, `envelope`, `ITEM_ID_PATTERN`, `_with_remote`, and `_member_line`'s format.
- Produces, in `core/hivewise_core/wire.py` (pydantic models both sides import; this task's two):
  - `class DisputeMember(BaseModel): id: str; citation: Citation | None; valid_from_explicit: bool = False` (`citation` is None when the member has no row).
  - `class DisputeView(BaseModel): id: str; scope: str; owner: str | None; members: list[DisputeMember]`.
- Produces, in `routes/__init__.py`:
  - `path_id(request: Request, name: str) -> str`: `request.path_params[name]` when it matches `ITEM_ID_PATTERN`, else `NotFound("not found")`, raised before any store call.
  - `run_path_handler[M: BaseModel](request: Request, model: type[M], handler: Callable[[ServerContext, Caller, str, str, M], Result], *, param: str, human_action: str, status_code: int = 200) -> Response`. Every route it serves is human-only, and its order is fixed:
    1. `resolve_caller`;
    2. `person = human_person(ctx, caller, human_action, related_id=<the path param when it matches ITEM_ID_PATTERN, else None>)`, inside its own acting block;
    3. `path_id(request, param)` (raising inside the route, so the 404 maps);
    4. `await json_body(request, model)`;
    5. `handler(ctx, caller, person, the id, args)` in the one acting block. A handler makes no human check of its own.
  - `run_handler` gains `human_action: str | None = None`. When set, step 2 runs between `resolve_caller` and `json_body`, and the handler is called as today. Task 10's `POST /v1/review/requeue` sets it.
- Produces, in `handlers.py`:
  - `human_person(ctx: ServerContext, caller: Caller, action: str, *, related_id: str | None = None) -> str` returns `caller.person_id` for a human caller, else `forbid(ctx, caller, "humans_only", action=action, related_id=related_id)`. `_reviewer` becomes a call to it. Every GET human-only route calls it first, in its own acting block, before reading any query parameter.
  - `class EmptyArgs(_Args): pass`.
  - `class RuleArgs(_Args): keep: str | None = None; replace: str | None = None; contexts: str | None = None`.
- Produces, in `routes/disputes.py`:
  - **`GET /v1/disputes`** takes any caller. It answers `{"data": [DisputeView]}`: `store.list_disputes(scopes=None if caller.reader.scopes is None else sorted(caller.reader.scopes))`, each member through `store.get(member_id, caller.reader)`, with `valid_from_explicit` from the item's core. It writes nothing and reroutes nothing.
  - **`POST /v1/disputes/{dispute_id}/rule`** takes `RuleArgs` and is human-only (`action="rule"`, `related_id=dispute_id`).
    - Exactly one field must be set, else `ValueError("give exactly one of keep, replace or contexts")` → 400.
    - `refuse_nul("kb rule text", (keep, replace, contexts))`.
    - Then `rule(ctx.store, dispute_id, outcome=..., owner=<person>, claim=<replace or contexts>, keep_id=<keep>, context=ctx.ingest_context(), blocklist=ctx.config.privacy.blocklist, actor=caller.actor)` → `{"data": RulingResult}`.
    - A `RulingBlocked` answers 400 with its message, through `http_error`'s refused row. `NotFound` and `NotAuthorised` answer 404.
- Produces, in `routes/items.py`: **`POST /v1/items/{item_id}/confirm`** takes `EmptyArgs` and is human-only (`action="confirm"`, `related_id=item_id`). `confirm(...)` → `{"data": Citation}` (`serving._citation` of the item as written). A `StoreError` for an item that is not contested answers 409. That comes only after core's read check, so it is no oracle.
- Produces, CLI in remote mode:
  - **`kb disputes [--json]`** → `GET /v1/disputes`. The text lines are as local, `dispute <id>  scope <scope>  owner <owner or (none eligible)>`, then per member `_member_line`'s format from the `DisputeMember` (`  <id>  (missing)` when `citation` is None). `--json` prints the views' dumps.
  - **`kb rule DISPUTE --keep/--replace/--contexts`** → the route, the claim redacted locally first. It prints `ruled <id>: <outcome>, ruling <rid>, superseded <n>`. A 400 is exit 2 with its detail, as the local `RulingBlocked`/`ValueError` is. A 404 prints `not found: <DISPUTE>`.
  - **`kb confirm ITEM`** → the route → `confirmed <id>`, with `not_found=ITEM`.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_disputes.py (the module's app fixture adds Recording(recorded=...))
def test_disputes_lists_only_readable_disputes_for_any_caller(client, store, seeded) -> None:
    # p1 (platform): ids == [seeded.disputes["platform"].id] with both members' citations; p2 (finance): only finance's; a bot bound to team:platform: platform's only;
    # a dispute whose member row is gone lists that member with citation None;
    # before `since`, store.update_dispute(<the platform dispute>, owner="clear", actor="test") while p1 still reads team:platform (so a reroute would write);
    # after every GET the platform dispute's stored owner is still None and audit_rows(store, since) == [] (no reroute; audit_rows leaves out each bearer's sign_in row)
def test_the_owner_rules_over_http_and_others_get_not_found(client, store, seeded) -> None:
    # every refusal runs while the platform dispute is open (rule answers NotFound for a closed dispute before its owner and tombstone checks):
    # a non-owner platform reader -> 404 {"error": "not found"} with refused_rule audited; an agent token of the owner -> 403 {"error": "humans_only"} audited refused_rule with related_id the dispute id;
    # two outcomes at once -> 400 {"error": "ValueError", "detail": "give exactly one of keep, replace or contexts"}; a replace claim forgotten for everyone (tombstone) -> 400 {"error": "RulingBlocked", ...}, the dispute still open and no ruling item written;
    # then the owner keeps one member -> 200 RulingResult(outcome "keep"), both members SUPERSEDED, the dispute closed;
    # dispute id "not-a-dispute" -> 404 {"error": "not found"} and no audit row added;
    # the owner's agent token with dispute id "not-a-dispute", and with body {"bogus": 1} -> 403 {"error": "humans_only"} both times, the first audited refused_rule with related_id None
def test_confirm_over_http_is_the_topic_owners(client, store, seeded) -> None:
    # a contested platform item; every refusal runs while it is still CONTESTED (confirm checks the read, then the status, then the owner):
    # first another platform reader (the one `route` does not pick) -> 404 {"error": "not found"}, refused_confirm audited, the item still CONTESTED;
    # then its routed owner -> 200 {"data": Citation(status "active")}; then a confirm of that now-active item -> 409 {"error": "StoreError"}
def test_remote_disputes_rule_and_confirm_from_the_member_cli(client, store, seeded, signed_in, tmp_path, monkeypatch) -> None:
    # the owner's member directory (cli_login): kb disputes prints "dispute <id>  scope team:platform  owner <owner>" then one member line per member as _member_line formats it;
    # kb rule <id> --replace "The cache TTL is 120 seconds, key AKIA<planted key>." prints "ruled <id>: replace, ruling <rid>, superseded 2"; no entry of `recorded.request_bodies` holds the key text (positive control: the /rule body was recorded);
    # kb rule <id> --keep X --replace Y exits 2 (the typer usage check, before any request);
    # kb confirm <contested id> prints "confirmed <id>"; kb confirm <absent id> exits 1 "not found: <absent id>"
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `wire.py`, the helpers, the two route modules and the three remote commands.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/wire.py server/hivewise_server/routes/__init__.py server/hivewise_server/routes/disputes.py server/hivewise_server/routes/items.py server/hivewise_server/handlers.py server/hivewise_server/app.py server/tests/test_server_disputes.py harvester/hivewise_harvester/cli/team_cmd.py`
  - `git commit -m "feat(server,cli): disputes, rulings and confirmation over HTTP" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 8: Erasure and key revocation over HTTP

`kb forget` and `kb retract` (spec Erasure: the authority list is core's `can_erase`, unchanged) and `kb key list` and `kb key revoke` run remotely. The remote revoke replaces M3b-1's team-mode refusal.

This task also folds in one deferred minor (M3b-1 Task 9: "the revocation-reason rule is written twice"). The remote revoke would have added a third copy.

**Files:**
- Create: `server/tests/test_server_items.py`
- Modify:
  - `core/hivewise_core/wire.py` (`WithdrawalSummary`);
  - `core/hivewise_core/privacy/redact.py` (`redact_line`);
  - `server/hivewise_server/routes/items.py` (forget, retract);
  - `server/hivewise_server/handlers.py` (`ForgetArgs`);
  - `server/hivewise_server/routes/keys.py` (the reason through `redact_line`);
  - `harvester/hivewise_harvester/cli/__init__.py` (`forget`);
  - `harvester/hivewise_harvester/cli/team_cmd.py` (`kb_retract`, `key_list`, `key_revoke` and its docstring's last sentence; `_revoke_on_the_server` removed);
  - `harvester/hivewise_harvester/keys.py` (`enrolled_key_id`).
- Test: `server/tests/test_server_items.py`, `core/tests/test_privacy_redact.py`, `harvester/tests/test_cli.py` (`test_team_mode_key_revoke_refuses_and_changes_nothing` is replaced by the remote test below and removed)

**Interfaces:**
- Consumes: `forget_item(store, item_id, *, person_id, everyone, context, actor) -> tuple[ErasureReport, WithdrawalReport]`, `retract(store, item_id, *, person_id, context, actor) -> WithdrawalReport`, `Store.merged_entry`, `Store.get(..., INGEST_READER)`, `CompromiseReport`, the routes `GET /v1/keys` and `POST /v1/keys/{key_id}/revoke`, `_compromise_time`, `_NEEDS_OFFSET`, `KeyRecord`, `ENROLMENT_FILE`, and `run_path_handler` / `human_person` (Task 7).
- Produces:
  - `redact_line(text: str | None, *, blocklist: Sequence[str]) -> str | None`: `None` for `None`, else `one_line_safe(redact_text(text, blocklist=blocklist).text) or None`. `team_cmd.key_revoke`'s local path and `routes/keys.revoke` both call it.
  - `class WithdrawalSummary(BaseModel): item_id: str; merged: bool; merged_into: str | None; tombstones: int; unlinked: int; restored: list[str]; rechecked: int; notified: int; deferred: int`. It holds only ids and counts. `restored` keeps only the ids whose rows the caller reads, and `rechecked` and `deferred` count only over readable ids. `notified = len(report.notified)`, unfiltered: core notifies only co-contributors who read the item (`post_notice`), so the count names no scope the caller cannot see.
- Produces, in `routes/items.py`:
  - **`POST /v1/items/{item_id}/forget`** takes `class ForgetArgs(_Args): everyone: bool = False` and is human-only (`action="forget"`).
    - `merged_into` is computed before the call, as the CLI's `_merged_target` computes it: the target id when `store.get(item_id, INGEST_READER) is None` and `store.merged_entry(item_id)` is not None. It is answered as that id only when `store.get(target, caller.reader)` is not None, else `None`: an author who left the team, or an admin, may erase an entry merged into a scope they do not read. `merged` is true on the merged path whether or not the target is named.
    - Then `forget_item(..., person_id=<person>, everyone=args.everyone, context=ctx.ingest_context(), actor=caller.actor)` → `{"data": WithdrawalSummary}`. `tombstones` and `unlinked` come from the `ErasureReport` (the `WithdrawalReport`'s `unlinked` is always 0 after a forget, since the store call drops the links itself); `restored`, `rechecked`, `notified` and `deferred` come from the `WithdrawalReport`, as the local `kb forget` prints them.
  - **`POST /v1/items/{item_id}/retract`** takes `EmptyArgs` and is human-only (`action="retract"`). `retract(...)` → `{"data": WithdrawalSummary}`. `merged` and `merged_into` are computed exactly as `/forget` computes them: before the call, `merged_into` named only when the caller reads the target. The counts and lists come from the `WithdrawalReport`.
  - `merged_into` is answered only on success, since core refuses an unauthorised runner first, and a refusal is 404.
- Produces: `enrolled_key_id(solo: Solo) -> str | None` is the `key_id` in `enrolment.json` when it parses, else None.
- Produces, CLI in remote mode:
  - **`kb forget ITEM [--everyone]`** and **`kb retract ITEM`** print exactly the local lines from the summary. That is `forgot <id> (merged into <t>): <n> tombstones` on the merged path, `forgot <id> (merged entry): <n> tombstones` when `merged` and `merged_into` is None, else `forgot <id>: <n> tombstones, <u> links removed, restored <ids or nothing>, rechecked <r>, notified <k>` plus `deferred re-checks: <d>` when non-zero, and the `retracted` forms likewise. Both use `not_found=ITEM`.
  - **`kb key list [--json]`** → `GET /v1/keys`. It prints the local columns (id, label, enrolled, revoked, compromised-since) from the server's records, through `_key_dict`.
  - **`kb key revoke KEY [--compromised-since T] [--reason TEXT]`** runs the offset check first, exit 2 as today. It then POSTs `/v1/keys/{KEY}/revoke {"compromised_since": <iso or null>, "reason": redact_line(reason, blocklist=<the member's>)}` and prints `revoked <KEY>; held <n> items, removed <m> merged entries` plus the deferred line, with `not_found=KEY`.
    - When `KEY == enrolled_key_id(solo)` it adds `this device's key is revoked; run kb enrol`.
    - No local store row is written. `kb enrol` already retires a key the server reports revoked (M3b-1 Task 9).

- [ ] **Step 1: Failing tests**

```python
# core/tests/test_privacy_redact.py
def test_redact_line_is_the_one_reason_rule() -> None:
    # redact_line(None, blocklist=[]) is None; redact_line("  \n", blocklist=[]) is None; a planted AKIA key is redacted; "a\nb" becomes one line; a blocklisted word is redacted
# server/tests/test_server_items.py (the module's app fixture adds Recording(recorded=...))
def test_forget_and_retract_over_http_follow_the_erasure_authority(client, store, seeded) -> None:
    # p1 forgets their own person:p1 item -> 200 summary with tombstones == 2, merged_into None; a re-ingest of that claim by p1 is BLOCKED;
    # p2 (not author, not expert, not admin) retracting the platform item -> 404 {"error": "not found"} with refused_retract audited; root (admin) retracts it -> 200; everyone=True by p1 (not expert, not admin) on a second, still-stored person:p1 item p1 authored -> 404, one refused_forget row naming it, and the item still stored
    # an agent token of p1 -> 403 {"error": "humans_only"} audited refused_forget; {"everyone": "maybe"} -> 400 ValidationError (lax bool accepts "yes")
def test_forget_names_the_merge_target_only_after_authority_passes(client, store, seeded) -> None:
    # an entry of p1's merged into the platform item (store.merge, author ALICE): p1's forget of the merged id -> merged_into == the target id, tombstones 2;
    # p2's forget of that id (before p1's) -> 404, and the response body names no id;
    # a second entry of p1's merged into the platform item, then root PATCHes p1 out of team platform: p1's forget (its author) -> 200, merged True, merged_into None
def test_a_summary_names_only_readable_restored_ids(client, store, seeded) -> None:
    # root PATCHed into org acme first (root is in no team or org in TEAM_PERSONS); an org:acme item supersedes p1's person:p1 item (cross-scope, stored on the narrower);
    # root (admin, now reads org:acme, not person:p1) forgets the org item:
    # summary.restored == [] and rechecked counts only readable ids; positive control: p1's own forget of a superseder in person:p1 lists the restored id
def test_remote_forget_retract_and_keys_from_the_member_cli(client, store, signed_in, tmp_path, monkeypatch) -> None:
    # alice's member directory (cli_login, MemberKb(..., recorded=recorded)), her device key enrolled through the browser flow as test_e2e_team_server does it;
    # her item is make_item(Status.ACTIVE, scope=Scope(kind="person", id=<alice id>), author=Author(person_id=<alice id>, ...)) put in through store.insert with signer_key_id None (never kb add: a pushed item is signed by her key and ingested at the FakeClock's T0, after the compromise time, so the revoke would hold it):
    # kb key list prints her key's line; kb key revoke <her key> --compromised-since 2026-01-01T00:00:00+00:00 --reason "lost laptop AKIA..." prints "revoked <key>; held 0 items, removed 0 merged entries" then
    #   "this device's key is revoked; run kb enrol"; store.get_key(<key>).revoked_at is set and its reason holds no AKIA text;
    #   no entry of `recorded.request_bodies` holds the planted AKIA text of --reason (positive control: the /v1/keys/<key>/revoke body was recorded);
    # kb key revoke X --compromised-since 2026-01-01 exits 2 with the offset message before any request; kb forget <her item> prints "forgot <id>: 2 tombstones, ..."; kb retract <absent id> exits 1 "not found: <absent id>"
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement `redact_line` and use it in both call sites. Then implement `WithdrawalSummary`, the two item routes, `enrolled_key_id` and the four remote commands. Remove `_revoke_on_the_server` and its test. Rewrite the last sentence of `key_revoke`'s docstring (its `--help` text) to: "On a member machine in remote mode ([team] server_url set, the store not Postgres) it revokes the key on the server through your kb login session; kb enrol then replaces this device's key if it was the one revoked."
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/wire.py core/hivewise_core/privacy/redact.py core/tests/test_privacy_redact.py server/hivewise_server/routes/items.py server/hivewise_server/handlers.py server/hivewise_server/routes/keys.py server/tests/test_server_items.py harvester/hivewise_harvester/cli/__init__.py harvester/hivewise_harvester/cli/team_cmd.py harvester/hivewise_harvester/keys.py harvester/tests/test_cli.py`
  - `git commit -m "feat(server,cli): forget, retract and key revocation over HTTP; one reason rule" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 9: Held items, notices and flagged notes over HTTP

Spec Withdrawal: a held item goes back to its key's person, to re-approve or decline. Spec Erasure: notices wait in the recipient's review queue until dismissed. Spec Privacy pipeline: a flagged note is shown only in review and `kb status`. Remote `kb review held`, `reapprove`, `decline` and `dismiss`, and the notices and notes sections of `kb review list`, call these routes. An admin also sees the orphaned held items of Task 2.

**Files:**
- Create: `server/hivewise_server/routes/held.py`, `server/hivewise_server/routes/notices.py`, `server/tests/test_server_held.py`
- Modify: `core/hivewise_core/wire.py` (`HeldView`, `HeldOutcome`, `FlaggedNote`), `server/hivewise_server/app.py`, `harvester/hivewise_harvester/cli/review_cmd.py` (`review_list`, `review_held`, `review_reapprove`, `review_decline`, `review_dismiss`)
- Test: `server/tests/test_server_held.py`

**Interfaces:**
- Consumes: `review.held(store, *, person_id, reader)`, `orphaned_held` (Task 2), `reapprove -> ReapproveResult | WithdrawalReport`, `decline -> WithdrawalReport`, `dismiss -> Notice`, `Store.list_notices(recipient)`, `flagged_notes(store, *, reader) -> list[tuple[Item, Vote]]`, `serving._citation`, `human_person`, `run_handler`, `run_path_handler`, `_with_remote`, and the local `review_list` sections.
- Produces, in `wire.py`:
  - `class HeldView(BaseModel): held: list[Citation]; orphaned: list[Citation]`.
  - `class HeldOutcome(BaseModel): item_id: str; outcome: Literal["reapproved", "declined"]; status: Status | None; reason: str | None; notified: int; deferred: int` (`notified = len(report.notified)`, unfiltered, as in `WithdrawalSummary`; `deferred` counts only the deferred ids whose rows `caller.reader` reads, computed as `WithdrawalSummary.deferred` is).
  - `class FlaggedNote(BaseModel): item_id: str; principal_id: str; value: Literal["helpful", "wrong"]; note: str | None`.
- Produces, in `routes/held.py`:
  - **`GET /v1/review/held`** is human-only (`action="review_held"`). It answers `{"data": HeldView}`: `held` is `review.held(store, person_id=P, reader=caller.reader)`. `orphaned` is `orphaned_held(store, graph=ctx.graph(), reader=caller.reader)` when `caller.admin`, else `[]`.
  - **`POST /v1/review/held/{item_id}/reapprove`** takes `EmptyArgs` and is human-only (`action="reapprove"`). It answers `{"data": HeldOutcome}`, built from either result: the status of `ReapproveResult.item`, or `outcome="declined"` with `reason=reject_reason`.
  - **`POST /v1/review/held/{item_id}/decline`** takes `EmptyArgs` and is human-only (`action="decline"`). It answers `{"data": HeldOutcome}`.
  - **`GET /v1/review/notes`** is human-only (`action="review_notes"`). It answers `{"data": [FlaggedNote]}` from `flagged_notes(store, reader=caller.reader)`.
  - Each handler uses `ctx.ingest_context()`.
- Produces, in `routes/notices.py`:
  - **`GET /v1/notices`** is human-only (`action="list_notices"`). It answers `{"data": [Notice]}` from `store.list_notices(P)`.
  - **`POST /v1/notices/{notice_id}/dismiss`** takes `EmptyArgs` and is human-only (`action="dismiss"`). It answers `{"data": Notice}`. Core's `dismiss` lets an admin dismiss any notice, a clause for the solo person, so the route first refuses anyone but `notice.recipient`: for a stored notice of another recipient it audits `refused_dismiss` (`item_id` the notice id, `actor=caller.actor`) and answers 404, as for an absent one. `NotFound` and `NotAuthorised` answer 404.
- Produces, CLI in remote mode:
  - **`kb review held`** prints `<id>  <claim>` per held citation, then the Task 2 admin section from `orphaned`.
  - **`kb review reapprove ITEM`** and **`decline ITEM`** print the local lines: `reapproved <id>: <status>`, `declined <id> (<reason>): notified <n>`, `declined <id>: notified <n>`, plus the deferred line.
  - **`kb review dismiss NOTICE`** prints `dismissed <id>`.
  - **`kb review list`** in remote mode prints the local candidate queue and the local expired documents as today, then `flagged feedback notes:` and `notices:` from `GET /v1/review/notes` and `GET /v1/notices`, in the local line formats. With no `session.json` it prints only the local sections and exits 0 (Global Constraints). On any other `RemoteError` the local sections still print, the failure line goes to stderr, and the exit is 1. `--json` is unchanged in remote mode: the local documents only.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_held.py
def test_the_key_person_lists_reapproves_and_declines_held_items_over_http(client, store, seeded) -> None:
    # seeded items are unsigned, so first ingest two team:platform items signed with p1's seeded key, as scope_leaks._push does;
    # p1's key revoked with compromised_since before them -> both HELD; GET /v1/review/held as p1 -> held ids == both, sorted, and orphaned == [];
    # while both are HELD: p2 reapproving the first -> 404 with refused_reapprove naming it, the item still HELD;
    # reapprove the first -> {"outcome": "reapproved", "status": "active"}; the second held item declined -> {"outcome": "declined", "reason": None}, row gone;
    # an agent token of p1 -> 403 humans_only audited refused_review_held / refused_reapprove
def test_an_admin_sees_and_declines_orphaned_held_items(client, store, seeded) -> None:
    # root PATCHed to {"teams": ["platform"], "org": "acme"} first (root reads no team in TEAM_PERSONS, and team platform is in org acme); a p1-signed platform item held as above;
    # p1 removed from team platform (root PATCH) after the hold: p1's GET held -> held []; root's -> orphaned == [it]; a non-admin platform reader's (p3) orphaned == [];
    # root's reapprove -> 404 with a refused_reapprove row naming the held id, the item still HELD; only then root's decline -> 200 declined
def test_notices_and_flagged_notes_are_the_callers_own(client, store, seeded) -> None:
    # GET /v1/notices as p1 -> [seeded.notices["p1"]]; as p2 -> [seeded.notices["p2"]]; p2 dismissing p1's notice -> 404 and refused_dismiss;
    # root (admin, not the recipient) dismissing p1's notice -> 404 {"error": "not found"}, refused_dismiss audited, the notice still undismissed; p1 -> 200 with dismissed_at set and it leaves the list;
    # a flagged "wrong" note on the platform item (screen flagged) -> GET /v1/review/notes as p1 lists it, as p2 lists nothing
def test_remote_review_held_list_and_dismiss_from_the_member_cli(client, store, seeded, signed_in, tmp_path, monkeypatch) -> None:
    # p1's member directory (cli_login): kb review held prints "<id>  <claim>"; kb review reapprove <id> prints "reapproved <id>: active";
    # kb review list prints "notices:" then the notice line; kb review dismiss <notice id> prints "dismissed <id>"; kb review list then prints no notice;
    # after kb logout: kb review list prints the local queue, exits 0 and writes nothing to stderr;
    # with a session.json whose session value is altered: the local queue prints, exit 1, stderr "your sign-in to testserver is no longer valid; run kb login"
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the wire models, the two route modules and the five remote paths.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/wire.py server/hivewise_server/routes/held.py server/hivewise_server/routes/notices.py server/hivewise_server/app.py server/tests/test_server_held.py harvester/hivewise_harvester/cli/review_cmd.py`
  - `git commit -m "feat(server,cli): held items, notices and flagged notes over HTTP; an admin's orphaned holds" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 10: The server's `kb_add` queue expires and is requeued

Spec Architecture > Review: candidates expire after a configurable period, 14 days by default, and `--requeue` brings an expired document back. M3b-1 deferred this for the server queue. No server code called `expire_candidates`, and a `kb_add` candidate whose reviewer lost its scope waited forever.

The server now sweeps every person's unapproved `kb_add` candidates. A member reviews the server queue from the CLI with `--server`.

**Files:**
- Create: `server/tests/test_server_queue.py`
- Modify: `core/hivewise_core/review.py` (`expire_candidates` takes `only`), `server/hivewise_server/context.py` (`expire_review_queue`), `server/hivewise_server/principals.py` (`resolve_caller` calls it), `server/hivewise_server/handlers.py` (`review_expired`, `review_requeue`, `RequeueArgs`, `mine`), `server/hivewise_server/routes/review.py`, `harvester/hivewise_harvester/cli/review_cmd.py` (`review_list` server sections; `--server` on `show`, `accept`, `reject` and `requeue`)
- Test: `server/tests/test_server_queue.py`, `harvester/tests/test_review.py`

**Interfaces:**
- Consumes: `review.expire_candidates`, `expired_documents(..., only=)` and `requeue(..., only=)` (Task 1), `resolve`, `QueueDocument`, `AcceptReport`, `is_kb_add`, `reviewable(caller)`, `config.harvest.review_expiry_days`, the routes `GET /v1/review`, `POST /v1/review/accept` and `/v1/review/reject`, `write_line`, `_header`, and the local `review_show` printing.
- Produces, in `review.py`: `expire_candidates(store, *, reviewer, now, window, actor, only: Callable[[Item], bool] | None = None)` considers only the candidates `only` passes. The CLI never passes it.
- Produces, in `context.py`:
  - `EXPIRY_SWEEP_EVERY = timedelta(minutes=10)`, and the field `_swept_at: datetime | None = field(default=None, init=False, repr=False)`.
  - `context.py` imports the sweep by name, `from hivewise_core.review import expire_candidates`, so a test can wrap `hivewise_server.context.expire_candidates`.
  - `ServerContext.expire_review_queue(self) -> list[str]` returns `[]` when `_swept_at` is within `EXPIRY_SWEEP_EVERY` of `self.clock()`. Otherwise, for each `store.list_persons()` person, it runs `expire_candidates(store, reviewer=person.person_id, now=self.clock(), window=timedelta(days=self.config.harvest.review_expiry_days), actor="server", only=is_kb_add)`, sets `_swept_at`, and returns the ids.
  - A `HivewiseError` is logged by type once and leaves `_swept_at` unchanged, so the next request retries. It fails no request, as `refresh_owners` fails soft.
  - `resolve_caller` calls it right after `ctx.refresh_owners()`, outside any acting block and never in a batch.
- Produces, in `handlers.py`:
  - `mine(caller: Caller) -> Callable[[Item], bool]` passes `is_kb_add(item) and item.core.author.person_id == caller.person_id and caller.reader.can_read(item.core.scope)`.
  - `class RequeueArgs(_Args): target: str`.
  - `review_expired(ctx, caller) -> list[QueueDocument]` is human-only (`action="review_expired"`): `expired_documents(store, reader=caller.reader, only=mine(caller))`.
  - `review_requeue(ctx, caller, args: RequeueArgs) -> list[str]` is human-only: its route calls `run_handler(..., human_action="review_requeue")`, so the check runs before the body is read. It runs `requeue(store, args.target, reader=caller.reader, actor=caller.actor, only=mine(caller))`, with `refuse_nul` on the target first.
- Produces, routes: **`GET /v1/review/expired`** → `{"data": [QueueDocument]}`, and **`POST /v1/review/requeue`** → `{"data": [ids]}`, with `NotFound` → 404.
- Produces, CLI in remote mode:
  - **`kb review list`** adds, after the local sections and before Task 9's server sections, `server queue:` then one `_header(doc)` line per `GET /v1/review` document. Without `session.json` every server section is left out silently (Global Constraints). When `GET /v1/review/expired` has documents it adds `server expired documents: <n> (kb review requeue --server KEY)`, then one `  <_header(doc)>` line per expired document, as the local expired section prints them.
  - **`kb review show --server TARGET [--json]`** resolves TARGET with `review.resolve` among `GET /v1/review` and then the expired documents. It prints through the same function the local show uses, which this task factors out as `_show_document(doc: review.QueueDocument, *, as_json: bool) -> None`. An unresolved target prints `not found: <TARGET>` and exits 1.
  - **`kb review accept --server TARGETS... [--include-flagged]`** POSTs `/v1/review/accept {"targets", "include_flagged"}` and prints the `AcceptReport` exactly as the local accept prints it (written lines, skipped, stopped, `not found:` lines, the same exit rule). No device key is used: a `kb_add` candidate is verified by its approval.
  - **`kb review reject --server IDS...`** POSTs `/v1/review/reject` → `rejected <id>` lines, with `not found:` for the rest, exiting as local does.
  - **`kb review requeue --server TARGET`** POSTs `/v1/review/requeue` → `requeued <n> candidates`, with `not_found=TARGET`.
  - `--server` outside remote mode exits 2 with `--server needs [team] server_url`.

- [ ] **Step 1: Failing tests**

```python
# harvester/tests/test_review.py
def test_expire_candidates_honours_only(store) -> None:
    # two stale candidates of one reviewer, one a kb_add: expire_candidates(..., only=is_kb_add) expires only the kb_add one; the other stays CANDIDATE
# server/tests/test_server_queue.py
# expire_candidates ages a candidate by its ULID time, which POST /v1/add mints from the wall clock; so this module overrides
# the conftest's clock fixture with FakeClock(datetime.now(UTC)), and the store and the context share it
def test_the_sweep_expires_only_stale_unapproved_kb_add_candidates(client, store, clock, ctx) -> None:  # Review Focus 4
    # p1 POST /v1/add twice (A, B) and approves nothing; an operator-harvested non-kb_add candidate C of p1 put on the server store; B approved in place (store.approve) -> pending write;
    # clock.tick(days=15); any request (GET /me) -> A is EXPIRED, B and C are still CANDIDATE; the expire audit rows carry actor "server" and on_behalf_of None;
    # p1 POST /v1/review/requeue {"target": A} at day 15 -> A is CANDIDATE again; clock.tick(minutes=11); GET /me -> A stays CANDIDATE (requeued within the window, so expire_candidates skips it);
    # the rate limit, pinned by call count: before the 11-minute tick, monkeypatch hivewise_server.context.expire_candidates with a counting wrapper around the real one;
    #   that GET /me makes len(store.list_persons()) calls; a second GET /me with no tick (within 10 minutes) makes 0 more;
    # a list_persons failure, in this order: sign p1 in first (signed_in's own GET /me sweeps, as does an OIDC bearer's sign_in, so neither may follow the patch); clock.tick(minutes=11) so the next request sweeps; before = ctx._swept_at;
    #   then monkeypatch store.list_persons to raise StoreError once; GET /me with p1's session cookie -> 200 (the sweep spent the failure; ctx.graph() then reads) and ctx._swept_at == before (not moved to clock.now);
    #   the next GET /me, with no tick, sweeps: it makes len(store.list_persons()) calls through the counting wrapper
def test_requeue_and_the_expired_list_are_the_callers_own(client, store, clock) -> None:  # Review Focus 4
    # p1's and p3's (both platform) kb_add candidates in team:platform, both expired by the sweep: GET /v1/review/expired as p1 lists only p1's; POST /v1/review/requeue {"target": <p3's id>} as p1 -> 404 and p3's stays EXPIRED;
    # as p1 with its own id -> {"data": [id]} and it is in p1's GET /v1/review again; an agent token -> 403 humans_only audited refused_review_requeue
def test_a_reviewer_who_lost_the_scope_sees_the_candidate_expire(client, store, clock) -> None:
    # p1 adds into team:platform; root removes p1 from platform; clock.tick(days=15); GET /me as root -> the candidate is EXPIRED (the M3b-1 "waits for M3b-2's server-side expiry" case)
def test_remote_review_of_the_server_queue_from_the_member_cli(client, store, signed_in, tmp_path, monkeypatch) -> None:
    # p1's agent token POSTs /v1/add; p1's member directory (cli_login): kb review list prints "server queue:" and the document's header line;
    # kb review show --server <id> prints the claim; kb review accept --server <id> prints "written <id>" and the item is ACTIVE with signature None;
    # a second kb_add, kb review reject --server <id> prints "rejected <id>"; a third kb_add (p1's agent token, POST /v1/add) is left unreviewed;
    # after expiry (clock.tick(days=15), then cli_login again, since the 12-hour session expired with the tick) kb review list prints "server expired documents: 1 (kb review requeue --server KEY)"
    #   followed by one "  <header>" line; <key> is the document key read from that expired line (not from any earlier "server queue:" line), and kb review requeue --server <key> prints "requeued 1 candidates";
    # on a member without [team] server_url, kb review accept --server x exits 2 "--server needs [team] server_url"
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the `only` keywords, the sweep and its call, the two handlers and routes, and the remote review commands.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/review.py server/hivewise_server/context.py server/hivewise_server/principals.py server/hivewise_server/handlers.py server/hivewise_server/routes/review.py server/tests/test_server_queue.py harvester/hivewise_harvester/cli/review_cmd.py harvester/tests/test_review.py`
  - `git commit -m "feat(server,cli): the kb_add queue expires and is requeued; kb review --server" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 11: `kb status` against the server

Spec Architecture > Review: `kb status` shows queue depth and expiry counts. Spec Data flows > Feedback and Topic owners: the admin's contested and unowned lists. In remote mode, `kb status` prints its local sections and then the server's view for the signed-in person, every aggregate scoped to what they read (Task 1).

**Files:**
- Create: `server/hivewise_server/routes/status.py`, `server/tests/test_server_status.py`
- Modify: `core/hivewise_core/wire.py` (`QueueCounts`, `TeamStatus`), `server/hivewise_server/app.py`, `harvester/hivewise_harvester/cli/__init__.py` (`status`)
- Test: `server/tests/test_server_status.py`

**Interfaces:**
- Consumes: `counts_by_status(reader)` (Task 1), `review.queue(..., only=reviewable(caller))`, `expired_documents(..., only=mine(caller))` (Task 10), `Store.list_disputes`, `unlisted_contested(store, *, owners, graph, reader)`, `flagged_notes`, `Store.list_notices`, `review.held`, `orphaned_held` (Task 2), and `human_person`.
- Produces, in `wire.py`:
  - `class QueueCounts(BaseModel): documents: int; candidates: int; flagged: int; expired: int`.
  - `class TeamStatus(BaseModel): person_id: str; counts: dict[str, int]; queue: QueueCounts; disputes_without_owner: list[str]; contested_unlisted: list[str]; flagged_notes: int; notices: int; held: int; held_orphaned: list[str]`.
- Produces: **`GET /v1/status`** is human-only (`action="status"`) and answers `{"data": TeamStatus}`:
  - `counts = store.counts_by_status(caller.reader)`;
  - `queue` comes from the caller's reviewable queue, and the item count of its own expired documents;
  - `disputes_without_owner` lists the readable open disputes whose owner is None;
  - `contested_unlisted` is `unlisted_contested(store, owners=ctx.owners(), graph=ctx.graph(), reader=caller.reader)` for an admin, else `[]`;
  - `flagged_notes`, `notices` and `held` are the counts of those lists;
  - `held_orphaned` holds the ids for an admin, else `[]`.

  It writes nothing.
- Produces: **`kb status`** in remote mode keeps every local section and line, plus Task 5's signed-in line. It then prints:

  ```
  server: <host>
    <status>: <n>                                    (one line per entry of counts)
  server queue: <d> documents, <c> candidates (<f> flagged), <e> expired
  disputes without an eligible owner: <ids>        (omitted when empty)
  contested without a listed expert: <ids>         (omitted when empty)
  flagged feedback notes: <n>                      (omitted when zero)
  notices: <n>                                     (omitted when zero)
  held: <n>                                        (omitted when zero)
  held without a reader to re-approve: <ids>       (omitted when empty)
  ```

  `--json` gains `"server": <TeamStatus dump>`. Without `session.json` the block is left out, `"server"` is `null`, nothing goes to stderr and the exit is 0 (Global Constraints). On any other `RemoteError`, `"server"` is `{"error": "<code>"}`, the local sections still print, the failure line goes to stderr, and the exit is 1.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_status.py
def test_status_counts_only_what_the_caller_reads(client, store, seeded) -> None:  # Review Focus 3
    # as p2: data["counts"] == store.counts_by_status(team_graph().reader("p2"));
    # as p3 (Carol, reads team:platform, not the candidate's author): no "candidate" or "expired" key although p1 holds a kb_add candidate in team:platform;
    # positive control: p1's counts include the platform items; p1's queue.candidates == 1, p2's == 0;
    # root PATCHed to {"teams": ["platform"], "org": "acme"} first (root reads no team in TEAM_PERSONS, and team platform is in org acme); seed a contested platform item with no listed expert and an orphaned held platform item (as Task 9's test builds one):
    # root (admin): contested_unlisted == [the contested id] and held_orphaned == [the held id]; p2's are []; disputes_without_owner names only a readable dispute (after the last PATCH, since a membership PATCH reroutes open disputes, clear one readable dispute's owner with store.update_dispute(<its id>, owner="clear", actor="test"); owner=None leaves it as is)
    # an agent token -> 403 humans_only audited refused_status; no audit row is added by a human's GET
def test_remote_kb_status_prints_the_server_block(client, store, seeded, signed_in, tmp_path, monkeypatch) -> None:
    # p1's member directory (cli_login): kb status prints "server: testserver" then "  active: <n>" lines and "server queue: 0 documents, 0 candidates (0 flagged), 0 expired";
    # --json["server"]["person_id"] == p1 and its counts equal the route's; after kb logout: the local lines print, no "server:" line, stderr "", exit 0, --json["server"] is None;
    # with a session.json whose session value is altered: stderr "your sign-in to testserver is no longer valid; run kb login", exit 1, --json["server"] == {"error": "unauthenticated"}
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the wire models, the route and the remote status block.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/wire.py server/hivewise_server/routes/status.py server/hivewise_server/app.py server/tests/test_server_status.py harvester/hivewise_harvester/cli/__init__.py`
  - `git commit -m "feat(server,cli): kb status against the server, scoped to the reader" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 12: Member-local tombstone sync

Spec Erasure, the "Member-local queues and caches" row: these are removed on the next harvester sync through tombstones (`tombstones_since`). A member's machine never holds the per-KB secret, so it cannot match keyed hashes. A server re-check blocks a re-harvested copy anyway (spec Ingest step 2).

What the sync removes is every local copy that carries a forgotten item's own id: a queued push batch item, a kept rejected or refused batch item, and a returned candidate. The server names a tombstone's id only to a person whose own audit rows record a copy of it they hold, so no other scope's erasures leak.

**Files:**
- Create: `server/hivewise_server/routes/tombstones.py`, `server/tests/test_server_tombstones.py`
- Modify: `core/hivewise_core/wire.py` (`TombstoneEntry`, `TombstonePage`), `server/hivewise_server/app.py`, `harvester/hivewise_harvester/push.py` (`drop_tombstoned`), `harvester/hivewise_harvester/remote.py` (`sync_tombstones`), `harvester/hivewise_harvester/harvest.py` (`HarvestStatus.tombstones_until`), `harvester/hivewise_harvester/cli/__init__.py` (`push_command`, `harvest_command`, `status`)
- Test: `server/tests/test_server_tombstones.py`, `harvester/tests/test_push_queue.py`

**Interfaces:**
- Consumes: `Store.tombstones_since(since) -> list[Tombstone]` (`time >= since`, by time), `Store.query_audit(item_id=...)`, `queued`, `_batch_paths`, `REFUSED_DIR`, `REJECTED_DIR`, `PushBatch`, `_write_atomically`, `load_status`/`save_status`, `INGEST_READER`, `Store.discard_candidate`, and `Store.delete_item(item_id, *, actor)`.
- Produces, in `wire.py`:
  - `class TombstoneEntry(BaseModel): item_id: str; kind: TombstoneKind; time: AwareDatetime`.
  - `class TombstonePage(BaseModel): tombstones: list[TombstoneEntry]; until: AwareDatetime`.
- Produces: **`GET /v1/tombstones?since=<ISO 8601 with offset>`** is human-only (`action="tombstones"`).
  - A `since` that is missing, does not parse, or has no offset → the one fixed `ValueError("since needs a time with a UTC offset")` → 400; `fromisoformat`'s own error, which quotes the input, is suppressed (`from None`), so no query text is echoed.
  - `until = max(since, ctx.clock() - TOMBSTONE_SYNC_LAG)`, with the module constant `routes.tombstones.TOMBSTONE_SYNC_LAG = timedelta(minutes=5)`, so a stone written but not yet committed is never skipped.
  - The answer is `{"data": TombstonePage}`: the stones of `store.tombstones_since(since)` with `time < until` whose `item_id` appears in some `store.query_audit(item_id=...)` row with `actor == P` and an action that records a copy P holds: `insert` (P's pushed item, written), P's own `forget` or `retract`, or P's own `forget_merged` or `retract_merged` (`withdrawal._erase_merged` audits the merged id itself; the store's `merge` row names only the target). No other row counts:
    - a `supersede` row is written on the item P's push superseded, across scopes the narrower neighbour (`ingest._act_across_scopes` → `_supersede(store, low, ...)`), so it names another person's item;
    - a `reject_<reason>` row carries whatever id the pusher chose (`routes/push._handle`, `ingest._reject`, `reject_id_conflict` included), and a rejected item's id names a stored item only when it collided with one: P's own, which P's `insert` row already covers, or another person's, whose erasure P must not learn;
    - a `refused_*` row is written with `actor=P` whenever P is refused on an item P cannot read.

    There is one entry per item id, the earliest, ordered by time.
  - `human_person` runs before `since` is parsed (Global Constraints).
  - It never carries a keyed hash.
- Produces, in `push.py`: `drop_tombstoned(solo: Solo, item_ids: Collection[str]) -> int` removes every local copy carrying one of the ids. Each of these counts once:
  - a local `CANDIDATE` row (`discard_candidate`, actor `solo.person_id`);
  - a local `EXPIRED` row (`solo.store.delete_item(item_id, actor=solo.person_id)`, no tombstone): a returned candidate keeps its original ULID, so `kb review list`'s `_expire` can move it to EXPIRED at once, where `discard_candidate` refuses it and `kb review requeue` would revive it;
  - an item in a queued batch file, a `refused/` file or a `rejected/` file. The file is rewritten atomically without it, and deleted when left empty.

  It also prunes the id from `HarvestStatus.returned_for_review`. That entry is not a copy (the returned candidate row is), so it is not counted.
- Produces, in `remote.py`: `sync_tombstones(solo: Solo, remote: Remote) -> int` reads `since = load_status(solo.directory).tombstones_until or datetime(1970, 1, 1, tzinfo=UTC)`, `GET /v1/tombstones`, then `drop_tombstoned` on the ids. It then re-reads the status (`load_status`, as the file is now, as `_add_spend` does, so the `returned_for_review` prune `drop_tombstoned` saved is kept), sets `tombstones_until = page.until` on that fresh copy, saves it and returns the count. `HarvestStatus` gains `tombstones_until: datetime | None = None`.
- Produces, CLI in remote mode:
  - `kb push` (after its push) and `kb harvest` (before harvesting, not on `--dry-run`) run `sync_tombstones` best-effort.
  - When it removed something, they print `removed <n> local copies of forgotten items`, on stdout, or on stderr under `--json` so the JSON on stdout still parses.
  - Without `session.json` the sync is skipped silently (Global Constraints). Any other `RemoteError` prints `tombstone sync skipped (<code>)` on stderr and leaves the exit code alone.
  - `sync_tombstones` passes `since` through `Remote.get(..., params={"since": ...})`, never in the path, so its `+` offset is encoded.
  - `kb status` prints `tombstone sync: until <iso>`, omitted when never synced, and `--json` gains `"tombstones_until"`.

- [ ] **Step 1: Failing tests**

```python
# harvester/tests/test_push_queue.py
def test_drop_tombstoned_counts_each_local_copy_once(tmp_path) -> None:
    # team mode; a queued batch of items X and Y, a rejected/ file holding X, a refused/ file holding only X, a local candidate X returned for review (returned_for_review == [X]);
    # a second returned id Z put as a local candidate and moved to EXPIRED (solo.store.update_state(Z, status=Status.EXPIRED, actor="review")), since one id has one row:
    # drop_tombstoned(solo, {X, Z}) == 5 (X's candidate row, queued item, refused item and rejected item; Z's expired row); the queued batch now holds only Y (file mode still 0600);
    # the refused file is gone; the rejected file has no X; solo.store.get(X, INGEST_READER) is None and solo.store.get(Z, INGEST_READER) is None; returned_for_review == []; a second call returns 0
# server/tests/test_server_tombstones.py
# kb push signs sent_at from the wall clock, and both stores stamp a stone with the store's clock; so this module overrides
# the conftest's clock fixture with FakeClock(datetime.now(UTC)), and the store and the context share it (as Tasks 10 and 13 do)
def test_tombstone_sync_names_only_the_callers_own_items(client, store, seeded, clock) -> None:
    # p1's pushed person:p1 item forgotten by p1 (POST /v1/items/{id}/forget), and the platform item retracted by root;
    # clock.tick(minutes=6); client.get("/v1/tombstones", params={"since": "1970-01-01T00:00:00+00:00"}) as p1 -> one entry, item_id the person:p1 item, kind "forget" (two stones, one entry);
    # as p2 -> [] although a stone exists for the platform item (p2's audit rows never name it); p2 POSTs /v1/items/<the platform id>/retract first (404, refused_retract with actor p2) and the page stays []; until == clock.now - 5 minutes;
    # each later case reads its pages only after clock.tick(minutes=6) following its last forget, so the lag alone never hides a stone:
    # p1 pushes an org:acme item that supersedes a team:finance item p2 authored (scripted classifier, as the cross-scope ingest tests script it; a supersede row with actor p1 on the finance id), then p2 forgets the finance item; tick; p1's page does not name it;
    # first insert a person:p2 item that p2 authored and approved (the seeded team has none): make_item(Status.ACTIVE, scope=Scope(kind="person", id="p2"), author=BOB,
    #   approval=Approval(approver="p2", approved_at=clock.now)), store.insert([item], actor="seed"); then p1 pushes an item under that id (reject_id_conflict, actor p1),
    #   and p2 forgets it; tick; p1's page does not name it;
    # p1 pushes two person:p1 items with the same content and different ids, in two batches (the second's outcome merged), then POSTs /v1/items/<the merged id>/forget (forget_merged, actor p1);
    #   p1's page read at once does not name the merged id (its stone is after until); tick; p1's page names the merged id, p2's and root's do not;
    # since=2026-01-01 (no offset) and since=garbage -> each 400 {"error": "ValueError", "detail": "since needs a time with a UTC offset"}; an agent token -> 403 humans_only audited refused_tombstones; no response body holds a keyed hash
# each kb push test below has its own fresh setup and runs exactly one kb push; "the forgotten item" means: alice's member directory, device enrolled, cli_login;
# kb add "The cache TTL is 60 seconds." -> written; the item read from the server store before kb forget <id>; then clock.tick(minutes=6) (past TOMBSTONE_SYNC_LAG,
# inside PUSH_WINDOW, so kb push's wall-clock sent_at is still accepted). "Planted as a candidate" means solo.store.put_candidate(<that item with approval None, signature None, signer_key_id None>)
def test_kb_push_removes_a_forgotten_items_local_candidate(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # the forgotten item planted as a candidate before the tick; kb push exits 0, stdout holds "removed 1 local copies of forgotten items", and solo.store.get(<id>, INGEST_READER) is None
def test_kb_push_prunes_a_forgotten_id_from_returned_for_review(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # the forgotten item planted as a candidate and save_status with returned_for_review == [<id>] before the tick, so push_all's _record keeps the id as waiting
    # and only the tombstone sync can prune it; kb push -> load_status(directory).returned_for_review == [] and load_status(directory).tombstones_until is not None
def test_kb_push_json_keeps_stdout_parseable_with_a_removal(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # a copy of the forgotten item planted in push-queue/rejected/ before the tick; kb push --json: json.loads(stdout) parses, stderr holds "removed 1 local copies of forgotten items",
    # stdout does not, and the rejected/ copy is gone; then kb status prints "tombstone sync: until "
def test_kb_push_skips_the_sync_silently_without_a_session(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # alice's member directory, device enrolled, cli_login, then kb logout; kb push exits 0 with stderr ""
def test_kb_push_reports_a_skipped_sync(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # alice's member directory, device enrolled, cli_login; session.json's session value altered; kb push exits 0 and stderr holds "tombstone sync skipped (unauthenticated)"
def test_kb_harvest_syncs_tombstones_except_on_dry_run(client, store, clock, signed_in, tmp_path, monkeypatch) -> None:
    # alice's member directory with harvest sources on empty directories (as test_cli._harvest_dir points them), device enrolled, cli_login; kb add -> written; a copy planted in push-queue/rejected/; kb forget <id>; clock.tick(minutes=6):
    # kb harvest --dry-run: the rejected/ copy is still there and load_status(directory).tombstones_until is unchanged (None); then kb harvest prints "removed 1 local copies of forgotten items", the copy is gone and tombstones_until is set
```

- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement the route, `drop_tombstoned`, `sync_tombstones` and the three CLI hooks.
- [ ] **Step 4:** Run the PASS gate → PASS and clean.
- [ ] **Step 5: Commit**
  - `git add core/hivewise_core/wire.py server/hivewise_server/routes/tombstones.py server/hivewise_server/app.py server/tests/test_server_tombstones.py harvester/hivewise_harvester/push.py harvester/hivewise_harvester/remote.py harvester/hivewise_harvester/harvest.py harvester/hivewise_harvester/cli/__init__.py harvester/tests/test_push_queue.py`
  - `git commit -m "feat(sync): member-local tombstone sync over HTTP" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 13: The scope-leak suite over every new route

The release gate "zero scope leaks" (spec Evaluation and testing), extended to every route this plan adds. The suite is written once over the seeded team and runs over memory and, in CI, Postgres, through the `store` fixture. Each test shows its positive control first. A failure is a leak, fixed in the owning module, never in the test.

**Files:**
- Create: `server/tests/test_server_leaks_remote.py`
- Test: `server/tests/test_server_leaks_remote.py`

The module overrides the conftest's `clock` fixture with `FakeClock(datetime.now(UTC))`, as Task 10's does, so the `kb_add` candidates `POST /v1/add` mints from the wall clock age under `clock.tick`.

**Interfaces:**
- Consumes: `seeded`, `Seeded`, `person_bearer`, `agent_token`, `bot_token`, `obo_grant`, `audit_rows`, `new_item_id`, every route of Tasks 5 and 7 to 12, and the `signed_in` fixture.

- [ ] **Step 1: The tests**

```python
def test_every_new_route_answers_unreadable_absent_and_malformed_ids_alike(client, issuer, store, seeded) -> None:  # Review Focus 2
    absent = new_item_id()
    malformed = "not-an-id"  # no "/" or "%2F": Starlette decodes the path before matching, so a slash would miss the route and get Starlette's own 404
    rows = (  # (an id p2 cannot read, the path it goes in, the body)
        (seeded.items["team:platform"].core.id, "/v1/items/{}/confirm", {}),
        (seeded.items["team:platform"].core.id, "/v1/items/{}/forget", {}),
        (seeded.items["team:platform"].core.id, "/v1/items/{}/retract", {}),
        (<a held platform item signed by p1>, "/v1/review/held/{}/reapprove", {}),
        (<the same>, "/v1/review/held/{}/decline", {}),
        (seeded.disputes["platform"].id, "/v1/disputes/{}/rule", {"keep": seeded.members["platform"][0].core.id}),
        (seeded.notices["p1"].id, "/v1/notices/{}/dismiss", {}),
    )
    for unreadable, path, body in rows:
        answers = [client.post(path.format(i), json=body, headers=person_bearer(issuer, "p2")) for i in (unreadable, absent, malformed)]
        assert all((a.status_code, a.json()) == (404, {"error": "not found"}) for a in answers)
    # each unreadable row's refusal is audited by core (refused_<action>); the malformed and absent ones add no refused_ row naming an item
    # positive control first in the module: p1's confirm of a contested platform item is 200
def test_reads_list_only_readable_disputes_holds_notices_and_notes(client, store, seeded) -> None:
    # p2: GET /v1/disputes names no platform or person:p1 id; GET /v1/review/held, /v1/notices and /v1/review/notes name no p1 item or notice id; positive controls as p1
def test_status_and_tombstones_never_count_or_name_other_scopes(client, store, seeded, clock) -> None:
    # every tombstone read is GET /v1/tombstones with params={"since": "1970-01-01T00:00:00+00:00"}, each after clock.tick(minutes=6) past the last stone written, so the 5-minute lag hides none;
    # p2's GET /v1/status counts equal counts_by_status(team_graph().reader("p2")); its lists name no platform id; p1 forgets their seeded person:p1 item: p2's tombstone page == [];
    # p2 refused on a platform id (POST .../retract -> 404), then root forgets that id: p2's tombstone page == [];
    # p1 pushes an org:acme item that supersedes a team:finance item p2 authored (scripted classifier), then p2 forgets it;
    # positive control as p1: the item ids of p1's tombstone page == [<p1's forgotten person:p1 id>], so the finance id and root's forgotten platform id are absent
def test_agents_bots_and_on_behalf_of_callers_are_refused_every_human_route(client, store, seeded) -> None:
    # for p1's agent token, a bot bound to team:platform owned by p1, and p2's agent with a grant from p1: each human-only route (rule, confirm, forget, retract,
    # held, reapprove, decline, notes, notices, dismiss, status, tombstones, expired, requeue) -> 403 {"error": "humans_only"} with exactly one refused_<action> row each and nothing changed;
    # GET /v1/disputes for the bot lists only team:platform disputes
def test_a_cli_code_and_its_session_bind_exactly_one_person(client, store, seeded, signed_in) -> None:
    # p1's code exchanged -> a session that reads as p1 on /me, /v1/status and /v1/disputes; it never reads person:p2 or finance; the same code with p2's verifier -> 400 cli_code
def test_requeue_and_expired_queues_are_private(client, store, seeded, clock) -> None:
    # p1's expired kb_add candidate is absent from p2's GET /v1/review/expired and p2's requeue of it answers 404; positive control as p1
```

- [ ] **Step 2:** Run over both stores → PASS. The Postgres parameter skips locally and runs in CI.
- [ ] **Step 3:** Run the PASS gate → PASS and clean.
- [ ] **Step 4: Commit**
  - `git add server/tests/test_server_leaks_remote.py`
  - `git commit -m "test(server): the scope-leak suite over every remote route" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 14: The Docker Compose team tier and its end-to-end run

D8: the team tier is Docker Compose. Spec Evaluation and testing > End to end: a Docker Compose run that harvests, approves, ingests, and queries over MCP with a test agent. Repo layout: `deploy/` holds compose.

No auto-approve fixture exists (`HIVEWISE_TEST=1` enables nothing new), so the person approves through the member CLI, as a member does. The run is a CI job. Locally the module skips.

**Files:**
- Create: `deploy/compose/Dockerfile`, `deploy/compose/docker-compose.yml`, `deploy/compose/docker-compose.e2e.yml`, `deploy/compose/kb.toml`, `deploy/compose/e2e/kb.toml`, `deploy/compose/.env.example`, `.dockerignore`, `server/hivewise_server/testing_issuer.py`, `server/tests/test_compose_e2e.py`
- Modify: `.github/workflows/ci.yml` (the `compose-e2e` job), `core/hivewise_core/testing/oidc.py` (`FakeIssuer.handle` made public, as an alias of `_handle`, so the HTTP wrapper reuses it)
- Test: `server/tests/test_compose_e2e.py`, and `server/tests/test_oidc.py` (one in-process test of the issuer app)

**Interfaces:**
- Consumes: `FakeIssuer(issuer, client_id=...)`, `.token(...)`, `.grant(sub, nonce=..., email=..., name=...)`, `.discovery()`, `.jwks()`, the token endpoint, `kb server`, `kb init/enrol/harvest/review accept/login/search/status`, `mcp.client.Client`, `streamable_http_client`, and `httpx2.AsyncClient`.
- Produces, in `testing_issuer.py` (test-only, never imported by `kb server`):
  - `issuer_app(issuer: FakeIssuer) -> Starlette` serves `GET /.well-known/openid-configuration`, `GET /jwks` and `POST /token`, each through `issuer.handle`. It builds the `httpx.Request` it hands `issuer.handle` from `issuer.issuer + request.url.path` (plus the query string, the method, the headers and the body), never from the request's own URL, so a request under any Host (`testserver`, `127.0.0.1`, `localhost:9000`) is answered.
  - It adds two test-only routes: `POST /grant {"sub", "nonce", "email"?, "name"?}` → `{"code": issuer.grant(...)}`, and `POST /mint {"sub", "email"?, "name"?}` → `{"token": issuer.token(...)}`.
  - `main()` parses `--issuer URL --client-id ID --host H --port P` and runs uvicorn. It runs as `python -m hivewise_server.testing_issuer`.
- Produces, `deploy/compose/Dockerfile`:
  - `FROM python:3.12.16-slim-bookworm` and `COPY --from=ghcr.io/astral-sh/uv:0.9.30 /uv /uvx /bin/`, with `WORKDIR /app`.
  - It copies `pyproject.toml`, `uv.lock` and the workspace members, then `RUN uv sync --locked --no-dev --package hivewise-harvester --extra server`.
  - `ENV PATH="/app/.venv/bin:$PATH"`, `EXPOSE 8787`, and `ENTRYPOINT ["kb"]` with `CMD ["server", "--dir", "/config"]`.
  - It runs as a non-root `USER hivewise` (uid 10001).
  - `.dockerignore` excludes `.venv`, `.git`, `**/__pycache__`, `.claude`, `docs` and `**/tests`.
- Produces, `deploy/compose/docker-compose.yml`:
  - **`postgres`**: `image: pgvector/pgvector:0.8.7-pg17`, with environment `POSTGRES_USER=hivewise`, `POSTGRES_DB=hivewise` and `POSTGRES_PASSWORD=${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD}`, the named volume `pgdata`, and the healthcheck `pg_isready -U hivewise` (interval 5s, retries 20).
  - **`server`**: built from `context: ../..`, `dockerfile: deploy/compose/Dockerfile`.
    - Its environment holds `HIVEWISE_PG_DSN=postgresql://hivewise:${POSTGRES_PASSWORD}@postgres:5432/hivewise`, `HIVEWISE_SESSION_SECRET=${HIVEWISE_SESSION_SECRET:?...}` and `HIVEWISE_OIDC_CLIENT_SECRET=${HIVEWISE_OIDC_CLIENT_SECRET:-}`.
    - It mounts `./kb.toml:/config/kb.toml:ro` and maps `ports: ["8787:8787"]`, with `depends_on: postgres: condition: service_healthy`.
    - Its healthcheck is `["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=3).status == 200 else 1)"]`.
  - `kb.toml` has `[store] adapter = "postgres"`, `[server] host = "0.0.0.0"`, `public_url = "http://localhost:8787"`, and a placeholder `[oidc]` whose comments say to set the issuer and client id. Models are `fake`, with comments naming the real roles.
  - `.env.example` lists the three variables and never a value beyond `change-me` placeholders, with `HIVEWISE_SESSION_SECRET` described as at least 32 bytes.
- Produces, `deploy/compose/docker-compose.e2e.yml` (an override):
  - It adds **`fake-issuer`**: the same build, `entrypoint: ["python", "-m", "hivewise_server.testing_issuer"]`, `command: ["--issuer", "http://fake-issuer:9000", "--client-id", "hivewise-e2e", "--host", "0.0.0.0", "--port", "9000"]`, `ports: ["9000:9000"]`, and the healthcheck `["CMD", "python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/.well-known/openid-configuration', timeout=3).status == 200 else 1)"]` (the slim image has no curl).
  - It mounts `./e2e/kb.toml` in place of the server's `kb.toml`. That file has `[oidc] issuer = "http://fake-issuer:9000"`, `client_id = "hivewise-e2e"` and `[server] admin_emails = ["admin@example.test"]`, and is otherwise the production file.
  - `server` gains `depends_on: fake-issuer: condition: service_healthy`.
- Produces, CI: a `compose-e2e` job on `ubuntu-latest`. Its job-level `env:` sets `POSTGRES_PASSWORD: e2e-postgres` and `HIVEWISE_SESSION_SECRET: e2e-session-secret-0123456789abcdefghij`, because Compose interpolates the whole file for every subcommand, `logs` and `down` included, and an unset `:?` variable fails the command. It checks out, sets up uv, runs `uv sync --locked`, and then:
  1. `docker compose -f deploy/compose/docker-compose.yml -f deploy/compose/docker-compose.e2e.yml up -d --build --wait --wait-timeout 300`;
  2. `uv run pytest server/tests/test_compose_e2e.py -v -rs | tee e2e.log`, then `grep -q "1 passed" e2e.log`, with env `HIVEWISE_COMPOSE_URL: http://localhost:8787` and `HIVEWISE_COMPOSE_ISSUER: http://localhost:9000`;
  3. on `failure()`, `docker compose ... logs`;
  4. under `if: always()`, `docker compose ... down -v`.
- `test_compose_e2e.py` begins with `URL = os.environ.get("HIVEWISE_COMPOSE_URL")` and `pytestmark = pytest.mark.skipif(not URL, reason="HIVEWISE_COMPOSE_URL is not set; the compose-e2e CI job runs it")`.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_oidc.py
def test_the_issuer_app_serves_discovery_jwks_grants_and_tokens() -> None:
    # TestClient(issuer_app(FakeIssuer("http://fake-issuer:9000", client_id="hivewise-e2e"))) (Host "testserver"): discovery answers 200 and its issuer == "http://fake-issuer:9000"; /jwks has one key;
    # POST /mint {"sub": "s"} -> a token jwt.decode verifies with the JWKS for audience hivewise-e2e; POST /grant then /token with that code -> an id_token for "s"
# server/tests/test_compose_e2e.py (real httpx against the Compose stack; one httpx.Client per browser, each with its own cookie jar and Origin http://localhost:8787)
def test_the_compose_team_tier_harvests_approves_ingests_and_serves_an_agent(tmp_path) -> None:
    # 1. browser sign-in for admin (email admin@example.test) and alice: GET /auth/login (no redirects) -> state, nonce; POST {ISSUER}/grant -> code; GET /auth/callback?code&state -> hw_session
    # 2. admin PATCHes alice into team platform, org acme
    # 3. member: kb init (memory roots pointed at tmp_path/"sources"/"memory", session roots at an empty dir), kb enrol http://localhost:8787 --person-id <alice> --display-name <name> --wait 0;
    #    alice's browser opens the link and POSTs /enrol with the csrf field and the last 4 characters; kb enrol --wait 0 again prints "enrolled <key id>"
    # 4. a memory file "The deploy window is Tuesday 10:00 UTC." ; kb harvest --source memory -> 1 candidate; kb review accept <its document key> prints "queued <id>" and "pushed 1 batches: written 1"
    # 5. kb login (two-phase through alice's browser); kb search "deploy window" prints the item's id; kb status prints "server: localhost"
    # 6. alice mints an agent token (POST /v1/tokens with her session and Origin); an MCP client over streamable_http_client(f"{URL}/mcp", http_client=httpx2.AsyncClient(headers=bearer(token)))
    #    calls kb_search {"query": "deploy window"} -> the structured content cites the item; a bob agent (bob signed in, no team) cites nothing
```

- [ ] **Step 2:** Run → the e2e module SKIPs locally with its reason. The issuer-app test FAILs, then is implemented.
- [ ] **Step 3:** Write the Dockerfile, the Compose files, the configs, `.dockerignore`, `testing_issuer.py` and the CI job.
- [ ] **Step 4:** Run the PASS gate → PASS and clean, with the e2e skipped locally. The Compose job's CI run is a controller check (Task 15 Step 4).
- [ ] **Step 5: Commit**
  - `git add deploy .dockerignore server/hivewise_server/testing_issuer.py server/tests/test_compose_e2e.py server/tests/test_oidc.py core/hivewise_core/testing/oidc.py .github/workflows/ci.yml`
  - `git commit -m "feat(deploy): the Docker Compose team tier and its CI end-to-end run" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

### Task 15: Docs, the deferral record, and the M3 exit re-checked

**Files:**
- Modify: `README.md`, `CONTRIBUTING.md`, and `docs/superpowers/followups/2026-10-28-m3b-deferred.md` (marks only). The controller writes the new M3b-2 deferral record itself.

`README.md` gains these sections:
- **Remote commands on a member machine.** Sign in on the server, run the `kb enrol` line `/me` shows, then `kb login` (the two-phase code). It lists every remote command, says that `kb logout` deletes only the local file, and that the session lasts `[server] session_hours`. It also says a stolen `session.json` acts as you until it expires, so keep the directory private. It covers the `--server` review commands, and `kb status`'s server block.
- **Held items an admin settles.**
- **The server's `kb_add` queue:** expiry after `review_expiry_days`, the 10-minute sweep, and `kb review requeue --server`.
- **Tombstone sync.**
- **Display names at sign-in:** the suffix rule. An admin should rename pre-M3b-2 namesakes by hand.
- **Sharing a Postgres cluster:** each deployment on a shared cluster needs both its own `[store] app_role` and its own DSN login user, a distinct non-superuser login that owns its schema and is granted only its own app role. The same login across deployments is not isolated: it owns both schemas and holds both roles. The operator creates each app role and grants it to its login once, since a non-superuser login without CREATEROLE cannot create it. Every deployment, the first included, must set a non-default `app_role`: `0001_init.sql` grants `hivewise_app` to every migrating owner, so a deployment left on the default is readable by every other owner on the cluster. The M3b-1 "one cluster per deployment" warning stays for a deployment that keeps the default.
- **Team tier with Docker Compose:** `deploy/compose`, `.env`, `docker compose up -d --build`, putting TLS and a reverse proxy in front, and the image tags.

`README.md` also gets five corrections:
- `README.md:5`'s status line names M3b-2 (remote commands through `kb login`, server-side `kb_add` expiry, tombstone sync, per-deployment app roles, the Compose tier) and drops the "Next: M3b-2" pointer;
- the M3b-1 "what still needs database access" list is now empty;
- `README.md:234`'s 409 for a lost Postgres connection becomes "409, or 401 for a bearer request", the parked M3b-1 re-review Minor;
- `README.md:282` (and the last sentence of `README.md:87`) no longer say `kb key revoke` refuses on a member machine: in remote mode `kb key revoke KEY [--compromised-since T] [--reason TEXT]` revokes the key on the server through the signed-in session (`kb login` first), and when the revoked key is this device's, `kb enrol` afterwards retires it and enrols a fresh one;
- `README.md:262` and `README.md:266` name the configured `[store] app_role` (default `hivewise_app`) as the role the store runs as and `SET ROLE`s to, keeping the membership in `hivewise_app` the migration still needs; `README.md:264`'s one-cluster rule applies to a deployment that keeps the default role and points to "Sharing a Postgres cluster".

`CONTRIBUTING.md` gains the Compose e2e (`HIVEWISE_COMPOSE_URL`, `HIVEWISE_COMPOSE_ISSUER`, the two compose files) and the member-CLI test helpers in `hivewise_server.testing`: `UnclosedClient`, `Recorded`, `Recording`, `MemberKb`, `member_directory` and `cli_login`.

- [ ] **Step 1: Docs.** Write the README and CONTRIBUTING changes above.
- [ ] **Step 2: Deferral marks.** In `docs/superpowers/followups/2026-10-28-m3b-deferred.md`, append each mark at the end of the line named:

  | Line | Mark |
  | --- | --- |
  | 145, the Task 4 status-aggregates carry | `(done M3b-2: counts_by_status(reader), Tasks 1 and 11)` |
  | 158, slack_user_id / git_email | `(decided M3b-2: deferred to M4, where the Slack app first reads them; see the plan's Global Constraints)` |
  | 160, the PR CI check | `(checked on the M3b-2 PR's CI run)`, only once the controller has seen it |
  | 162, I4 | `(done M3b-2: [store] app_role, Task 4)` |
  | 163, M4 | `(decided M3b-2: disambiguate at sign-in, Task 3)` |
  | 221, the Task 9 reason-rule minor | `(done M3b-2: redact_line, Task 8)` |

  In `docs/superpowers/followups/2026-10-26-m3a-deferred.md`:
  - line 92's held-item clause gets `(done M3b-2: orphaned_held and an admin's decline, Task 2)`;
  - line 148 gets `(done M3b-2: /v1/items/{id}/confirm answers through http_error, Task 7)`.

- [ ] **Step 3: Full gate**

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b2-venv && uv run --project . pytest && uv run --project . python -m hivewise_evals --threshold 1.0 && uv run --project . python -m hivewise_evals --suite corpus && uv run --project . ruff check . && uv run --project . ruff format --check . && uv run --project . mypy && uv lock --check
  ```

  → all green. The corpus gates must show `cross_scope_leaks == 0`, `followed_injections == 0`, `conflict_outcomes_ok`, `disagreements_preserved`, and both recalls 1.0. The Postgres suites and the Compose e2e skip locally. The implementer's gate ends here.
- [ ] **Step 4: The CI check.** A controller step, not part of the implementer's commit. On the M3b-2 PR's CI run, confirm that `adapters/postgres`, the server tests' `postgres` parameter and `test_pg_roles.py` ran and passed, not skipped, and that the `compose-e2e` job reported `1 passed`; then append line 160's mark.
- [ ] **Step 5: The conflict-accuracy exit.** A controller step, not part of the implementer's commit. As M3b-1 Task 13 Step 4 did: with a developer `kb.toml` outside the repo whose `[models.classify]` names a real provider and whose `api_key_env` variable is set, run:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b2-venv && uv run --project . python -m hivewise_evals --suite corpus --classify <dir>
  ```

  Record `conflict_accuracy` in the M3b-2 deferral record. Otherwise record `conflict_accuracy: not measured (no key)`.
- [ ] **Step 6: Commit**
  - `git add README.md CONTRIBUTING.md docs/superpowers/followups/2026-10-28-m3b-deferred.md docs/superpowers/followups/2026-10-26-m3a-deferred.md`
  - `git commit -m "docs: remote commands, the Compose tier, app roles; M3b carries marked" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`

---

## Self-Review

**1. Spec coverage**

- **Remote commands.** Every remote command M3b-1's Scope split names is built:
  - `kb search`, `kb brief`, `kb hook session-start` and `kb feedback`: Task 6;
  - `kb disputes`, `kb rule` and `kb confirm`: Task 7;
  - `kb forget`, `kb retract`, `kb key list` and `kb key revoke`: Task 8;
  - `kb review held`, `reapprove`, `decline` and `dismiss`, and `list`'s notices and notes: Task 9;
  - `kb status`: Task 11;
  - the `kb_add` queue's review from the CLI: Task 10.
- **Credentials and leak rules.** The credential, argued from Principals and D27, is Task 5. The `NotAuthorised`→`NotFound` rule is applied on every route through `http_error` and `path_id`, and the leak suite is extended in Task 13.
- **Held items.** Held-item discoverability: Tasks 2 and 9 (spec Withdrawal; Status lifecycle `held → removed`).
- **Sync and expiry.** Member tombstone sync: Task 12 (spec Erasure, the Member-local row; `tombstones_since`). Server-side expiry and requeue: Task 10 (spec Architecture > Review).
- **Compose.** The Compose tier and its end-to-end run: Task 14 (D8; Evaluation and testing > End to end; Repo layout `deploy/`).
- **Carries.**
  - status aggregates: Tasks 1 and 11;
  - slack/git: Global Constraints, deferred to M4 with the reason;
  - I4: Task 4;
  - M4: Task 3;
  - one deferred minor folded: Task 8.
- **The M3 exit.** Zero scope leaks: Task 13, plus Task 15 Step 4's CI check, a controller step. Corpus gates: Task 15. The 85% exit: Task 15 Step 5, as a controller step.
- **Kept out, as the brief says:** `kb_ask`, question matching, the notifier, Slack, team sources, Helm, the git adapter, `kb forget --person`, erasure reports, and export/import.

**2. Step scan.** Every code step names its file, signature and pinned values. Where a test body is `...`, the assertions it must make are in its comment. Three places give more than a signature, because neither the tests nor the signature fix them:
- the `/auth/cli` page's exact sentences and the code's element id, which the test helper parses;
- `grant_app_role`'s statement order, because the PG16 `SET`-option grant guard is not derivable;
- the remote `kb status` block's line layout.

No function body is transcribed.

**3. Type consistency**

- **Remote client.** `CliSession`, `Remote`, `RemoteError`, `segment`, `open_remote`, `model`, `models`, `CliToken`, `remote_mode` and `sync_tombstones` (`remote.py`), and `_with_remote` / `_remote_failure` (`_common.py`), are introduced in Task 5 or Task 12 and used under those names in Tasks 6 to 12.
- **Route helpers.** `path_id`, `run_path_handler`, `run_handler(human_action=)`, `human_person` and `EmptyArgs` (Task 7) are used by Tasks 8 to 12. `mine` (Task 10) is used by Task 11.
- **Wire models.** `wire.py` gains `DisputeMember`/`DisputeView` (Task 7), `WithdrawalSummary` (Task 8), `HeldView`/`HeldOutcome`/`FlaggedNote` (Task 9), `QueueCounts`/`TeamStatus` (Task 11) and `TombstoneEntry`/`TombstonePage` (Task 12). Each is consumed by the CLI under the same names.
- **Core functions.** `counts_by_status(reader)` (Task 1) is consumed by Task 11. `orphaned_held` and `key_person` (Task 2) are consumed by Tasks 9 and 11. `expired_documents`/`find_document`/`requeue` with `only=` (Task 1) are used by the team-store CLI and Task 10's handlers; `expire_candidates` with `only=` (Task 10) by the context sweep.
- **Test helpers.** `UnclosedClient`, `Recorded`, `Recording`, `MemberKb`, `member_directory` and `cli_login` (Task 5) are used by Tasks 6 to 13.

**4. Review Focus**

- RF1 is pinned in Task 5, RF2 in Task 13, RF3 in Tasks 1 and 11, RF4 in Task 10, and RF5 in Task 6.
- **Pinned beyond them:**
  - the redaction of every remote argument before it leaves the machine (Tasks 6, 7 and 8);
  - no reroute on a read (Task 7);
  - merge-target ids named only after authority passes (Task 8);
  - restored ids filtered to readable ones (Task 8);
  - a failing sweep failing no request (Task 10);
  - a tombstone page that never carries a keyed hash (Task 12);
  - the cross-deployment privilege test (Task 4);
  - the namesake key disjointness (Task 3).

**5. Proportion.** Fifteen tasks, against the M3b-1 plan's thirteen. Most of each task is the Interfaces block, because the decisions an implementer seeing one task cannot make alone are which credential, which caller may call, what a response may name, and which lines the CLI prints. Test bodies are names and assertions.

## Revision log

- Round 0: written 2026-11-12 by the M3b-2 planner (Opus 5.5) from the planner brief. One plan, fifteen tasks, no split.
- Round 1: 22 findings; applied 22, declined 0, rejected 0. No session.json is now a normal state for kb status, kb review list and tombstone sync, so the M3b-1 team-mode tests stay green; member_directory writes [solo] itself so seeded ids work, and the queue tests run on a wall-clock FakeClock.
- Round 2: 12 findings; applied 12, declined 0, rejected 0. Tombstone sync now names an id only through P's own `insert`, `forget` or `retract` rows (no `supersede` or `reject_*` row), and the human check runs before any path id or body is read, through `human_action` on the route helpers.
- Round 3: 5 findings; applied 5, declined 0, rejected 0. `kb login` stores and compares `server_url.rstrip("/")`, so a kb.toml with a trailing slash no longer reads as another server; the remote forget summary takes `unlinked` from the erasure report.
- Round 4: 5 findings; applied 5, declined 0, rejected 0. An admin's decline of an orphaned hold is pinned to the `delete_item` audit row `_decline` really writes (no `decline` action exists), and the Postgres remote-line check runs on `_text_leaves_machine(load_config(...))` without opening a store.
- Round 5: 10 findings; applied 10, declined 0, rejected 0. `PgStore.__init__` now runs `grant_app_role` before `ensure_meta`, which grants `items_vec` to the configured role, so no per-KB secret is written while `hivewise_app` still reads the schema; refusal cases in Tasks 2, 7 and 9 now run before the successful decline or ruling.
- Round 6: 5 findings; applied 5, declined 0, rejected 0. `StoreConfig.app_role` drops the look-around pattern that pydantic's Rust regex engine rejects at import, refusing `pg_` names in a field validator instead; Task 10's sweep rate limit is pinned by call count and its CLI test leaves a candidate to expire.
- Round 7: 4 findings; applied 4, declined 0, rejected 0. Remote `kb review list` now prints one header line per server expired document, so `kb review requeue --server KEY` has a key to take, and the Task 10 CLI test reads that key from the expired line.
- Round 8: 3 findings; applied 3, declined 0, rejected 0. Task 8's member-CLI test now inserts alice's item unsigned through `store.insert`, so `kb key revoke` holds nothing and `kb forget` runs on an ACTIVE row.
- Round 9: 3 findings; applied 3, declined 0, rejected 0. Task 12's tombstone page now names an id P erased through its merged entry (`forget_merged`/`retract_merged`, actor P), with a test case.
- Round 10: 3 findings; applied 3, declined 0, rejected 0. Task 10's list_persons-failure case now signs p1 in and ticks 11 minutes before patching, so the sweep (not ctx.graph()) spends the failure; `model`/`models` raise `from None`; Task 6's three voters all read team:platform.
- Round 11: 4 findings; applied 4, declined 0, rejected 0. Task 10's list_persons-failure case now asserts `_swept_at` is unchanged from the value recorded before the patch (an earlier sweep set it), and Task 4's failed-grant check reads `meta` in one transaction behind a `db_version` positive control.
- Round 12: 3 findings; applied 3, declined 0, rejected 0. Task 13's tombstone leak checks now read with `since` 1970 after a 6-minute tick and pin p1's page to p1's own forgotten id, so the 5-minute lag no longer lets every negative pass vacuously; the PR CI check moves to a controller step (Task 15 Step 4).
- Round 13: 4 findings; applied 4, declined 0, rejected 0. Task 7's confirm test now runs the non-owner refusal while the item is still contested, before the owner's confirm, so the 404 and refused_confirm assertions hold.
- Round 14: 3 findings; applied 3, declined 0, rejected 0. Task 12's test module now overrides the conftest clock with FakeClock(datetime.now(UTC)) shared by store and context, and the kb push sync test ticks 6 minutes after each forget instead of monkeypatching TOMBSTONE_SYNC_LAG, so each stone is stamped after the previous page's until.
- Round 15: 7 findings; applied 7, declined 0, rejected 0. Task 12's kb push sync test now plants the second forgotten id as an unapproved local candidate, so push_all's _record keeps it and only sync_tombstones' re-read can prune it; kb harvest's sync and --dry-run skip get their own test.
- Round 16: 3 findings; applied 3, declined 0, rejected 0. Task 12's multi-push kb push sync test is replaced by five single-push tests with their own setup, and drop_tombstoned now also deletes a local EXPIRED row for a forgotten id; Task 1's _scoped spy ignores the None that _tx records.
