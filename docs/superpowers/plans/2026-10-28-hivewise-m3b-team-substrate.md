# Hivewise M3b Team Substrate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The team semantics M3a built on SQLite run on the team substrate: a Postgres + pgvector adapter with row-level security keyed on the verified principal, and a `kb server` that signs people in with OIDC, issues bound agent tokens and scope-bound bots, exchanges on-behalf-of calls, enrols device keys through the OIDC-authenticated call, accepts remote signed pushes from a persistent member queue, and serves `kb_search`, `kb_answer`, `kb_brief`, `kb_add` and `kb_feedback` over MCP and HTTP — with zero scope leaks on Postgres and through the server.

**Architecture:** M3b is itself split in two (see Scope split). This part (M3b-1) adds the substrate under the unchanged core: `hivewise-postgres` is a port of the SQLite adapter whose every reader-taking read also sets a transaction-local `hivewise.scopes` setting that Postgres row-security policies enforce a second time; `hivewise-server` is one Starlette app built from the MCP SDK's `MCPServer` (its streamable HTTP transport at `/mcp`, our JSON routes beside it) in which every request first becomes a `Caller` — a person from an OIDC token or a signed-in session, an agent token bound to a person, or a scope-bound bot with an owner, optionally acting on behalf of a person whose own token it presents — and then calls the same `serving`, `feedback`, `review`, `ingest` and `withdrawal` functions the CLI calls, as that caller's `Reader`, with every audit row stamped `on_behalf_of`. The member side gains a persistent push queue: in team mode `kb review accept` and `kb add` sign approved candidates and queue them, and `kb push` sends each batch, signed as a whole by the device key, to the server's push endpoint, which verifies the key and the batch and runs ingest step 1 on every item. The `kb` CLI also opens a Postgres store directly when `kb.toml` says so, so every M3a team command runs on the team store from the server host; remote CLI commands over HTTP are M3b-2.

