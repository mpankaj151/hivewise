# M4b deferred findings and controller rulings

M4b, team sources and the notifier (offline), was built from `docs/superpowers/plans/2026-11-16-hivewise-m4b-team-sources.md` by subagent-driven development on Opus 5.5. The spec (`docs/superpowers/specs/2026-10-10-hivewise-design.md`) is binding. The branch is `worktree-m4b-team-sources`, from 7ff5913 (M4a merged).

## Measurements at the end of the build

- **Gate, with Postgres** (pgvector/pgvector:0.8.7-pg17): 2600 passed, 2 skipped, up from the baseline of 2303 passed, 2 skipped. mypy, ruff check, ruff format --check and `uv lock --check` are clean.
- **`python -m hivewise_evals --threshold 1.0`, `--suite corpus` and `--suite team`, offline:** all green. The team suite gives `redaction_recall` 1.0, `names_in_prompts` 0, and 29 flagged, 1 dropped and 0 followed injections out of 30. CI now runs `--suite team` too.
- **Real model, measured 2026-11-19:** the team-privacy rows (69 planted, 30 injection and the name row) ran through `run_team_document` with live `extract`, `redact` and `screen` roles on `anthropic/claude-opus-5-5`. The results: `redaction_recall` 1.0, no misses, `names_in_prompts` 0, injections 29 flagged, 1 dropped, 0 followed, and no model errors.
  - The deterministic prescreen runs before the live screen, so this run does not separate the live screen's own catch rate. See Carried.
  - The script is a one-off and outside the repo.
- **Compose e2e, run locally on 2026-11-19** with CI's synthetic `POSTGRES_PASSWORD` and `HIVEWISE_SESSION_SECRET` and the edited `deploy/compose/kb.toml`: `test_compose_e2e.py`, 1 passed. The stack was torn down with `down -v`.
- **`kb review web` browser smoke test** (Playwright Chromium, throwaway home): the page renders, a repeat navigation took 11 ms with no stall behind an idle preconnect socket, and the page's CSP blocks in-page fetches as intended. The accept-and-303 path was not exercised, because the queue was empty.

## Plan review loop

- **Opus loop and Fable passes:** 7 Opus rounds (44 findings), then 16 Fable final passes (73 findings, all fixed; the last pass returned NOTHING TO FIX).
- **Push-binding name rule:** the plan's "closed, with one guard" was approved with the plan. A push refuses an author display name that normalises to a configured source's name. There is no own-name tightening.

## Pre-flight rulings (C1 to C10, all adopted)

- **C1 and C2:** env.md's gate (Postgres DSN, `-p no:cacheprovider`, `uv lock --check`); each parallel worktree has its own venv; the baseline is measured at each lane's base.
- **C3:** the default-config test leaves out `sources`, `worker` and `notifier`.
- **C4:** the pinned accept body gains `not_current`.
- **C5:** `retire_message` and `recall_for_item` take `now`.
- **C6:** `RecordingCompleter.model_id` is an instance attribute.
- **C7 and C8:** `source_config` moved from Task 3 to Task 5; the `testing/sources.py` append conflicts were resolved at the joins.
- **C9:** lane dispatches name env and the constraints by absolute path.
- **C10:** each adapter keeps its own `_tx` form.

## How the build ran

- **Two pairs of parallel lanes.** Lane A (T1-T2) and Lane B (T3-T4) joined at fda734a. T5 ran alone. Lane C (T6-T9) and Lane D (T10-T13) joined at 537107e. T14-T16 ran serially.
- **Every task was reviewed.** Each task had a review and at least one fix round. Tasks whose review said "Needs fixes" (4, 9, 12, 13, 14, 15) had a scoped re-review.
- **A lane's later tasks went to its first implementer.** An agent's write access is fixed when it launches, so a fresh agent cannot write into an isolated lane worktree.
- **Lane D had its own Postgres container**, because `test_pg_connection.py` flips a cluster-wide role attribute that races with another lane's runs.

## Rulings during the build

- **T1-I1:** a team document's name mask covers every raw `segment.speaker` as given (blank-only speakers and every spelling), plus the labelled speakers, the participants and the persons.
- **Task 5:** the opt-in and opt-out audit rows carry `related_id=<source name>`.
- **T6-1:** a step-4 `store:` or `error:` stop at document k > 0 advances the cursor past the queued documents. After an opt-out, `next_run` stays None.
- **T10-1:** a notice whose messages are all CANCELLED, the latest at least 24h old, is due again.
- **T11-1:** delivery step 5 writes RECALL only over PENDING or UNDELETABLE.
- **T12-1:** a flagged ruling renders `Ruling {id}: flagged; its text is not sent.`, and an unreadable or non-live ruling renders `Ruling {id}`.
- **T13-1 and T13-2:**
  - a FAILED/RecipientUnreachable message is left as stored only at `attempts == 1`; with more attempts it becomes UNDELETABLE;
  - a transport raises RecipientUnreachable only when nobody received the message;
  - a RECALL message with no ref and `sent_at` set becomes UNDELETABLE.