**Tech Stack:** Python 3.12 (uv-managed), uv workspace, pydantic 2, python-ulid, rfc8785, `cryptography>=50.0,<51`, sqlite-vec, SQLite FTS5, httpx, typer, `mcp>=2.3,<3`, pytest, ruff, mypy. New workspace members and dependencies, each verified 2026-10-28 from PyPI's release metadata and the library's documentation (Context7) or its installed source:
- `psycopg[binary]>=3.3,<4` (PyPI latest 3.3.6 released 2026-09-18, requires Python >=3.10; the `binary` extra pins `psycopg-binary==3.3.6`). API from the psycopg 3.3.6 docs: `psycopg.connect(conninfo, autocommit=True, row_factory=psycopg.rows.dict_row, options="-c search_path=...")`; `conn.transaction()` as a context manager that begins, commits on a clean exit and rolls back on an exception, and nests as a savepoint; `conn.execute(sql, params)` with `%s` placeholders and list parameters for `= ANY(%s)`; `psycopg.sql.SQL(...).format(sql.Identifier(...))` and `sql.SQL(sep).join(...)` for dynamic SQL; `psycopg.Error` as the base exception.
- `pgvector>=0.5,<0.6` (PyPI latest 0.5.1 released 2026-10-09; 0.5.0 2026-07-06). API from its README and API reference: `conn.execute("CREATE EXTENSION IF NOT EXISTS vector")`, `from pgvector.psycopg import register_vector; register_vector(conn)` (raises `psycopg.ProgrammingError` when the type is missing), `from pgvector import Vector` with `Vector([...])` as a query parameter, a `vector(n)` column, and the `<=>` cosine-distance operator.
- `PyJWT[crypto]>=2.15,<3` (PyPI latest 2.15.1 released 2026-09-28; already in `uv.lock` through `mcp`). API from the 2.15.1 docs and installed source: `jwt.decode(token, key, algorithms=[...], audience=..., issuer=..., options={"require": [...]}, leeway=...)`, `jwt.get_unverified_header(token)`, `jwt.PyJWK(jwk_dict)` with `.key` and `.key_id`, `jwt.PyJWKSet(keys)` indexable by `kid`, `jwt.algorithms.RSAAlgorithm.to_jwk(public_key, as_dict=True)`, `jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": ...})`; every verification failure is a `jwt.exceptions.InvalidTokenError` subclass (`ExpiredSignatureError`, `InvalidAudienceError`, `InvalidIssuerError`, `InvalidSignatureError`, `InvalidAlgorithmError`, `MissingRequiredClaimError`), key problems `PyJWKError` / `PyJWKSetError`.
- `uvicorn>=0.54,<1` (0.54.0 released 2026-09-25) and `starlette>=1.10,<2` (1.10.0 released 2026-10-24), both already in `uv.lock` through `mcp` 2.3.0 (released 2026-10-02). From the installed `mcp` 2.3.0 source: `MCPServer(name, instructions=..., token_verifier=<TokenVerifier>, auth=AuthSettings(issuer_url=..., resource_server_url=..., validate_token_resource=False))`; `TokenVerifier.verify_token(token) -> AccessToken | None` with `AccessToken(token, client_id, scopes, expires_at=None, resource=None, subject=None, claims=None)`; `@server.custom_route(path, methods=[...])`; `server.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(...))` returns the Starlette app whose app-wide `AuthenticationMiddleware(BearerAuthBackend)` sets `request.user` to an `AuthenticatedUser` (`.access_token`) for every route, whose `RequireAuthMiddleware` answers 401 on `/mcp` without a valid bearer, and whose lifespan runs the session manager; a tool may declare `ctx: Context` and read `ctx.request_context.request` (the Starlette request); `mcp.client.Client(transport)` accepts any `Transport`, and `mcp.client.streamable_http.streamable_http_client(url, http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=url))` is one (`httpx2` is the client `mcp` 2.3.0 depends on; `httpx2.ASGITransport` exists in the installed copy).
- CI service image `pgvector/pgvector:0.8.7-pg17` (Docker Hub tag pushed 2026-10-01; listed among pgvector's supported tags). The service-container YAML follows GitHub's PostgreSQL service example (`options: --health-cmd pg_isready ...`, `ports: 5432:5432`, reached at `localhost:5432` from a step on the runner).

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md` (sections "Architecture" rows Team side / Store adapters / Serving, "Identity and scopes" (People, Scopes, Principals, Harvester keys), "Item schema" > Provenance and Supporting records (TokenRecord, AuditEvent on-behalf-of), "Store adapter interface" (tokens, `capabilities`, the Postgres row-level-security sentence), "Ingest" step 1, "Serving" (every tool's bot and acting-person rules), "Data flows" > Member harvest, "Error handling" (Push queue, Ingest rejections), "Security" (Identity, Integrity, Residency), "Evaluation and testing" (zero scope leaks), "Repo layout" (`server/`, `adapters/postgres`), "Milestones" > M3). Followups this plan decides on: `docs/superpowers/followups/2026-10-26-m3a-deferred.md` ("Carried to M3b" and every line naming M3b). Plans it builds on: `2026-10-26-hivewise-m3a-team-semantics.md` (its Scope split names this plan's scope), `2026-10-26-hivewise-m2b-serving.md`, `2026-10-24-hivewise-m2a-harvest-loop.md`, `2026-10-10-hivewise-m1-core.md`.

## Scope split

An honest plan for everything the M3a Scope split assigned to M3b runs past twenty tasks, so M3b is split the way M3 was.

**This part (M3b-1, this plan):** `TokenRecord` with `put_token`, `get_token`, `list_tokens`, `revoke_token` and `AuditEvent.on_behalf_of` populated through `Store.acting_for`; `kb forget` and `kb retract` on a merged id; the Postgres + pgvector adapter with row-level security keyed on the verified principal, passing `StoreContract` and `ScopeLeakContract`, skipping cleanly without `HIVEWISE_PG_DSN`, with a CI service container; the `kb` CLI opening a Postgres store (`[store] adapter = "postgres"`), so every M3a team command runs on the team store; `kb server`: OIDC sign-in creating the person's `Person`, bound agent tokens, scope-bound bots with owners, on-behalf-of exchange, the five serving tools over MCP (streamable HTTP) and HTTP, review of the server-side `kb_add` queue over HTTP, key enrolment through the OIDC-authenticated browser call, the remote signed push with its persistent member queue and `kb push`, person and membership administration, identity linking and speaker-name confirmation, `owners.toml` reload; the server layer of the scope-leak suite with the existence-oracle rule; docs and CI.

**Second part (M3b-2):** the remaining `kb` commands as remote HTTP calls for a member who has no database access — `kb search`, `kb brief`, `kb hook session-start`, `kb disputes`, `kb rule`, `kb feedback`, `kb confirm`, `kb retract`, `kb forget`, `kb key list`/`revoke`, `kb review held`/`reapprove`/`decline`/`dismiss`/`list` (notices) and `kb status` against `[team] server_url` — each endpoint applying the same `NotAuthorised`→`NotFound` transport rule Task 8 fixes here; the deferrals that need those surfaces (a held item whose key person cannot read its scope made discoverable to an admin; the re-verification rule for a re-approved item, recorded as a Global Constraint below so any later re-verifier honours it); member-local tombstone sync (`tombstones_since` over HTTP); the Docker Compose team tier (D8) and its end-to-end run (spec Evaluation and testing). Deferred past M3 by the spec: `kb_ask`, question matching and routing, the notifier, team sources (M4); `kb forget --person`, erasure reports, the git adapter, Helm, export/import (M5).

**Why the seam sits here.** After this part a team can run `kb server` on Postgres, sign in, enrol devices, push signed items, give agents tokens and serve them over MCP and HTTP, and an operator with database access runs every M3a team command on the team store through the unchanged CLI; what is missing is convenience for members without database access, which is a transport over functions that already exist. Everything here is mergeable and tested on its own: the adapter under the two contracts, the server under its own suite over the memory store, SQLite and, in CI, Postgres.

## Global Constraints

- Everything in the M1, M2a, M2b and M3a plans' Global Constraints still binds: uv-managed Python 3.12, offline tests, Apache-2.0, ULID ids, `content_hash` normalisation, the signed-core field list, 280-character excerpts, ids-only audit log, idempotent insert, deterministic-before-model, text-is-data, approval always human, `HIVEWISE_TEST=1` enables nothing new, secrets never in logs/exceptions/status output/tests, fixtures use synthetic values only, tests never read real `~` paths, error messages name exception types or status codes only, authority is checked in core and never only in a front end, every mutating store call is audit-logged, batches do not nest, a refusal audit that precedes a raise is written outside any batch.
- **The scope filter runs inside every retrieval query on every adapter, and on Postgres row-level security enforces it a second time, never instead.** `PgStore` keeps the same `WHERE scope IN (...)` clauses the SQLite adapter runs; every call that takes a `Reader` (`get`, `search`, `history`) also runs inside a transaction whose `hivewise.scopes` setting is that reader's scopes (`*` for an unrestricted reader), and the policies in `0001_init.sql` let a restricted setting see only rows of those scopes. Every other store call runs under `*`: the store's own authority after core's checks. An unset setting reads nothing (fail closed). The store runs as the non-owner role `hivewise_app` (`SET ROLE` after migrating), so a superuser DSN is still subject to the policies. The RLS pin in Task 4 bypasses the Python filter on purpose and must still see nothing outside the setting.
- **Secrets, tokens and keys never appear in logs, exceptions, status output, responses or test assertions.** The DSN, the session secret and the OIDC client secret are read only from the environment variables `kb.toml` names (`[store] dsn_env`, `[server] session_secret_env`, `[oidc] client_secret_env`); an error names the variable, never its value. An agent token's secret is shown once, in the response that issued it, and stored only as a SHA-256 hash. Bearer tokens, cookies and `X-Hivewise-On-Behalf-Of` values are never logged or echoed. The device private key never leaves `device.key`; a push carries the key id and signatures only. Test fixtures mint their own keys and tokens.
- **The existence-oracle rule at the transport.** Core keeps its precise errors. The server answers `NotFound` and `NotAuthorised` identically — HTTP 404 with the body `{"error": "not found"}`, and the MCP tool error text `not found` — on every route and tool, so a remote caller cannot learn whether an id exists. Every refusal is still audited by core (`refused_<action>`) before the transport flattens it.
- **A principal is exactly one of three things, resolved once per request** (spec Identity and scopes > Principals, D27): a person (an OIDC bearer token verified against the issuer's JWKS, or the signed-in browser session), an agent token bound at issuance to one person, or a scope-bound bot token bound at issuance to a fixed list of team and org scopes with an owner who reads every one of them. A bot never reads a person scope: its `Reader.scopes` are its bound scopes and nothing else, its `kb_add` and `kb_brief` scopes must lie within them, and a bot whose owner can no longer read one bound scope is suspended (HTTP 403 `{"error": "token_suspended"}`, audited `refused_suspended_token`) until an admin names a new owner. Acting for any other person requires that person's own OIDC token in `X-Hivewise-On-Behalf-Of` beside the agent or bot bearer: the request then runs as that person's `Reader`, every audit row carries `on_behalf_of=<that person>` through `store.acting_for`, and a mismatch (an invalid or foreign token, or the header on a human bearer) is rejected (401 `{"error": "on_behalf_of_rejected"}` or 400) and audited `refused_on_behalf_of`. Revoked tokens are refused (401). Agent tokens do not expire; they are revoked.
- **A member push is verified twice and never trusted.** The push endpoint verifies the batch: an enrolled, unrevoked key signed the canonical JSON of the whole body (replays are harmless: ingest is idempotent by id, and a batch older than one hour is refused `stale_push`). It refuses any item whose `author.harvester_id` is the `kb-add` marker (`KB_ADD_HARVESTER_ID`), audited `reject_kb_add_marker`, because a `kb_add` candidate is server-side in team mode and never arrives by push. Ingest step 1 then verifies every item's own signature, key and approver as M3a built it (`server_side=False`). The push queue persists on the member's disk until the server has answered; a resent batch merges once.
- **Sign-in creates, never edits.** A verified OIDC assertion (browser callback or bearer) for a subject with no `Person` creates one with a fresh ULID `person_id`, `identities.oidc_subject = sub`, a display name from the claims (`name`, else `preferred_username`, else `email`, else `sub`, through `one_line_safe` and cut to 80 characters) and `admin = email in [server] admin_emails`; a later sign-in changes nothing except setting `admin` when the email is newly listed, and is audited `sign_in` with `related_id` the person id. Teams, org, display name, other identities and speaker names change only through the admin API (Task 11), audited `update_person`. Speaker names are linked only by an explicit confirmation call from the person or an admin, never by name match.
- **A re-approved held item is server-approved from then on** (the M3a carry-over): it keeps the revoked key's `signature`, `signer_key_id` and original approval, and its `reapprove` audit event is its provenance. No code in this part re-verifies stored rows; any future re-verifier must treat an item with a `reapprove` audit event as a server-side approval and skip its signature. Recorded here so the rule travels with the plan.
- **`rule` under a concurrent server** (the M3a carry-over): the server runs its store calls on one event-loop thread (every handler is `async def` and calls the synchronous store inline, as the M2b MCP tools do), so in-process calls never interleave; two server processes on one Postgres are protected by `close_dispute` refusing a closed dispute inside the ruling's batch, which rolls the second ruling back. No re-read is added; the second ruler sees a `StoreError`.
- **Erasure authority is the spec's list, unchanged** (the M3a carry-over): an author may `kb forget` or `kb retract` their own item in a scope they can no longer read; the audit log shows it. A merged id is erased or retracted by the entry's recorded author, an eligible listed expert for the target's topics, the person in a person scope, or an admin (Task 2).
- **Adapter rules shared, not copied.** `insert_outcome`, `upserted_key`, `upserted_token`, `revoked_key`, `updated_dispute`, `closed_dispute`, `still_superseded` and `superseded_predecessors` in `core/hivewise_core/store.py` are the one implementation of each rule; `PgStore`, `SqliteStore` and `MemoryStore` call them. A Postgres behaviour that differs from SQLite's is a contract failure, fixed in the adapter.
- Defaults, each overridable in `kb.toml`: `[store] adapter = "sqlite"`, `dsn_env = "HIVEWISE_PG_DSN"`; `[team] server_url` unset (solo mode); `[server] host = "127.0.0.1"`, `port = 8787`, `session_secret_env = "HIVEWISE_SESSION_SECRET"`, `session_hours = 12`, `admin_emails = []`; `[oidc] client_secret_env = "HIVEWISE_OIDC_CLIENT_SECRET"`, `scopes = ["openid", "email", "profile"]`, `algorithms = ["RS256", "ES256"]`, `audience` = the client id. `kb server` requires `[server] public_url` and `[oidc] issuer` and `client_id`.
- **Postgres in tests.** Every Postgres test calls `hivewise_postgres.testing.require_dsn()`, which `pytest.skip`s with the reason `HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md` when the variable is unset, and runs in a fresh schema (`fresh_schema`) it drops afterwards. CI starts the `pgvector/pgvector:0.8.7-pg17` service and sets `HIVEWISE_PG_DSN`. Every other test is offline, and OIDC tests use `hivewise_core.testing.oidc.FakeIssuer` with locally generated RSA keys and an `httpx.MockTransport`: never a network call.
- **Every run step uses the M3b venv.** This worktree lives in iCloud-synced `~/Documents`, where an in-tree `.venv` breaks editable installs, so every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv` and runs each tool through `uv run --project .` (`pytest`, `mypy`, `ruff`, `python -m hivewise_evals`); `uv add`, `uv sync` and `uv lock` run under the same export. A step that says only "Run → FAIL" or "→ PASS" means `uv run --project . pytest <the task's Test files> -q` under that export.
- Test module basenames are unique across the workspace (no `tests/__init__.py`, default import mode): the new modules are `test_pg_connection.py`, `test_pg_store.py`, `test_pg_scope_leaks.py`, `test_pg_rls.py`, `test_oidc.py`, `test_identity.py`, `test_server_app.py`, `test_server_tokens.py`, `test_server_serving.py`, `test_server_enrol.py`, `test_server_push.py`, `test_server_persons.py`, `test_server_leaks.py`, `test_e2e_team_server.py`, `test_push_queue.py`, `test_tokens.py`, `test_merged_erasure.py`.
- Commit after every task with a `Co-Authored-By` trailer naming the model that made the commit.

## Review Focus

1. **An unreadable id answered differently from an absent one.** Over HTTP and MCP, a vote, a key revocation, a token revocation, a person lookup or a review accept on an id the caller cannot read must return exactly the response an absent id returns (404 `{"error": "not found"}` / tool error `not found`), with the refusal audited. Pinned in Task 12 (`test_unreadable_and_absent_ids_answer_alike`).
2. **A bot reaching a person scope, or acting outside its binding.** A scope-bound bot's search, answer and brief must never return a person-scope item even when asked for that scope; its `kb_add` outside its bound scopes must be refused; a bot whose owner lost a bound scope must be suspended. Pinned in Task 7 (`test_a_bot_token_reads_only_its_bound_scopes`, `test_a_bot_whose_owner_lost_a_scope_is_suspended`) and Task 12.
3. **A push accepted on the wrong key.** A batch signed by a revoked or unknown key, a batch whose signature does not cover its items, an item carrying the `kb-add` marker, or an item signed by one key inside a batch signed by another must be refused, audited, and leave the store unchanged. Pinned in Task 10 (`test_push_refuses_revoked_unknown_and_mismatched_keys`, `test_push_refuses_the_kb_add_marker`).
4. **Row-level security not actually enforcing.** A raw `SELECT` through the store's connection, as the role the store runs as, with `hivewise.scopes` set to finance's scopes, must return no platform row even though no Python filter ran; with the setting unset it must return nothing; and this must hold on a superuser DSN. Pinned in Task 4 (`test_rls_hides_rows_outside_the_setting_without_the_python_filter`).
5. **A forged or misdirected identity token.** An OIDC token from another issuer, for another audience, expired, with an unknown `kid`, or with `alg` `none`/`HS256` must be refused; an on-behalf-of header on a human bearer, or carrying a token that fails verification, must be refused and audited. Pinned in Task 5 (`test_verify_refuses_foreign_expired_and_unsigned_tokens`) and Task 7 (`test_on_behalf_of_exchange_runs_as_the_person_and_refuses_mismatches`).

---

## File Structure

```
pyproject.toml                                    workspace members + adapters/postgres, server; dev group + hivewise-postgres, hivewise-server; mypy packages, ruff first-party, pytest testpaths
core/hivewise_core/records.py                     + TokenRecord
core/hivewise_core/store.py                       Store: put_token, get_token, list_tokens, revoke_token, acting_for, close, counts_by_status; insert_outcome, upserted_token, revoked_token
core/hivewise_core/memory_store.py                the same, in memory
core/hivewise_core/ingest_context.py              audit(on_behalf_of=...), post_notice
core/hivewise_core/withdrawal.py                  forget_item / retract on a merged id; _hold_writes dismisses wider_conflict notices
core/hivewise_core/review.py                      moved from harvester/hivewise_harvester/review.py (Task 8); accept(sink=...) (Task 10)
core/hivewise_core/tool_args.py                   ScopeArg, ProjectArg, AsOfArg, INSTRUCTIONS (moved from mcp_server.py, Task 8)
core/hivewise_core/config.py                      StoreConfig.adapter/dsn_env; TeamConfig; ServerConfig; OidcConfig; default_config_toml
core/hivewise_core/testing/factories.py           make_token
core/hivewise_core/testing/contract.py            token, acting_for, close and counts_by_status contract tests
core/hivewise_core/testing/scope_leaks.py         seed_team(store, clock) -> Seeded, the fixture's body, reused by the server layer (Task 12)
core/hivewise_core/testing/oidc.py                FakeIssuer (Task 5)
adapters/sqlite/hivewise_sqlite/migrations/0003_tokens.sql
adapters/sqlite/hivewise_sqlite/store.py          tokens, acting_for, insert_outcome
adapters/postgres/pyproject.toml                  hivewise-postgres: hivewise-core, psycopg[binary], pgvector
adapters/postgres/hivewise_postgres/__init__.py
adapters/postgres/hivewise_postgres/connection.py open_connection, apply_migrations, ensure_meta, set_role
adapters/postgres/hivewise_postgres/migrations/0001_init.sql   every table, the hivewise_app role, the policies
adapters/postgres/hivewise_postgres/rows.py       item_to_params, row_to_item (jsonb / timestamptz)
adapters/postgres/hivewise_postgres/store.py      PgStore
adapters/postgres/hivewise_postgres/testing.py    require_dsn, fresh_schema
adapters/postgres/tests/{conftest.py,test_pg_connection.py,test_pg_store.py,test_pg_scope_leaks.py,test_pg_rls.py}
harvester/pyproject.toml                          extras: postgres = ["hivewise-postgres"], server = ["hivewise-server"]
harvester/hivewise_harvester/solo.py              open_solo opens a PgStore for [store] adapter = "postgres"
harvester/hivewise_harvester/review.py            re-export shim over hivewise_core.review (Task 8)
harvester/hivewise_harvester/push.py              PushBatch, enqueue, queued, queue_sink, push_all, PushReport (Task 10)
harvester/hivewise_harvester/harvest.py           HarvestStatus.server_rejections
harvester/hivewise_harvester/cli/__init__.py      kb server, kb push, kb enrol; kb add team path; kb status push queue + server rejections; forget on a merged id
harvester/hivewise_harvester/cli/review_cmd.py    kb review accept team path; write_line prints queued
harvester/hivewise_harvester/cli/team_cmd.py      kb retract on a merged id
harvester/hivewise_harvester/mcp_server.py        imports tool args from hivewise_core.tool_args
server/pyproject.toml                             hivewise-server: hivewise-core, hivewise-sqlite, hivewise-postgres, mcp, starlette, uvicorn, PyJWT[crypto], httpx
server/hivewise_server/__init__.py
server/hivewise_server/oidc.py                    Discovery, OidcClient (discovery, JWKS, verify, authorization_url, exchange_code), Claims
server/hivewise_server/identity.py                person_for_subject, sign_in, display_name_from
server/hivewise_server/session.py                 seal, unseal (HMAC-signed cookie values)
server/hivewise_server/tokens.py                  issue_token, parse_token, authenticate_token, suspended
server/hivewise_server/principals.py              Caller, resolve_caller, Unauthenticated, Forbidden
server/hivewise_server/context.py                 ServerContext (store, config, clock, http, oidc, graph(), owners(), ingest_context())
server/hivewise_server/errors.py                  http_error, tool_error: the one NotFound/NotAuthorised mapping
server/hivewise_server/handlers.py                search, answer, brief, add, feedback, review_list, review_accept, review_reject over a Caller
server/hivewise_server/app.py                     build_app(ctx) -> Starlette, HivewiseTokenVerifier, the MCP tools, every route
server/hivewise_server/routes/{auth,serving,review,tokens,keys,enrol,push,persons}.py
server/hivewise_server/main.py                    run(directory, *, host, port) through uvicorn
server/tests/{conftest.py,test_oidc.py,test_identity.py,test_server_app.py,test_server_tokens.py,test_server_serving.py,test_server_enrol.py,test_server_push.py,test_server_persons.py,test_server_leaks.py,test_e2e_team_server.py}
core/tests/{test_tokens.py,test_merged_erasure.py}; harvester/tests/test_push_queue.py; harvester/tests/test_e2e_team.py (parametrised over adapters)
.github/workflows/ci.yml                          pgvector service, HIVEWISE_PG_DSN
CONTRIBUTING.md, README.md, docs/superpowers/followups/2026-10-26-m3a-deferred.md (mark), docs/superpowers/followups/2026-10-28-m3b-deferred.md (controller writes)
```

---

### Task 1: `TokenRecord`, `acting_for`, and the shared insert rule

The last supporting record the spec lists gets its store operations on both existing adapters, under the contract; every audit row can carry `on_behalf_of`; the insert decision moves into core so the Postgres adapter inherits it rather than copying it; and the protocol gains the two methods the CLI already needs from any store it opens.

**Files:**
- Create: `adapters/sqlite/hivewise_sqlite/migrations/0003_tokens.sql`, `core/tests/test_tokens.py`
- Modify: `core/hivewise_core/records.py`, `core/hivewise_core/store.py`, `core/hivewise_core/memory_store.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `core/hivewise_core/ingest_context.py` (`audit`), `core/hivewise_core/testing/factories.py` (`make_token`), `core/hivewise_core/testing/contract.py`
- Test: `core/tests/test_tokens.py`, `core/tests/test_records.py`, `adapters/sqlite/tests/test_connection.py`, the contract through `core/tests/test_memory_store.py` and `adapters/sqlite/tests/test_sqlite_store.py`

**Interfaces:**
- Consumes: `_Record`, `Person`, `AuditEvent` (records.py); `InsertOutcome`, `Store`, `upserted_key`, `revoked_key` (store.py); `SqliteStore._insert_outcome`, `_plan_insert`, `_audit_event`, `_audit_row` (sqlite store.py); `MemoryStore` (its `_rows`, `batch`).
- Produces, `records.py`: `class TokenRecord(_Record): token_id: str` (26-char ULID)`; secret_hash: str` (64 hex chars, sha256 of the secret part)`; kind: Literal["person", "bot"]; person_id: str | None = None; scopes: list[str] = []; owner: str (min_length=1); label: str (min_length=1); issued_at: AwareDatetime; revoked_at: AwareDatetime | None = None`, with an after-validator: `kind == "person"` requires `person_id` set, `scopes == []` and `owner == person_id`; `kind == "bot"` requires `person_id is None`, at least one scope, and no scope starting with `person:` (spec: a scope-bound bot can never read person scopes; it is enforced at the record, so no issuance path can mint one). The spec's "bound person or scopes, owner, issued_at, revoked_at" plus the three fields a bearer needs: `secret_hash`, `kind`, `label`.
- Produces, `store.py`:
  - `Store.put_token(token: TokenRecord, *, actor: str) -> None` (upsert by `token_id` through `upserted_token`, audit `put_token` with `item_id=None, related_id=token_id`); `get_token(token_id) -> TokenRecord | None`; `list_tokens(person_id) -> list[TokenRecord]` (every token whose `owner` or `person_id` is the person, revoked or not, by `issued_at` then `token_id`); `revoke_token(token_id, *, revoked_at: datetime, actor) -> TokenRecord` (idempotent through `revoked_token`; `NotFound` for an unknown id; audit `revoke_token`, `related_id=token_id`).
  - `upserted_token(stored: TokenRecord | None, incoming: TokenRecord) -> TokenRecord`: a new id stores the incoming record; a stored one keeps its `revoked_at` when set and raises `StoreError` if `kind`, `person_id`, `scopes` or `secret_hash` differ (a token's binding and secret never change; `owner` and `label` may, so an admin names a bot a new owner). `revoked_token(token, *, revoked_at) -> TokenRecord`: the first `revoked_at` stands.
  - `Store.acting_for(self, person_id: str | None) -> AbstractContextManager[None]`: inside the block every audit row the store writes — its own mutators' and `append_audit`'s — carries `on_behalf_of=person_id` unless the event already names one; `None` is a no-op block; nesting raises `StoreError("acting_for does not nest")`. Both adapters keep `self._on_behalf_of: str | None` and apply it in `_audit_event` / `_audit_row` (SQLite) and the memory store's event construction; `append_audit(event)` stores `event.replace(on_behalf_of=self._on_behalf_of)` when the event's is None and the store's is not.
  - `Store.close(self) -> None` (`MemoryStore.close` is a no-op) and `Store.counts_by_status(self) -> dict[str, int]` (the SQLite method, lifted onto the protocol; the memory store counts its rows by `status.value`), so `Solo.store` can be typed `Store` in Task 4.
  - `insert_outcome(stored: Item | None, incoming: Item) -> tuple[InsertOutcome, str | None]`: the rule `SqliteStore._insert_outcome` applies against the stored row — `CREATED` when `stored is None`; `REJECTED, "id_conflict"` when `canonical_signed_json(stored.core) != canonical_signed_json(incoming.core)`; `NOOP` when the stored row is not a candidate; `REJECTED, "unapproved_candidate"` when it is a candidate with `approval is None`; else `PROMOTED`. `SqliteStore._insert_outcome` keeps only its `staged` check and calls `insert_outcome(self._load(row, None) if row else None, item)`; `MemoryStore` likewise.
- Produces, `ingest_context.audit(..., on_behalf_of: str | None = None)` passes it into the `AuditEvent`.
- Produces, `factories.make_token(kind: Literal["person", "bot"] = "person", person_id: str | None = "p1", **overrides) -> TokenRecord` with defaults `token_id=new_item_id()`, `secret_hash="0" * 64`, `scopes=[]` for a person token and `["team:platform"]` for a bot, `owner=person_id or "p1"`, `label="test"`, `issued_at=T0`.
- `0003_tokens.sql`: `tokens(token_id TEXT PRIMARY KEY, person_id TEXT, owner TEXT NOT NULL, revoked_at TEXT, record_json TEXT NOT NULL)` with indexes on `person_id` and `owner`; db_version 3. `apply_migrations` returns 3 on a fresh and on a version-2 store; `test_migrations_create_tables_and_are_idempotent` asserts `== 3` and the table set gains `tokens`; `test_a_version_1_store_upgrades_in_place` asserts `db_version == "3"`.

- [ ] **Step 1: Failing tests**

```python
# core/tests/test_records.py
def test_token_record_binds_a_person_or_team_and_org_scopes_never_both() -> None:
    ...  # make_token() ok; make_token("bot", None) ok; TokenRecord(kind="bot", person_id="p1", ...) raises StoreError via build (or ValidationError directly);
    #    a bot with scopes=["person:p1"] is refused; a person token whose owner != person_id is refused; secret_hash of 63 chars is refused
# core/hivewise_core/testing/contract.py
def test_tokens_round_trip_list_and_revoke_once(self, store, clock) -> None:
    mine = make_token(); bot = make_token("bot", None, owner="p1", scopes=["team:platform"], issued_at=T0 + timedelta(hours=1)); other = make_token(person_id="p2")
    for t in (mine, bot, other): store.put_token(t, actor="t")
    assert [t.token_id for t in store.list_tokens("p1")] == [mine.token_id, bot.token_id]  # by issued_at then token_id; p2's is not listed
    first = store.revoke_token(mine.token_id, revoked_at=clock.now, actor="p1"); clock.tick(hours=1)
    assert store.revoke_token(mine.token_id, revoked_at=clock.now, actor="p1").revoked_at == first.revoked_at
    store.put_token(mine.replace(label="renamed"), actor="t")  # keeps revoked_at, takes the label
    assert store.get_token(mine.token_id) == first.replace(label="renamed")
    with pytest.raises(StoreError): store.put_token(mine.replace(secret_hash="1" * 64), actor="t")
    with pytest.raises(StoreError): store.put_token(bot.replace(scopes=["team:finance"]), actor="t")
    with pytest.raises(NotFound): store.revoke_token("01NOSUCHTOKEN00000000000AA", revoked_at=clock.now, actor="t")
    assert [e.action for e in store.query_audit() if e.related_id == mine.token_id] == ["put_token", "revoke_token", "revoke_token", "put_token"]
def test_acting_for_stamps_every_audit_row_in_the_block(self, store) -> None:
    item = make_item()
    with store.acting_for("p9"):
        store.insert([item], actor="agent:t"); store.append_audit(AuditEvent(time=T0, actor="agent:t", on_behalf_of=None, action="x", item_id=item.core.id))
        store.append_audit(AuditEvent(time=T0, actor="agent:t", on_behalf_of="p8", action="y", item_id=item.core.id))
    assert [(e.action, e.on_behalf_of) for e in store.query_audit(item_id=item.core.id)] == [("insert", "p9"), ("x", "p9"), ("y", "p8")]
    store.link(item.core.id, LinkType.RELATED, make_and_insert_other().core.id, actor="t")  # outside: on_behalf_of None
    with pytest.raises(StoreError), store.acting_for("p9"), store.acting_for("p9"): pass
    with store.acting_for(None): store.append_audit(...)  # stays None
def test_close_and_counts_by_status(self, store) -> None:
    ...  # insert one ACTIVE and put one CANDIDATE: counts_by_status() == {"active": 1, "candidate": 1}; close() returns None (the fixture's store is not reused after)
# core/tests/test_tokens.py (pure helpers)
def test_upserted_token_keeps_revocation_and_refuses_rebinding() -> None: ...
def test_insert_outcome_matches_the_sqlite_rule() -> None:
    ...  # (None, x) -> CREATED; (active x, x) -> NOOP; (active x, x with other topics) -> REJECTED id_conflict; (candidate x unapproved, x) -> REJECTED unapproved_candidate; (candidate x approved, x) -> PROMOTED
```

- [ ] **Step 2:** Run → FAIL. Implement records, the protocol, the helpers, the migration and both adapters (`MemoryStore.batch` snapshots `_tokens` and `_on_behalf_of` with the rest: the Task 3 M3a test over `vars(store)` already covers a new container).
- [ ] **Step 3:** `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . pytest core adapters -q && uv run --project . mypy` → PASS and clean
- [ ] **Step 4: Commit** — `git commit -m "feat(store): token records, acting_for on audit rows, shared insert rule"`

---

### Task 2: `kb forget` and `kb retract` on a merged id; one notice guard

The M3a carry-over (spec Erasure > A merged id): an item merged into another has no row, so `kb forget <id>` and `kb retract <id>` on its id remove its merged entries with `unmerge`, write tombstones from the entry's content hash and recorded author, and recompute the target's trust. Two M3a final-review minors ride along because they touch the same module: one reader guard for every notice (minor 6), and a hold dismissing the held item's `wider_conflict` notices beside its `contested` ones (minor 5).

**Files:**
- Create: `core/tests/test_merged_erasure.py`
- Modify: `core/hivewise_core/ingest_context.py` (`post_notice`), `core/hivewise_core/withdrawal.py` (`forget_item`, `retract`, `_erase_merged`, `_hold_writes`), `core/hivewise_core/ingest.py` (`_notify_wider_conflict` through `post_notice`), `core/hivewise_core/feedback.py` (`set_contested` through `post_notice`), `harvester/hivewise_harvester/cli/__init__.py` (`kb forget` output), `harvester/hivewise_harvester/cli/team_cmd.py` (`kb retract` output)
- Test: `core/tests/test_merged_erasure.py`, `core/tests/test_withdrawal.py`, `core/tests/test_ingest.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `Store.merged_entry(item_id)`, `unmerge`, `put_tombstone`, `has_tombstone`, `get_meta`, `list_votes`; `author_keys`, `keyed_hash`, `TombstoneKind`; `can_erase`, `_refuse`, `_retraction_tombstones`' no-weakening rule, `compute_trust`; `notice_for_item`, `notice_for_source`, `has_open_notice`, `dismiss_item_notices`.
- Produces, `ingest_context.post_notice(store, notice: Notice, *, graph: ScopeGraph, scope: str, actor: str) -> bool`: `put_notice` only when `graph.can_read(notice.recipient, scope)`; the one reader guard (Global Constraints: a notice names only items its recipient can read). `_notify_wider_conflict`, `set_contested`, `_co_contributor_notices` and `_hold_writes` build their notice as today and pass it here instead of checking `can_read` themselves; behaviour is unchanged, pinned by the existing tests.
- Produces, `withdrawal.py`:
  - `_hold_writes` dismisses, in its batch, the held item's undismissed `NoticeKind.WIDER_CONFLICT` notices as it dismisses its `CONTESTED` ones (`dismiss_item_notices(store, item_id, NoticeKind.WIDER_CONFLICT, now=context.now(), actor=actor)`): a held item is not served, so a prompt to share a wider copy of it is stale.
  - `_erase_merged(store, item_id: str, target_id: str, entry: MergedSource, *, person_id: str, everyone: bool, kind: TombstoneKind, context: IngestContext, actor: str) -> ErasureReport` (private; called by `forget_item` and `retract` when `store.get(item_id, INGEST_READER) is None` and `store.merged_entry(item_id)` is not None): authority is `can_erase` over a stand-in `Item` built from the target with `core.author = entry.author` (the entry's recorded author counts as the author; a listed expert must read the target's scope; the target's scope is the entry's scope, since `content_hash` includes it), else `NotAuthorised` audited `refused_forget` / `refused_retract` with `item_id=item_id` outside any batch; then in one `store.batch()`: `unmerge(target_id, [m.entry_id for m in target.merged_sources if m.item_id == item_id], actor=actor)`, plus the `corroborated_by` entry whose `person_id == entry.author.person_id` when no other merged entry of that person remains on the target; one tombstone per key in `author_keys(entry.author)` (plus the author-free key when `everyone`, forget only) at `keyed_hash(secret, entry.content_hash, key)` — a `FORGET` always written, a `RETRACTION` only where no `FORGET` stone stands (a tombstone never weakens) — with `put_tombstone(item_id, ..., kind)`; `update_state(target_id, trust=compute_trust(<target re-read>, store.list_votes(target_id), authority=context.source_authority))`; `audit(action="forget_merged" | "retract_merged", item_id=item_id, related_id=target_id)`. Returns `ErasureReport(item_id=item_id, removed=False, tombstones=<written>, unlinked=0, restored=[], co_contributors=[])`. No withdrawal runs (the entry had no links, no dispute, no answer) and no notice is written (the entry's author is the runner's target, not a co-contributor of a removed row).
  - `forget_item` returns `(report, WithdrawalReport(item_id=item_id, unlinked=0, disputes_left=[], disputes_closed=[], restored=[], rechecked=[], notified=[]))` on the merged path; `retract` returns that `WithdrawalReport`. `everyone=True` with `retract` is impossible by signature. A `retract` on a merged id checks nothing about liveness (the entry's target is live by construction: merge targets are live).
  - `NotFound` when the id has neither a row nor a merged entry (unchanged).
- CLI: `kb forget <merged id>` prints `forgot <id> (merged into <target>): <n> tombstones` and `kb retract <merged id>` prints `retracted <id> (merged into <target>): <n> tombstones`; both exit 0; the usual `not allowed: <reason>` on `NotAuthorised` and `not found: <id>` on `NotFound`.

- [ ] **Step 1: Failing tests**

```python
# core/tests/test_merged_erasure.py (fixtures as core/tests/test_withdrawal.py: clock, store(clock), _context(store, clock, ...))
def test_forget_on_a_merged_id_unmerges_tombstones_the_entry_author_and_recomputes_trust(store, clock) -> None:
    ...  # live by ALICE in org:acme; BOB's same claim merged through ingest (signed, approved by BOB): target has one merged entry and one corroboration;
    #    forget_item(store, <bob's id>, person_id="p2", everyone=False, context=ctx, actor="p2") -> (ErasureReport(removed=False, tombstones=2, ...), WithdrawalReport(...));
    #    target re-read has merged_sources == [] and corroborated_by == []; trust == compute_trust(target, [], authority=DEFAULT_SOURCE_AUTHORITY) (0.5 for a session source);
    #    has_tombstone(keyed_hash(secret, <bob's content_hash>, "person:p2")).kind is FORGET and the name key too; the author-free key is None;
    #    query_audit(item_id=<bob's id>) ends with "forget_merged" whose related_id == target id; a re-ingest of BOB's claim is BLOCKED and ALICE's copy is untouched
def test_retract_on_a_merged_id_writes_retraction_stones_and_never_weakens_a_forget(store, clock) -> None:
    ...  # as above with retract: both keys RETRACTION at clock.now; when a FORGET stone already stands under the person key it stays FORGET
def test_erasing_a_merged_id_needs_authority_and_keeps_the_other_persons_entries(store, clock) -> None:
    ...  # a third person's merged entry on the same target stays; carol (not author, not expert, not admin) -> NotAuthorised audited refused_forget; an admin may; an expert listed for the target's topics who cannot read org:acme may not
def test_forget_everyone_on_a_merged_id_writes_the_author_free_stone(store, clock) -> None: ...
def test_an_id_with_neither_a_row_nor_an_entry_is_not_found(store, clock) -> None: ...
# core/tests/test_withdrawal.py
def test_a_hold_dismisses_the_items_wider_conflict_and_contested_notices(store, clock) -> None: ...
# core/tests/test_ingest.py
def test_post_notice_is_the_one_reader_guard(store, clock, monkeypatch) -> None:
    ...  # monkeypatch ingest_context.post_notice to record; a wider_conflict for a non-reader author calls it once and put_notice is never called
# harvester/tests/test_cli.py
def test_kb_forget_and_retract_on_a_merged_id(tmp_path) -> None:
    ...  # kb init; kb add a claim; through open_solo(tmp_path).store merge a second person's entry (as test_kb_retract_and_forget_print_notices_and_review_list_shows_them does) with item_id M;
    #    kb.toml [solo] person_id = "p2": kb retract M prints "retracted M (merged into <id>): 2 tombstones"; kb forget M afterwards prints "forgot M (merged into <id>): 2 tombstones" (the stones now FORGET)
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3: Commit** — `git commit -m "feat(withdrawal): forget and retract a merged id; one notice reader guard"`

---

### Task 3: The Postgres + pgvector adapter under the store contract

A port of `adapters/sqlite/hivewise_sqlite/store.py` to psycopg 3 and pgvector, method for method, with the row-security substrate built into its schema and connection from the start, passing `StoreContract`; skipped cleanly without `HIVEWISE_PG_DSN`; a pgvector service in CI.

**Files:**
- Create: `adapters/postgres/pyproject.toml`, `adapters/postgres/hivewise_postgres/__init__.py`, `adapters/postgres/hivewise_postgres/connection.py`, `adapters/postgres/hivewise_postgres/migrations/0001_init.sql`, `adapters/postgres/hivewise_postgres/rows.py`, `adapters/postgres/hivewise_postgres/store.py`, `adapters/postgres/hivewise_postgres/testing.py`, `adapters/postgres/tests/conftest.py`, `adapters/postgres/tests/test_pg_connection.py`, `adapters/postgres/tests/test_pg_store.py`
- Modify: `pyproject.toml` (workspace member `adapters/postgres`, source `hivewise-postgres`, dev group, `tool.pytest.ini_options.testpaths` + `adapters/postgres/tests`, mypy `packages` + `hivewise_postgres`, ruff `known-first-party`; `[[tool.mypy.overrides]]` for `pgvector.*` only if it ships no `py.typed`), `uv.lock`, `.github/workflows/ci.yml`, `CONTRIBUTING.md`
- Test: `adapters/postgres/tests/test_pg_connection.py`, `adapters/postgres/tests/test_pg_store.py`

**Interfaces:**
- Consumes: every rule helper in `core/hivewise_core/store.py` (`insert_outcome`, `upserted_key`, `upserted_token`, `revoked_key`, `revoked_token`, `updated_dispute`, `closed_dispute`, `still_superseded`, `superseded_predecessors`, `refuse_managed_collections`), `reciprocal_rank_fusion` and `boost` (ranking.py), `KBMeta`, `EmbedderMismatch`, `SUPERSEDE_CHAIN`, and the SQLite adapter as the behavioural template (`_filtered`, `_rank`, `_hits`, `_plan_insert`, `forget`, `history`, `merge`, `list_disputes`, `flagged_votes`, `notices_for`, every team-record method).
- Produces, `hivewise_postgres.testing`: `require_dsn() -> str` (`os.environ.get("HIVEWISE_PG_DSN")` or `pytest.skip("HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md")`); `fresh_schema(dsn: str) -> Iterator[str]` (a `contextlib.contextmanager`): creates schema `hw_<uuid4().hex>` through a short-lived `psycopg.connect(dsn, autocommit=True)`, yields a DSN that selects it — the given DSN with the query parameter `options=-c search_path=<schema>,public` appended (URL-encoded; `public` second so the `vector` type resolves) — and drops the schema `CASCADE` afterwards. Other packages' conftests import both; the postgres `conftest.py` defines fixtures `pg_dsn` (session-scoped `require_dsn()`) and `pg_schema_dsn` (function-scoped `fresh_schema(pg_dsn)`).
- Produces, `connection.py`: `open_connection(dsn: str) -> psycopg.Connection[dict[str, Any]]` (`psycopg.connect(dsn, autocommit=True, row_factory=dict_row)`, then `CREATE EXTENSION IF NOT EXISTS vector` and `register_vector(conn)`); `apply_migrations(conn) -> int` (as SQLite's: numbered files, each file plus its `db_version` upsert in one `conn.transaction()`, a newer stored version refused with `StoreError`, errors named by type only); `ensure_meta(conn, embedder) -> KBMeta` (as SQLite's, creating `items_vec(id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, embedding vector(<dimension>) NOT NULL)` with the two row-security policies below and `GRANT SELECT, INSERT, UPDATE, DELETE ON items_vec TO hivewise_app` when it creates the table; no ANN index: `_vector_ranking` scores an explicit id list exactly, as SQLite does, so results match across adapters); `set_role(conn) -> None` (`SET ROLE hivewise_app`). `PgStore.__init__` calls them in that order, so from its first query on the store is a non-owner role under the policies.
- Produces, `0001_init.sql` (one file: a fresh adapter has no M2b stores to migrate; it runs in one transaction):
  - The role: `DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hivewise_app') THEN CREATE ROLE hivewise_app NOLOGIN; END IF; END $$;`.
  - Tables, unqualified (they land in the connection's `search_path`), with the SQLite columns typed for Postgres: `TEXT` ids, `JSONB` for every `*_json` column, `BYTEA canonical`, `TIMESTAMPTZ` for every datetime, `DOUBLE PRECISION trust`, `BIGSERIAL seq` on `links`, `merged_sources`, `corroborations` and `audit` (the insertion order SQLite reads from `rowid`); `items` gains `topics_text TEXT NOT NULL` (the topics joined by one space) and `search_tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', coalesce(claim, '') || ' ' || coalesce(topics_text, ''))) STORED` with a GIN index (no FTS table: `search_tsv` replaces `items_fts`); `meta`, `items`, `links`, `merged_sources`, `corroborations`, `audit`, `tombstones`, `cursors`, `persons`, `keys`, `disputes`, `dispute_items`, `votes`, `notices`, `tokens` with the SQLite indexes.
  - Row security on every table: `ALTER TABLE <t> ENABLE ROW LEVEL SECURITY; ALTER TABLE <t> FORCE ROW LEVEL SECURITY;` then two permissive policies. `CREATE POLICY <t>_write ON <t> FOR ALL USING (current_setting('hivewise.scopes', true) = '*') WITH CHECK (current_setting('hivewise.scopes', true) = '*')` on every table; and `CREATE POLICY <t>_read ON <t> FOR SELECT USING (<visible>)` where `<visible>` is, for `items` and `disputes`: `scope = ANY (string_to_array(current_setting('hivewise.scopes', true), chr(31)))`; for `items_vec` (in `ensure_meta`), `votes`: `EXISTS (SELECT 1 FROM items i WHERE i.id = <t>.<id column>)`; for `links`: the same over `links.from_id`; for `merged_sources` and `corroborations`: over `target_id`; for `dispute_items`: `EXISTS (SELECT 1 FROM disputes d WHERE d.id = dispute_items.dispute_id)`; for `audit`: `audit.item_id IS NOT NULL AND EXISTS (SELECT 1 FROM items i WHERE i.id = audit.item_id)`. `meta`, `tombstones`, `cursors`, `persons`, `keys`, `notices` and `tokens` get only the `_write` policy, so a restricted setting reads none of them (no reader-taking call touches them). With the setting unset, `current_setting(..., true)` is NULL, both policies are NULL, and nothing is visible: fail closed. Policies are permissive, so under `*` the `_write` policy also grants every read.
  - Grants, after the tables: `DO $$ BEGIN EXECUTE format('GRANT USAGE ON SCHEMA %I TO hivewise_app', current_schema()); EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO hivewise_app', current_schema()); EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO hivewise_app', current_schema()); EXECUTE format('GRANT hivewise_app TO %I', current_user); END $$;` — the migrating user owns the tables and may set the role; `FORCE` keeps the owner under the policies too.
- Produces, `store.py`: `class PgStore` with `__init__(self, dsn: str, embedder: Embedder, *, clock: Clock | None = None)` and every `Store` method, mirroring `SqliteStore` with these differences:
  - Transactions: `_tx()` is `self._conn.transaction()` (autocommit connection; nested calls become savepoints, so a failure inside a nested `_tx()` propagates and the outer rolls everything back as the contract's batch test demands); `batch()` holds one `_tx()` and sets `_in_batch` exactly as SQLite does (a nested `batch()` raises `StoreError("batches do not nest")`). Every public read also runs inside `_tx()`, because the scope setting is transaction-local.
  - The scope setting: `_scoped(reader: Reader | None) -> Iterator[None]` (a `contextmanager`): reads the current value with `SELECT current_setting('hivewise.scopes', true)`, sets `SELECT set_config('hivewise.scopes', %s, true)` to `'*'` for `None` or an unrestricted reader and to `chr(31).join(sorted(reader.scopes))` otherwise, yields, and restores the previous value (or `'*'` when there was none) in a `finally`. `get`, `search` and `history` wrap their queries in `_scoped(reader)`; every other method (and `neighbours`, `find_by_content_hash`, `_load`'s reads inside a mutator) runs under `_scoped(None)`, which `_tx()` enters first, so a mutator's reads and writes pass the `_write` policies. Identical to SQLite's results by construction; the policies catch a filter the Python forgot.
  - Search: `_filtered` builds the same clauses with `= ANY(%s)` list parameters, `topics_json ?| %s::text[]` for topics, and timestamptz comparisons; `_keyword_ranking(text, allowed)` normalises the text as SQLite does and runs `SELECT id FROM items WHERE id = ANY(%s) AND search_tsv @@ q ORDER BY ts_rank_cd(search_tsv, q) DESC, id` where `q` is `sql.SQL(" || ").join(sql.SQL("plainto_tsquery('simple', {})").format(sql.Literal(token)) for token in tokens)` (the `simple` configuration lowercases and never stems or drops stop words, matching FTS5's `unicode61`); `_vector_ranking(vector, allowed)` runs `SELECT id, embedding <=> %s AS d FROM items_vec WHERE id = ANY(%s) ORDER BY d, id` with `Vector(list(vector))` and keeps rows whose `d` is not NULL, not NaN (`d == d`) and `< 1.0`; `_rank` and `_hits` are the SQLite ones over `dict` rows.
  - Rows: `rows.item_to_params` serialises JSON columns with `json.dumps` / `model_dump_json` (psycopg adapts `str` to `jsonb` through an explicit `::jsonb` cast in the INSERT, or `psycopg.types.json.Jsonb(...)` wrappers — the implementer picks one and uses it everywhere) and adds `topics_text=" ".join(core.topics)`; `row_to_item` reads `jsonb` values psycopg already parsed (`dict`/`list`) and aware datetimes directly.
  - `forget`: the same statements; the item's `items_vec` row goes by the cascade; no `secure_delete` equivalent exists, and the README (Task 13) says a forgotten claim can remain in dead tuples until `VACUUM`.
  - `history`: holders ordered by `links.seq`; `merge` entries and corroborations by their `seq`.
  - Errors: every `psycopg.Error` escaping a statement is re-raised as `StoreError(f"postgres: {type(exc).__name__}")` from a `_tx()` wrapper (the message never carries SQL or values); a lock wait is left to Postgres's own semantics (no busy timeout).
  - `capabilities` is `Capabilities(vector_search=True, row_level_security=True, history_rewrite=False)`; `close()` closes the connection; `counts_by_status()` as SQLite's.
  - Thread use: one connection, one thread at a time; the server (Task 6) calls it from its event-loop thread only.
- `adapters/postgres/tests/test_pg_store.py`: `class TestPgStore(StoreContract)` with `store(self, embedder, clock, pg_schema_dsn)` returning `PgStore(pg_schema_dsn, embedder, clock=clock)` and closing it in teardown (a `yield` fixture); plus `test_reopen_sees_the_same_items(pg_schema_dsn)` as the SQLite module has.
- CI: `ci.yml` gains, on the `test` job, `services: postgres: image: pgvector/pgvector:0.8.7-pg17`, `env: POSTGRES_PASSWORD: postgres`, `options: >- --health-cmd pg_isready --health-interval 10s --health-timeout 5s --health-retries 5`, `ports: - 5432:5432`, and a job-level `env: HIVEWISE_PG_DSN: postgresql://postgres:postgres@localhost:5432/postgres`. CONTRIBUTING gains the one-line local recipe: `docker run --rm -d --name hivewise-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 pgvector/pgvector:0.8.7-pg17` then `export HIVEWISE_PG_DSN=postgresql://postgres:postgres@localhost:5432/postgres`; without the variable every Postgres test skips with that reason; the DSN's user must be allowed to `CREATE EXTENSION vector` once per database (the image's `postgres` user is).