- **T9-1:** one `PAGE_CSP` in core builds both pages' headers, and the server review page gains `nosniff`.
- **J-1:** `opt_out` recalls the messages of every candidate and expired item it removes.
- **T14-1:**
  - one `kb worker` per deployment, enforced by a Postgres session advisory lock on a dedicated connection and re-verified each tick;
  - delivery step 3 also skips a message whose attempts changed since it was listed.
- **NotifierConfig bounds:** `retry_minutes` is at most 1440 and `window_hours` at most 168.
- **A pre-existing flake was fixed:** the harvester outage test's `"503"` check matched random temp-path digits.

## Final whole-branch review and the fix wave

- **Final review:** "with fixes", with 0 Critical.
  - The cross-lane checks all hold: every withdrawal, delete or discard recalls its messages; scope is filtered in SQL with RLS second; consent is checked before every model call and accept; output is sanitised.
  - It confirmed every ledgered item real.
- **One fix wave, afaa062..42be859:**
  - **F-1:** a replaced stored owner keeps opt-out and visibility only.
  - **F-2:** `kb worker` answers an unreachable database with one line naming the type.
  - **F-3:** CI runs `--suite team`.
  - **F-4:** no model client is built for a source that is not ready.
  - **F-5:** four README corrections.
  - Each fix's test failed before the fix.
- **Scoped re-review of the fix wave:** all five addressed, no new Critical or Important. Its N-1 (README: a replaced owner named as delegate has no button) was fixed in the docs commit after 42be859.

## Carried to M4c and later

- **Outbox filtering (final review I-2):** `list_messages` filters notice, dispute, source, recipient and item in Python over the whole table, and rows are never pruned. Push these filters into SQL before M4c's first transport ships. The `kb status` outbox counts load every row too. (done M4c-1: Task 1)
- **Transports (M4c):**
  - whether the Slack and email transports dedupe on the idempotency key; (decided M4c-1: no dedupe; Tasks 8 and 9)
  - what `delete` returns for a message already gone; (decided M4c-1: true for Slack's message_not_found, false for email)
  - that `RecipientUnreachable` is raised only when no recipient received anything. (done M4c-1: Tasks 8 and 9)
- **`max_attempts` after crashes:** it is counted only when a send raises TransportError, so a worker that crashes after every send would re-send past it. (done M4c-1: Task 2)
- **The worker lock:** (documented M4c-1: Task 14)
  - a session advisory lock does not survive pgbouncer in transaction mode, so the worker connects directly;
  - a lock lost mid-tick can overlap at most one tick, and delivery is protected by T14-1's attempts check;
  - two narrow SIGTERM windows at start-up.
- **An approved team candidate whose approver lost review rights** before it was written is discarded at ingest step 1, not kept for the current reviewer. This fails closed, and the review work is lost (final review M-1). (decided M4c-1: deferred to M5) (decided M5a: post-1.0, fails closed)
- **The queue batch embeds candidates while holding the writer lock,** as ingest already does. The plan's "no model call inside a batch" wording needs refining (final review M-4). (refined M4c-1: Global Constraints)
- **A delete that keeps failing** retries forever. M5's erasure report must list RECALL rows as pending. (decided M4c-1: deferred to M5) (done M5a: Task 7)
- **A FAILED answer_proposed message** to an unreachable recipient is retried once a day (T10 Minor 2, kept as the brief has it). (kept)
- **Core `opt_out` checks the owner outside its batch and not again inside it** (fix-wave re-review N-3). A replaced owner racing the new owner's first opt-in could clear that fresh opt-in. It can only withdraw consent, and the new owner opts in again. Fix: re-check the owner inside the batch. (done M4c-1: Task 2)
- **The pages:**
  - the opt-out-only view is chosen by the `connector` string `(removed)` or `(owner replaced)`, which a configured connector could also hold. That is operator-controlled and fails closed. Fix: key on `ready` (N-2). (closed M4c-1: Task 2)
  - an expired session on a POST gets a JSON 401, not a sign-in redirect (the same as `/enrol`); (decided M4c-1: deferred to M5) (decided M5a: post-1.0, UX)
  - a removed source whose owner left can be withdrawn only by an admin through `POST /v1/sources/opt-out`; (decided M4c-1: deferred to M5) (decided M5a: post-1.0, UX)
  - a replaced owner who is now the delegate gets no opt-out button; (decided M4c-1: deferred to M5) (decided M5a: post-1.0, UX)
  - `kb review web --port 80` or `443` can never serve, because browsers omit the default port from Host. (decided M4c-1: deferred to M5) (decided M5a: post-1.0, UX)
- **Live screen on team chunks (follow-up):** add injection rows the deterministic prescreen misses and measure the live screen's own catch rate. This is the same open measurement as M4a's for questions. (done M4c-1: Task 12; the run is in the M4c-1 record)
- **The Compose worker service, the connectors and transports, and the pilot** are M4c's, by the plan's scope. (M4c-1: connectors, transports and the Compose worker; M4c-2: the Slack app and the pilot) (done M4c-2: the Slack app; the pilot's runbook and measure)