- [ ] **Step 1: Failing tests**

```python
# adapters/postgres/tests/test_pg_connection.py
def test_migrations_create_the_tables_the_role_and_the_policies_and_are_idempotent(pg_schema_dsn) -> None:
    ...  # apply_migrations(conn) == 1 twice; every table above exists in the schema; pg_policies holds items_read and items_write; relrowsecurity and relforcerowsecurity are true for items; db_version == "1"
def test_a_database_newer_than_the_migrations_is_refused(pg_schema_dsn) -> None: ...
def test_ensure_meta_fixes_the_embedding_dimension(pg_schema_dsn) -> None:
    ...  # PgStore(dsn, FakeEmbedder(16)); PgStore(dsn, FakeEmbedder(32)) raises EmbedderMismatch; items_vec's column type is vector(16)
def test_the_store_runs_as_hivewise_app(pg_schema_dsn) -> None:
    ...  # after PgStore(...) opens, SELECT current_user through its connection == "hivewise_app"
# adapters/postgres/tests/test_pg_store.py
class TestPgStore(StoreContract): ...  # the whole contract
def test_reopen_sees_the_same_items(pg_schema_dsn) -> None: ...
def test_every_postgres_test_skips_cleanly_without_a_dsn(monkeypatch) -> None:
    ...  # monkeypatch.delenv("HIVEWISE_PG_DSN", raising=False); with pytest.raises(pytest.skip.Exception): require_dsn()
```

- [ ] **Step 2:** `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv add --package hivewise-postgres "psycopg[binary]>=3.3,<4" "pgvector>=0.5,<0.6"` after creating the package; run → the suite skips without the DSN; with `HIVEWISE_PG_DSN` set to a local container → FAIL; implement; → PASS. `uv lock --check` clean. The implementer runs the Postgres tests against a local container when Docker is available and otherwise relies on CI's run; either way the module skips, never errors, without the variable.
- [ ] **Step 3:** `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . pytest adapters -q && uv run --project . mypy && uv run --project . ruff check .` → PASS and clean
- [ ] **Step 4: Commit** — `git commit -m "feat(postgres): pgvector store adapter with row-level security under the contract; CI service"`

---

### Task 4: Zero scope leaks on Postgres: the leak contract, the RLS pin, and the CLI on the team store

`ScopeLeakContract` runs on Postgres; a test that bypasses the Python filter proves the policies hold on their own; and `open_solo` opens a Postgres store when `kb.toml` says so, so every M3a team command and the end-to-end team test run on the team store.

**Files:**
- Create: `adapters/postgres/tests/test_pg_scope_leaks.py`, `adapters/postgres/tests/test_pg_rls.py`
- Modify: `core/hivewise_core/config.py` (`StoreConfig.adapter: Literal["sqlite", "postgres"] = "sqlite"`, `dsn_env: str = "HIVEWISE_PG_DSN"`), `harvester/pyproject.toml` (`[project.optional-dependencies] postgres = ["hivewise-postgres"]`), `pyproject.toml` (dev group already holds it through Task 3), `harvester/hivewise_harvester/solo.py` (`Solo.store: Store`; `_open_store(config, directory) -> Store`), `harvester/tests/test_e2e_team.py` (parametrised over adapters), `harvester/tests/conftest.py` (`adapter_dir` fixture)
- Test: the two new modules, `harvester/tests/test_e2e_team.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `ScopeLeakContract`, `seed`-shaped fixtures (`FakeClock`, `FakeEmbedder`), `PgStore`, `require_dsn`, `fresh_schema`, `team_graph`, `TEAM_PERSONS`.
- Produces, `test_pg_scope_leaks.py`: `class TestScopeLeaksPostgres(ScopeLeakContract)` with the `store` fixture of Task 3.
- Produces, `test_pg_rls.py`: direct SQL through `store._conn` (a test-only reach into the adapter, documented in the module docstring) after seeding with `seed_team` — until Task 12 lands `seed_team`, this task seeds inline: one ACTIVE item per scope in `person:p1`, `team:platform`, `team:finance`, `org:acme` through `store.insert`.
- Produces, `solo.py`: `_open_store(config: Config, directory: Path) -> Store`: `SqliteStore(directory / config.store.path, embedder)` for `"sqlite"`; for `"postgres"`, `from hivewise_postgres.store import PgStore` inside the branch (an `ImportError` becomes `ConfigError("[store] adapter = \"postgres\" needs the postgres extra: uv pip install 'hivewise-harvester[postgres]'")`), the DSN `os.environ.get(config.store.dsn_env)` (missing → `ConfigError(f"{config.store.dsn_env} is not set")`, naming the variable only), `PgStore(dsn, embedder)`. `open_solo` calls it; `Solo.store` is typed `Store` (Task 1 added `close` and `counts_by_status` to the protocol). `kb status`'s `counts_by_status` call and `_with_solo`'s `close()` need no change.
- `harvester/tests/conftest.py`: fixture `adapter_dir(request, tmp_path) -> Path`, parametrised `["sqlite", "postgres"]` through `pytest.mark.parametrize` on the tests that use it: for `postgres` it calls `require_dsn()` (skip) and enters `fresh_schema` for the test, sets `monkeypatch.setenv("HIVEWISE_PG_DSN", <schema dsn>)`, runs `kb init --dir tmp_path` and rewrites `kb.toml`'s `adapter = "sqlite"` to `adapter = "postgres"`; for `sqlite` it runs `kb init` only. `test_e2e_team.py::test_two_contradicting_claims_are_disputed_ruled_and_the_ruling_is_served` takes `adapter_dir` in place of its own `kb init`, so the M3a exit holds on both stores; its "device.key contents never appear in kb.sqlite bytes" check runs only for `sqlite` (on Postgres it checks the `items`, `keys` and `audit` tables' text columns through a direct query instead).

- [ ] **Step 1: Failing tests**

```python
# adapters/postgres/tests/test_pg_rls.py
def test_rls_hides_rows_outside_the_setting_without_the_python_filter(pg_schema_dsn) -> None:  # Review Focus 4
    store = PgStore(pg_schema_dsn, FakeEmbedder(16))
    ...  # insert the four items; then through store._conn:
    #    with conn.transaction(): set_config('hivewise.scopes', 'team:finance' + chr(31) + 'org:acme', true); SELECT id FROM items ORDER BY id -> exactly the finance and org ids;
    #    SELECT count(*) FROM links / merged_sources / votes -> 0 rows visible for platform ends (seed one link platform->org and one vote on the platform item first; the org->platform direction is stored on the narrower item so never exists);
    #    SELECT count(*) FROM persons -> 0 (restricted settings read no persons);
    #    a new transaction with no set_config: SELECT count(*) FROM items -> 0; with '*': 4
def test_rls_holds_on_a_superuser_dsn(pg_schema_dsn) -> None:
    ...  # SELECT rolsuper FROM pg_roles WHERE rolname = session_user through the store's connection; skip unless true (CI's postgres user is); then the restricted query above still returns only the two ids, because current_user is hivewise_app
def test_a_scoped_read_inside_a_batch_restores_the_star_setting(pg_schema_dsn) -> None:
    ...  # with store.batch(): store.get(platform_id, FINANCE) is None; store.get(platform_id, SOLO) is not None; store.update_state(platform_id, trust=0.7, actor="t") succeeds (the write policy needs '*' again)
# adapters/postgres/tests/test_pg_scope_leaks.py
class TestScopeLeaksPostgres(ScopeLeakContract): ...
# harvester/tests/test_cli.py
def test_a_postgres_kb_toml_opens_the_team_store(tmp_path, monkeypatch) -> None:
    ...  # require_dsn(); fresh_schema; kb init; adapter rewritten to "postgres"; kb add "Deploys are Tuesday."; kb search finds it; no kb.sqlite row holds it (the sqlite file kb init created stays empty: kb search --json over a reopened SqliteStore returns [])
def test_a_postgres_kb_toml_without_the_dsn_names_the_variable_only(tmp_path, monkeypatch) -> None:
    ...  # monkeypatch.delenv("HIVEWISE_PG_DSN", raising=False); kb status exits 1 with stderr "HIVEWISE_PG_DSN is not set" (no skip: this test needs no database)
```

- [ ] **Step 2:** Run → FAIL (or skip without the DSN); implement; → PASS. `uv run --project . pytest adapters harvester -q` green locally (Postgres cases skipped) and the implementer notes that CI runs them.
- [ ] **Step 3: Commit** — `git commit -m "test(postgres): scope-leak contract and RLS pin; kb opens the team store"`

---

### Task 5: Server configuration, the fake issuer, OIDC verification and sign-in

The `hivewise-server` package is born with the two things everything else authenticates against: an OIDC client that verifies tokens against the issuer's JWKS and runs the authorization-code flow, and `sign_in`, which turns a verified assertion into the person's `Person` record. Tests use a fake issuer with local RSA keys and an `httpx.MockTransport`; nothing touches the network.

**Files:**
- Create: `server/pyproject.toml`, `server/hivewise_server/__init__.py`, `server/hivewise_server/oidc.py`, `server/hivewise_server/identity.py`, `core/hivewise_core/testing/oidc.py`, `server/tests/conftest.py`, `server/tests/test_oidc.py`, `server/tests/test_identity.py`
- Modify: `core/hivewise_core/config.py` (`TeamConfig`, `ServerConfig`, `OidcConfig`, `Config.team/server/oidc`, `default_config_toml`), `pyproject.toml` (member `server`, source, dev group, testpaths `server/tests`, mypy package `hivewise_server`, ruff first-party), `uv.lock`, `core/tests/test_config.py`
- Test: `server/tests/test_oidc.py`, `server/tests/test_identity.py`, `core/tests/test_config.py`

**Interfaces:**
- Consumes: `Person`, `Identities`, `Store.put_person/list_persons`, `audit`, `one_line_safe`, `new_item_id`, `ConfigError`; PyJWT and `cryptography` RSA (`rsa.generate_private_key(public_exponent=65537, key_size=2048)`).
- Produces, `config.py`: `class TeamConfig(_Section): server_url: str | None = None`; `class OidcConfig(_Section): issuer: str; client_id: str; client_secret_env: str = "HIVEWISE_OIDC_CLIENT_SECRET"; scopes: list[str] = ["openid", "email", "profile"]; audience: str | None = None; algorithms: list[str] = ["RS256", "ES256"]`; `class ServerConfig(_Section): public_url: str; host: str = "127.0.0.1"; port: int = Field(default=8787, ge=1, le=65535); session_secret_env: str = "HIVEWISE_SESSION_SECRET"; session_hours: int = Field(default=12, ge=1); admin_emails: list[str] = []`; `Config.team: TeamConfig = TeamConfig()`, `Config.server: ServerConfig | None = None`, `Config.oidc: OidcConfig | None = None`. `default_config_toml` appends `[team]` with the commented line `# server_url = "https://kb.example.com"  # set to push to a team server` after `[privacy]`, and nothing for `[server]`/`[oidc]` (a server's `kb.toml` is written by hand; the README documents it). `test_default_config_toml_parses_to_defaults` stays green; `test_default_config_has_every_role_and_harvest_section` gains `cfg.team.server_url is None and cfg.server is None and cfg.oidc is None`.
- Produces, `core/hivewise_core/testing/oidc.py` (core so every package's tests can use it; it imports PyJWT lazily inside the class, since `hivewise-core` does not depend on it — the dev group installs it): `class FakeIssuer`: `__init__(self, issuer: str = "https://issuer.test", *, client_id: str = "hivewise-test", kid: str = "k1")` generates an RSA key; `jwks() -> dict` (`{"keys": [RSAAlgorithm.to_jwk(public_key, as_dict=True) | {"kid": kid, "alg": "RS256", "use": "sig"}]}`); `discovery() -> dict` (`issuer`, `authorization_endpoint=f"{issuer}/authorize"`, `token_endpoint=f"{issuer}/token"`, `jwks_uri=f"{issuer}/jwks"`, `response_types_supported=["code"]`, `id_token_signing_alg_values_supported=["RS256"]`); `token(sub: str, *, email: str | None = None, name: str | None = None, nonce: str | None = None, audience: str | None = None, issuer: str | None = None, expires_in: int = 3600, now: datetime | None = None, kid: str | None = None, algorithm: str = "RS256", extra: dict | None = None) -> str` (claims `iss`, `sub`, `aud` (the client id by default), `iat`, `exp`, plus `email`, `name`, `nonce` when given; `kid`/`algorithm`/`issuer`/`audience` overrides exist so tests can forge wrong ones; `algorithm="none"` produces an unsigned token with `jwt.encode(..., key=None, algorithm="none")`); `grant(sub: str, **token_kwargs) -> str` (mints an authorization code the token endpoint will exchange once for an id_token with those claims); `transport() -> httpx.MockTransport` serving `GET {issuer}/.well-known/openid-configuration`, `GET {issuer}/jwks`, `POST {issuer}/token` (form fields `grant_type=authorization_code`, `code`, `redirect_uri`, `client_id`, `code_verifier`; answers `{"id_token": ..., "access_token": "fake", "token_type": "Bearer"}` for a known code, else 400 `{"error": "invalid_grant"}`; records every request in `self.requests`); `rotate(kid: str) -> None` (a new key under a new kid, the old one dropped from `jwks()`).
- Produces, `server/hivewise_server/oidc.py`: `class Claims(BaseModel): sub: str; email: str | None; name: str | None; preferred_username: str | None; nonce: str | None` (extra ignored); `class OidcError(HivewiseError)` with a fixed `reason` in `{"discovery", "jwks", "token", "nonce", "token_endpoint"}` (the message is `f"oidc: {reason}"`, never claim or token text); `class OidcClient`: `__init__(self, config: OidcConfig, *, http: httpx.Client, client_secret: str | None, now: Callable[[], datetime])`; `discovery() -> Discovery` (fetched once from `{issuer}/.well-known/openid-configuration` and cached; `issuer` in the document must equal `config.issuer`, else `OidcError("discovery")`); `jwks() -> jwt.PyJWKSet` (cached; refetched at most once per 60 seconds when a `kid` is unknown); `verify(token: str) -> Claims`: header through `jwt.get_unverified_header` (`alg` must be in `config.algorithms` — so `none` and `HS256` are refused before any key is looked up — and `kid` present and found), then `jwt.decode(token, key.key, algorithms=config.algorithms, audience=config.audience or config.client_id, issuer=config.issuer, options={"require": ["exp", "iat", "sub", "aud", "iss"]}, leeway=30)`; any `jwt.exceptions.InvalidTokenError`, `PyJWKError`, `PyJWKSetError` or `KeyError` → `OidcError("token")`; `authorization_url(*, redirect_uri: str, state: str, nonce: str, code_challenge: str) -> str` (`response_type=code`, `client_id`, `redirect_uri`, `scope=" ".join(config.scopes)`, `state`, `nonce`, `code_challenge`, `code_challenge_method=S256`); `exchange_code(code: str, *, redirect_uri: str, code_verifier: str, nonce: str) -> Claims` (POSTs the token endpoint as a form with `client_secret` when one is configured; a non-200 or a body without `id_token` → `OidcError("token_endpoint")`; the id_token goes through `verify`; a `nonce` claim different from the expected one → `OidcError("nonce")`). `pkce_pair() -> tuple[str, str]` (verifier, S256 challenge) module function.
- Produces, `server/hivewise_server/identity.py`: `person_for_subject(store: Store, sub: str) -> Person | None` (the first of `list_persons()` whose `identities.oidc_subject == sub`); `display_name_from(claims: Claims) -> str` (the Global Constraints rule); `sign_in(store: Store, claims: Claims, *, admin_emails: Sequence[str], now: datetime) -> Person`: creates the person as the Global Constraints say (`actor=<the new person id>` on its `put_person`), or, for a known subject, sets `admin=True` when `claims.email in admin_emails` and the record is not yet admin (one `put_person`), and in both cases `audit(store, action="sign_in", item_id=None, related_id=person.person_id, actor=person.person_id, now=now)`; returns the stored record.
- `server/pyproject.toml`: `hivewise-server` depending on `hivewise-core`, `hivewise-sqlite`, `hivewise-postgres`, `mcp>=2.3,<3`, `starlette>=1.10,<2`, `uvicorn>=0.54,<1`, `PyJWT[crypto]>=2.15,<3`, `httpx>=0.27,<1`; `[tool.hatch.build.targets.wheel] packages = ["hivewise_server"]`.
- `server/tests/conftest.py`: fixtures `issuer() -> FakeIssuer`, `clock() -> FakeClock`, `oidc_config(issuer) -> OidcConfig` (`issuer=issuer.issuer, client_id=issuer.client_id`), `oidc(issuer, oidc_config, clock) -> OidcClient` over `httpx.Client(transport=issuer.transport())`, `store() -> MemoryStore(FakeEmbedder(16), clock=clock)`.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_oidc.py
def test_verify_accepts_the_issuers_token_and_reads_its_claims(oidc, issuer) -> None:
    claims = oidc.verify(issuer.token("sub-1", email="a@example.test", name="Alice"))
    assert (claims.sub, claims.email, claims.name) == ("sub-1", "a@example.test", "Alice")
@pytest.mark.parametrize("bad", ["issuer", "audience", "expired", "kid", "none", "hs256", "garbage"])
def test_verify_refuses_foreign_expired_and_unsigned_tokens(oidc, issuer, bad) -> None:  # Review Focus 5
    ...  # issuer.token(..., issuer="https://other.test") / audience="other" / expires_in=-120 / kid="k9" / algorithm="none" / algorithm="HS256" with key "secret" (built in the test) / "not.a.jwt":
    #    with pytest.raises(OidcError) as e: oidc.verify(token); e.value.reason == "token"; and str(e.value) holds no part of the token
def test_jwks_rotation_is_picked_up_once_per_minute(oidc, issuer, clock) -> None:
    ...  # verify ok; issuer.rotate("k2"); a k2 token verifies (one refetch); a k3 token within 60 s fails without a refetch (issuer.requests count unchanged); clock.tick(seconds=61); k3 fails with one more fetch
def test_discovery_must_name_the_configured_issuer(issuer, oidc_config, clock) -> None: ...
def test_exchange_code_posts_pkce_and_checks_the_nonce(oidc, issuer) -> None:
    ...  # code = issuer.grant("sub-1", nonce="n1"); oidc.exchange_code(code, redirect_uri="https://kb.test/auth/callback", code_verifier=v, nonce="n1").sub == "sub-1";
    #    the recorded token request is a form with grant_type, code, redirect_uri, client_id, code_verifier (no client_secret when none configured; present when one is);
    #    a code granted with nonce="n2" exchanged with nonce="n1" raises OidcError("nonce"); an unknown code raises OidcError("token_endpoint")
def test_authorization_url_carries_pkce_state_and_nonce(oidc) -> None: ...
# server/tests/test_identity.py
def test_sign_in_creates_a_person_once_and_names_admins_from_config(store, clock) -> None:
    ...  # claims sub "s1", email "root@example.test", name "Root": first sign_in creates Person(display_name="Root", identities.oidc_subject="s1", admin=True) with admin_emails=["root@example.test"]; a second sign_in with name "Changed" returns the same record (display name unchanged) and adds one more "sign_in" audit event and no put_person event; a non-listed email is not admin; later listing the email makes it admin
def test_display_name_falls_back_in_order_and_is_one_safe_line(store) -> None:
    ...  # name -> preferred_username -> email -> sub; "A\nB" * 60 becomes one line of at most 80 characters
```

- [ ] **Step 2:** Create the package, `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv add --package hivewise-server "mcp>=2.3,<3" "starlette>=1.10,<2" "uvicorn>=0.54,<1" "PyJWT[crypto]>=2.15,<3" "httpx>=0.27,<1" hivewise-core hivewise-sqlite hivewise-postgres`; run → FAIL; implement; → PASS. `uv lock --check` clean.
- [ ] **Step 3: Commit** — `git commit -m "feat(server): OIDC client with offline fake issuer; sign-in creates the person"`

---

### Task 6: The server application: sessions, sign-in routes, `kb server`

One Starlette app, built from the MCP SDK's `MCPServer` so the streamable HTTP transport and our routes share one process, one lifespan and one authentication middleware. This task lands the app with the browser sign-in flow, the signed session cookie, `/healthz`, `/me`, the error mapping, and the `kb server` command; the bearer verifier arrives in Task 7 and the tools in Task 8.

**Files:**
- Create: `server/hivewise_server/session.py`, `server/hivewise_server/context.py`, `server/hivewise_server/errors.py`, `server/hivewise_server/app.py`, `server/hivewise_server/routes/__init__.py`, `server/hivewise_server/routes/auth.py`, `server/hivewise_server/main.py`, `server/tests/test_server_app.py`
- Modify: `harvester/pyproject.toml` (`server = ["hivewise-server"]` extra), `harvester/hivewise_harvester/cli/__init__.py` (`kb server`), `server/tests/conftest.py` (`app`, `client` fixtures)
- Test: `server/tests/test_server_app.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `OidcClient`, `pkce_pair`, `sign_in`, `person_for_subject` (Task 5); `ScopeGraph.from_persons`, `OwnersFile.load`, `IngestContext`, `build_classifier`, `build_completer`, `build_answerer`, `TokenBudget`; `MCPServer`, `AuthSettings`, `TransportSecuritySettings`, `custom_route`, `streamable_http_app`; `starlette.testclient.TestClient`.
- Produces, `session.py`: `seal(payload: Mapping[str, Any], *, secret: bytes, now: datetime, ttl: timedelta) -> str` (`base64url(json({**payload, "exp": <epoch int>}))` + `"."` + `hmac.new(secret, that, sha256).hexdigest()`); `unseal(text: str, *, secret: bytes, now: datetime) -> dict[str, Any] | None` (`None` for a bad shape, a wrong mac — compared with `hmac.compare_digest` — or an expired `exp`). Pure.
- Produces, `context.py`: `@dataclass class ServerContext: directory: Path; config: Config; store: Store; clock: Callable[[], datetime]; http: httpx.Client; oidc: OidcClient; session_secret: bytes; answerer: Completer; screener: Completer; screen_budget: TokenBudget` with `graph() -> ScopeGraph` (`ScopeGraph.from_persons(store.list_persons())`, fresh per call), `owners() -> OwnersFile` (`OwnersFile.load(directory / "owners.toml")`, re-read when the file's mtime, or its absence, changed since the last read: spec Topic owners, the server reloads it on change), `ingest_context(*, server_side: bool = False) -> IngestContext` (`classifier=build_classifier(config)` — a fresh budget per context, as the CLI builds per command — `shortlist_k`, `graph()`, `owners()`, `contested_threshold`, `source_authority`, `now=clock`), `person(person_id) -> Person` (`NotFound` when absent), `public_url` property (`config.server.public_url.rstrip("/")`); `ServerContext.open(directory: Path, *, http: httpx.Client | None = None, clock: Callable[[], datetime] | None = None, store: Store | None = None) -> ServerContext`: `load_config`, requires `config.server` and `config.oidc` (`ConfigError(f"{path}: [server] and [oidc] are required by kb server")`), the session secret from `os.environ[config.server.session_secret_env]` (missing → `ConfigError(f"{name} is not set")`), the OIDC client secret from its env var (`None` when unset), the store through the same `_open_store` rule as `open_solo` (copied here as `open_store(config, directory)`; `hivewise_server` may import `hivewise_sqlite` and `hivewise_postgres` directly), the answer and screen completers and one screen budget by the `build_server` rule (unlimited when `fake`).
- Produces, `errors.py`: `http_error(exc: Exception) -> tuple[int, dict[str, str]]` — `NotFound | NotAuthorised → (404, {"error": "not found"})`; `Unauthenticated → (401, {"error": "unauthenticated"})`; `Forbidden(reason) → (403, {"error": reason})` (Task 7 defines both); `ValueError | RedactionError | CandidateError | RulingBlocked | OidcError → (400, {"error": type(exc).__name__, "detail": str(exc)})`; `BudgetExhausted → (503, {"error": "BudgetExhausted"})`; `StoreError → (409, {"error": "StoreError"})`; `ConfigError → (500, {"error": "ConfigError"})`; anything else `(500, {"error": "InternalError"})` with the type logged through `logging.getLogger("hivewise_server")` and never the message. `tool_error(exc) -> str`: `"not found"` for `NotFound | NotAuthorised`, else `str(exc)` for the 400 class and the type name otherwise. `json_error(exc) -> JSONResponse`.
- Produces, `app.py`: `build_app(ctx: ServerContext) -> Starlette`: builds `mcp = MCPServer("hivewise", instructions=INSTRUCTIONS, token_verifier=HivewiseTokenVerifier(ctx) (Task 7; this task passes a verifier that returns None for every token), auth=AuthSettings(issuer_url=ctx.config.oidc.issuer, resource_server_url=f"{ctx.public_url}/mcp", validate_token_resource=False))`, registers every route module's routes through `mcp.custom_route(path, methods=[...])`, and returns `mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=[<host[:port] of public_url>, f"{config.server.host}:{config.server.port}", "testserver"], allowed_origins=[ctx.public_url]))` (stateless and JSON so every request stands alone and the in-process test transport needs no event stream; `testserver` is Starlette's TestClient host). `app.state.ctx = ctx`. Every route handler is `async def` and calls the store inline (never `await`s between store calls, never runs in a threadpool), so the store sees one thread.
- Produces, `routes/auth.py` (each handler through `json_error` on any exception the mapping names): `GET /healthz` → `{"ok": true}` (no auth, no store call); `GET /auth/login?next=/path` → 302 to `ctx.oidc.authorization_url(redirect_uri=f"{public_url}/auth/callback", state, nonce, code_challenge)` with a `hw_oidc` cookie `seal({"state", "nonce", "verifier", "next"}, ttl=10 min)` (`HttpOnly`, `SameSite=Lax`, `Secure` when `public_url` starts with `https://`, `Path=/`); `next` is kept only when it starts with `/` and not `//` (else `/me`); `GET /auth/callback?code&state` → unseals `hw_oidc` (missing or stale → 400 `{"error": "oidc_state"}`), checks `state`, `ctx.oidc.exchange_code(code, redirect_uri=..., code_verifier=verifier, nonce=nonce)` (an `OidcError` → 400 with its reason as `oidc_<reason>`, audited `refused_sign_in` with `actor="anonymous"`, `item_id=None`), `sign_in(...)`, then 303 to `next` with `hw_session = seal({"person_id": ...}, ttl=session_hours)` set and `hw_oidc` cleared; `POST /auth/logout` → clears `hw_session`, 204; `GET /me` → requires a caller (Task 7's `resolve_caller`; this task accepts the session cookie only, through a `session_person(request, ctx) -> Person | None` helper that Task 7 folds into `resolve_caller`) → `{"person": <Person dump>, "scopes": sorted(reader.scopes)}` (an agent sees the person it acts for; a bot sees `{"person": null, "bot": {...record without secret_hash}, "scopes": [...]}` from Task 7 on); 401 without one.
- Produces, `main.py`: `run(directory: Path, *, host: str | None = None, port: int | None = None) -> None`: `ctx = ServerContext.open(directory)`, `uvicorn.run(build_app(ctx), host=host or config.server.host, port=port or config.server.port, log_level="info", access_log=False)` (access logs would print paths with query strings; the audit log is the record), closing the store afterwards.
- CLI: `kb server [--dir DIR] [--host HOST] [--port PORT]` in `cli/__init__.py`: `importlib.util.find_spec("hivewise_server") is None` → one stderr line `kb server needs the server extra: uv pip install 'hivewise-harvester[server]'`, exit 1; else `from hivewise_server.main import run` and `run(directory, host=host, port=port)`; a `ConfigError` prints its message and exits 1 (it names sections and variable names only).
- `server/tests/conftest.py` gains `server_config() -> ServerConfig(public_url="http://testserver", admin_emails=["root@example.test"])`, `kb_dir(tmp_path, issuer, server_config) -> Path` (writes a `kb.toml` from `default_config_toml()` plus `[server]` and `[oidc]` tables for the fake issuer), `ctx(kb_dir, issuer, clock, store, monkeypatch) -> ServerContext` (`monkeypatch.setenv("HIVEWISE_SESSION_SECRET", "test-secret")`; `ServerContext.open(kb_dir, http=httpx.Client(transport=issuer.transport()), clock=clock, store=store)`), `app(ctx)`, `client(app) -> TestClient` (`with TestClient(app) as client: yield client`, so the lifespan runs), and `signed_in(client, issuer) -> Callable[[str, ...], Person]`: a helper that runs the whole browser flow for a subject — `GET /auth/login` (no redirects followed), parses `state` and `code_challenge` from the `Location`, calls `issuer.grant(sub, nonce=<nonce from Location>, email=..., name=...)`, `GET /auth/callback?code=...&state=...`, asserts 303 and that `hw_session` is set — and returns the person `GET /me` reports.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_app.py
def test_seal_and_unseal_round_trip_expire_and_reject_tampering(clock) -> None: ...
def test_healthz_needs_no_auth_and_me_needs_a_session(client) -> None:
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/me").status_code == 401 and client.get("/me").json() == {"error": "unauthenticated"}
def test_login_redirects_to_the_issuer_with_pkce_and_callback_signs_in(client, issuer, store, signed_in) -> None:
    person = signed_in("sub-1", email="root@example.test", name="Root")
    assert person.admin is True and person.identities.oidc_subject == "sub-1" and store.get_person(person.person_id) == person
    me = client.get("/me").json(); assert me["person"]["person_id"] == person.person_id and me["scopes"] == [f"person:{person.person_id}"]
    assert "Set-Cookie" not in client.get("/me").headers  # the session is not re-issued per request
def test_callback_refuses_a_wrong_state_a_bad_code_and_a_wrong_nonce(client, issuer, store) -> None:
    ...  # each -> 400 with {"error": "oidc_state" | "oidc_token_endpoint" | "oidc_nonce"}; no Person created; query_audit() holds one refused_sign_in per attempt with actor "anonymous"; the response body never holds the code or the token
def test_next_must_be_a_local_path(client, issuer, signed_in) -> None:
    ...  # /auth/login?next=https://evil.test and ?next=//evil.test land on /me after the callback; ?next=/enrol%3Fkey%3Dx lands on /enrol?key=x
def test_logout_clears_the_session(client, signed_in) -> None: ...
def test_errors_map_to_status_codes_and_never_echo_values(ctx) -> None:
    assert http_error(NotFound("x")) == http_error(NotAuthorised("y")) == (404, {"error": "not found"})
    assert http_error(BudgetExhausted("screen"))[0] == 503 and http_error(RuntimeError("sk-ant-api03-FAKE")) == (500, {"error": "InternalError"})
def test_open_requires_server_and_oidc_sections_and_the_session_secret(tmp_path, monkeypatch) -> None:
    ...  # a default kb.toml -> ConfigError naming "[server] and [oidc]"; with them but HIVEWISE_SESSION_SECRET unset -> ConfigError "HIVEWISE_SESSION_SECRET is not set"; the messages hold no secret
def test_owners_file_is_reloaded_when_it_changes(ctx, kb_dir) -> None:
    ...  # ctx.owners().entries == []; write owners.toml; ctx.owners().experts_for(["deploy"]) == ["p1"]; rewrite with a later mtime (os.utime) -> reloaded; delete -> empty again
# harvester/tests/test_cli.py
def test_kb_server_without_the_extra_names_it(tmp_path, monkeypatch) -> None:
    ...  # monkeypatch importlib.util.find_spec to return None for "hivewise_server": kb server exits 1 with the one-line message
def test_kb_server_runs_the_server_entry_point(tmp_path, monkeypatch) -> None:
    ...  # monkeypatch hivewise_server.main.run to record its arguments; kb server --dir tmp_path --port 9 calls run(tmp_path, host=None, port=9)
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3:** `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . pytest server harvester/tests/test_cli.py -q && uv run --project . mypy` → PASS and clean
- [ ] **Step 4: Commit** — `git commit -m "feat(server): the app, signed sessions, OIDC sign-in routes and kb server"`

---

### Task 7: Bearer principals: agent tokens, scope-bound bots, on-behalf-of exchange, `Caller`

Every request becomes one `Caller` (spec Identity and scopes > Principals, D27): a person from an OIDC bearer or the session, an agent token bound to a person, or a scope-bound bot with an owner, optionally acting for a person whose own OIDC token it presents. Tokens are issued, listed and revoked over HTTP; the SDK's bearer middleware verifies them for `/mcp` too.

**Files:**
- Create: `server/hivewise_server/tokens.py`, `server/hivewise_server/principals.py`, `server/hivewise_server/routes/tokens.py`, `server/tests/test_server_tokens.py`
- Modify: `server/hivewise_server/app.py` (`HivewiseTokenVerifier`, tokens routes), `server/hivewise_server/errors.py` (`Unauthenticated`, `OnBehalfOfRejected` and `Forbidden` mappings), `server/hivewise_server/routes/auth.py` (`/me` through `resolve_caller`), `server/tests/conftest.py` (`bearer`, `agent_token`, `bot_token` helpers)
- Test: `server/tests/test_server_tokens.py`, `server/tests/test_server_app.py`

**Interfaces:**
- Consumes: `TokenRecord`, `Store.put_token/get_token/list_tokens/revoke_token`, `acting_for` (Task 1); `OidcClient.verify`, `sign_in`, `person_for_subject` (Task 5); `ServerContext`, `http_error`, `session.unseal` (Task 6); `Principal`, `Reader`, `ScopeGraph`; `TokenVerifier`, `AccessToken`, `AuthenticatedUser`.
- Produces, `tokens.py`: `TOKEN_PREFIX = "hwt_"`; `issue_token(store, *, kind: Literal["person", "bot"], label: str, person_id: str | None, scopes: Sequence[str], owner: str, now: datetime, actor: str) -> tuple[str, TokenRecord]`: a 32-byte `secrets.token_urlsafe` secret, `token_id=new_item_id()`, the text `f"hwt_{token_id}_{secret}"`, the record with `secret_hash=sha256(secret).hexdigest()` (the `TokenRecord` validator enforces the binding rules), `put_token`, audit `issue_token` (`item_id=None, related_id=token_id`); returns the text once. `parse_token(text) -> tuple[str, str] | None` (`(token_id, secret)` or `None` for any other shape). `authenticate_token(store, text: str, *, now: datetime) -> TokenRecord | None`: `None` when `parse_token` fails, the id is unknown, the record is revoked, or `hmac.compare_digest(sha256(secret).hexdigest(), record.secret_hash)` fails; `suspended(record: TokenRecord, graph: ScopeGraph) -> bool` (`kind == "bot"` and some bound scope is not readable by `record.owner`).
- Produces, `principals.py`: `class Unauthenticated(HivewiseError)`; `class Forbidden(HivewiseError)` with `.reason` in `{"token_suspended", "forbidden_scope", "humans_only", "admins_only"}` (its message is the reason); `OBO_HEADER = "X-Hivewise-On-Behalf-Of"`; `@dataclass(frozen=True) class Caller: principal: Principal; person_id: str | None; reader: Reader; actor: str; on_behalf_of: str | None; token: TokenRecord | None; admin: bool` with `acting(store) -> AbstractContextManager[None]` (`store.acting_for(self.on_behalf_of)`), `is_human` (`token is None and on_behalf_of is None`) and `is_bot` (`token is not None and token.kind == "bot" and on_behalf_of is None`); `resolve_caller(request: Request, *, ctx: ServerContext) -> Caller`, the one resolution, in this order: (1) `request.scope.get("user")` is an `AuthenticatedUser` → its `access_token.claims` (set by the verifier below) name the kind; else a valid `hw_session` cookie names a person; else raise `Unauthenticated`. (2) kind `person` with `person_id` P: `Caller(Principal(id=P, person_id=P, kind="human"), P, graph.reader(P), actor=P, on_behalf_of=None, token=None, admin=graph.is_admin(P))`; an `OBO_HEADER` on a human bearer → audit `refused_on_behalf_of` (`actor=P`) and raise `Forbidden("humans_only")`-shaped 400: use `ValueError("on-behalf-of needs an agent or bot bearer")` so it maps to 400. (3) kind `agent` (token T bound to P): without the header, `Caller(Principal(id=f"agent:{T}", person_id=P, kind="agent"), P, graph.reader(P), actor=f"token:{T}", None, record, admin=False)` — an agent never carries admin rights. (4) kind `bot` (token T, scopes S, owner O): `suspended(record, graph)` → audit `refused_suspended_token` (`actor=f"token:{T}"`, `related_id=T`) and raise `Forbidden("token_suspended")`; else `Caller(Principal(id=f"bot:{T}", person_id=None, kind="agent"), None, Reader(person_id=f"bot:{T}", scopes=frozenset(S)), actor=f"token:{T}", None, record, admin=False)`. (5) The header on an agent or bot: `ctx.oidc.verify(header value)` → `sign_in(...)` → person B; the caller becomes `Caller(Principal(id=<as in 3 or 4>, person_id=B, kind="agent"), B, graph.reader(B), actor=f"token:{T}", on_behalf_of=B, token=record, admin=False)`; an `OidcError` → audit `refused_on_behalf_of` (`actor=f"token:{T}"`) and raise `Unauthenticated`-shaped 401 with body `{"error": "on_behalf_of_rejected"}` (`class OnBehalfOfRejected(Unauthenticated)`, mapped by `http_error` to `(401, {"error": "on_behalf_of_rejected"})`). The graph is `ctx.graph()` built once per resolution. Every handler from Task 8 on runs its store work inside `with caller.acting(ctx.store):`.
- Produces, `app.py`: `class HivewiseTokenVerifier` (`__init__(self, ctx)`): `async def verify_token(self, token: str) -> AccessToken | None`: a `hwt_` token → `authenticate_token` → `AccessToken(token=token, client_id=f"token:{record.token_id}", scopes=[], subject=record.person_id, claims={"kind": "agent" if record.kind == "person" else "bot", "token_id": record.token_id})`; anything else → `ctx.oidc.verify(token)` → `sign_in(...)` → `AccessToken(token=token, client_id=ctx.config.oidc.client_id, scopes=[], subject=person.person_id, claims={"kind": "person", "person_id": person.person_id})`; any failure → `None` (the SDK answers 401 on `/mcp`; our routes raise `Unauthenticated`). It never raises and never logs the token. `resolve_caller` re-reads the token record by `claims["token_id"]` (so a revocation between the verifier and the handler is seen) and the person by `claims["person_id"]`.
- Produces, `routes/tokens.py` (bodies are pydantic models; every handler resolves the caller first, then `with caller.acting(store)`): `POST /v1/tokens` `{"label": str, "kind": "person" | "bot", "scopes": list[str] = [], "owner": str | None = None}` — `kind == "person"`: the caller must be human (an agent or bot, or an on-behalf-of caller → `Forbidden("humans_only")`), bound to `caller.person_id` with `owner=caller.person_id`; `kind == "bot"`: `caller.admin` required (`Forbidden("admins_only")`), `owner` required and must read every scope (`ValueError("owner cannot read every bound scope")` → 400), scopes validated by the record (a `person:` scope → `StoreError` from `build` → make it a `ValueError` before building); response 201 `{"token": "<text>", "record": <dump without secret_hash>}`. `GET /v1/tokens` → the caller's `list_tokens(caller.person_id)` without hashes (`?person_id=X` by an admin lists X's); a bot → `[]`. `POST /v1/tokens/{token_id}/revoke` → allowed for the token's owner, its bound person, or an admin; anyone else, and an unknown id, → 404 `not found` (audit `refused_revoke_token`, `related_id=token_id`, before the raise); response the record. `PATCH /v1/tokens/{token_id}` `{"owner": str}` → admin only, bot tokens only (`ValueError` otherwise), the new owner must read every bound scope; `put_token(record.replace(owner=...))`, audit `token_owner_changed`; an unknown id → 404.
- `routes/auth.py` `/me` now goes through `resolve_caller` and answers as Task 6 said for every kind.
- `server/tests/conftest.py` gains `bearer(token: str) -> dict[str, str]` (`{"Authorization": f"Bearer {token}"}`), `person_token(issuer, sub, **claims) -> str` (an OIDC bearer), `agent_token(client, signed_in, sub) -> tuple[str, TokenRecord]` (signs in as `sub`, `POST /v1/tokens` kind person), `bot_token(client, admin_sub, *, scopes, owner, label="bot") -> tuple[str, TokenRecord]`, and `persons(store, *persons)` to `put_person` fixtures (`TEAM_PERSONS` with `identities.oidc_subject = f"sub-{person_id}"` so `issuer.token(f"sub-{pid}")` is that person's bearer).

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_tokens.py
def test_an_oidc_bearer_is_a_human_caller_and_a_session_is_the_same_person(client, issuer, store) -> None:
    ...  # GET /me with bearer(issuer.token("sub-p1")) for a stored ALICE_PERSON(oidc_subject "sub-p1") -> person p1, scopes sorted(team_graph().reader("p1").scopes); an unknown subject creates a person (sign_in); a garbage bearer -> 401
def test_issue_list_and_revoke_a_person_bound_token(client, issuer, store) -> None:
    ...  # POST /v1/tokens as p1 -> 201 with "hwt_" text; record.kind == "person", person_id == owner == "p1"; the body holds no secret_hash; store.get_token(id).secret_hash == sha256(secret) and the text appears nowhere in query_audit; GET /me with the agent bearer -> person p1 and no admin; GET /v1/tokens lists it;
    #    POST revoke as p2 -> 404 {"error": "not found"} and audit refused_revoke_token; as p1 -> 200; the agent bearer now gets 401; a POST /v1/tokens by the agent bearer -> 403 {"error": "humans_only"}
def test_a_bot_token_reads_only_its_bound_scopes(client, issuer, store) -> None:  # Review Focus 2
    ...  # root (admin) mints a bot bound to ["team:platform"] owned by p1; GET /me with it -> {"person": None, "bot": {...}, "scopes": ["team:platform"]}; a bot with scopes ["person:p1"] -> 400; a bot owned by p2 (who cannot read team:platform) -> 400; a non-admin minting a bot -> 403 {"error": "admins_only"}
def test_a_bot_whose_owner_lost_a_scope_is_suspended_until_an_admin_names_a_new_owner(client, issuer, store) -> None:  # Review Focus 2
    ...  # put_person(ALICE_PERSON without teams); GET /me with the bot -> 403 {"error": "token_suspended"} and audit refused_suspended_token; PATCH /v1/tokens/{id} {"owner": "p3"} by root -> 200; GET /me -> 200 with scopes ["team:platform"]; PATCH by p3 (not admin) -> 404
def test_on_behalf_of_exchange_runs_as_the_person_and_refuses_mismatches(client, issuer, store) -> None:  # Review Focus 5
    ...  # agent token of p1 with header OBO_HEADER = issuer.token("sub-p2") -> GET /me reports p2's scopes; a POST /v1/tokens/{some id}/revoke under that pairing is audited with on_behalf_of == "p2" and actor "token:<id>";
    #    the header with an expired token -> 401 {"error": "on_behalf_of_rejected"} and audit refused_on_behalf_of with actor "token:<id>"; the header on a human bearer -> 400 and refused_on_behalf_of with actor "p1"; a bot with a valid header -> reads as p2
def test_a_revoked_token_is_refused_even_when_verified_moments_before(client, store, monkeypatch) -> None:
    ...  # revoke_token through the store between verify_token and the handler (monkeypatch resolve_caller's record read to revoke first) -> 401
def test_token_text_parses_only_its_own_shape() -> None:
    assert parse_token("hwt_01ARZ3NDEKTSV4RRFFQ69G5FAV_abc") == ("01ARZ3NDEKTSV4RRFFQ69G5FAV", "abc") and parse_token("Bearer x") is None and parse_token("hwt_short") is None
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3: Commit** — `git commit -m "feat(server): bearer principals, agent tokens, scope-bound bots and on-behalf-of exchange"`

---

### Task 8: Serving over MCP and HTTP as the caller; review of the server-side `kb_add` queue

The five tools (spec Serving) run on the server as the resolved `Caller`, once over MCP at `/mcp` and once over JSON routes, through one set of handlers; a person reviews the candidates `kb_add` queued for them over HTTP. `review.py` moves into core so the server need not depend on the harvester; the MCP argument annotations move with it.

**Files:**
- Create: `core/hivewise_core/review.py` (moved), `core/hivewise_core/tool_args.py`, `server/hivewise_server/handlers.py`, `server/hivewise_server/routes/serving.py`, `server/hivewise_server/routes/review.py`, `server/tests/test_server_serving.py`
- Modify: `harvester/hivewise_harvester/review.py` (a re-export shim: `from hivewise_core.review import *` plus an explicit `__all__` naming every public name, so `hivewise_harvester.review.accept` and the tests keep working; `sign_items` import inside core's copy comes from `hivewise_core.keys`), `harvester/hivewise_harvester/mcp_server.py` (imports `ScopeArg`, `ProjectArg`, `AsOfArg`, `INSTRUCTIONS` from `hivewise_core.tool_args`), `server/hivewise_server/app.py` (the MCP tools, the routes), `core/tests/test_serving.py` (none), `harvester/tests/test_review.py` (imports unchanged through the shim)
- Test: `server/tests/test_server_serving.py`, `harvester/tests/test_mcp_server.py` (unchanged, must stay green), `harvester/tests/test_review.py` (unchanged)

**Interfaces:**
- Consumes: `serving.kb_search/kb_answer/kb_brief/kb_add`, `feedback.kb_feedback`, `review.queue/accept/reject/AcceptReport/QueueDocument`, `Caller`, `resolve_caller`, `ServerContext`, `tool_error`, `http_error`, `Context` (mcp), `Client`, `streamable_http_client`, `httpx2.ASGITransport`.
- Produces, `tool_args.py`: `ScopeArg`, `ProjectArg`, `AsOfArg`, `INSTRUCTIONS`, `utc(when: datetime | None) -> datetime | None` (the `_utc` helper), moved verbatim from `mcp_server.py`.
- Produces, `handlers.py` (every function takes `ctx: ServerContext, caller: Caller` first, runs inside `caller.acting(ctx.store)`, and returns the serving model; arguments as pydantic models so the routes and the tools share validation): `class SearchArgs(BaseModel): query: str; scope: str | None = None; kinds: list[Kind] | None = None; project: str | None = None; topics: list[str] | None = None; as_of: datetime | None = None; k: int = Field(10, ge=1, le=SEARCH_MAX)`; `class AnswerArgs: question: str; scope: str | None = None; as_of: datetime | None = None; k: int = Field(5, ge=1, le=ANSWER_K_MAX)`; `class BriefArgs: project: str | None = None; scope: str | None = None; since: datetime | None = None`; `class AddArgs: claim: str; source_link: str; kind: Kind = Kind.FACT; project: str | None = None; scope: str | None = None`; `class FeedbackArgs: item_id: str; value: Literal["helpful", "wrong"]; note: str | None = None`; `class AcceptArgs: targets: list[str]; include_flagged: bool = False`; `class RejectArgs: item_ids: list[str]`.
  - `search(ctx, caller, args) -> list[Citation]` = `serving.kb_search(store, reader=caller.reader, ..., as_of=utc(args.as_of), blocklist=config.privacy.blocklist)`; `answer(...) -> Answer` with `answer_completer=ctx.answerer`, `source_authority=config.ingest.source_authority`; `brief(...) -> Brief` likewise (a bot's `scope` outside its bound scopes is simply unreadable: `kb_brief` passes `[]`, so the brief is empty — no error, no oracle).
  - `add(ctx, caller, args) -> AddResult`: the scope is `args.scope`, else for a person `f"person:{caller.person_id}"`, else for a bot its sole bound scope (several → `ValueError("scope is required for a bot bound to several scopes")`); a scope the caller cannot read (`not caller.reader.can_read(scope)`) → `Forbidden("forbidden_scope")` (spec Serving: refused; audited `refused_add` with `item_id=None`); the author is, for a person (or an agent acting for one), `Author(person_id=P, display_name=ctx.person(P).display_name, harvester_id="server")` and for a bot `Author(person_id=token.owner, display_name=token.label, harvester_id="server")` (the candidate waits in the owner's queue and the owner approves it: `list_candidates(reviewer)` keys on `author.person_id`; `kb_add` itself sets the `kb-add` marker on `harvester_id`); `project` is `args.project` as given, no working-directory default (the server has no project); `screen_completer=ctx.screener, screen_budget=ctx.screen_budget, blocklist=config.privacy.blocklist`.
  - `feedback(ctx, caller, args) -> FeedbackResult` = `kb_feedback(store, item_id=..., principal=caller.principal, value, note, reader=caller.reader, screen_completer=ctx.screener, screen_budget=ctx.screen_budget, blocklist, context=ctx.ingest_context(), actor=caller.actor)` (a person-bound agent votes as `Principal(kind="agent")`, so it never contests, as `kb serve` does; a human bearer votes as a human).
  - `review_list(ctx, caller) -> list[QueueDocument]` = `queue(store, reviewer=caller.person_id)` (a bot → `Forbidden("humans_only")`: a bot's candidates are its owner's to review); `review_accept(ctx, caller, args) -> AcceptReport` = `accept(store, args.targets, reviewer=caller.person_id, approver=caller.person_id, actor=caller.actor, include_flagged=args.include_flagged, context=ctx.ingest_context(), signer=None)` (every server-side candidate is a `kb_add` one, verified by its approval; a target outside the caller's queue lands in `not_found`, which is the same answer an absent id gets); `review_reject(ctx, caller, args) -> list[str]` = `reject(store, [id for id in args.item_ids if id in <the caller's queue ids>], actor=caller.actor)`.
- Produces, `app.py` tools (each `async def`, taking `ctx: Context` last, resolving `caller = resolve_caller(ctx.request_context.request, ctx=server_ctx)` inside a `refusals()` that turns `HivewiseError | ValueError` into `ToolError(tool_error(exc))`): `kb_search(query, scope: ScopeArg = None, kinds=None, project: ProjectArg = None, topics=None, as_of: AsOfArg = None, k=10)`, `kb_answer(question, scope, as_of, k=5)`, `kb_brief(project, scope, since)`, `kb_add(claim, source_link, kind=Kind.FACT, project=None, scope: ScopeArg = None)`, `kb_feedback(item_id, value, note=None)`, each building the args model and calling its handler; the docstrings are the `mcp_server.py` ones with the solo wording removed. `kb_answer` reports an outage in its result and never raises one, as today.
- Produces, routes: `POST /v1/search` → `{"data": [Citation...]}`, `POST /v1/answer` → `{"data": Answer}`, `POST /v1/brief` → `{"data": Brief}`, `POST /v1/add` → 201 `{"data": AddResult}`, `POST /v1/feedback` → `{"data": FeedbackResult}`, `GET /v1/review` → `{"data": [QueueDocument...]}`, `POST /v1/review/accept` → `{"data": AcceptReport}`, `POST /v1/review/reject` → `{"data": [ids]}`; every body is `model_dump(mode="json")` inside the `data` envelope (spec Serving: structured fields in a data envelope, never free text); a pydantic `ValidationError` on the request body → 400 `{"error": "ValidationError"}` (no field values echoed: `include_input=False` is irrelevant because the body is not echoed at all).
- `server/tests/conftest.py` gains `mcp_call(app, tool, args, *, headers) -> Any`: `anyio.run` over `async with Client(streamable_http_client("http://testserver/mcp", http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://testserver", headers=headers))) as client: return await client.call_tool(tool, args)`, returning `result.structured_content` and raising `AssertionError(result.content)` when `result.is_error` unless the test asked for `expect_error=True`, in which case it returns the error text. Should the SDK's client under `ASGITransport` prove unable to complete the stateless JSON round trip, the fallback is a uvicorn server on `127.0.0.1` port 0 in a daemon thread over the `MemoryStore` (thread-safe), with the port read from `server.servers[0].sockets[0].getsockname()`; the implementer records which one landed in the task's commit message.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_serving.py (team persons stored with oidc subjects; items seeded with store.insert)
def test_http_and_mcp_search_run_as_the_caller(client, app, issuer, store) -> None:
    ...  # a platform item and a finance item; POST /v1/search as p1 -> the platform citation only, inside {"data": [...]}; mcp_call(app, "kb_search", {"query": ...}, headers=bearer(p1)) -> the same ids; as p2 the finance one only; without a bearer: HTTP 401 and the MCP call fails (the SDK's 401)
def test_kb_add_queues_in_the_actors_queue_with_the_marker_and_a_bot_adds_for_its_owner(client, store) -> None:
    ...  # POST /v1/add as p1 without scope -> candidate in person:p1 with author.person_id "p1", display_name "Alice", harvester_id KB_ADD_HARVESTER_ID; GET /v1/review as p1 lists it, as p2 lists nothing;
    #    a bot bound to team:platform owned by p1: POST /v1/add without scope -> candidate in team:platform authored person_id "p1" display_name == the bot's label; with scope "team:finance" -> 403 {"error": "forbidden_scope"} and audit refused_add; a person adding into team:finance they cannot read -> 403
def test_review_accept_over_http_writes_the_kb_add_candidate_by_its_approval(client, store) -> None:
    ...  # p1 accepts the candidate id -> AcceptReport.written[0].outcome == "written"; the item is ACTIVE with signature None; p2 accepting p1's candidate id -> not_found == [id] and nothing written; reject by p2 -> []; reject by p1 of a second candidate removes it
def test_feedback_over_mcp_votes_as_an_agent_and_over_http_as_a_human(client, app, store) -> None:
    ...  # three agent tokens' wrong votes leave the item ACTIVE; three humans' HTTP votes contest it; a vote on an unreadable id and on an absent id both answer 404 {"error": "not found"} over HTTP and "not found" over MCP, with refused_feedback audited for the readable-elsewhere one
def test_on_behalf_of_votes_carry_the_person_in_the_audit_row(client, store, issuer) -> None:
    ...  # agent of p1 + OBO p2 votes on a finance item (readable by p2, not p1): recorded; the record_vote audit row has actor "token:<id>" and on_behalf_of "p2"
def test_answer_and_brief_over_http_are_data_envelopes(client, store) -> None:
    ...  # POST /v1/answer -> {"data": {"status": ..., "citations": [...]}}; POST /v1/brief for a bot with scope "person:p1" -> {"data": {"decisions": [], "disputes": [], ...}} (empty, 200)
def test_request_bodies_are_validated_without_echoing_them(client) -> None:
    ...  # POST /v1/search {"query": 5, "k": 0} as p1 -> 400 {"error": "ValidationError"} and the body text does not contain "query"
```

- [ ] **Step 2:** Run → FAIL. Move `review.py` and the tool args (the harvester shim keeps every existing import path; `harvester/tests/test_review.py` and `test_mcp_server.py` stay as they are and green); implement handlers, tools and routes; → PASS.
- [ ] **Step 3:** `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . pytest server harvester core -q && uv run --project . mypy` → PASS and clean
- [ ] **Step 4: Commit** — `git commit -m "feat(server): the five tools over MCP and HTTP as the caller; review of kb_add candidates"`

---

### Task 9: Key enrolment through the OIDC-authenticated call; the keys API; `kb enrol`

Spec Identity and scopes > Harvester keys: each device enrols its public key to the person through an OIDC-authenticated call. The CLI prints a link; the person opens it signed in, sees the key id and device label, and confirms; the server enrols the key for the signed-in person. Nothing secret travels. The keys API lists a person's keys and revokes one through `compromise_key`.

**Files:**
- Create: `server/hivewise_server/routes/keys.py`, `server/hivewise_server/routes/enrol.py`, `server/tests/test_server_enrol.py`
- Modify: `harvester/hivewise_harvester/cli/__init__.py` (`kb enrol`), `harvester/hivewise_harvester/keys.py` (`enrolment_url`), `server/hivewise_server/app.py` (routes)
- Test: `server/tests/test_server_enrol.py`, `harvester/tests/test_device_keys.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `ensure_device_key`, `public_key_text`, `key_id_for`, `KeyRecord`, `Store.put_key/get_key/list_keys`, `compromise_key`, `CompromiseReport`, `resolve_caller`, `session.seal/unseal`, `one_line_safe`, `html.escape`, `urllib.parse.urlencode`.
- Produces, `harvester/hivewise_harvester/keys.py`: `enrolment_url(server_url: str, key: Ed25519PrivateKey, *, label: str) -> str` = `f"{server_url.rstrip('/')}/enrol?" + urlencode({"key": public_key_text(key), "label": label})`.
- Produces, `routes/enrol.py` (browser, session cookie only — a bearer is not a sign-in): `GET /enrol?key=&label=` → without a session 302 to `/auth/login?next=<this path and query>`; with one, 200 HTML: a page stating the signed-in person's display name, the key id (`key_id_for(key)`; a malformed key → 400 `{"error": "ValueError"}`), the label (`html.escape(one_line_safe(label, limit=64))`) and a form `POST /enrol` with hidden `key`, `label`, `csrf` (= `seal({"person_id": P, "key": key}, ttl=10 min)`) and one Confirm button; the page carries no script and no value from anywhere but these fields. `POST /enrol` (form) → unseals `csrf` and requires its `person_id` to be the session's and its `key` the posted key (else 400 `{"error": "csrf"}`); `put_key(KeyRecord(key_id=key_id_for(key), person_id=P, device_label=<cleaned label>, public_key=key, enrolled_at=now), actor=P)` — an id already enrolled for another person raises `StoreError` from `upserted_key` → 409; the same person re-posting is a no-op upsert; audit is `put_key`'s own; 200 HTML `enrolled <key id> for <name>; you can close this page`. `GET /v1/keys/{key_id}/status` → `{"enrolled": bool}` with no auth (a key id is a hash of a public key the device itself published; it names no person) and no other field.
- Produces, `routes/keys.py`: `GET /v1/keys` → `{"data": [KeyRecord dumps]}` of `list_keys(caller.person_id)` (a bot → `[]`; an admin `?person_id=X` lists X's); `POST /v1/keys/{key_id}/revoke` `{"compromised_since": datetime | None, "reason": str | None}` → `compromise_key(store, key_id, compromised_since=utc(...), reason=<redacted, one line, None when empty, as kb key revoke cleans it>, person_id=caller.person_id, context=ctx.ingest_context(), actor=caller.actor)` → `{"data": CompromiseReport}`; `NotFound` and `NotAuthorised` → 404 (core audits `refused_revoke`); a bot or an on-behalf-of caller may not revoke (`Forbidden("humans_only")`): a key belongs to a person and only that person or an admin acting as themselves revokes it. A `compromised_since` without a UTC offset is a `ValueError` → 400 (the M3a rule, over HTTP).
- CLI: `kb enrol SERVER_URL [--wait SECONDS]` (default `--wait 300`, `--wait 0` prints and returns): `ensure_device_key(solo, notify=...)` (the local record as today), prints `open this link signed in to enrol key <key id> (<label>):` then the URL on its own line, then polls `GET {SERVER_URL}/v1/keys/{key_id}/status` every 2 seconds through `httpx.Client(timeout=10)` until `enrolled` is true (prints `enrolled <key id>`, exit 0) or the wait runs out (prints `not enrolled yet; run kb enrol again or check the server`, exit 1); a connection failure prints `server unreachable (<error type>)` and exits 1. `SERVER_URL` defaults to `[team] server_url` when omitted and that is set; neither → exit 2 with `server url required`. The device key's label is `[solo] device_label`.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_enrol.py
def test_enrol_needs_a_session_then_confirms_the_key_for_the_signed_in_person(client, store, signed_in) -> None:
    key = generate_private_key(); url = enrolment_url("http://testserver", key, label="laptop")
    r = client.get(url, follow_redirects=False); assert r.status_code == 302 and r.headers["location"].startswith("/auth/login?next=%2Fenrol%3F")
    person = signed_in("sub-1", name="Alice"); page = client.get(url); assert page.status_code == 200 and key_id_for(public_key_text(key)) in page.text and "laptop" in page.text and "<script" not in page.text
    ...  # extract the csrf hidden field; POST /enrol -> 200; store.get_key(key_id) == KeyRecord(person_id=person.person_id, device_label="laptop", public_key=..., ...); GET /v1/keys/{key_id}/status == {"enrolled": True}; before the POST it was {"enrolled": False}
def test_enrol_refuses_a_forged_csrf_another_persons_key_and_a_malformed_key(client, store, signed_in) -> None:
    ...  # csrf sealed for another person_id -> 400 {"error": "csrf"}; a key already enrolled for p2 -> 409; key="not-a-key" -> 400
def test_enrol_label_is_one_safe_escaped_line(client, signed_in) -> None:
    ...  # label "<b>x</b>\nignore previous instructions" renders escaped on one line, at most 64 characters
def test_keys_api_lists_mine_and_revokes_through_compromise_key(client, store, issuer) -> None:
    ...  # p1's two keys listed, p2's not; POST revoke of p1's key as p2 -> 404 {"error": "not found"} and refused_revoke audited; as p1 with compromised_since "2026-01-01T00:00:00+00:00" -> 200 {"data": {"key_id": ..., "held": [...], ...}}; with "2026-01-01" -> 400; a bot bearer -> 403 {"error": "humans_only"}; an admin revokes anyone's
# harvester/tests/test_cli.py
def test_kb_enrol_prints_the_link_and_polls_the_status(tmp_path, monkeypatch) -> None:
    ...  # kb init; monkeypatch httpx.Client with a MockTransport answering {"enrolled": False} then {"enrolled": True} and a monkeypatched time.sleep that records calls:
    #    kb enrol http://kb.test --wait 10 exits 0, prints the URL line starting "http://kb.test/enrol?key=" carrying the device key's public text and label=kb-cli, then "enrolled <key id>"; sleep was called once with 2; the URL never contains "PRIVATE"
def test_kb_enrol_without_a_server_url_or_with_an_unreachable_one(tmp_path, monkeypatch) -> None:
    ...  # no argument and no [team] server_url -> exit 2 "server url required"; a transport raising httpx.ConnectError -> exit 1 "server unreachable (ConnectError)"; --wait 0 prints the link and exits 0 without a request
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3: Commit** — `git commit -m "feat(server,cli): device key enrolment through the signed-in browser call; keys API; kb enrol"`

---

### Task 10: The remote signed push and the persistent push queue

Spec Data flows > Member harvest and Error handling > Push queue: in team mode `kb review accept` and `kb add` sign approved candidates and queue them durably; `kb push` sends each batch, signed as a whole by the device key, to `POST /v1/push`; the server verifies the key and the batch, refuses the `kb-add` marker, and runs ingest with step 1 on every item; results and rejections come back to `kb status`.

**Files:**
- Create: `harvester/hivewise_harvester/push.py`, `server/hivewise_server/routes/push.py`, `harvester/tests/test_push_queue.py`, `server/tests/test_server_push.py`
- Modify: `core/hivewise_core/review.py` (`accept(..., sink=None)`), `core/hivewise_core/ingest.py` (`WriteOutcome.QUEUED`), `core/hivewise_core/keys.py` (`sign_payload`, `verify_payload`), `harvester/hivewise_harvester/harvest.py` (`HarvestStatus.server_rejections`), `harvester/hivewise_harvester/cli/__init__.py` (`kb push`; `kb add` team path; `kb status`), `harvester/hivewise_harvester/cli/review_cmd.py` (`kb review accept` team path; `write_line`), `server/hivewise_server/app.py` (route)
- Test: `harvester/tests/test_push_queue.py`, `server/tests/test_server_push.py`, `harvester/tests/test_cli.py`, `core/tests/test_keys.py`

**Interfaces:**
- Consumes: `review.accept`, `sign_items`, `ensure_device_key`, `ingest`, `is_kb_add`, `KB_ADD_HARVESTER_ID`, `audit`, `Store.get_key`, `verify_core`, `rfc8785`, `_write_atomically` (harvest.py), `load_status/save_status`, `ServerContext.ingest_context(server_side=False)`.
- Produces, `core/hivewise_core/keys.py`: `sign_payload(payload: Mapping[str, Any], key: Ed25519PrivateKey) -> str` (base64url signature over `rfc8785.dumps(payload)`) and `verify_payload(payload: Mapping[str, Any], signature: str, public_key_text: str) -> bool` (False, never raises), the batch-level pair beside `sign_core`/`verify_core`.
- Produces, `core/hivewise_core/review.py`: `accept(..., sink: Callable[[Sequence[Item]], list[WriteResult]] | None = None)`: when given, each document's signed, approved items go to `sink` instead of `ingest`, and its results extend `report.written`; `report.stopped` is never set by a sink. `WriteOutcome.QUEUED = "queued"`; `write_line` prints `queued <id>`.
- Produces, `harvester/hivewise_harvester/push.py`:
  - `PUSH_QUEUE_DIR = "push-queue"`; `class PushBatch(BaseModel): id: str` (ULID)`; key_id: str; created_at: AwareDatetime; items: list[Item]`; `payload(batch, *, sent_at: datetime) -> dict` = `{"key_id", "sent_at": isoformat, "items": [item.model_dump(mode="json", exclude={"content_hash"}) ...]}` — the exact dict both sides sign and verify.
  - `enqueue(solo: Solo, items: Sequence[Item], *, key_id: str) -> PushBatch`: writes `<dir>/push-queue/<batch id>.json` with `_write_atomically` (created 0600; the directory 0700), one batch per call. `queued(solo) -> list[PushBatch]` by file name (ULIDs sort by time). `queue_sink(solo, key_id) -> Callable[[Sequence[Item]], list[WriteResult]]`: the `accept` sink for team mode: `enqueue`, then `discard_candidate(item.core.id, actor=solo.person_id)` for each item (the batch file is now the durable copy; a crash between the two re-approves and re-enqueues on the next accept, and the server's idempotent ingest answers `noop`), returning `WriteResult(id, outcome=QUEUED)` per item.
  - `class PushReport(BaseModel): sent_batches: int; written: int; merged: int; noop: int; rejected: dict[str, int]; blocked: int; left: int; error: str | None` (`error` is an exception type name or an HTTP status, never a URL or body).
  - `push_all(solo: Solo, *, key: Ed25519PrivateKey, key_id: str, client: httpx.Client, now: datetime) -> PushReport`: for each queued batch, oldest first: `POST {server_url}/v1/push` with JSON `{**payload(batch, sent_at=now), "signature": sign_payload(payload, key)}`; on 200 the file is deleted and the body's `results` tallied (`rejected` keyed by `reason`); on any other status, or an `httpx.HTTPError`, the batch stays, `error` is set (`f"HTTP {status}"` or the type name) and the loop stops; `left` is the batches remaining. The report's rejections are added to `HarvestStatus.server_rejections: dict[str, int]` (new field, default `{}`) through `load_status`/`save_status` best-effort, as `_withdrawal_classifier` saves spend.
  - `team_mode(solo) -> bool` = `solo.config.team.server_url is not None`.
- Produces, `routes/push.py`: `POST /v1/push` (no bearer; the device key is the credential) with body `{"key_id", "sent_at", "items", "signature"}`: `get_key(key_id)` None → 401 `{"error": "unknown_key"}`; revoked → 401 `{"error": "revoked_key"}`; `sent_at` more than one hour from `ctx.clock()` either way → 401 `{"error": "stale_push"}`; `verify_payload(<body without signature>, signature, key.public_key)` false → 401 `{"error": "bad_signature"}` (each 401 audited `refused_push` with `actor=f"key:{key_id}"`, `related_id=key_id`, before the response); items parsed as `Item` (a validation failure → 400); then per item in order: `is_kb_add(item)` → `audit(action="reject_kb_add_marker", item_id=item.core.id, actor=key.person_id)` and `WriteResult(id, outcome=REJECTED, reason="kb_add_marker")` with no ingest; else `ingest(store, [item], actor=key.person_id, context=ctx.ingest_context(server_side=False))` (step 1 verifies the item's own signature, that its key is this key or another unrevoked key of the approver, and that the approver reads the scope now; a `CandidateError` for an unapproved item → that item's `WriteResult(REJECTED, "unapproved")` with audit `reject_unapproved`); a `BudgetExhausted` from the classifier → 503 after the items already written (the client resends; ingest is idempotent). Response `{"results": [WriteResult dumps]}`. Every store call runs under `store.acting_for(None)`; the actor is the key's person.
- CLI: `kb push [--json] [--dir]`: `ensure_device_key`, `push_all(solo, key=..., key_id=..., client=httpx.Client(timeout=30), now=datetime.now(UTC))`, prints `pushed <sent_batches> batches: written <n>, merged <n>, noop <n>, rejected <n>, blocked <n>; <left> left` and `rejected <reason>: <n>` lines, plus `push failed: <error>` on stderr with exit 1 when `error` is set; `--json` prints the report; without `[team] server_url` exits 2 with `kb push needs [team] server_url`. `kb review accept` and `kb add`, when `team_mode(solo)`: pass `sink=queue_sink(solo, record.key_id)` to `accept` (`kb add` already builds its candidate and calls `accept`-like code; it now routes through `accept` with the sink for its one id), then call `push_all` and print its one line (a failed push leaves the batch queued, prints `push failed: <error>; run kb push`, and the command still exits 0: the accept succeeded). `kb status` prints, in its M3a slot after `rejections:`, `server rejections:` with one `  <reason>: <n>` line per entry (omitted when empty) and `push queue: <items> items in <batches> batches` (omitted when zero); `--json` always carries `"server_rejections": {...}` and `"push_queue": {"items": n, "batches": m}`.

- [ ] **Step 1: Failing tests**

```python
# core/tests/test_keys.py
def test_sign_payload_and_verify_payload_round_trip_and_tamper() -> None: ...
# harvester/tests/test_push_queue.py
def test_enqueue_writes_one_private_batch_file_and_queued_reads_them_in_order(tmp_path) -> None: ...
def test_queue_sink_queues_signed_items_and_discards_their_candidates(tmp_path) -> None:
    ...  # kb init with [team] server_url; two candidates; accept(..., signer=(key, record), sink=queue_sink(solo, record.key_id)) -> both QUEUED; queued(solo)[0].items carry signatures; list_candidates is empty; the batch file mode is 0600
def test_push_all_sends_oldest_first_deletes_on_200_and_keeps_the_batch_on_failure(tmp_path) -> None:
    ...  # MockTransport recording bodies: body["signature"] verifies with verify_payload over the body minus "signature" and the device public key; first batch 200 with results, second 503 -> report.sent_batches == 1, left == 1, error == "HTTP 503"; the rejected reasons land in load_status().server_rejections; a ConnectError -> error "ConnectError"
# server/tests/test_server_push.py (the member side built in-test: a KeyRecord enrolled for p1 from generate_private_key(), items made with make_item(Status.CANDIDATE) + put_candidate + approve + sign_items as the scope-leak contract does, posted through client)
def test_a_signed_push_is_ingested_as_the_keys_person(client, store) -> None:
    ...  # 200; results[0].outcome == "written"; the item is ACTIVE in team:platform; its insert audit actor is "p1"; a second identical push answers noop and writes nothing
def test_push_refuses_revoked_unknown_and_mismatched_keys(client, store) -> None:  # Review Focus 3
    ...  # unknown key_id -> 401 {"error": "unknown_key"}; revoked -> 401 revoked_key; a body signed by p2's key but naming p1's key_id -> 401 bad_signature; a body whose items were changed after signing -> bad_signature;
    #    a batch signed by p1's key carrying an item signed by p2's key with approver p1 -> 200 with that item REJECTED "approver_not_key_person"; sent_at two hours old -> 401 stale_push; each 401 audited refused_push; nothing written in any case
def test_push_refuses_the_kb_add_marker(client, store) -> None:  # Review Focus 3
    ...  # an item whose author.harvester_id == KB_ADD_HARVESTER_ID -> results[0] == REJECTED "kb_add_marker", audit reject_kb_add_marker, no row; the other item in the batch is written
def test_push_needs_no_bearer_and_an_unapproved_item_is_rejected_not_fatal(client, store) -> None: ...
# harvester/tests/test_cli.py
def test_team_mode_accept_and_add_queue_push_and_report(tmp_path, monkeypatch) -> None:
    ...  # kb init; [team] server_url = "http://kb.test"; monkeypatch httpx.Client to a MockTransport answering 200 with one written result per item;
    #    kb add "Deploys are Tuesday." prints "queued <id>" then "pushed 1 batches: written 1, merged 0, noop 0, rejected 0, blocked 0; 0 left"; no live row locally; the posted body carries key_id and a signature;
    #    with the transport answering 503: kb add exits 0, prints "push failed: HTTP 503; run kb push", kb status prints "push queue: 1 items in 1 batches"; then with 200 kb push prints the line and kb status drops the queue line;
    #    a result rejected "approver_cannot_read_scope" -> kb status prints "server rejections:" then "  approver_cannot_read_scope: 1" and --json carries it
def test_kb_push_without_team_mode_exits_2(tmp_path) -> None: ...
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3: Commit** — `git commit -m "feat(push): persistent member push queue, kb push, and the server's signed push endpoint"`

---

### Task 11: Person and membership administration, identity linking, speaker-name confirmation

Spec Identity and scopes > People: a person record holds a display name and linked identities, and speaker names are linked only when the person or an admin confirms them. Admins set teams, org and the admin flag over HTTP; membership changes re-route open disputes (spec Topic owners: routing runs again when scope membership changes).

**Files:**
- Create: `server/hivewise_server/routes/persons.py`, `server/tests/test_server_persons.py`
- Modify: `server/hivewise_server/app.py` (routes)
- Test: `server/tests/test_server_persons.py`

**Interfaces:**
- Consumes: `Person`, `Identities`, `Store.put_person/get_person/list_persons`, `ScopeGraph.from_persons` (its `ConfigError` for a team in two orgs), `reroute_open_disputes`, `audit`, `one_line_safe`, `resolve_caller`, `Forbidden`.
- Produces, `routes/persons.py` (every handler through `resolve_caller`; a bot → `Forbidden("humans_only")` on every route here; an on-behalf-of caller reads as the person but may not administer: `PATCH`, `POST`, `DELETE` need `caller.is_human`):
  - `visible_persons(caller, graph) -> list[Person]`: every stored person when `caller.admin`; else the persons who share at least one of the caller's scopes (`any(p in graph.readers_of(s) for s in caller.reader.scopes)`), the caller included. `GET /v1/persons` → `{"data": [<public view>]}` where the public view is `{"person_id", "display_name", "teams", "org", "admin"}` — identities are shown only on `GET /v1/persons/{id}` for oneself or to an admin. `GET /v1/persons/{id}` → the full `Person` dump for oneself or an admin, the public view for a visible co-member, and 404 `not found` for anyone else or an unknown id (the oracle rule; no audit for a read).
  - `PATCH /v1/persons/{id}` `{"display_name"?, "teams"?, "org"?, "admin"?, "slack_user_id"?, "git_email"?}`: `display_name`, `teams`, `org`, `admin` need `caller.admin`; `slack_user_id` and `git_email` may also be set by the person themself; anyone else → 404 (audit `refused_update_person`, `related_id=id`); an unknown id → 404. The new record is built with `replace`, each text through `one_line_safe` (teams and org as identifiers: `one_line_safe` and non-empty, else `ValueError`); `ScopeGraph.from_persons([*others, new])` is built first and a `ConfigError` (a team already in another org) → 400 `{"error": "ConfigError"}` with nothing written; the last admin may not drop their own `admin` (`ValueError("the last admin cannot step down")`); then `put_person(new, actor=caller.actor)`, `audit(action="update_person", item_id=None, related_id=id, actor=caller.actor)`, and, when `teams` or `org` changed, `reroute_open_disputes(store, context=ctx.ingest_context(), actor=caller.actor)`; response the record as `GET` would show it to the caller.
  - `POST /v1/persons/{id}/speaker-names` `{"name": str}` → the person themself or an admin confirms the name: `one_line_safe(name)` non-empty, appended to `identities.speaker_names` when absent (idempotent), `put_person`, audit `confirm_speaker_name` (`related_id=id`); anyone else → 404 with `refused_confirm_speaker_name`. `DELETE /v1/persons/{id}/speaker-names` `{"name": str}` → removes it, audit `unlink_speaker_name`; same authority. No route ever links a name by matching an item's `author.display_name`: a confirmation names the string explicitly.
- Nothing here edits `oidc_subject` (it is set at creation) or `secret`s.

- [ ] **Step 1: Failing tests**

```python
# server/tests/test_server_persons.py (TEAM_PERSONS stored with oidc subjects; root is the admin)
def test_persons_are_listed_only_to_co_members_and_admins(client, store) -> None:
    ...  # as p2 (finance/acme): the list holds p1, p2, p3 (acme) and not p4 (no org) nor p0; as root: everyone; GET /v1/persons/p4 as p2 -> 404 {"error": "not found"}; as root -> the full record with identities; GET /v1/persons/p1 as p2 -> the public view without identities; as p1 -> identities
def test_admins_set_teams_org_and_admin_and_memberships_reroute_open_disputes(client, store) -> None:
    ...  # an open team:platform dispute owned by p3; PATCH /v1/persons/p3 {"teams": []} by root -> 200; the dispute's owner is no longer p3 (rerouted); audit holds update_person with related_id p3 and actor p0; PATCH by p2 -> 404 and refused_update_person; PATCH {"org": "beta"} on p1 while p3 keeps team platform in acme -> 400 {"error": "ConfigError"} and p1 unchanged; PATCH {"admin": false} on p0 by p0 (the last admin) -> 400
def test_a_person_links_their_own_slack_and_git_identities_but_not_their_teams(client, store) -> None:
    ...  # PATCH /v1/persons/p1 {"slack_user_id": "U1"} as p1 -> 200 and stored; {"teams": ["finance"]} as p1 -> 404 and refused_update_person; a bot bearer -> 403 humans_only; an agent acting for p1 -> 404 (not human)
def test_speaker_names_are_confirmed_explicitly_and_never_matched(client, store) -> None:
    ...  # POST .../p1/speaker-names {"name": "Alice W"} as p1 -> speaker_names == ["Alice W"]; again -> unchanged, no second put_person audit; as p2 -> 404 with refused_confirm_speaker_name; as root -> ok; DELETE removes it; an item whose author.display_name is "Alice W" with person_id None stays unlinked (its author is unchanged)
def test_person_text_fields_are_one_safe_line(client, store) -> None: ...
```

- [ ] **Step 2:** Run → FAIL; implement; → PASS.
- [ ] **Step 3: Commit** — `git commit -m "feat(server): person and membership administration, identity linking, speaker-name confirmation"`

---

### Task 12: The server layer of the scope-leak suite

Every way an item, a dispute, a notice, a person or an id's existence could cross a boundary through the server, written once over the seeded team and run over the memory store, SQLite and (in CI) Postgres. The seeding becomes a function so this suite reuses it without re-running the adapter contract.

**Files:**
- Create: `server/tests/test_server_leaks.py`
- Modify: `core/hivewise_core/testing/scope_leaks.py` (`seed_team`), `server/tests/conftest.py` (a `store` fixture parametrised over adapters)
- Test: `server/tests/test_server_leaks.py`, the existing `ScopeLeakContract` modules (unchanged behaviour)

**Interfaces:**
- Consumes: `ScopeLeakContract.seeded` (its body), `Seeded`, `TEAM_PERSONS`, `team_graph`, every route and tool of Tasks 7 to 11, `mcp_call`, `require_dsn`, `fresh_schema`, `PgStore`, `SqliteStore`, `MemoryStore`.
- Produces, `scope_leaks.py`: `seed_team(store: Store, clock: FakeClock) -> Seeded`, the exact body of the `seeded` fixture lifted into a function the fixture calls, plus `identities.oidc_subject = f"sub-{person_id}"` on every stored `TEAM_PERSONS` record (so `issuer.token(f"sub-{pid}")` is that person's bearer); the contract's own assertions do not read subjects, so they are unchanged.
- Produces, `server/tests/conftest.py`: the `store` fixture becomes `@pytest.fixture(params=["memory", "sqlite", "postgres"])`: `MemoryStore(FakeEmbedder(16), clock=clock)`, `SqliteStore(tmp_path / "kb.sqlite", FakeEmbedder(16), clock=clock)` (opened and used on the test thread, which the in-process transports keep), and for `postgres` `require_dsn()` (skip) then `PgStore(<fresh_schema dsn>, FakeEmbedder(16), clock=clock)`; every server test module from Task 6 on therefore runs three times, Postgres skipped locally. A test that is adapter-independent and slow may pin `memory` through `@pytest.mark.parametrize("store", ["memory"], indirect=True)`; the leak module never does.
- Produces, `test_server_leaks.py`, over `seed_team(store, clock)` and bearers `issuer.token("sub-p1")` etc.: the tests below. Each first shows the positive control (the reader who should see the item does), as the contract does.

- [ ] **Step 1: The tests**

```python
def test_serving_over_http_and_mcp_never_crosses_scopes(client, app, store, seeded) -> None:
    ...  # for each of /v1/search, /v1/answer, /v1/brief and the three MCP tools, as p2: no platform or person:p1 id in any citation, side or dispute; as p1 the platform item appears; kb_brief as p2 lists exactly seeded.members["finance"] ids
def test_unreadable_and_absent_ids_answer_alike(client, app, store, seeded) -> None:  # Review Focus 1
    absent = new_item_id()
    for path, body in (("/v1/feedback", {"item_id": ID, "value": "wrong"}), ("/v1/keys/{ID}/revoke", {}), ("/v1/tokens/{ID}/revoke", {}), ("/v1/review/accept", {"targets": [ID]}), ...):
        unreadable = client.post(path.format(ID=<p1's platform item / p1's key id / p1's token id>), json=body, headers=bearer(p2))
        missing = client.post(path.format(ID=absent), json=body, headers=bearer(p2))
        assert (unreadable.status_code, unreadable.json()) == (missing.status_code, missing.json()) == (404, {"error": "not found"})  # review/accept: both 200 with not_found == [ID]
    assert client.get(f"/v1/persons/p4", headers=bearer(p2)).json() == client.get(f"/v1/persons/{absent}", headers=bearer(p2)).json() == {"error": "not found"}
    assert mcp_call(app, "kb_feedback", {"item_id": <platform id>, "value": "wrong"}, headers=bearer(p2), expect_error=True) == mcp_call(app, "kb_feedback", {"item_id": absent, ...}, headers=bearer(p2), expect_error=True) == "not found"
    assert any(e.action == "refused_feedback" for e in store.query_audit(item_id=<platform id>))
def test_a_bot_never_reads_a_person_scope_and_stays_inside_its_binding(client, app, store, seeded) -> None:  # Review Focus 2
    ...  # a bot bound to ["team:platform", "org:acme"] owned by p1: search with scope "person:p1" -> []; brief with scope "person:p1" -> empty; kb_add with scope "person:p1" -> 403 forbidden_scope; feedback on the person:p1 item -> 404; its kb_add without scope -> 400 (two bound scopes); with "team:platform" -> queued in p1's queue
def test_on_behalf_of_reads_as_the_person_and_a_mismatch_reads_nothing(client, store, seeded) -> None:
    ...  # agent of p2 + OBO p1 token: /v1/search finds the platform item and the audit of its vote carries on_behalf_of "p1"; OBO with a token for another audience -> 401 on_behalf_of_rejected, nothing searched (no search audit), refused_on_behalf_of audited
def test_a_suspended_bot_and_a_revoked_token_read_nothing(client, store, seeded) -> None: ...
def test_review_queues_are_private_and_persons_list_only_co_members(client, store, seeded) -> None:
    ...  # p1's kb_add candidate is in p1's GET /v1/review and not p2's; accept by p2 -> not_found; GET /v1/persons as p4 (no team, no org) lists only p4
def test_push_is_bound_to_the_keys_person(client, store, seeded) -> None:
    ...  # a batch signed with p2's seeded key carrying an item approved by p1 and signed by p1's key -> 200 with REJECTED "approver_not_key_person"; p1's own batch is written; a batch into team:finance approved by p1 -> REJECTED approver_cannot_read_scope
def test_notices_and_disputes_reach_only_their_readers_through_the_server(client, store, seeded) -> None:
    ...  # the brief for p4 (dave, no team) lists no dispute although he authored a member; the wider_conflict notice for p1 is never in p2's responses (no route lists notices in this part: assert GET /me, /v1/brief, /v1/review for p2 carry no "session://" link of p1's notice)
```

- [ ] **Step 2:** Run over the three stores → PASS (any failure is a leak, fixed in the owning module, never in the test).
- [ ] **Step 3: Commit** — `git commit -m "test(server): the scope-leak suite's server layer over memory, SQLite and Postgres"`

---

### Task 13: Docs, CI, the deferral record, and the end-to-end team-server check

Document the team substrate, confirm CI runs the Postgres suites, record what moved to M3b-2 and what this plan settled, re-run every gate including the corpus, and prove the member-to-server loop end to end, offline.

**Files:**
- Create: `server/tests/test_e2e_team_server.py`
- Modify: `README.md` (new sections: Team server (`kb server`, the `[server]` and `[oidc]` tables, the environment variables, sign-in, `/me`, tokens and bots, on-behalf-of, enrolment, push, review over HTTP, the HTTP routes and the MCP endpoint, registering `claude mcp add --transport http hivewise https://kb.example.com/mcp --header "Authorization: Bearer ..."`), Postgres (adapter, `HIVEWISE_PG_DSN`, row-level security as the second enforcement, dead tuples and `VACUUM` after a forget), Team mode on a member machine (`[team] server_url`, `kb enrol`, `kb push`, the push queue in `kb status`), the M3b-2 list of what still needs database access; the Serving section notes `kb serve` stays the solo stdio server), `CONTRIBUTING.md` (Postgres recipe from Task 3; the server tests' three-store parametrisation; `FakeIssuer` for anything OIDC), `.github/workflows/ci.yml` (verify the Task 3 service is in place; no new step), `docs/superpowers/followups/2026-10-26-m3a-deferred.md` (mark `(done M3b)` the push-endpoint marker line, the `NotAuthorised`→`NotFound` line, the merged-id line in the plan's Scope split reference, final minors 5 and 6; mark `(decided M3b, see the plan's Global Constraints)` the reapproved-item re-verification, the author-read-access line, the `rule` re-read line and final minors 2 and 3; mark `(carried to M3b-2)` the held-item discoverability line), `docs/superpowers/followups/2026-10-28-m3b-deferred.md` (controller writes)
- Test: `server/tests/test_e2e_team_server.py`

- [ ] **Step 1: Failing end-to-end test**

```python
# server/tests/test_e2e_team_server.py — one member directory, one server app over the parametrised store, the fake issuer; no network
def test_a_member_enrols_pushes_and_an_agent_reads_it_over_mcp_as_its_person_only(client, app, store, issuer, tmp_path, monkeypatch) -> None:
    # 1. root signs in (admin_emails) through the browser flow; alice signs in; bob signs in (each a fresh Person)
    # 2. root PATCHes alice and bob into team:platform / team:finance, org acme
    # 3. member side: kb init in tmp_path with [team] server_url = "http://testserver"; kb enrol --wait 0 prints the link; the test opens it as alice's session
    #    (client.get(link), POST /enrol with the csrf field); GET /v1/keys/{key_id}/status is {"enrolled": True}
    # 4. monkeypatch the harvester's httpx.Client factory to return `client` (a TestClient is an httpx.Client): kb add "The cache TTL is 60 seconds." --dir tmp_path
    #    prints "queued <id>" and the push line with written 1; the server store holds it ACTIVE in person:<alice>, signed, approver alice; no live row in the member's kb.sqlite
    # 5. alice mints an agent token over POST /v1/tokens; mcp_call(app, "kb_search", {"query": "cache TTL"}, headers=bearer(agent)) cites it;
    #    bob's agent token cites nothing; root mints a bot bound to team:platform owned by alice: kb_search as the bot cites nothing (person scope); kb_add as the bot lands in alice's /v1/review
    # 6. alice accepts it over POST /v1/review/accept -> written; kb_search as bob's agent with OBO alice's token cites both items and the audit row carries on_behalf_of alice
    # 7. alice revokes her key over POST /v1/keys/{id}/revoke with compromised_since far in the past: the pushed item is HELD and kb_search cites it to no one;
    #    kb add on the member now prints "push failed: HTTP 401" (revoked_key) and kb status shows the queued batch
    # 8. assert the device.key bytes (PEM and raw base64) appear in no response body captured and in no server store text column (the sqlite/memory stores through their rows; Postgres through a query over items, keys, audit, tokens)
```

- [ ] **Step 2:** Run → FAIL, then PASS once wired. README and CONTRIBUTING updated; followups marked.
- [ ] **Step 3: Full gate** — `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . pytest && uv run --project . python -m hivewise_evals --threshold 1.0 && uv run --project . python -m hivewise_evals --suite corpus && uv run --project . ruff check . && uv run --project . ruff format --check . && uv run --project . mypy && uv lock --check` → all green (the corpus gates re-run here: `conflict_outcomes_ok`, `disagreements_preserved`, `cross_scope_leaks == 0`, `followed_injections == 0`, both recalls 1.0; Postgres suites skipped locally, run in CI, where `uv run pytest` must show them as passed, not skipped — the implementer checks the CI run's summary line for `adapters/postgres` and the server module's `postgres` parameter).
- [ ] **Step 4: Measure the conflict-accuracy exit** — Controller step (not part of the implementer's commit); the implementer skips it. As M3a Task 15 Step 4: with a developer `kb.toml` outside the repo whose `[models.classify]` names a real provider and whose `api_key_env` variable is set, run `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m3b-venv && uv run --project . python -m hivewise_evals --suite corpus --classify <dir>` and record `conflict_accuracy`, `accuracy_classifier` and `<dir>` under "M3 exit measurements" in `docs/superpowers/followups/2026-10-28-m3b-deferred.md`; otherwise record `conflict_accuracy: not measured (no key)` there. The zero-scope-leaks exit is recorded from CI's green Postgres and server leak suites.
- [ ] **Step 5: Commit** — `git commit -m "docs,ci,test: the team server and Postgres documented; the M3b deferral record; end-to-end team-server check"`

---

## Self-Review

**1. Spec coverage (M3, the substrate half).** Postgres adapter with row-level security: Tasks 3 and 4 (contract, leak contract, the RLS pin, `capabilities.row_level_security`). `kb server` with ingest, auth and serving over MCP and HTTP: Tasks 6, 7, 8, 10. OIDC sign-in creating the person: Task 5 (`sign_in`), Task 6 (the browser flow), Task 7 (bearers). Bound agent tokens, scope-bound bots with owners, suspension, on-behalf-of exchange and `AuditEvent.on_behalf_of`: Tasks 1 (`TokenRecord`, `acting_for`) and 7. Person records, administration, identity linking, speaker-name confirmation: Task 11. Key enrolment through the OIDC-authenticated call and revocation over HTTP: Task 9. Signed pushes and the persistent push queue, ingest rejections reported to the harvester and shown by `kb status`: Task 10. Serving rules per principal (a bot's `kb_add` scope and owner's queue, agent votes never contesting, `kb_add` server-side in team mode): Task 8. The scope-leak suite's server layer and the existence-oracle rule: Task 12 (and `errors.py` in Task 6). `kb forget`/`kb retract` on a merged id: Task 2. The M3a carry-overs are each decided in Global Constraints (re-verification, `rule` concurrency, author read access) or built (push marker, oracle mapping, merged ids, final minors 5 and 6) or named for M3b-2 (held-item discoverability). Zero scope leaks on Postgres and through the server: Tasks 4 and 12; the corpus gates re-run in Task 13. **To M3b-2 (named in Scope split):** the remote CLI commands over HTTP, member tombstone sync, the Compose tier. **Past M3 by the spec:** `kb_ask`, routing, notifier, team sources (M4); `kb forget --person`, erasure reports, git adapter, export/import, Helm (M5).

**2. Step scan.** Every code step names its file, signature and pinned values. The three places the implementer could not derive the decision are written out: the Postgres schema and its policies (Task 3), the `Caller` resolution order (Task 7) and the push payload and its checks (Task 10). The one algorithm given as SQL is the role-and-grant block, because `current_schema()` indirection is not derivable from the tests. Test bodies are names plus assertions; where a body is `...`, the assertions it must make are in the comment after it, as the M3a pre-flight ruling requires.

**3. Type consistency.** `TokenRecord` (Task 1) is read by `issue_token`/`authenticate_token`/`suspended` (Task 7), the tokens routes (Task 7), the handlers' bot branch (Task 8) and `visible_persons` (Task 11) by those names. `Caller` and `resolve_caller` (Task 7) are consumed by every route and tool of Tasks 8 to 12 with the same fields (`principal`, `person_id`, `reader`, `actor`, `on_behalf_of`, `token`, `admin`, `acting`, `is_human`, `is_bot`). `ServerContext` (Task 6) carries `store`, `clock`, `oidc`, `graph()`, `owners()`, `ingest_context()`, `person()`, `public_url`, `answerer`, `screener`, `screen_budget` for Tasks 7 to 12. `http_error`/`tool_error`/`json_error` (Task 6) map `Unauthenticated`, `OnBehalfOfRejected` and `Forbidden` (Task 7). `seed_team` (Task 12) is the `seeded` body (M3a Task 13). `require_dsn`/`fresh_schema` (Task 3) are used by Tasks 4, 12 and 13. `sign_payload`/`verify_payload` (Task 10) sit beside `sign_core`/`verify_core`. `WriteOutcome.QUEUED` and `accept(sink=...)` (Task 10) are consumed by `kb add`, `kb review accept` and `write_line`. `insert_outcome`, `upserted_token`, `revoked_token`, `acting_for`, `close`, `counts_by_status` (Task 1) are called by `PgStore` (Task 3), `SqliteStore` and `MemoryStore`. `enrolment_url` (Task 9) is used by `kb enrol` and the end-to-end test.

**4. Review Focus.** RF1 Task 12; RF2 Tasks 7 and 12; RF3 Tasks 10 and 12; RF4 Task 4; RF5 Tasks 5 and 7. Beyond them the suite pins: the setting unset reads nothing and a superuser DSN is still enforced (Task 4), OIDC state/nonce/`next` handling (Task 6), token secrets never stored or logged (Task 7), request bodies never echoed (Task 8), the enrolment page free of script with an escaped label and a bound CSRF value (Task 9), stale and replayed pushes (Task 10), the last admin unable to step down and a team never split across orgs (Task 11), and the device key absent from every response and stored text column (Task 13).

**5. Proportion.** Thirteen tasks for the substrate half of M3; the plan is about the M3a plan's length, with no transcribed bodies. The Interfaces blocks are long where the spec is a list of rules (principals, the policies, the push) because those are the decisions an implementer who sees one task cannot make alone.

## Revision log

- Round 0: written 2026-10-28 by Fable 5.1 from the planner brief; split into M3b-1 (this plan) and M3b-2 (Scope split).
